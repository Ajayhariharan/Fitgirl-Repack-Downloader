from __future__ import annotations

import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from playwright.sync_api import sync_playwright
from pydantic import BaseModel

from browser_factory import open_browser_context
from downloader import AutomationDownloader, ManualInterventionError
from link_extractor import extract_links_from_raw_input, fetch_links_from_url
from models import AppConfig, DownloadPart, PartStatus

APP_DIR = Path(__file__).resolve().parent
WEB_UI_PATH = APP_DIR / "web_ui.html"
STREAM_CHUNK_SIZE = 64 * 1024  # 64 KB low-memory chunks for Render Free Tier

app = FastAPI(title="FitGirl Repack Downloader Web")


class FetchRequest(BaseModel):
    source_url: str
    paste_password: str = ""
    filter_regex: str = ""


class ParseRequest(BaseModel):
    raw_text: str
    filter_regex: str = ""


class PartInput(BaseModel):
    index: int
    url: str
    filename: str = ""
    enabled: bool = True


class SessionCreateRequest(BaseModel):
    parts: list[PartInput]
    parallel_parts: int = 2
    transfer_mode: str = "stream"  # "stream" or "direct"
    file_password: str = ""
    start_part: int = 1
    end_part: int | None = None


@dataclass
class ResolvedLink:
    token: str
    part_index: int
    session_id: str
    dl_url: str
    filename: str
    referer: str
    user_agent: str
    cookies: dict[str, str]
    total_bytes: int
    created_at: float = field(default_factory=time.time)
    done_event: threading.Event = field(default_factory=threading.Event)


@dataclass
class WebPartState:
    index: int
    url: str
    filename: str
    enabled: bool = True
    status: str = "Pending"
    status_detail: str = ""
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    error_message: str = ""
    download_token: str = ""


@dataclass
class DownloadSession:
    session_id: str
    parts: list[WebPartState]
    parallel_parts: int = 2
    transfer_mode: str = "stream"
    file_password: str = ""
    stop_event: threading.Event = field(default_factory=threading.Event)
    pause_event: threading.Event = field(default_factory=threading.Event)
    logs: list[str] = field(default_factory=list)
    finished: bool = False
    stopped: bool = False
    completed: int = 0
    failed: int = 0
    created_at: float = field(default_factory=time.time)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def get_part(self, index: int) -> WebPartState | None:
        return next((p for p in self.parts if p.index == index), None)

    def log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self.lock:
            self.logs.append(f"[{ts}] {msg}")
            if len(self.logs) > 250:
                self.logs = self.logs[-250:]


SESSIONS: dict[str, DownloadSession] = {}
TOKENS: dict[str, ResolvedLink] = {}
STORE_LOCK = threading.Lock()
PLAYWRIGHT_LOCK = threading.Lock()


def _cleanup_old_records() -> None:
    now = time.time()
    with STORE_LOCK:
        stale_sids = [sid for sid, s in SESSIONS.items() if s.finished and (now - s.created_at) > 7200]
        for sid in stale_sids:
            SESSIONS.pop(sid, None)
        stale_toks = [t for t, r in TOKENS.items() if (now - r.created_at) > 7200]
        for t in stale_toks:
            TOKENS.pop(t, None)


def _part_to_dict(p: DownloadPart) -> dict[str, Any]:
    return {
        "index": p.index,
        "url": p.url,
        "filename": p.filename,
        "enabled": p.enabled,
        "status": p.status.value,
        "downloaded_bytes": p.downloaded_bytes,
        "total_bytes": p.total_bytes,
        "speed_bps": p.speed_bps,
        "error_message": p.error_message,
    }


def _run_session_worker(session: DownloadSession) -> None:
    parallel = max(1, min(session.parallel_parts, 2))
    slot_sem = threading.Semaphore(parallel)
    cfg = AppConfig(
        headless=True,
        browser_engine="auto",
        file_password=session.file_password,
        max_retries=3,
        timeout_seconds=35,
    )

    def on_part_update(dp: DownloadPart) -> None:
        with session.lock:
            wp = session.get_part(dp.index)
            if wp is not None:
                if wp.status not in ("Ready", "Completed"):
                    wp.status = dp.status.value
                    wp.status_detail = dp.error_message if dp.status == PartStatus.WAITING else ""
                wp.filename = dp.filename
                if dp.total_bytes > 0:
                    wp.total_bytes = dp.total_bytes

    helper = AutomationDownloader(
        config=cfg,
        stop_event=session.stop_event,
        pause_event=session.pause_event,
        on_part_update=on_part_update,
        on_log=session.log,
    )

    try:
        with PLAYWRIGHT_LOCK:
            with sync_playwright() as p:
                with open_browser_context(
                    p,
                    headless=True,
                    browser_engine="auto",
                    accept_downloads=True,
                ) as (context, engine_name):
                    session.log(f"Browser engine ready: {engine_name} (background, {parallel} parallel)")
                    main_page = context.pages[0] if context.pages else context.new_page()

                    def on_new_page(new_pg) -> None:
                        if new_pg is not main_page:
                            try:
                                session.log(f"Closed ad/popup tab: {new_pg.url[:70]}")
                                new_pg.close()
                            except Exception:
                                pass

                    context.on("page", on_new_page)
                    pending_tokens: list[ResolvedLink] = []

                    for wp in session.parts:
                        if session.stop_event.is_set():
                            break
                        if not wp.enabled or wp.status == "Completed":
                            continue

                        while session.pause_event.is_set():
                            if session.stop_event.is_set():
                                break
                            time.sleep(0.25)
                        if session.stop_event.is_set():
                            break

                        acquired = False
                        while not acquired:
                            if session.stop_event.is_set():
                                break
                            acquired = slot_sem.acquire(timeout=0.25)
                        if not acquired:
                            break

                        if main_page.is_closed():
                            main_page = context.new_page()

                        dp = DownloadPart(index=wp.index, url=wp.url, filename=wp.filename)
                        resolved_meta = None
                        last_err = ""
                        for attempt in range(1, 4):
                            if session.stop_event.is_set():
                                break
                            try:
                                resolved_meta = helper.resolve_stream_metadata(dp, main_page, context)
                                break
                            except ManualInterventionError as exc:
                                last_err = str(exc)
                                break
                            except Exception as exc:
                                last_err = str(exc)
                                session.log(f"[Part {wp.index}] Attempt {attempt}/3 failed: {last_err}")
                                if attempt < 3:
                                    time.sleep(1.5)

                        if resolved_meta is None:
                            slot_sem.release()
                            with session.lock:
                                wp.status = "Stopped" if session.stop_event.is_set() else "Error"
                                wp.error_message = last_err
                            if not session.stop_event.is_set():
                                session.failed += 1
                            if "captcha" in last_err.lower() or "cloudflare" in last_err.lower():
                                session.log(f"[Part {wp.index}] Paused/stopped on verification gate.")
                                break
                            continue

                        tok = uuid.uuid4().hex
                        rec = ResolvedLink(
                            token=tok,
                            part_index=wp.index,
                            session_id=session.session_id,
                            dl_url=str(resolved_meta["dl_url"]),
                            filename=str(resolved_meta["filename"]),
                            referer=str(resolved_meta["referer"]),
                            user_agent=str(resolved_meta["user_agent"]),
                            cookies=dict(resolved_meta["cookies"]),  # type: ignore[arg-type]
                            total_bytes=int(resolved_meta["total_bytes"]),
                        )
                        with STORE_LOCK:
                            TOKENS[tok] = rec
                        with session.lock:
                            wp.filename = rec.filename
                            wp.total_bytes = rec.total_bytes
                            wp.download_token = tok
                            wp.status = "Ready"
                            wp.status_detail = "Ready"

                        session.log(f"[Part {wp.index}] Download ready: {rec.filename}")

                        pending_tokens.append(rec)

                        def watch_release(r: ResolvedLink = rec) -> None:
                            while not r.done_event.wait(timeout=0.5):
                                if session.stop_event.is_set():
                                    break
                            slot_sem.release()

                        threading.Thread(target=watch_release, daemon=True).start()

                        if parallel == 1:
                            while not rec.done_event.wait(timeout=0.5):
                                if session.stop_event.is_set():
                                    break

                    # Wait for any remaining active proxy streams
                    for rec in pending_tokens:
                        while not rec.done_event.wait(timeout=0.5):
                            if session.stop_event.is_set():
                                break
    except Exception as exc:
        session.log(f"Session error: {exc}")
    finally:
        session.stopped = session.stop_event.is_set()
        session.finished = True
        session.log(
            "Stopped." if session.stopped else f"Finished! Completed: {session.completed}, Failed: {session.failed}"
        )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(WEB_UI_PATH.read_text(encoding="utf-8"))


@app.post("/api/fetch")
def api_fetch(req: FetchRequest) -> dict[str, Any]:
    _cleanup_old_records()
    try:
        with PLAYWRIGHT_LOCK:
            parts = fetch_links_from_url(
                source_url=req.source_url,
                paste_password=req.paste_password,
                filter_regex=req.filter_regex,
                headless=True,
                browser_engine="auto",
                timeout_seconds=35,
            )
        return {"parts": [_part_to_dict(p) for p in parts]}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/parse")
def api_parse(req: ParseRequest) -> dict[str, Any]:
    parts = extract_links_from_raw_input(req.raw_text, req.filter_regex)
    if not parts:
        raise HTTPException(status_code=400, detail="No valid http/https URLs found.")
    return {"parts": [_part_to_dict(p) for p in parts]}


@app.post("/api/sessions")
def api_create_session(req: SessionCreateRequest) -> dict[str, str]:
    _cleanup_old_records()
    if not req.parts:
        raise HTTPException(status_code=400, detail="No parts in queue.")

    sid = uuid.uuid4().hex[:12]
    start_part = max(1, int(req.start_part or 1))
    end_part = int(req.end_part) if (req.end_part and req.end_part > 0) else None
    web_parts = [
        WebPartState(
            index=p.index,
            url=p.url,
            filename=p.filename or f"part_{p.index:03d}.rar",
            enabled=p.enabled and (p.index >= start_part) and (end_part is None or p.index <= end_part),
        )
        for p in req.parts
    ]
    sess = DownloadSession(
        session_id=sid,
        parts=web_parts,
        parallel_parts=req.parallel_parts,
        transfer_mode=req.transfer_mode,
        file_password=req.file_password,
    )
    with STORE_LOCK:
        SESSIONS[sid] = sess
    threading.Thread(target=_run_session_worker, args=(sess,), daemon=True).start()
    return {"session_id": sid}


@app.get("/api/sessions/{session_id}")
def api_get_session(session_id: str) -> dict[str, Any]:
    with STORE_LOCK:
        sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")

    with sess.lock:
        parts_payload = [
            {
                "index": p.index,
                "url": p.url,
                "filename": p.filename,
                "enabled": p.enabled,
                "status": p.status,
                "status_detail": p.status_detail,
                "downloaded_bytes": p.downloaded_bytes,
                "total_bytes": p.total_bytes,
                "speed_bps": p.speed_bps,
                "error_message": p.error_message,
                "download_token": p.download_token,
            }
            for p in sess.parts
        ]
        logs_copy = list(sess.logs)

    return {
        "session_id": sess.session_id,
        "parts": parts_payload,
        "logs": logs_copy,
        "finished": sess.finished,
        "stopped": sess.stopped,
        "completed": sess.completed,
        "failed": sess.failed,
    }


@app.post("/api/sessions/{session_id}/pause")
def api_pause_session(session_id: str) -> dict[str, bool]:
    with STORE_LOCK:
        sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    if sess.pause_event.is_set():
        sess.pause_event.clear()
        sess.log("Resumed.")
        return {"paused": False}
    sess.pause_event.set()
    sess.log("Paused.")
    return {"paused": True}


@app.post("/api/sessions/{session_id}/stop")
def api_stop_session(session_id: str) -> dict[str, bool]:
    with STORE_LOCK:
        sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    sess.stop_event.set()
    sess.pause_event.clear()
    sess.log("Stop requested...")
    return {"stopped": True}


@app.post("/api/sessions/{session_id}/parts/{part_index}/done")
def api_mark_part_done(session_id: str, part_index: int) -> dict[str, bool]:
    with STORE_LOCK:
        sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")

    token_to_release = ""
    with sess.lock:
        wp = sess.get_part(part_index)
        if not wp:
            raise HTTPException(status_code=404, detail="Part not found")
        token_to_release = wp.download_token
        if wp.status != "Completed":
            wp.status = "Completed"
            wp.status_detail = "Done"
            sess.completed += 1

    if token_to_release:
        with STORE_LOCK:
            rec = TOKENS.get(token_to_release)
        if rec:
            rec.done_event.set()
    sess.log(f"[Part {part_index}] Marked done -> advancing queue.")
    return {"ok": True}


@app.get("/api/direct/{token}")
def api_direct(token: str) -> RedirectResponse:
    with STORE_LOCK:
        rec = TOKENS.get(token)
        sess = SESSIONS.get(rec.session_id) if rec else None
    if not rec:
        raise HTTPException(status_code=404, detail="Download link expired or not found")
    if sess:
        with sess.lock:
            wp = sess.get_part(rec.part_index)
            if wp is not None and wp.status == "Ready":
                wp.status = "Downloading"
                wp.status_detail = "In Chrome (Direct)"
    return RedirectResponse(url=rec.dl_url, status_code=302)


@app.get("/api/stream/{token}")
def api_stream(token: str, request: Request) -> StreamingResponse:
    with STORE_LOCK:
        rec = TOKENS.get(token)
        sess = SESSIONS.get(rec.session_id) if rec else None
    if not rec:
        raise HTTPException(status_code=404, detail="Download token not found")

    upstream_headers = {
        "User-Agent": rec.user_agent,
        "Referer": rec.referer,
    }
    range_hdr = request.headers.get("range")
    if range_hdr:
        upstream_headers["Range"] = range_hdr

    upstream = requests.get(
        rec.dl_url,
        headers=upstream_headers,
        cookies=rec.cookies,
        stream=True,
        timeout=30,
    )
    if upstream.status_code >= 400:
        upstream.close()
        rec.done_event.set()
        if sess:
            with sess.lock:
                wp = sess.get_part(rec.part_index)
                if wp is not None:
                    wp.status = "Error"
                    wp.error_message = f"Upstream HTTP {upstream.status_code}"
                sess.failed += 1
        raise HTTPException(status_code=502, detail=f"Host returned HTTP {upstream.status_code}")

    safe_name = re.sub(r'["\\\r\n]', "_", rec.filename)
    resp_headers: dict[str, str] = {
        "Content-Disposition": f'attachment; filename="{safe_name}"',
        "Cache-Control": "no-store",
        "Accept-Ranges": "bytes",
    }
    for h in ("Content-Length", "Content-Range"):
        if h in upstream.headers:
            resp_headers[h] = upstream.headers[h]

    content_type = upstream.headers.get("Content-Type", "application/octet-stream")

    def iter_stream():
        sent = 0
        started = time.monotonic()
        last_emit = started
        completed_cleanly = False
        try:
            if sess:
                with sess.lock:
                    wp = sess.get_part(rec.part_index)
                    if wp is not None:
                        wp.status = "Downloading"
                        wp.status_detail = "Streaming"

            for chunk in upstream.iter_content(chunk_size=STREAM_CHUNK_SIZE):
                if sess and sess.stop_event.is_set():
                    break
                if not chunk:
                    continue
                sent += len(chunk)
                yield chunk
                now = time.monotonic()
                if sess and (now - last_emit >= 0.25):
                    elapsed = max(now - started, 0.05)
                    with sess.lock:
                        wp = sess.get_part(rec.part_index)
                        if wp is not None:
                            wp.downloaded_bytes = sent
                            wp.speed_bps = sent / elapsed
                    last_emit = now
            else:
                completed_cleanly = True
        finally:
            upstream.close()
            if sess:
                with sess.lock:
                    wp = sess.get_part(rec.part_index)
                    if wp is not None:
                        wp.downloaded_bytes = sent
                        wp.speed_bps = 0.0
                        if completed_cleanly:
                            wp.status = "Completed"
                            wp.status_detail = "Completed"
                            sess.completed += 1
                        elif sess.stop_event.is_set():
                            wp.status = "Stopped"
            if completed_cleanly or (sess and sess.stop_event.is_set()):
                rec.done_event.set()

    return StreamingResponse(
        iter_stream(),
        status_code=upstream.status_code,
        media_type=content_type,
        headers=resp_headers,
    )

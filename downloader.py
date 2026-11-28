from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests
from playwright.sync_api import BrowserContext, Download, Error as PlaywrightError, Page, sync_playwright

from browser_factory import open_browser_context
from models import AppConfig, DownloadPart, PartStatus

CHUNK_SIZE = 128 * 1024  # 128 KB


class ManualInterventionError(Exception):
    """Raised when a CAPTCHA, password prompt, or unsupported challenge requires user action."""


class IncompleteDownloadError(Exception):
    """Raised when a stream closes before all expected bytes are received."""


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name.strip()).strip(" .")
    return cleaned or "download.bin"


def _parse_total_from_content_range(header_val: str | None) -> int:
    if not header_val:
        return 0
    # Examples: "bytes 0-63/524288000" or "bytes */524288000"
    match = re.search(r"/(\d+)$", header_val.strip())
    return int(match.group(1)) if match else 0


class AutomationDownloader:
    """Sequential background Playwright + HTTP-Range streaming downloader."""

    def __init__(
        self,
        config: AppConfig,
        stop_event: threading.Event,
        pause_event: threading.Event,
        on_part_update: Callable[[DownloadPart], None] | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.config = config
        self.stop_event = stop_event
        self.pause_event = pause_event
        self.on_part_update = on_part_update
        self.on_log = on_log

    def _log(self, msg: str) -> None:
        if self.on_log:
            self.on_log(msg)

    def _emit(self, part: DownloadPart) -> None:
        if self.on_part_update:
            self.on_part_update(part)

    def _wait_if_paused(self, part: DownloadPart, page: Page | None = None) -> bool:
        """Block while paused; returns False if stopped while waiting."""
        if not self.pause_event.is_set():
            return not self.stop_event.is_set()

        prev_status = part.status
        is_manual_gate = "verification" in (part.error_message or "").lower()
        part.status = PartStatus.PAUSED
        part.speed_bps = 0.0
        part.eta_seconds = 0.0
        self._emit(part)
        if not is_manual_gate:
            self._log(f"[Part {part.index}] Paused.")

        while self.pause_event.is_set():
            if self.stop_event.is_set():
                part.status = PartStatus.STOPPED
                self._emit(part)
                return False
            if page is not None:
                page.wait_for_timeout(200)
            else:
                time.sleep(0.2)

        if self.stop_event.is_set():
            part.status = PartStatus.STOPPED
            self._emit(part)
            return False

        part.status = PartStatus.PREPARING if is_manual_gate else prev_status
        if is_manual_gate:
            part.error_message = ""
        self._emit(part)
        self._log(f"[Part {part.index}] Resumed.")
        return True

    def run_queue(self, parts: list[DownloadPart]) -> tuple[int, int, int]:
        """Download enabled parts (up to config.parallel_parts simultaneously). Returns (completed, skipped, failed)."""
        download_dir = Path(self.config.download_dir)
        download_dir.mkdir(parents=True, exist_ok=True)

        parallel_parts = max(1, min(int(self.config.parallel_parts), 4))
        slot_sem = threading.Semaphore(parallel_parts)
        counts_lock = threading.Lock()
        counts = {"completed": 0, "skipped": 0, "failed": 0}
        manual_abort_event = threading.Event()
        active_futures = []

        with sync_playwright() as p:
            with open_browser_context(
                p,
                headless=self.config.headless,
                browser_engine=self.config.browser_engine,
                brave_path=self.config.brave_path,
                brave_profile_dir=self.config.brave_profile_dir,
                accept_downloads=True,
            ) as (context, active_browser):
                self._log(
                    f"Browser engine ready: {active_browser} "
                    f"({'background' if self.config.headless else 'visible'}, {parallel_parts} parallel part(s))"
                )
                # Keep one primary page alive so closing a tab never exits a persistent Brave context
                main_page = context.pages[0] if context.pages else context.new_page()

                def on_new_page(new_pg: Page) -> None:
                    if new_pg is not main_page:
                        try:
                            self._log(f"Closed popup/ad tab: {new_pg.url[:80]}")
                            new_pg.close()
                        except Exception:
                            pass

                context.on("page", on_new_page)

                with ThreadPoolExecutor(max_workers=parallel_parts) as download_pool:
                    for part in parts:
                        if self.stop_event.is_set() or manual_abort_event.is_set():
                            break

                        if not part.enabled or part.status in (PartStatus.COMPLETED, PartStatus.SKIPPED):
                            with counts_lock:
                                if part.status == PartStatus.COMPLETED:
                                    counts["completed"] += 1
                                elif part.status == PartStatus.SKIPPED:
                                    counts["skipped"] += 1
                            continue

                        if not self._wait_if_paused(part):
                            break

                        final_path = download_dir / part.filename
                        part_temp_path = download_dir / f"{part.filename}.part"
                        if (
                            self.config.skip_existing
                            and final_path.exists()
                            and final_path.stat().st_size > 0
                            and not part_temp_path.exists()
                        ):
                            size = final_path.stat().st_size
                            part.status = PartStatus.SKIPPED
                            part.downloaded_bytes = size
                            part.total_bytes = size
                            part.speed_bps = 0.0
                            part.eta_seconds = 0.0
                            part.error_message = ""
                            self._emit(part)
                            self._log(f"[Part {part.index}] Skipped existing file: {part.filename}")
                            with counts_lock:
                                counts["skipped"] += 1
                            continue

                        # Wait for a download slot before resolving the next part URL
                        acquired = False
                        while not acquired:
                            if self.stop_event.is_set() or manual_abort_event.is_set():
                                break
                            acquired = slot_sem.acquire(timeout=0.25)
                        if not acquired:
                            break

                        if self.stop_event.is_set() or manual_abort_event.is_set():
                            slot_sem.release()
                            break

                        if main_page.is_closed():
                            main_page = context.new_page()

                        resolved = self._resolve_part_with_retries(part, main_page, context, download_dir)
                        if resolved is None:
                            slot_sem.release()
                            if self.stop_event.is_set():
                                if part.status not in (PartStatus.COMPLETED, PartStatus.SKIPPED):
                                    part.status = PartStatus.STOPPED
                                    part.speed_bps = 0.0
                                    self._emit(part)
                                break
                            if part.status == PartStatus.SKIPPED:
                                with counts_lock:
                                    counts["skipped"] += 1
                            elif part.status == PartStatus.COMPLETED:
                                with counts_lock:
                                    counts["completed"] += 1
                            else:
                                with counts_lock:
                                    counts["failed"] += 1
                                if part.status == PartStatus.ERROR and "manual" in part.error_message.lower():
                                    manual_abort_event.set()
                                    break
                            continue

                        dl_url, referer, ua, cookies, resolved_temp, resolved_final = resolved

                        def run_http_download(
                            p_obj: DownloadPart = part,
                            u: str = dl_url,
                            ref: str = referer,
                            agent: str = ua,
                            ck: dict[str, str] = cookies,
                            t_path: Path = resolved_temp,
                            f_path: Path = resolved_final,
                        ) -> None:
                            try:
                                ok = self._download_http_with_retries(p_obj, u, ref, agent, ck, t_path, f_path)
                                with counts_lock:
                                    if ok:
                                        if p_obj.status == PartStatus.SKIPPED:
                                            counts["skipped"] += 1
                                        else:
                                            counts["completed"] += 1
                                    elif not self.stop_event.is_set():
                                        counts["failed"] += 1
                            finally:
                                slot_sem.release()

                        fut = download_pool.submit(run_http_download)
                        active_futures.append(fut)

                        # When running strictly 1 part at a time, wait before resolving the next URL
                        if parallel_parts == 1:
                            fut.result()

                        if self.config.delay_between_parts_seconds > 0 and not self.stop_event.is_set():
                            time.sleep(min(self.config.delay_between_parts_seconds, 5.0))

                    for fut in active_futures:
                        fut.result()

        return counts["completed"], counts["skipped"], counts["failed"]

    def _download_http_with_retries(
        self,
        part: DownloadPart,
        dl_url: str,
        referer: str,
        user_agent: str,
        cookies: dict[str, str],
        part_temp_path: Path,
        final_path: Path,
    ) -> bool:
        attempts = max(1, int(self.config.max_retries))
        for attempt in range(1, attempts + 1):
            if self.stop_event.is_set():
                if part.status not in (PartStatus.COMPLETED, PartStatus.SKIPPED):
                    part.status = PartStatus.STOPPED
                    part.speed_bps = 0.0
                    part.eta_seconds = 0.0
                    self._emit(part)
                return False
            if not self._wait_if_paused(part):
                return False

            try:
                ok = self._stream_http_file(part, dl_url, referer, user_agent, cookies, part_temp_path, final_path)
                if not ok:
                    raise RuntimeError("Host rejected direct HTTP stream for this signed URL.")
                if self.stop_event.is_set() and part.status not in (PartStatus.COMPLETED, PartStatus.SKIPPED):
                    return False
                return True
            except Exception as exc:
                if self.stop_event.is_set():
                    return False
                err_text = str(exc).strip() or exc.__class__.__name__
                self._log(f"[Part {part.index}] Download attempt {attempt}/{attempts} failed: {err_text}")
                if attempt < attempts:
                    time.sleep(min(2 * attempt, 6))
                else:
                    part.status = PartStatus.ERROR
                    part.error_message = err_text
                    part.speed_bps = 0.0
                    part.eta_seconds = 0.0
                    self._emit(part)
                    return False
        return False

    def _resolve_part_with_retries(
        self,
        part: DownloadPart,
        page: Page,
        context: BrowserContext,
        download_dir: Path,
    ) -> tuple[str, str, str, dict[str, str], Path, Path] | None:
        """Resolve part to HTTP download metadata or handle browser-managed download inline."""
        attempts = max(1, int(self.config.max_retries))
        for attempt in range(1, attempts + 1):
            if self.stop_event.is_set():
                return None
            if not self._wait_if_paused(part, page=page):
                return None

            try:
                return self._resolve_or_browser_save_once(part, page, context, download_dir)
            except ManualInterventionError as exc:
                part.status = PartStatus.ERROR
                part.error_message = f"Manual action needed: {exc}"
                part.speed_bps = 0.0
                part.eta_seconds = 0.0
                self._emit(part)
                self._log(f"[Part {part.index}] {part.error_message}")
                return None
            except Exception as exc:
                if self.stop_event.is_set():
                    return None
                err_text = str(exc).strip() or exc.__class__.__name__
                self._log(f"[Part {part.index}] Resolve attempt {attempt}/{attempts} failed: {err_text}")
                if attempt < attempts:
                    time.sleep(min(2 * attempt, 6))
                else:
                    part.status = PartStatus.ERROR
                    part.error_message = err_text
                    part.speed_bps = 0.0
                    part.eta_seconds = 0.0
                    self._emit(part)
                    return None
        return None

    def _resolve_or_browser_save_once(
        self,
        part: DownloadPart,
        page: Page,
        context: BrowserContext,
        download_dir: Path,
    ) -> tuple[str, str, str, dict[str, str], Path, Path] | None:
        part.error_message = ""
        part.status = PartStatus.PREPARING
        self._emit(part)
        self._log(f"[Part {part.index}] Opening {part.url}")

        page.set_default_timeout(self.config.timeout_seconds * 1000)

        captured_downloads: list[Download] = []
        on_download = lambda d: captured_downloads.append(d)
        page.on("download", on_download)

        try:
            try:
                page.goto(part.url, wait_until="commit", timeout=self.config.timeout_seconds * 1000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=12000)
                except Exception:
                    pass
            except Exception as exc:
                # Playwright throws "Download is starting" when navigating directly to a file URL
                if "download is starting" not in str(exc).lower() or not captured_downloads:
                    raise

            if not captured_downloads:
                self._wait_for_countdown_and_click(page, part, captured_downloads)

            if not captured_downloads:
                raise RuntimeError("Could not trigger file download from the page.")

            dl = captured_downloads[0]
            suggested = _sanitize_filename(dl.suggested_filename or part.filename)
            if suggested and suggested != "download":
                part.filename = suggested
                self._emit(part)

            final_path = download_dir / part.filename
            part_temp_path = download_dir / f"{part.filename}.part"
            if (
                self.config.skip_existing
                and final_path.exists()
                and final_path.stat().st_size > 0
                and not part_temp_path.exists()
            ):
                try:
                    dl.cancel()
                except Exception:
                    pass
                size = final_path.stat().st_size
                part.status = PartStatus.SKIPPED
                part.downloaded_bytes = size
                part.total_bytes = size
                part.speed_bps = 0.0
                part.eta_seconds = 0.0
                self._emit(part)
                self._log(f"[Part {part.index}] Skipped existing file: {part.filename}")
                return None

            dl_url = dl.url or ""
            if dl_url.startswith(("http://", "https://")):
                cookies = {c["name"]: c["value"] for c in context.cookies()}
                ua = page.evaluate("navigator.userAgent")
                referer = page.url
                probe = self._probe_range_support(dl_url, {"User-Agent": ua, "Referer": referer}, cookies)
                if probe is not False:
                    try:
                        dl.cancel()
                    except Exception:
                        pass
                    return (dl_url, referer, ua, cookies, part_temp_path, final_path)

                # Fallback to Playwright native save if HTTP stream probe was rejected (401/403/405/html)
                self._log(f"[Part {part.index}] Falling back to browser download...")

            # Browser-managed save_as fallback (or blob:/data: URL)
            part.status = PartStatus.DOWNLOADING
            self._emit(part)
            self._log(f"[Part {part.index}] Saving via browser engine: {part.filename}")
            dl.save_as(str(part_temp_path))
            os.replace(part_temp_path, final_path)
            size = final_path.stat().st_size if final_path.exists() else 0
            part.downloaded_bytes = size
            part.total_bytes = size
            part.speed_bps = 0.0
            part.eta_seconds = 0.0
            part.status = PartStatus.COMPLETED
            self._emit(part)
            self._log(f"[Part {part.index}] Completed: {part.filename}")
            return None
        finally:
            try:
                page.remove_listener("download", on_download)
            except Exception:
                pass

    def resolve_stream_metadata(
        self,
        part: DownloadPart,
        page: Page,
        context: BrowserContext,
    ) -> dict[str, object]:
        """Resolve a part URL to its direct CDN URL, filename, headers, cookies, and total_bytes."""
        part.error_message = ""
        part.status = PartStatus.PREPARING
        self._emit(part)
        self._log(f"[Part {part.index}] Opening {part.url}")

        page.set_default_timeout(self.config.timeout_seconds * 1000)
        captured_downloads: list[Download] = []
        on_download = lambda d: captured_downloads.append(d)
        page.on("download", on_download)

        try:
            try:
                page.goto(part.url, wait_until="commit", timeout=self.config.timeout_seconds * 1000)
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=12000)
                except Exception:
                    pass
            except Exception as exc:
                if "download is starting" not in str(exc).lower() or not captured_downloads:
                    raise

            if not captured_downloads:
                self._wait_for_countdown_and_click(page, part, captured_downloads)

            if not captured_downloads:
                raise RuntimeError("Could not trigger file download from the page.")

            dl = captured_downloads[0]
            suggested = _sanitize_filename(dl.suggested_filename or part.filename)
            if suggested and suggested != "download":
                part.filename = suggested

            dl_url = dl.url or ""
            if not dl_url.startswith(("http://", "https://")):
                raise RuntimeError("Resolved download is not an HTTP/HTTPS stream URL.")

            cookies = {c["name"]: c["value"] for c in context.cookies()}
            ua = page.evaluate("navigator.userAgent")
            referer = page.url
            try:
                dl.cancel()
            except Exception:
                pass

            headers = {"User-Agent": ua, "Referer": referer}
            probe = self._probe_range_support(dl_url, headers, cookies)
            total_bytes = probe if isinstance(probe, int) else 0
            if not total_bytes:
                try:
                    with requests.get(dl_url, headers=headers, cookies=cookies, stream=True, timeout=15) as r:
                        clen = r.headers.get("Content-Length")
                        if clen and clen.isdigit():
                            total_bytes = int(clen)
                except Exception:
                    pass

            part.total_bytes = total_bytes
            self._emit(part)
            return {
                "dl_url": dl_url,
                "filename": part.filename,
                "referer": referer,
                "user_agent": ua,
                "cookies": cookies,
                "total_bytes": total_bytes,
            }
        finally:
            try:
                page.remove_listener("download", on_download)
            except Exception:
                pass

    def _wait_for_countdown_and_click(
        self,
        page: Page,
        part: DownloadPart,
        captured_downloads: list[Download],
    ) -> None:
        max_wait = max(float(self.config.timeout_seconds), 45.0)
        deadline = time.monotonic() + max_wait
        last_sec_logged = ""
        step1_clicked = False

        while time.monotonic() < deadline:
            if self.stop_event.is_set():
                return
            if not self._wait_if_paused(part, page=page):
                return
            if captured_downloads:
                return

            try:
                state = page.evaluate(
                    """() => {
                        const title = (document.title || '').trim();
                        const bodyText = (document.body && document.body.innerText) || '';
                        const cdEl = document.getElementById('download-countdown');
                        const hasCaptchaAttr = cdEl && cdEl.getAttribute('data-has-captcha') === 'true';
                        const hasPwdAttr = cdEl && cdEl.getAttribute('data-has-password') === 'true';
                        const numEl = document.getElementById('countdown-number') || document.getElementById('countdown-text');
                        const countdownVal = numEl ? numEl.textContent.trim() : '';

                        const isVisible = (el) => {
                            if (!el) return false;
                            const s = window.getComputedStyle(el);
                            return s.display !== 'none' && s.visibility !== 'hidden' && el.offsetParent !== null;
                        };

                        // Step 1 FileKeeper form (op=download1 + method_free) before the 5s countdown page
                        const step1Btn = document.querySelector('button[name="method_free"], input[name="method_free"]');
                        const hasStep1 = Boolean(step1Btn && isVisible(step1Btn) && !cdEl);

                        const dlBtn = document.getElementById('download-button')
                            || (!hasStep1 && Array.from(document.querySelectorAll('button, a')).find(
                                el => isVisible(el) && /^(free\\s+download|download(\\s+now)?|start\\s+download)$/i.test((el.innerText || '').trim())
                            ));
                        const dlLink = document.getElementById('download-link');
                        const pwdField = document.getElementById('file-password');

                        const captchaIframe = document.querySelector(
                            'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"], iframe[src*="challenges.cloudflare.com"], .g-recaptcha, .h-captcha, .cf-turnstile'
                        );
                        const isCloudflareGate = Boolean(window._cf_chl_opt)
                            || /^just a moment/i.test(title)
                            || Boolean(document.querySelector('#challenge-running, #challenge-stage, #cf-challenge-running'));

                        const notFound = /file\\s+not\\s+found|has\\s+been\\s+deleted|link\\s+expired|404\\s+not\\s+found/i.test(bodyText);

                        return {
                            countdownVal,
                            hasStep1,
                            btnReady: !hasStep1 && (isVisible(dlBtn) || isVisible(dlLink)),
                            hasCaptcha: Boolean(hasCaptchaAttr && isVisible(document.getElementById('download-button'))) || isVisible(captchaIframe),
                            isCloudflareGate,
                            hasPwd: Boolean(hasPwdAttr && isVisible(pwdField)) || isVisible(pwdField),
                            notFound,
                        };
                    }"""
                )
            except PlaywrightError as exc:
                msg = str(exc).lower()
                if "execution context was destroyed" in msg or "navigation" in msg or "cannot find context" in msg:
                    page.wait_for_timeout(350)
                    continue
                raise

            if state["notFound"]:
                raise RuntimeError("File not found or link expired on host.")

            if state["isCloudflareGate"] or state["hasCaptcha"]:
                gate_name = "Cloudflare anti-bot verification" if state["isCloudflareGate"] else "CAPTCHA verification"
                if self.config.headless:
                    raise ManualInterventionError(
                        f"{gate_name} detected. Uncheck 'Run in Background (Headless)' to complete verification "
                        "manually in a visible Brave window, or use a non-gated mirror."
                    )

                # In visible browser mode, pause strictly until the user verifies in Brave and clicks Resume
                self._log(
                    f"[Part {part.index}] {gate_name} detected in Brave. "
                    "Complete verification in the Brave window, then click 'Resume'."
                )
                part.status = PartStatus.PAUSED
                part.error_message = "Verification needed in Brave — click Resume after verifying"
                part.speed_bps = 0.0
                part.eta_seconds = 0.0
                self._emit(part)
                self.pause_event.set()
                if not self._wait_if_paused(part, page=page):
                    return
                deadline = time.monotonic() + max_wait
                last_sec_logged = ""
                continue

            if state["hasStep1"] and not step1_clicked:
                step1_clicked = True
                self._log(f"[Part {part.index}] Submitting Free Download step...")
                try:
                    page.locator("button[name='method_free'], input[name='method_free']").first.click(timeout=5000)
                except Exception:
                    step1_clicked = False
                page.wait_for_timeout(800)
                continue

            if state["btnReady"]:
                if state["hasPwd"]:
                    if self.config.file_password:
                        page.locator("#file-password").fill(self.config.file_password)
                    else:
                        raise ManualInterventionError("File password is required by the host.")
                break

            cd_val = state["countdownVal"]
            if cd_val and cd_val != last_sec_logged:
                last_sec_logged = cd_val
                part.status = PartStatus.WAITING
                part.error_message = f"Countdown: {cd_val}s"
                self._emit(part)
                self._log(f"[Part {part.index}] Waiting countdown ({cd_val}s)...")

            page.wait_for_timeout(350)

        if self.stop_event.is_set():
            return

        part.error_message = ""
        part.status = PartStatus.PREPARING
        self._emit(part)
        self._click_download_trigger(page, part, captured_downloads)

    def _click_download_trigger(
        self,
        page: Page,
        part: DownloadPart,
        captured_downloads: list[Download],
    ) -> None:
        expected_host = urlparse(page.url).netloc
        download_re = re.compile(r"^download(\s+now)?$", re.IGNORECASE)
        free_dl_re = re.compile(r"^free\s+download$", re.IGNORECASE)
        click_here_re = re.compile(r"^click\s+here\.?$", re.IGNORECASE)

        candidates = [
            page.locator("#download-button"),
            page.locator("#download-button"),
            page.locator("#download-button"),
            page.locator("#download-button"),
            page.locator("#download-link"),
            page.locator("button", has_text=free_dl_re),
            page.locator("a", has_text=download_re),
            page.locator("a", has_text=download_re),
            page.locator("a", has_text=download_re),
            page.locator("button", has_text=download_re),
            page.locator("a", has_text=click_here_re),
            page.locator("a[download]"),
        ]
        for idx, loc in enumerate(candidates, start=1):
            if self.stop_event.is_set() or captured_downloads:
                return

            # If a click redirected the main tab to an ad domain, navigate back to the part URL
            if expected_host and urlparse(page.url).netloc != expected_host:
                self._log(f"[Part {part.index}] Redirected to ad page; returning to host page...")
                try:
                    page.goto(part.url, wait_until="domcontentloaded", timeout=self.config.timeout_seconds * 1000)
                except Exception:
                    pass

            if loc.count() == 0:
                continue
            try:
                if not loc.first.is_visible():
                    continue
                self._log(f"[Part {part.index}] Clicking download button (attempt {idx})...")
                loc.first.click(timeout=4000)
            except Exception:
                continue

            # Pump Playwright event loop while checking for download start
            for _ in range(20):
                if self.stop_event.is_set() or captured_downloads:
                    return
                page.wait_for_timeout(150)

    def _stream_http_file(
        self,
        part: DownloadPart,
        dl_url: str,
        referer: str,
        user_agent: str,
        cookies: dict[str, str],
        part_temp_path: Path,
        final_path: Path,
    ) -> bool:
        """Stream file over HTTP using multi-connection Range acceleration when supported."""
        connections = max(1, min(int(self.config.connections), 16))
        base_headers = {
            "User-Agent": user_agent,
            "Referer": referer,
        }

        if connections > 1:
            probe = self._probe_range_support(dl_url, base_headers, cookies)
            if probe is False:
                return False
            if isinstance(probe, int) and probe >= 1024 * 1024:
                return self._stream_multi_connection(
                    part=part,
                    dl_url=dl_url,
                    base_headers=base_headers,
                    cookies=cookies,
                    total_bytes=probe,
                    connections=connections,
                    part_temp_path=part_temp_path,
                    final_path=final_path,
                )

        return self._stream_single_http(
            part=part,
            dl_url=dl_url,
            base_headers=base_headers,
            cookies=cookies,
            part_temp_path=part_temp_path,
            final_path=final_path,
        )

    def _probe_range_support(
        self,
        dl_url: str,
        base_headers: dict[str, str],
        cookies: dict[str, str],
    ) -> int | bool | None:
        """Return total_bytes if HTTP 206 Range is supported, False if fallback needed, None if single-stream."""
        try:
            with requests.get(
                dl_url,
                headers={**base_headers, "Range": "bytes=0-0"},
                cookies=cookies,
                stream=True,
                timeout=20,
            ) as resp:
                if resp.status_code in (401, 403, 405):
                    return False
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    return False
                if resp.status_code == 206:
                    total = _parse_total_from_content_range(resp.headers.get("Content-Range"))
                    return total if total > 0 else None
                return None
        except Exception:
            return None

    def _stream_multi_connection(
        self,
        part: DownloadPart,
        dl_url: str,
        base_headers: dict[str, str],
        cookies: dict[str, str],
        total_bytes: int,
        connections: int,
        part_temp_path: Path,
        final_path: Path,
    ) -> bool:
        """Download file across N parallel HTTP Range segments with pause/resume metadata."""
        meta_path = Path(f"{part_temp_path}.meta.json")

        while True:
            if self.stop_event.is_set():
                return True
            if not self._wait_if_paused(part):
                return True

            segments = self._load_or_init_segments(part_temp_path, meta_path, total_bytes, connections)
            already_done = sum(max(0, min(cur, end + 1) - start) for start, end, cur in segments)

            if already_done >= total_bytes:
                meta_path.unlink(missing_ok=True)
                os.replace(part_temp_path, final_path)
                part.downloaded_bytes = total_bytes
                part.total_bytes = total_bytes
                part.speed_bps = 0.0
                part.eta_seconds = 0.0
                part.status = PartStatus.COMPLETED
                self._emit(part)
                self._log(f"[Part {part.index}] Completed: {part.filename}")
                return True

            part.total_bytes = total_bytes
            part.downloaded_bytes = already_done
            part.chunks = [tuple(s) for s in segments]
            part.status = PartStatus.DOWNLOADING
            self._emit(part)
            active_workers = min(connections, max(1, sum(1 for _, end, cur in segments if cur <= end)))
            self._log(
                f"[Part {part.index}] Downloading {part.filename} in {len(segments)} chunks ({active_workers} connections)"
                + (f" (resumed at {already_done} bytes)" if already_done > 0 else "")
            )

            # Ensure file exists and is sized up to total_bytes without clobbering existing prefix
            if not part_temp_path.exists():
                with open(part_temp_path, "wb") as init_fh:
                    init_fh.truncate(total_bytes)
            elif part_temp_path.stat().st_size < total_bytes:
                with open(part_temp_path, "r+b") as init_fh:
                    init_fh.truncate(total_bytes)

            lock = threading.Lock()
            speed_samples: deque[tuple[float, int]] = deque()
            assigned_segments: set[int] = set()
            state = {
                "downloaded": already_done,
                "last_ui_emit": time.monotonic(),
                "last_meta_save": time.monotonic(),
                "fatal_error": None,
                "fallback_needed": False,
            }

            def save_meta_locked() -> None:
                payload = {"total_bytes": total_bytes, "segments": segments}
                tmp_meta = Path(f"{meta_path}.tmp")
                tmp_meta.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(tmp_meta, meta_path)

            with lock:
                save_meta_locked()

            def claim_next_segment_locked() -> int | None:
                """Claim an unassigned unfinished chunk, or steal half of the largest active chunk."""
                for idx, (_, seg_end, seg_cur) in enumerate(segments):
                    if idx not in assigned_segments and seg_cur <= seg_end:
                        assigned_segments.add(idx)
                        return idx

                # Dynamic work-stealing: split the chunk with the most remaining bytes (>= 512 KB)
                best_idx = -1
                best_remaining = 0
                for idx, (_, seg_end, seg_cur) in enumerate(segments):
                    rem = (seg_end - seg_cur) + 1
                    if rem > best_remaining:
                        best_remaining = rem
                        best_idx = idx

                if best_idx >= 0 and best_remaining >= 512 * 1024:
                    _, old_end, cur_pos = segments[best_idx]
                    split_mid = cur_pos + (best_remaining // 2) - 1
                    if cur_pos <= split_mid < old_end:
                        segments[best_idx][1] = split_mid
                        new_idx = len(segments)
                        segments.append([split_mid + 1, old_end, split_mid + 1])
                        assigned_segments.add(new_idx)
                        return new_idx
                return None

            def download_worker(initial_seg_idx: int, fh) -> None:
                session = requests.Session()
                seg_idx: int | None = initial_seg_idx

                while seg_idx is not None:
                    for seg_attempt in range(1, 5):
                        with lock:
                            start, end, cur = segments[seg_idx]
                            if cur > end:
                                break
                        if self.stop_event.is_set() or self.pause_event.is_set():
                            return

                        try:
                            headers = {**base_headers, "Range": f"bytes={cur}-{end}"}
                            with session.get(dl_url, headers=headers, cookies=cookies, stream=True, timeout=30) as resp:
                                if resp.status_code in (401, 403, 405):
                                    with lock:
                                        state["fallback_needed"] = True
                                    return
                                if resp.status_code in (429, 503):
                                    time.sleep(0.6 * seg_attempt)
                                    continue
                                if resp.status_code != 206:
                                    raise IncompleteDownloadError(f"Expected HTTP 206, got {resp.status_code}")

                                ctype = (resp.headers.get("Content-Type") or "").lower()
                                if "text/html" in ctype:
                                    with lock:
                                        state["fallback_needed"] = True
                                    return

                                for chunk in resp.iter_content(chunk_size=32 * 1024):
                                    if self.stop_event.is_set() or self.pause_event.is_set():
                                        return
                                    if not chunk:
                                        continue

                                    with lock:
                                        if state["fatal_error"] or state["fallback_needed"]:
                                            return
                                        _, seg_end, seg_cur = segments[seg_idx]
                                        remaining_for_seg = (seg_end - seg_cur) + 1
                                        if remaining_for_seg <= 0:
                                            break
                                        data = chunk[:remaining_for_seg] if len(chunk) > remaining_for_seg else chunk
                                        fh.seek(seg_cur)
                                        fh.write(data)
                                        dlen = len(data)
                                        segments[seg_idx][2] = seg_cur + dlen
                                        state["downloaded"] += dlen

                                        now = time.monotonic()
                                        speed_samples.append((now, dlen))
                                        while speed_samples and now - speed_samples[0][0] > 2.0:
                                            speed_samples.popleft()

                                        if now - state["last_meta_save"] >= 0.6:
                                            save_meta_locked()
                                            state["last_meta_save"] = now

                                        if now - state["last_ui_emit"] >= 0.15:
                                            elapsed_win = max(now - speed_samples[0][0], 0.05) if speed_samples else 1.0
                                            window_bytes = sum(b for _, b in speed_samples)
                                            speed = window_bytes / elapsed_win
                                            downloaded_now = state["downloaded"]
                                            eta = ((total_bytes - downloaded_now) / speed) if speed > 0 else 0.0
                                            part.downloaded_bytes = downloaded_now
                                            part.total_bytes = total_bytes
                                            part.speed_bps = speed
                                            part.eta_seconds = eta
                                            part.chunks = [tuple(s) for s in segments]
                                            self._emit(part)
                                            state["last_ui_emit"] = now

                                with lock:
                                    if segments[seg_idx][2] > segments[seg_idx][1]:
                                        break
                        except Exception as exc:
                            if self.stop_event.is_set() or self.pause_event.is_set():
                                return
                            if seg_attempt >= 4:
                                with lock:
                                    if state["fatal_error"] is None:
                                        state["fatal_error"] = exc
                                return
                            time.sleep(0.6 * seg_attempt)

                    with lock:
                        assigned_segments.discard(seg_idx)
                        if state["fatal_error"] or state["fallback_needed"] or self.stop_event.is_set() or self.pause_event.is_set():
                            return
                        seg_idx = claim_next_segment_locked()

            with open(part_temp_path, "r+b") as fh:
                with lock:
                    initial_indices: list[int] = []
                    for _ in range(active_workers):
                        claimed = claim_next_segment_locked()
                        if claimed is None:
                            break
                        initial_indices.append(claimed)

                with ThreadPoolExecutor(max_workers=max(1, len(initial_indices))) as pool:
                    futures = [pool.submit(download_worker, idx, fh) for idx in initial_indices]
                    for fut in futures:
                        fut.result()
                fh.flush()

            with lock:
                save_meta_locked()

            if state["fallback_needed"]:
                meta_path.unlink(missing_ok=True)
                return False

            if self.stop_event.is_set():
                part.status = PartStatus.STOPPED
                part.speed_bps = 0.0
                part.eta_seconds = 0.0
                part.chunks = [tuple(s) for s in segments]
                self._emit(part)
                return True

            if self.pause_event.is_set():
                part.chunks = [tuple(s) for s in segments]
                if not self._wait_if_paused(part):
                    return True
                continue

            if state["fatal_error"] is not None:
                raise state["fatal_error"]

            if all(cur > end for _, end, cur in segments):
                meta_path.unlink(missing_ok=True)
                os.replace(part_temp_path, final_path)
                part.downloaded_bytes = total_bytes
                part.total_bytes = total_bytes
                part.speed_bps = 0.0
                part.eta_seconds = 0.0
                part.chunks = []
                part.status = PartStatus.COMPLETED
                self._emit(part)
                self._log(f"[Part {part.index}] Completed: {part.filename}")
                return True

            raise IncompleteDownloadError("Multi-connection download ended with unfinished segments.")

    @staticmethod
    def _load_or_init_segments(
        part_temp_path: Path,
        meta_path: Path,
        total_bytes: int,
        connections: int,
    ) -> list[list[int]]:
        if meta_path.exists():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                if data.get("total_bytes") == total_bytes and isinstance(data.get("segments"), list):
                    return [[int(s), int(e), int(c)] for s, e, c in data["segments"]]
            except Exception:
                pass

        # If a single-stream .part already has a contiguous prefix, preserve it and split only remaining bytes
        start_offset = 0
        if part_temp_path.exists():
            existing = part_temp_path.stat().st_size
            if 0 < existing < total_bytes:
                start_offset = existing

        segments: list[list[int]] = []
        if start_offset > 0:
            segments.append([0, start_offset - 1, start_offset])

        remaining = total_bytes - start_offset
        if remaining > 0:
            seg_count = min(connections, max(1, remaining // (512 * 1024)))
            chunk_len = remaining // seg_count
            pos = start_offset
            for i in range(seg_count):
                seg_end = (total_bytes - 1) if (i == seg_count - 1) else (pos + chunk_len - 1)
                segments.append([pos, seg_end, pos])
                pos = seg_end + 1

        return segments

    def _stream_single_http(
        self,
        part: DownloadPart,
        dl_url: str,
        base_headers: dict[str, str],
        cookies: dict[str, str],
        part_temp_path: Path,
        final_path: Path,
    ) -> bool:
        """Stream file over single HTTP connection with Range resume support. Returns False if fallback is needed."""
        session = requests.Session()

        while True:
            if self.stop_event.is_set():
                return True
            if not self._wait_if_paused(part):
                return True

            resume_offset = part_temp_path.stat().st_size if part_temp_path.exists() else 0
            headers = dict(base_headers)
            if resume_offset > 0:
                headers["Range"] = f"bytes={resume_offset}-"

            with session.get(dl_url, headers=headers, cookies=cookies, stream=True, timeout=30) as resp:
                if resp.status_code in (401, 403, 405):
                    return False

                if resp.status_code == 416 and resume_offset > 0:
                    total = _parse_total_from_content_range(resp.headers.get("Content-Range"))
                    if total > 0 and resume_offset >= total:
                        os.replace(part_temp_path, final_path)
                        part.downloaded_bytes = total
                        part.total_bytes = total
                        part.speed_bps = 0.0
                        part.eta_seconds = 0.0
                        part.status = PartStatus.COMPLETED
                        self._emit(part)
                        self._log(f"[Part {part.index}] Completed (resumed): {part.filename}")
                        return True
                    # Otherwise restart from byte 0
                    part_temp_path.unlink(missing_ok=True)
                    continue

                resp.raise_for_status()

                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    return False

                if resp.status_code == 206:
                    total_bytes = _parse_total_from_content_range(resp.headers.get("Content-Range"))
                    mode = "ab"
                    downloaded = resume_offset
                else:
                    clen = resp.headers.get("Content-Length")
                    total_bytes = int(clen) if clen and clen.isdigit() else 0
                    mode = "wb"
                    downloaded = 0

                part.total_bytes = total_bytes
                part.downloaded_bytes = downloaded
                part.status = PartStatus.DOWNLOADING
                self._emit(part)
                self._log(
                    f"[Part {part.index}] Downloading {part.filename}"
                    + (f" (resuming from {downloaded} bytes)" if mode == "ab" else "")
                )

                speed_samples: deque[tuple[float, int]] = deque()
                last_ui_emit = time.monotonic()
                paused_mid_stream = False

                with open(part_temp_path, mode) as fh:
                    for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                        if self.stop_event.is_set():
                            part.status = PartStatus.STOPPED
                            part.speed_bps = 0.0
                            part.eta_seconds = 0.0
                            self._emit(part)
                            return True

                        if self.pause_event.is_set():
                            paused_mid_stream = True
                            break

                        if not chunk:
                            continue

                        fh.write(chunk)
                        chunk_len = len(chunk)
                        downloaded += chunk_len

                        now = time.monotonic()
                        speed_samples.append((now, chunk_len))
                        while speed_samples and now - speed_samples[0][0] > 2.0:
                            speed_samples.popleft()

                        if now - last_ui_emit >= 0.15:
                            elapsed_win = max(now - speed_samples[0][0], 0.05) if speed_samples else 1.0
                            window_bytes = sum(b for _, b in speed_samples)
                            speed = window_bytes / elapsed_win
                            eta = ((total_bytes - downloaded) / speed) if (total_bytes > 0 and speed > 0) else 0.0

                            part.downloaded_bytes = downloaded
                            part.total_bytes = total_bytes
                            part.speed_bps = speed
                            part.eta_seconds = eta
                            self._emit(part)
                            last_ui_emit = now

                if paused_mid_stream:
                    # Wait until unpaused and reconnect using Range header
                    if not self._wait_if_paused(part):
                        return True
                    continue

                actual_size = part_temp_path.stat().st_size if part_temp_path.exists() else downloaded
                if total_bytes > 0 and actual_size < total_bytes:
                    raise IncompleteDownloadError(
                        f"Download interrupted at {actual_size}/{total_bytes} bytes."
                    )

                os.replace(part_temp_path, final_path)
                part.downloaded_bytes = actual_size
                part.total_bytes = total_bytes if total_bytes > 0 else actual_size
                part.speed_bps = 0.0
                part.eta_seconds = 0.0
                part.status = PartStatus.COMPLETED
                self._emit(part)
                self._log(f"[Part {part.index}] Completed: {part.filename}")
                return True

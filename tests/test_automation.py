from __future__ import annotations

import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

from browser_factory import BrowserLaunchError, find_brave_executable
from downloader import AutomationDownloader
from link_extractor import extract_links_from_raw_input, fetch_links_from_url, filter_extracted_urls
from models import AppConfig, DownloadPart, PartStatus, filename_from_url, format_bytes, format_duration


PARTS_PAYLOADS = {
    "part001.rar": b"PART001-" + (b"A" * 65536),
    "part002.rar": b"PART002-" + (b"B" * 81920),
    "part003.rar": b"PART003-" + (b"C" * 49152),
    "big_multi.rar": bytes((i % 251 for i in range(4 * 1024 * 1024))),
}


class MockDownloadSiteHandler(BaseHTTPRequestHandler):
    """Simulates a PrivateBin-style paste page + FileKeeper countdown + popup ads + Range CDN."""

    click_counts: dict[str, int] = {}

    def log_message(self, format: str, *args) -> None:
        return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/paste_redirect":
            self._send_html(
                "<!doctype html><html><body>Redirecting...<script>setTimeout(() => location.replace('/paste' + location.hash), 150);</script></body></html>"
            )
            return

        if path == "/paste":
            html = """<!doctype html>
<html>
<head><title>Mock Pastebin</title></head>
<body>
  <a href="/about">Home</a>
  <img src="/logo.png" />
  <div id="prettyprint">Decrypting...</div>
  <script>
    setTimeout(() => {
      const origin = window.location.origin;
      document.getElementById('prettyprint').innerHTML = `
        <h3>Download links</h3>
        <ul>
          <li><a href="${origin}/fk/1/Game_--_.part001.rar">${origin}/fk/1/Game_--_.part001.rar</a></li>
          <li><a href="${origin}/fk/2/Game_--_.part002.rar">${origin}/fk/2/Game_--_.part002.rar</a></li>
          <li><a href="${origin}/fk/3/Game_--_.part003.rar">${origin}/fk/3/Game_--_.part003.rar</a></li>
        </ul>
      `;
    }, 300);
  </script>
</body>
</html>"""
            self._send_html(html)
            return

        m = re.match(r"^/fk/(\d+)/(.+)$", path)
        if m:
            part_num = int(m.group(1))
            filename = f"part00{part_num}.rar"
            MockDownloadSiteHandler.click_counts[filename] = 0
            # Simulate Step 1 (op=download1 + method_free) with click-1 ad popup before Step 2 countdown for part 1
            if part_num == 1:
                html = f"""<!doctype html>
<html>
<head><title>FileKeeper Step 1 - {filename}</title></head>
<body>
  <form id="step1-form" method="POST" action="/fk_step2/{part_num}">
    <input type="hidden" name="op" value="download1" />
    <button id="step1-btn" type="submit" name="method_free" value="Free Download">Free Download</button>
  </form>
  <script>
    let s1Clicks = 0;
    document.getElementById('step1-btn').addEventListener('click', (e) => {{
      s1Clicks += 1;
      if (s1Clicks === 1) {{
        e.preventDefault();
        window.open('/ad_popup', '_blank');
      }}
    }});
  </script>
</body>
</html>"""
                self._send_html(html)
                return
            html = self._fk_step2_html(filename)
            self._send_html(html)
            return

        m2 = re.match(r"^/fk_step2/(\d+)$", path)
        if m2:
            part_num = int(m2.group(1))
            filename = f"part00{part_num}.rar"
            self._send_html(self._fk_step2_html(filename))
            return

        if path == "/paste_plaintext":
            html = """<!doctype html>
<html>
<head><title>Mock Plaintext Pastebin</title></head>
<body>
  <pre id="prettyprint"></pre>
  <div id="plaintext">Decrypting...</div>
  <script>
    setTimeout(() => {
      const origin = window.location.origin;
      document.getElementById('plaintext').innerHTML = `
        Download links<br/>
        <a href="${origin}/ff/1#Game_--_.part001.rar">${origin}/ff/1#Game_--_.part001.rar</a><br/>
        <a href="${origin}/ff/2#Game_--_.part002.rar">${origin}/ff/2#Game_--_.part002.rar</a>
      `;
    }, 250);
  </script>
</body>
</html>"""
            self._send_html(html)
            return

        m_ff = re.match(r"^/ff/(\d+)$", path)
        if m_ff:
            part_num = int(m_ff.group(1))
            filename = f"part00{part_num}.rar"
            key = f"ff:{filename}"
            count = MockDownloadSiteHandler.click_counts.get(key, 0)
            MockDownloadSiteHandler.click_counts[key] = count + 1
            html = f"""<!doctype html>
<html>
<head><title>Mock FF - {filename}</title></head>
<body>
  <h3>FUCKINGFAST</h3>
  <a href="#" id="ff-dl">DOWNLOAD</a>
  <p>First click - open ads. Second - start download</p>
  <script>
    let clicks = {count};
    document.getElementById('ff-dl').addEventListener('click', (e) => {{
      e.preventDefault();
      clicks += 1;
      window.open('/ad_popup', '_blank');
      if (clicks === 1) {{
        return;
      }}
      window.location.href = '/cdn/{filename}';
    }});
  </script>
</body>
</html>"""
            self._send_html(html)
            return

        if path == "/cf_gate":
            html = """<!doctype html>
<html>
<head><title>Just a moment...</title></head>
<body>
  <script>window._cf_chl_opt = { cType: 'managed' };</script>
  <div id="challenge-running">Checking your browser...</div>
</body>
</html>"""
            self._send_html(html)
            return

        if path == "/fk_captcha":
            html = """<!doctype html>
<html>
<body>
  <div id="download-countdown" data-countdown="0" data-has-captcha="true" data-has-password="false">
    <div class="g-recaptcha">Mock Captcha</div>
    <button id="download-button">Free download</button>
  </div>
</body>
</html>"""
            self._send_html(html)
            return

        if path == "/ad_popup":
            self._send_html("<html><body>Popup Ad</body></html>")
            return

        if path.startswith("/cdn/"):
            fname = path.split("/cdn/", 1)[1]
            payload = PARTS_PAYLOADS.get(fname)
            if payload is None:
                self.send_error(404)
                return
            self._send_file(fname, payload)
            return

        self.send_error(404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.startswith("/fk_step2/"):
            part_num = int(parsed.path.split("/fk_step2/", 1)[1])
            self._send_html(self._fk_step2_html(f"part00{part_num}.rar"))
            return
        if parsed.path.startswith("/cdn/"):
            fname = parsed.path.split("/cdn/", 1)[1]
            self.send_response(302)
            self.send_header("Location", f"/cdn/{fname}")
            self.end_headers()
            return
        self.send_error(404)

    @staticmethod
    def _fk_step2_html(filename: str) -> str:
        return f"""<!doctype html>
<html>
<head><title>FileKeeper Mock - {filename}</title></head>
<body>
  <div id="download-countdown" data-countdown="1" data-has-captcha="false" data-has-password="false">
    <span id="countdown-number">1</span>
    <span id="countdown-text">1</span>
  </div>
  <script>
    let clicks = 0;
    setTimeout(() => {{
      const el = document.getElementById('download-countdown');
      el.innerHTML = `
        <button id="download-button">Free download</button>
        <a href="#" id="download-link">click here.</a>
      `;
      function trigger() {{
        clicks += 1;
        window.open('/ad_popup', '_blank');
        if (clicks === 1) {{
          return;
        }}
        const form = document.createElement('form');
        form.method = 'POST';
        form.action = '/cdn/{filename}';
        document.body.appendChild(form);
        form.submit();
      }}
      document.getElementById('download-button').addEventListener('click', trigger);
      document.getElementById('download-link').addEventListener('click', (e) => {{
        e.preventDefault();
        trigger();
      }});
    }}, 900);
  </script>
</body>
</html>"""

    def _send_html(self, html: str) -> None:
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_file(self, fname: str, payload: bytes) -> None:
        total = len(payload)
        range_hdr = self.headers.get("Range")
        if range_hdr and range_hdr.startswith("bytes="):
            start_str = range_hdr.split("=", 1)[1].split("-", 1)[0]
            start = int(start_str)
            if start >= total:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.end_headers()
                return
            chunk = payload[start:]
            self.send_response(206)
            self.send_header("Content-Type", "application/x-rar-compressed")
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{total - 1}/{total}")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/x-rar-compressed")
        self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture(scope="module")
def mock_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockDownloadSiteHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


def test_models_helpers():
    assert filename_from_url("https://filekeeper.net/abc/Game.part001.rar") == "Game.part001.rar"
    assert (
        filename_from_url(
            "https://fuckingfast.co/oobeqg8tfpsx#God_of_War_Ragnarok_--_fitgirl-repacks.site_--_.part002.rar"
        )
        == "God_of_War_Ragnarok_--_fitgirl-repacks.site_--_.part002.rar"
    )
    assert filename_from_url("https://example.com/download", 4) == "part_004.bin"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1024 * 1024 * 2.5) == "2.50 MB"
    assert format_duration(65) == "01:05"
    assert format_duration(0) == "--:--"


def test_link_filtering_and_raw_parsing():
    raw = """
    ignore https://example.com/logo.png
    https://filekeeper.net/aaa/MyGame.part001.rar
    https://filekeeper.net/aaa/MyGame.part001.rar
    https://filekeeper.net/bbb/MyGame.part002.rar,
    """
    parts = extract_links_from_raw_input(raw, filter_regex=r"filekeeper\.net")
    assert [p.filename for p in parts] == ["MyGame.part001.rar", "MyGame.part002.rar"]

    urls = filter_extracted_urls(
        anchor_hrefs=[
            "https://paste.fitgirl-repacks.site/",
            "https://filekeeper.net/111/test.part001.rar",
            "https://filekeeper.net/?op=report_file&id=111",
        ],
        body_text="Mirror: https://filekeeper.net/222/test.part002.rar.",
        source_url="https://paste.fitgirl-repacks.site/?abc#key",
    )
    assert urls == [
        "https://filekeeper.net/111/test.part001.rar",
        "https://filekeeper.net/222/test.part002.rar",
    ]


def test_end_to_end_sequential_download_and_resume(mock_server: str, tmp_path: Path):
    paste_url = f"{mock_server}/paste#mockkey"
    profile_dir = str(tmp_path / "brave_profile")
    parts = fetch_links_from_url(
        paste_url,
        headless=True,
        timeout_seconds=15,
        browser_engine="brave" if find_brave_executable() else "chromium",
        brave_profile_dir=profile_dir,
    )
    assert len(parts) == 3
    assert [p.filename for p in parts] == [
        "Game_--_.part001.rar",
        "Game_--_.part002.rar",
        "Game_--_.part003.rar",
    ]

    # Pre-seed a partial .part file for part002 to verify HTTP Range resume!
    partial_bytes = PARTS_PAYLOADS["part002.rar"][:16384]
    (tmp_path / "part002.rar.part").write_bytes(partial_bytes)

    updates: list[tuple[int, str]] = []
    cfg = AppConfig(
        source_url=paste_url,
        download_dir=str(tmp_path),
        headless=True,
        skip_existing=True,
        max_retries=2,
        browser_engine="brave" if find_brave_executable() else "chromium",
        brave_profile_dir=profile_dir,
        timeout_seconds=15,
        delay_between_parts_seconds=0.1,
    )
    stop_event = threading.Event()
    pause_event = threading.Event()

    engine = AutomationDownloader(
        config=cfg,
        stop_event=stop_event,
        pause_event=pause_event,
        on_part_update=lambda p: updates.append((p.index, p.status.value)),
    )
    completed, skipped, failed = engine.run_queue(parts)
    assert (completed, skipped, failed) == (3, 0, 0)

    # Verify exact bytes for all 3 files
    for fname in ("part001.rar", "part002.rar", "part003.rar"):
        expected = PARTS_PAYLOADS[fname]
        saved = tmp_path / fname
        assert saved.exists(), f"{fname} missing"
        assert saved.read_bytes() == expected
        assert not (tmp_path / f"{fname}.part").exists()

    # Re-run with skip_existing=True and ensure all 3 are skipped instantaneously
    for p in parts:
        p.status = PartStatus.PENDING
    completed2, skipped2, failed2 = engine.run_queue(parts)
    assert (completed2, skipped2, failed2) == (0, 3, 0)


def test_captcha_triggers_manual_pause_without_bypass(mock_server: str, tmp_path: Path):
    part = DownloadPart(index=1, url=f"{mock_server}/fk_captcha", filename="blocked.rar")
    cfg = AppConfig(
        download_dir=str(tmp_path),
        headless=True,
        browser_engine="auto",
        brave_profile_dir=str(tmp_path / "brave_profile"),
        max_retries=2,
        timeout_seconds=10,
    )
    engine = AutomationDownloader(
        config=cfg,
        stop_event=threading.Event(),
        pause_event=threading.Event(),
    )
    completed, skipped, failed = engine.run_queue([part])
    assert (completed, skipped, failed) == (0, 0, 1)
    assert part.status == PartStatus.ERROR
    assert "captcha" in part.error_message.lower()


def test_plaintext_paste_and_fuckingfast_style_download(mock_server: str, tmp_path: Path):
    MockDownloadSiteHandler.click_counts.clear()
    paste_url = f"{mock_server}/paste_plaintext#key"
    profile_dir = str(tmp_path / "brave_profile")
    parts = fetch_links_from_url(
        paste_url,
        headless=True,
        timeout_seconds=15,
        browser_engine="auto",
        brave_profile_dir=profile_dir,
    )
    assert [p.filename for p in parts] == ["Game_--_.part001.rar", "Game_--_.part002.rar"]

    cfg = AppConfig(
        source_url=paste_url,
        download_dir=str(tmp_path),
        headless=True,
        skip_existing=True,
        max_retries=2,
        browser_engine="auto",
        brave_profile_dir=profile_dir,
        timeout_seconds=15,
        delay_between_parts_seconds=0.1,
    )
    engine = AutomationDownloader(
        config=cfg,
        stop_event=threading.Event(),
        pause_event=threading.Event(),
    )
    completed, skipped, failed = engine.run_queue(parts)
    assert (completed, skipped, failed) == (2, 0, 0)
    assert (tmp_path / "part001.rar").read_bytes() == PARTS_PAYLOADS["part001.rar"]
    assert (tmp_path / "part002.rar").read_bytes() == PARTS_PAYLOADS["part002.rar"]


def test_cloudflare_gate_reports_manual_block_immediately(mock_server: str, tmp_path: Path):
    part = DownloadPart(index=1, url=f"{mock_server}/cf_gate", filename="gated.rar")
    cfg = AppConfig(
        download_dir=str(tmp_path),
        headless=True,
        browser_engine="auto",
        brave_profile_dir=str(tmp_path / "brave_profile"),
        max_retries=2,
        timeout_seconds=10,
    )
    engine = AutomationDownloader(
        config=cfg,
        stop_event=threading.Event(),
        pause_event=threading.Event(),
    )
    started = time.monotonic()
    completed, skipped, failed = engine.run_queue([part])
    elapsed = time.monotonic() - started
    assert (completed, skipped, failed) == (0, 0, 1)
    assert part.status == PartStatus.ERROR
    assert "cloudflare" in part.error_message.lower()
    assert elapsed < 8.0


def test_visible_mode_pauses_on_gate_until_stop_or_resume(mock_server: str, tmp_path: Path):
    part = DownloadPart(index=1, url=f"{mock_server}/cf_gate", filename="gated_visible.rar")
    cfg = AppConfig(
        download_dir=str(tmp_path),
        headless=False,
        browser_engine="chromium",
        max_retries=1,
        timeout_seconds=10,
    )
    stop_event = threading.Event()
    pause_event = threading.Event()
    paused_seen = threading.Event()

    def on_update(p: DownloadPart) -> None:
        if p.status == PartStatus.PAUSED and "verification" in p.error_message.lower():
            paused_seen.set()
            stop_event.set()

    engine = AutomationDownloader(
        config=cfg,
        stop_event=stop_event,
        pause_event=pause_event,
        on_part_update=on_update,
    )
    engine.run_queue([part])
    assert paused_seen.is_set()
    assert pause_event.is_set()


def test_brave_detection_and_missing_error(monkeypatch):
    import browser_factory

    assert find_brave_executable() is not None
    monkeypatch.setattr(browser_factory, "DEFAULT_BRAVE_LOCATIONS", [])
    monkeypatch.setattr(browser_factory.shutil, "which", lambda _cmd: None)
    assert find_brave_executable(r"C:\nonexistent\brave.exe") is None

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        with pytest.raises(BrowserLaunchError):
            with browser_factory.open_browser_context(p, browser_engine="brave"):
                pass


def test_paste_redirect_survives_execution_context_destroyed(mock_server: str, tmp_path: Path):
    parts = fetch_links_from_url(
        f"{mock_server}/paste_redirect#key",
        headless=True,
        timeout_seconds=15,
        browser_engine="auto",
        brave_profile_dir=str(tmp_path / "brave_profile"),
    )
    assert len(parts) == 3


def test_multi_connection_segmented_download_and_resume(mock_server: str, tmp_path: Path):
    # Test direct multi-connection HTTP Range download (4 MB across 6 connections) + prefix resume
    expected = PARTS_PAYLOADS["big_multi.rar"]
    part_file = tmp_path / "big_multi.rar.part"
    part_file.write_bytes(expected[:300_000])

    part = DownloadPart(index=1, url=f"{mock_server}/cdn/big_multi.rar", filename="big_multi.rar")
    cfg = AppConfig(
        download_dir=str(tmp_path),
        headless=True,
        connections=6,
        browser_engine="auto",
        brave_profile_dir=str(tmp_path / "brave_profile"),
        max_retries=2,
        timeout_seconds=15,
    )
    chunk_counts: list[int] = []
    engine = AutomationDownloader(
        config=cfg,
        stop_event=threading.Event(),
        pause_event=threading.Event(),
        on_part_update=lambda p: chunk_counts.append(len(p.chunks)) if p.chunks else None,
    )
    completed, skipped, failed = engine.run_queue([part])
    assert (completed, skipped, failed) == (1, 0, 0)
    assert max(chunk_counts, default=0) >= 6
    saved = tmp_path / "big_multi.rar"
    assert saved.exists()
    assert saved.read_bytes() == expected
    assert not (tmp_path / "big_multi.rar.part").exists()
    assert not (tmp_path / "big_multi.rar.part.meta.json").exists()


def test_simultaneous_two_parts_download(mock_server: str, tmp_path: Path):
    parts = [
        DownloadPart(index=1, url=f"{mock_server}/cdn/part001.rar", filename="part001.rar"),
        DownloadPart(index=2, url=f"{mock_server}/cdn/part002.rar", filename="part002.rar"),
        DownloadPart(index=3, url=f"{mock_server}/cdn/part003.rar", filename="part003.rar"),
    ]
    cfg = AppConfig(
        download_dir=str(tmp_path),
        headless=True,
        parallel_parts=2,
        connections=4,
        browser_engine="auto",
        brave_profile_dir=str(tmp_path / "brave_profile"),
        max_retries=2,
        timeout_seconds=15,
        delay_between_parts_seconds=0.0,
    )
    engine = AutomationDownloader(
        config=cfg,
        stop_event=threading.Event(),
        pause_event=threading.Event(),
    )
    completed, skipped, failed = engine.run_queue(parts)
    assert (completed, skipped, failed) == (3, 0, 0)
    for fname in ("part001.rar", "part002.rar", "part003.rar"):
        assert (tmp_path / fname).read_bytes() == PARTS_PAYLOADS[fname]


def test_mobile_web_app_end_to_end(mock_server: str, tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    import browser_factory
    import web_app

    monkeypatch.setattr(browser_factory, "get_app_data_dir", lambda: tmp_path)
    client = TestClient(web_app.app)

    # 1. Health & HTML UI
    assert client.get("/health").json() == {"status": "ok"}
    html_res = client.get("/")
    assert html_res.status_code == 200
    assert "FitGirl Repack Downloader" in html_res.text

    # 2. Fetch paste links via Playwright
    fetch_res = client.post("/api/fetch", json={"source_url": f"{mock_server}/paste#key"})
    assert fetch_res.status_code == 200
    parts = fetch_res.json()["parts"]
    assert len(parts) == 3

    # 3. Start session with start_part=2 (skips part 1, downloads part 2 cleanly)
    sess_res = client.post(
        "/api/sessions",
        json={"parts": parts[:2], "parallel_parts": 1, "transfer_mode": "stream", "start_part": 2},
    )
    assert sess_res.status_code == 200
    sid = sess_res.json()["session_id"]

    token = None
    for _ in range(40):
        st = client.get(f"/api/sessions/{sid}").json()
        assert st["parts"][0]["enabled"] is False
        p1 = st["parts"][1]
        if p1.get("download_token"):
            token = p1["download_token"]
            break
        assert not st["finished"], f"Unexpected finish: {st}"
        time.sleep(0.25)

    assert token is not None
    dl_res = client.get(f"/api/stream/{token}")
    assert dl_res.status_code == 200
    assert dl_res.content == PARTS_PAYLOADS["part002.rar"]

    # Wait briefly for session completion
    for _ in range(40):
        st = client.get(f"/api/sessions/{sid}").json()
        if st["finished"]:
            break
        time.sleep(0.25)
    assert st["finished"] is True
    assert st["completed"] == 1
    assert st["failed"] == 0

    # 4. Verify Direct CDN pacing + /done endpoint advances cleanly without flooding
    sess2_res = client.post(
        "/api/sessions",
        json={"parts": parts[:1], "parallel_parts": 1, "transfer_mode": "direct"},
    )
    assert sess2_res.status_code == 200
    sid2 = sess2_res.json()["session_id"]

    tok2 = None
    for _ in range(40):
        st2 = client.get(f"/api/sessions/{sid2}").json()
        if st2["parts"][0].get("download_token"):
            tok2 = st2["parts"][0]["download_token"]
            break
        time.sleep(0.25)
    assert tok2 is not None
    redir = client.get(f"/api/direct/{tok2}", follow_redirects=False)
    assert redir.status_code == 302
    assert "/cdn/part001.rar" in redir.headers["location"]
    done_res = client.post(f"/api/sessions/{sid2}/parts/1/done")
    assert done_res.status_code == 200
    for _ in range(40):
        st2 = client.get(f"/api/sessions/{sid2}").json()
        if st2["finished"]:
            break
        time.sleep(0.25)
    assert st2["finished"] is True
    assert st2["completed"] == 1

    # Verify app.py Space entrypoint exports FastAPI app cleanly
    import app as hf_app

    assert hf_app.app is not None


def test_pyqt_ui_smoke(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    import main as ui_main

    monkeypatch.setattr(ui_main, "SETTINGS_PATH", tmp_path / "settings.json")
    app = QApplication.instance() or QApplication([])
    win = ui_main.MainWindow()
    win.dir_input.setText(str(tmp_path))

    sample_parts = [
        DownloadPart(index=1, url="https://filekeeper.net/a/test.part001.rar"),
        DownloadPart(index=2, url="https://filekeeper.net/b/test.part002.rar"),
    ]
    win._on_links_fetched([sample_parts, False])
    assert win.table.rowCount() == 2

    win._on_part_updated(
        1,
        PartStatus.DOWNLOADING.value,
        500,
        1000,
        250.0,
        2.0,
        "test.part001.rar",
        "",
        chunks=[(0, 499, 500), (500, 999, 500)],
    )
    assert win.table.item(0, 2).text() == "Downloading"
    assert "1/2 active chunks" in win.chunk_stats_lbl.text()
    win.chunk_map_bar.repaint()
    win._on_part_updated(1, PartStatus.COMPLETED.value, 1000, 1000, 0.0, 0.0, "test.part001.rar", "")
    assert "1 / 2 parts" in win.overall_lbl.text()

    win.tray_icon.hide()
    win.close()

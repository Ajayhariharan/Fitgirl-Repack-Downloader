from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import webbrowser
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from playwright.sync_api import BrowserContext, Error as PlaywrightError, Playwright

from models import get_app_data_dir


DEFAULT_BRAVE_LOCATIONS = [
    r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
    r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
    str(Path.home() / r"AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe"),
]


class BrowserLaunchError(RuntimeError):
    """Raised when the requested browser executable cannot be located or launched."""


def find_brave_executable(custom_path: str = "") -> str | None:
    """Locate brave.exe from custom path, PATH, or standard Windows install locations."""
    candidates: list[str] = []
    if custom_path.strip():
        candidates.append(custom_path.strip())
    for cmd in ("brave", "brave-browser"):
        found = shutil.which(cmd)
        if found:
            candidates.append(found)
    candidates.extend(DEFAULT_BRAVE_LOCATIONS)

    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def open_url_in_browser(url: str, browser_engine: str = "brave", custom_brave_path: str = "") -> None:
    """Open a URL externally in Brave when available, falling back to system default."""
    if browser_engine in ("brave", "auto"):
        brave_exe = find_brave_executable(custom_brave_path)
        if brave_exe:
            subprocess.Popen([brave_exe, url])
            return
    webbrowser.open(url)


@contextmanager
def open_browser_context(
    playwright: Playwright,
    headless: bool = True,
    browser_engine: str = "brave",
    brave_path: str = "",
    brave_profile_dir: str = "",
    accept_downloads: bool = True,
) -> Iterator[tuple[BrowserContext, str]]:
    """Launch Brave (preferred) or Chromium and yield (BrowserContext, resolved_engine_name)."""
    engine = (browser_engine or "brave").strip().lower()
    brave_exe = find_brave_executable(brave_path) if engine in ("brave", "auto") else None

    if engine == "brave" and not brave_exe:
        raise BrowserLaunchError(
            "Brave Browser was not found. Install Brave or set brave.exe path in Advanced Options "
            "(or switch Browser to Chromium)."
        )

    if brave_exe:
        profile_path = Path(brave_profile_dir) if brave_profile_dir else (get_app_data_dir() / ".brave_profile")
        profile_path.mkdir(parents=True, exist_ok=True)
        temp_fallback_dir: str | None = None
        launch_kwargs = dict(
            executable_path=brave_exe,
            headless=headless,
            accept_downloads=accept_downloads,
            viewport={"width": 1280, "height": 800},
            ignore_default_args=["--disable-component-update", "--disable-popup-blocking"],
            args=[
                "--no-first-run",
                "--no-default-browser-check",
                "--hide-crash-restore-bubble",
                "--disable-session-crashed-bubble",
            ],
        )
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_path),
                **launch_kwargs,
            )
        except PlaywrightError as exc:
            if "processsingleton" in str(exc).lower() or "already in use" in str(exc).lower():
                temp_fallback_dir = tempfile.mkdtemp(prefix="autopart_brave_")
                context = playwright.chromium.launch_persistent_context(
                    user_data_dir=temp_fallback_dir,
                    **launch_kwargs,
                )
            else:
                raise
        try:
            # Open one clean tab and close any restored/welcome startup tabs so Brave doesn't navigate underneath us
            clean_page = context.new_page()
            for existing in list(context.pages):
                if existing is not clean_page:
                    try:
                        existing.close()
                    except Exception:
                        pass
            yield context, "Brave"
        finally:
            try:
                context.close()
            except Exception:
                pass
            if temp_fallback_dir:
                shutil.rmtree(temp_fallback_dir, ignore_errors=True)
        return

    launch_args = []
    launch_kwargs: dict[str, object] = {"headless": headless}
    if os.name != "nt":
        launch_args = ["--no-sandbox", "--disable-dev-shm-usage"]
        for candidate in (
            shutil.which("chromium"),
            shutil.which("chromium-browser"),
            shutil.which("google-chrome"),
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
        ):
            if candidate and os.path.isfile(candidate):
                launch_kwargs["executable_path"] = candidate
                break
    launch_kwargs["args"] = launch_args
    browser = playwright.chromium.launch(**launch_kwargs)
    context = browser.new_context(
        accept_downloads=accept_downloads,
        viewport={"width": 1280, "height": 800},
    )
    try:
        yield context, "Chromium"
    finally:
        try:
            context.close()
        except Exception:
            pass
        try:
            browser.close()
        except Exception:
            pass

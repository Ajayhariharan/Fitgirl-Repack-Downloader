from __future__ import annotations

import os
import shutil
import subprocess
import sys

os.environ["GRADIO_SSR_MODE"] = "false"

import uvicorn

import web_app


def _ensure_browser_available() -> None:
    """Install Playwright Chromium if no system Chromium binary is present."""
    if os.name == "nt":
        return
    for cmd in ("chromium", "chromium-browser", "google-chrome"):
        if shutil.which(cmd):
            return
    for path in ("/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome"):
        if os.path.isfile(path):
            return
    subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=False)


# Serve FastAPI Mobile UI directly on port 7860 without Gradio SSR binding port 7860 during lifespan
app = web_app.app


if __name__ == "__main__":
    _ensure_browser_available()
    port = int(os.environ.get("PORT", os.environ.get("GRADIO_SERVER_PORT", "7860")))
    uvicorn.run(app, host="0.0.0.0", port=port)

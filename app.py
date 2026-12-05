from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import sys

# Must be set before importing gradio/spaces so Gradio 6 SSR does not hijack port 7860
os.environ["GRADIO_SSR_MODE"] = "false"

import uvicorn

import web_app

try:
    import spaces
except ImportError:

    class _FallbackSpaces:
        @staticmethod
        def GPU(fn=None, **_kwargs):
            return fn if fn is not None else (lambda f: f)

    spaces = _FallbackSpaces()


@spaces.GPU
def gpu_ping() -> str:
    """Required top-level @spaces.GPU registration for Hugging Face ZeroGPU startup."""
    return "ready"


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


try:
    import gradio as gr

    with gr.Blocks(title="FitGirl Repack Downloader") as _demo:
        gr.Markdown("FitGirl Repack Downloader Mobile Web UI is served at `/`")
        _out = gr.Textbox(visible=False)
        _btn = gr.Button("Check", visible=False)
        _btn.click(fn=gpu_ping, outputs=_out)

    _mount_kwargs: dict[str, object] = {"path": "/gradio"}
    if "ssr_mode" in inspect.signature(gr.mount_gradio_app).parameters:
        _mount_kwargs["ssr_mode"] = False
    app = gr.mount_gradio_app(web_app.app, _demo, **_mount_kwargs)
except ImportError:
    app = web_app.app


if __name__ == "__main__":
    _ensure_browser_available()
    port = int(os.environ.get("PORT", os.environ.get("GRADIO_SERVER_PORT", "7860")))
    uvicorn.run(app, host="0.0.0.0", port=port)

---
title: FitGirl Repack Downloader
emoji: ⬇️
colorFrom: blue
colorTo: green
sdk: gradio
app_file: app.py
app_port: 7860
---

# FitGirl Repack Downloader

A PyQt6 + Playwright desktop automation downloader for sequential multi-part downloads with Brave Browser support and multi-chunk HTTP Range acceleration.

## Features

- **Automatic Link Extraction**: Parses PrivateBin paste pages (client-side decrypted `#prettyprint` / `#plaintext` containers) or direct pasted URL lists.
- **Brave Browser Automation**: Uses your local Brave Browser (`brave.exe`) with an isolated `.brave_profile` directory, automatic ad-popup tab dismissal, and off-host redirect recovery.
- **Background or Visible Mode**: Runs silently in headless mode by default, or visibly when unchecking **Run in Background (Headless)**.
- **Simultaneous Part Downloads**: Downloads multiple parts in parallel (default `2`, configurable `1–4`) while Playwright pre-resolves upcoming links cleanly.
- **Multi-Chunk Acceleration**: Splits each download across parallel HTTP `Range` connections (default `8`, configurable `1–16`) with dynamic chunk work-stealing and a live multi-chunk piece visualizer.
- **Pause / Resume & Skip Existing**: Saves chunk progress in `.part` + `.part.meta.json` files for resumable transfers and skips already-completed files automatically.

## Setup

```powershell
pip install -r requirements.txt
playwright install chromium
```

> **Note**: Brave Browser (`C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe` or custom path in **Advanced Options**) is used by default when installed, with automatic fallback options in the **Browser** selector.

## Run

### Option 1: Standalone Windows App (No Python Needed)

Download `FitGirl Repack Downloader.exe` from the repository's **Releases** page (`v1.0.0`) or build it locally into `dist\FitGirl Repack Downloader.exe`, then double-click to launch.

### Option 2: Run from Source

Double-click `run.bat` or run:

```powershell
python main.py
```

### Option 3: Mobile Web App (Hugging Face Gradio Space — Free / Render / Browser)

- **Recommended Free Cloud Host (No 5 GB bandwidth suspension)**:
  1. Go to https://huggingface.co/new-space
  2. Choose **Gradio** -> **Blank** -> **CPU Basic (Free tier)** (Docker Spaces require paid tier on HF, while Gradio + CPU Basic is free).
  3. Push or sync `https://github.com/Ajayhariharan/Fitgirl-Repack-Downloader` into the Space (`app.py`, `packages.txt`, and `requirements.txt` are preconfigured).
  4. Open the direct `https://<username>-<space>.hf.space` URL in Mobile Chrome.
- **Direct CDN Mode (`0 Server GB`)**: Redirects Mobile Chrome directly to the resolved host URL so zero file bytes count against server bandwidth.
- **Render Blueprint URL** (note: Render's free Hobby plan suspends at 5 GB/month if using Proxy Stream): `https://render.com/deploy?repo=https://github.com/Ajayhariharan/Fitgirl-Repack-Downloader`
- Or run locally for mobile/LAN testing:

```powershell
uvicorn web_app:app --host 0.0.0.0 --port 7860
```

## Build Standalone `.exe`

```powershell
pip install pyinstaller
python build_app.py
```

## Tests

```powershell
python -m pytest -v tests/test_automation.py
```

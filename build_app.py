from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"
APP_NAME = "FitGirl Repack Downloader"

EXCLUDES = [
    "tkinter",
    "customtkinter",
    "pytest",
    "torch",
    "torchvision",
    "transformers",
    "numpy",
    "pandas",
    "scipy",
    "matplotlib",
    "cv2",
    "PIL",
    "chromadb",
    "langchain",
    "langgraph",
    "streamlit",
    "fastapi",
    "uvicorn",
    "Flask",
    "PyQt6.QtQml",
    "PyQt6.QtQuick",
    "PyQt6.QtQuickWidgets",
    "PyQt6.QtSql",
    "PyQt6.QtSvg",
    "PyQt6.QtTest",
    "PyQt6.QtWebSockets",
    "PyQt6.QtBluetooth",
    "PyQt6.QtDBus",
    "PyQt6.QtDesigner",
    "PyQt6.QtMultimedia",
    "PyQt6.QtNfc",
    "PyQt6.QtOpenGL",
    "PyQt6.QtOpenGLWidgets",
    "PyQt6.QtPdf",
    "PyQt6.QtPositioning",
    "PyQt6.QtPrintSupport",
    "PyQt6.QtSensors",
    "PyQt6.QtSerialPort",
    "PyQt6.QtXml",
]


def main() -> int:
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR, ignore_errors=True)
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR, ignore_errors=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onefile",
        "--name",
        APP_NAME,
        "--icon",
        str(ROOT / "assets" / "app.ico"),
        "--add-data",
        f"{ROOT / 'assets' / 'app.ico'};assets",
        "--collect-data",
        "playwright",
        "--hidden-import",
        "playwright.sync_api",
    ]
    for mod in EXCLUDES:
        cmd.extend(["--exclude-module", mod])
    cmd.append(str(ROOT / "main.py"))

    print("Running PyInstaller...")
    rc = subprocess.call(cmd, cwd=str(ROOT))
    if rc != 0:
        return rc

    exe_path = DIST_DIR / f"{APP_NAME}.exe"
    if exe_path.exists():
        mb = exe_path.stat().st_size / (1024 * 1024)
        print(f"Built: {exe_path} ({mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

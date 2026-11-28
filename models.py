from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from urllib.parse import unquote, urlparse
import os
import re
import sys


def get_app_data_dir() -> Path:
    """Return persistent writable directory for settings and browser profile."""
    if getattr(sys, "frozen", False):
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "FitGirlRepackDownloader"
        base.mkdir(parents=True, exist_ok=True)
        return base
    return Path(__file__).resolve().parent


def get_resource_path(relative_path: str) -> Path:
    """Resolve bundled asset path for both source and frozen PyInstaller builds."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative_path


class PartStatus(str, Enum):
    PENDING = "Pending"
    PREPARING = "Preparing"
    WAITING = "Waiting"
    DOWNLOADING = "Downloading"
    PAUSED = "Paused"
    COMPLETED = "Completed"
    SKIPPED = "Skipped"
    ERROR = "Error"
    STOPPED = "Stopped"


@dataclass
class DownloadPart:
    index: int
    url: str
    filename: str = ""
    status: PartStatus = PartStatus.PENDING
    downloaded_bytes: int = 0
    total_bytes: int = 0
    speed_bps: float = 0.0
    eta_seconds: float = 0.0
    error_message: str = ""
    enabled: bool = True
    chunks: list[tuple[int, int, int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.filename:
            self.filename = filename_from_url(self.url, self.index)

    @property
    def progress_percent(self) -> float:
        if self.status in (PartStatus.COMPLETED, PartStatus.SKIPPED):
            return 100.0 if self.status == PartStatus.COMPLETED else self._raw_percent()
        return self._raw_percent()

    def _raw_percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(100.0, (self.downloaded_bytes / self.total_bytes) * 100.0)


@dataclass
class AppConfig:
    source_url: str = ""
    download_dir: str = str(Path.home() / "Downloads" / "AutoParts")
    headless: bool = True
    skip_existing: bool = True
    max_retries: int = 3
    connections: int = 8
    parallel_parts: int = 2
    browser_engine: str = "brave"  # "brave", "auto", or "chromium"
    brave_path: str = ""
    brave_profile_dir: str = field(default_factory=lambda: str(get_app_data_dir() / ".brave_profile"))
    url_filter_regex: str = ""
    paste_password: str = ""
    file_password: str = ""
    timeout_seconds: int = 30
    delay_between_parts_seconds: float = 1.0


def filename_from_url(url: str, fallback_index: int = 1) -> str:
    """Derive a sanitized filename from a download URL or its fragment."""
    parsed = urlparse(url.strip())
    frag_name = unquote(parsed.fragment).strip()
    path_name = unquote(Path(parsed.path).name).strip()

    # Hosts like fuckingfast.co place the real filename in the URL fragment (#...part002.rar)
    if frag_name and "/" not in frag_name and re.search(r"\.[a-z0-9]{2,5}$", frag_name, re.IGNORECASE):
        raw_name = frag_name
    elif path_name and path_name not in ("/", "download"):
        raw_name = path_name
    else:
        raw_name = f"part_{fallback_index:03d}.bin"

    # Strip Windows-forbidden characters
    sanitized = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", raw_name).strip(" .")
    return sanitized or f"part_{fallback_index:03d}.bin"


def format_bytes(num_bytes: int | float) -> str:
    """Format byte counts into human-readable units."""
    if num_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(num_bytes)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            if unit in ("B", "KB"):
                return f"{value:.0f} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def format_duration(seconds: float) -> str:
    """Format seconds into mm:ss or hh:mm:ss."""
    if seconds <= 0 or seconds == float("inf"):
        return "--:--"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"

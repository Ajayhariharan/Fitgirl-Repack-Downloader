from __future__ import annotations

import re
import threading
from typing import Callable
from urllib.parse import urljoin, urlparse

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from browser_factory import open_browser_context
from models import DownloadPart, filename_from_url

URL_REGEX = re.compile(r'https?://[^\s<>"\'\)\]\},;]+', re.IGNORECASE)
IGNORED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js")
ARCHIVE_OR_PART_REGEX = re.compile(
    r"(filekeeper\.net/|fuckingfast\.co/|/download|\.(rar|zip|7z|iso|tar|gz|xz|bz2|bin|exe|part\d+)(\?|$|#)|part\d+)",
    re.IGNORECASE,
)


class LinkExtractionError(Exception):
    """Raised when links cannot be fetched or decrypted from a source page."""


class PastePasswordError(LinkExtractionError):
    """Raised when a paste requires a password or has an invalid decryption fragment."""


def _clean_url(raw: str) -> str:
    return raw.strip().rstrip(".,;:")


def _is_relevant_link(url: str, source_url: str, custom_filter: re.Pattern[str] | None) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False

    lower = url.lower()
    path_lower = parsed.path.lower()

    # Skip static assets, report links, homepage/nav links
    if any(path_lower.endswith(ext) for ext in IGNORED_EXTENSIONS):
        return False
    if "op=report_file" in lower or "/premium" in path_lower or "/register" in path_lower:
        return False

    # Skip exact source page or its bare root
    src_parsed = urlparse(source_url)
    if parsed.netloc == src_parsed.netloc and (
        url.split("#")[0] == source_url.split("#")[0] or path_lower in ("", "/")
    ):
        return False

    if custom_filter is not None:
        return bool(custom_filter.search(url))

    return bool(ARCHIVE_OR_PART_REGEX.search(url))


def extract_links_from_raw_input(raw_text: str, filter_regex: str = "") -> list[DownloadPart]:
    """Parse newline-separated or mixed text containing URLs into DownloadPart items."""
    custom_filter = re.compile(filter_regex, re.IGNORECASE) if filter_regex.strip() else None
    seen: set[str] = set()
    urls: list[str] = []

    for match in URL_REGEX.findall(raw_text):
        cleaned = _clean_url(match)
        if cleaned in seen:
            continue
        if custom_filter is not None and not custom_filter.search(cleaned):
            continue
        seen.add(cleaned)
        urls.append(cleaned)

    return [
        DownloadPart(index=idx, url=u, filename=filename_from_url(u, idx))
        for idx, u in enumerate(urls, start=1)
    ]


def filter_extracted_urls(
    anchor_hrefs: list[str],
    body_text: str,
    source_url: str,
    filter_regex: str = "",
) -> list[str]:
    """Combine anchor hrefs and plain-text URLs into a deduplicated ordered list."""
    custom_filter = re.compile(filter_regex, re.IGNORECASE) if filter_regex.strip() else None
    candidates: list[str] = []

    for href in anchor_hrefs:
        if href:
            candidates.append(_clean_url(urljoin(source_url, href)))

    for match in URL_REGEX.findall(body_text or ""):
        candidates.append(_clean_url(match))

    # First pass with smart/custom filter
    seen: set[str] = set()
    filtered: list[str] = []
    for url in candidates:
        if url in seen:
            continue
        if _is_relevant_link(url, source_url, custom_filter):
            seen.add(url)
            filtered.append(url)

    # If custom filter wasn't provided and smart filter found nothing, fallback to external non-asset links
    if not filtered and custom_filter is None:
        src_host = urlparse(source_url).netloc
        for url in candidates:
            if url in seen:
                continue
            parsed = urlparse(url)
            if parsed.scheme in ("http", "https") and parsed.netloc != src_host:
                if not any(parsed.path.lower().endswith(ext) for ext in IGNORED_EXTENSIONS):
                    seen.add(url)
                    filtered.append(url)

    return filtered


def fetch_links_from_url(
    source_url: str,
    paste_password: str = "",
    filter_regex: str = "",
    headless: bool = True,
    timeout_seconds: int = 30,
    browser_engine: str = "brave",
    brave_path: str = "",
    brave_profile_dir: str = "",
    log_cb: Callable[[str], None] | None = None,
    stop_event: threading.Event | None = None,
) -> list[DownloadPart]:
    """Open the source/paste URL in Playwright, wait for decryption/render, and extract part URLs."""
    source_url = source_url.strip()
    if not source_url:
        raise LinkExtractionError("Please enter a website or paste URL.")

    def log(msg: str) -> None:
        if log_cb:
            log_cb(msg)

    with sync_playwright() as p:
        with open_browser_context(
            p,
            headless=headless,
            browser_engine=browser_engine,
            brave_path=brave_path,
            brave_profile_dir=brave_profile_dir,
            accept_downloads=False,
        ) as (context, active_browser):
            log(f"Opening source page in {active_browser} ({'background' if headless else 'visible'})...")
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(timeout_seconds * 1000)

            page.goto(source_url, wait_until="domcontentloaded", timeout=timeout_seconds * 1000)

            # Give client-side scripts (e.g. PrivateBin decryption or startup redirects) time to execute
            for _ in range(35):
                if stop_event and stop_event.is_set():
                    raise LinkExtractionError("Cancelled by user.")
                try:
                    # Check if decrypted PrivateBin content or external links are ready
                    has_decrypted = page.evaluate(
                        """() => {
                            for (const sel of ['#prettyprint', '#plaintext']) {
                                const el = document.querySelector(sel);
                                if (el && ((el.innerText && el.innerText.trim().length > 20) || el.querySelectorAll('a[href]').length > 0)) {
                                    return true;
                                }
                            }
                            const links = Array.from(document.querySelectorAll('a[href]'));
                            return links.some(a => /filekeeper\\.net|fuckingfast\\.co|\\.rar|\\.zip|\\.7z|part\\d+/i.test(a.href));
                        }"""
                    )
                    if has_decrypted:
                        break

                    # Detect PrivateBin password prompt
                    modal_visible = page.evaluate(
                        """() => {
                            const modal = document.querySelector('#passwordmodal');
                            if (!modal) return false;
                            const style = window.getComputedStyle(modal);
                            return style.display !== 'none' && style.visibility !== 'hidden' && modal.offsetParent !== null;
                        }"""
                    )
                    if modal_visible:
                        if paste_password:
                            log("Paste password prompt detected; submitting provided password...")
                            pwd_input = page.locator("#passworddecrypt")
                            if pwd_input.count() > 0:
                                pwd_input.fill(paste_password)
                                submit_btn = page.locator("#passwordform button[type='submit'], #passwordform button")
                                if submit_btn.count() > 0:
                                    submit_btn.first.click()
                                else:
                                    pwd_input.press("Enter")
                                page.wait_for_timeout(1500)
                                paste_password = ""  # try once
                                continue
                        raise PastePasswordError(
                            "Paste requires a password (or the decryption key after '#' in the URL is missing/invalid)."
                        )
                except PastePasswordError:
                    raise
                except PlaywrightError as exc:
                    msg = str(exc).lower()
                    if "execution context was destroyed" in msg or "navigation" in msg or "cannot find context" in msg:
                        page.wait_for_timeout(350)
                        continue
                    raise

                page.wait_for_timeout(350)

            # Extract from PrivateBin decrypted container (#prettyprint or #plaintext, whichever has content), else body
            extracted = {"anchors": [], "text": ""}
            for _ in range(5):
                try:
                    extracted = page.evaluate(
                        """() => {
                            const pickContainer = () => {
                                for (const sel of ['#prettyprint', '#plaintext']) {
                                    const el = document.querySelector(sel);
                                    if (el && ((el.innerText && el.innerText.trim().length > 0) || el.querySelectorAll('a[href]').length > 0)) {
                                        return el;
                                    }
                                }
                                return document.body;
                            };
                            const container = pickContainer();
                            if (!container) return { anchors: [], text: '' };
                            const anchors = Array.from(container.querySelectorAll('a[href]')).map(a => a.href);
                            const text = container.innerText || '';
                            return { anchors, text };
                        }"""
                    )
                    break
                except PlaywrightError as exc:
                    if "execution context was destroyed" in str(exc).lower() or "navigation" in str(exc).lower():
                        page.wait_for_timeout(350)
                        continue
                    raise

            urls = filter_extracted_urls(
                anchor_hrefs=extracted.get("anchors", []),
                body_text=extracted.get("text", ""),
                source_url=source_url,
                filter_regex=filter_regex,
            )

            if not urls:
                raise LinkExtractionError(
                    "No download part links were found on this page. Check the URL or adjust the URL filter."
                )

            parts = [
                DownloadPart(index=idx, url=url, filename=filename_from_url(url, idx))
                for idx, url in enumerate(urls, start=1)
            ]
            log(f"Found {len(parts)} download part(s).")
            return parts

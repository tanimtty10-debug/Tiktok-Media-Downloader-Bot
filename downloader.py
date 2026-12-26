#!/usr/bin/env python3
"""TikTok link handling and downloading (videos via yt-dlp, photos via HTTP).

This module has no Telegram dependency, so it can be tested and reused on its
own. Only public TikTok video and photo/slideshow links are accepted.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_FORMAT_SELECTOR",
    "DEFAULT_FORMAT_SORT",
    "DEFAULT_TIKWM_API_URL",
    "DownloadError",
    "DownloadedMedia",
    "DownloadedPhotos",
    "DownloadedVideo",
    "LinkError",
    "MAX_PHOTOS",
    "NoTikTokLinkError",
    "PhotoPost",
    "TikTokDownloader",
    "UnsupportedTikTokLinkError",
    "WORKDIR_PREFIX",
    "build_ytdlp_command",
    "classify_ytdlp_error",
    "default_ytdlp_bin",
    "detect_image_extension",
    "extract_photo_post_from_html",
    "extract_photo_post_from_tikwm",
    "extract_tiktok_url",
    "extract_tiktok_urls",
    "format_size",
    "is_photo_url",
    "is_short_url",
    "is_video_url",
    "normalize_tiktok_url",
]

# Prefer progressive MP4 with audio. Never prefer TikTok's "download" formats,
# which are marked as watermarked by the extractor. The later alternatives are
# fallbacks for videos that only expose other format combinations.
DEFAULT_FORMAT_SELECTOR = (
    "best[ext=mp4][vcodec!=none][acodec!=none][height<=720][format_id!*=download]"
    "[format_note!*='watermark']/"
    "best[ext=mp4][vcodec!=none][acodec!=none][height<=720][format_id!*=download]/"
    "best[vcodec!=none][acodec!=none][height<=720][format_id!*=download]/"
    "best[ext=mp4][vcodec!=none][acodec!=none][format_id!*=download]"
    "[format_note!*='watermark']/"
    "best[ext=mp4][vcodec!=none][acodec!=none][format_id!*=download]/"
    "best[vcodec!=none][acodec!=none]"
)
# Cap at 720p for speed, then H.264 compatibility.
DEFAULT_FORMAT_SORT = "height:-720,res,codec:h264,ext:mp4:m4a"

DEFAULT_TIKWM_API_URL = "https://www.tikwm.com/api/"
MAX_PHOTOS = 35
MAX_REDIRECT_HOPS = 5
PHOTO_DOWNLOAD_CONCURRENCY = 8
PHOTO_HTTP_TIMEOUT = 8.0
REDIRECT_TIMEOUT = 4.0

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

WORKDIR_PREFIX = "tiktok-bot-"
MAX_URL_LENGTH = 2048

# Matches full URLs and bare "tiktok.com/..." links. Lookbehind/lookahead keep
# it from matching lookalike domains such as notiktok.com or tiktok.com.evil.io.
_TIKTOK_URL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9@._-])(?:https?://)?(?:[A-Za-z0-9-]+\.)*tiktok\.com/"
    r"[^\s<>\"'`]+"
)
_VIDEO_PATH_RE = re.compile(r"(?i)/video/\d+(?:/|$)")
_PHOTO_PATH_RE = re.compile(r"(?i)/photo/(\d+)(?:/|$)")
_SHORT_PATH_RE = re.compile(r"(?i)^/t/[A-Za-z0-9_-]+/?$")
_MOBILE_PATH_RE = re.compile(r"(?i)^/v/\d+\.html(?:/|$)")
_SHORT_HOSTS = {"vt.tiktok.com", "vm.tiktok.com"}

_UNIVERSAL_DATA_RE = re.compile(
    r'<script[^>]*\bid=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_SIGI_STATE_RE = re.compile(
    r'<script[^>]*\bid=["\']SIGI_STATE["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

_TRAILING_PUNCTUATION = ".,;:!?)]}>'\"`。，；：！？）】》」』"
_ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\u2060\ufeff"
_STRIP_CHARS = _TRAILING_PUNCTUATION + _ZERO_WIDTH_CHARS

# Events that are usually transient and worth one automatic retry.
_NETWORK_MARKERS = (
    "unable to download webpage",
    "http error 403",
    "http error 429",
    "http error 500",
    "http error 502",
    "http error 503",
    "http error 504",
    "timed out",
    "timeout",
    "temporary failure",
    "connection reset",
    "connection refused",
    "connection aborted",
    "unable to extract webpage data",
    "remote end closed connection",
    "remote disconnected",
    "ssl",
)


class LinkError(ValueError):
    """Base class for problems with a user-supplied TikTok link."""

    code = "invalid_link"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NoTikTokLinkError(LinkError):
    """The text does not contain a TikTok link."""

    code = "no_link"


class UnsupportedTikTokLinkError(LinkError):
    """A TikTok link was found but it is not a usable single-post link."""

    code = "unsupported_link"


def _strip_link(raw: str) -> str:
    value = raw.strip().strip(_STRIP_CHARS)
    while value and value[-1] in _STRIP_CHARS:
        value = value[:-1]
    return value


def _is_tiktok_host(host: str) -> bool:
    normalized = (host or "").lower().rstrip(".")
    return bool(
        normalized and (normalized == "tiktok.com" or normalized.endswith(".tiktok.com"))
    )


def _is_safe_http_url(value: str) -> bool:
    if not isinstance(value, str):
        return False
    url = value.strip()
    if not url or len(url) > MAX_URL_LENGTH:
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    if not parts.hostname or parts.username or parts.password:
        return False
    try:
        _ = parts.port
    except ValueError:
        return False
    return True


def is_photo_url(url: str) -> bool:
    """Return True if the normalized URL points directly to a TikTok photo post."""
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    return bool(_PHOTO_PATH_RE.search(path))


def is_video_url(url: str) -> bool:
    """Return True if the normalized URL points directly to a TikTok video post."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return bool(
        _VIDEO_PATH_RE.search(parts.path)
        or (host == "m.tiktok.com" and _MOBILE_PATH_RE.match(parts.path))
    )


def is_short_url(url: str) -> bool:
    """Return True if the URL is a TikTok share redirect (vt/vm/t)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    path = parts.path or "/"
    return (host in _SHORT_HOSTS and len(path.strip("/")) > 0) or bool(
        _SHORT_PATH_RE.match(path)
    )


def normalize_tiktok_url(value: str) -> str:
    """Validate and normalize a TikTok video or photo URL.

    Raises UnsupportedTikTokLinkError with a human-readable message when the
    URL is not a single-post TikTok link.
    """
    raw = _strip_link(str(value or ""))
    if not raw:
        raise UnsupportedTikTokLinkError("That TikTok link is empty.")
    if len(raw) > MAX_URL_LENGTH:
        raise UnsupportedTikTokLinkError("That TikTok link is too long.")
    if raw.startswith("//"):
        raw = "https:" + raw
    elif "://" not in raw:
        raw = "https://" + raw

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise UnsupportedTikTokLinkError("That TikTok link is malformed.") from exc

    if parts.scheme.lower() not in ("http", "https"):
        raise UnsupportedTikTokLinkError("Only regular TikTok web links are supported.")
    if parts.username or parts.password:
        raise UnsupportedTikTokLinkError("That TikTok link is malformed.")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsupportedTikTokLinkError("That TikTok link is malformed.") from exc
    if port is not None:
        raise UnsupportedTikTokLinkError("That TikTok link is malformed.")

    host = (parts.hostname or "").lower().rstrip(".")
    if not _is_tiktok_host(host):
        raise UnsupportedTikTokLinkError("Only TikTok links are supported.")

    path = parts.path or "/"
    is_video_path = bool(_VIDEO_PATH_RE.search(path))
    is_photo_path = bool(_PHOTO_PATH_RE.search(path))
    is_mobile_video = host == "m.tiktok.com" and bool(_MOBILE_PATH_RE.match(path))
    is_short_host = host in _SHORT_HOSTS and len(path.strip("/")) > 0
    is_share_code = bool(_SHORT_PATH_RE.match(path))
    if not (
        is_video_path
        or is_photo_path
        or is_mobile_video
        or is_short_host
        or is_share_code
    ):
        raise UnsupportedTikTokLinkError(
            "That link isn't a single TikTok post. Send a video or photo link, "
            "or use TikTok's Share → Copy link option."
        )

    clean = urlunsplit(("https", host, path, parts.query, ""))
    if len(clean) > MAX_URL_LENGTH:
        raise UnsupportedTikTokLinkError("That TikTok link is too long.")
    return clean


def extract_tiktok_urls(text: str | None) -> list[str]:
    """Return all unique usable TikTok video/photo URLs found in text, in order.

    Raises NoTikTokLinkError when there is no TikTok link at all, or
    UnsupportedTikTokLinkError when TikTok links exist but none is usable.
    """
    if not isinstance(text, str) or not text.strip():
        raise NoTikTokLinkError("No TikTok link found.")

    urls: list[str] = []
    seen: set[str] = set()
    first_unsupported: UnsupportedTikTokLinkError | None = None
    for match in _TIKTOK_URL_RE.finditer(text):
        candidate = _strip_link(match.group(0))
        if not candidate:
            continue
        try:
            normalized = normalize_tiktok_url(candidate)
        except UnsupportedTikTokLinkError as exc:
            if first_unsupported is None:
                first_unsupported = exc
            continue
        if normalized not in seen:
            seen.add(normalized)
            urls.append(normalized)

    if urls:
        return urls
    if first_unsupported is not None:
        raise first_unsupported
    raise NoTikTokLinkError("No TikTok link found.")


def extract_tiktok_url(text: str | None) -> str:
    """Return the first usable TikTok video or photo URL found in text.

    Raises NoTikTokLinkError when there is no TikTok link at all, or
    UnsupportedTikTokLinkError when TikTok links exist but none is usable.
    """
    return extract_tiktok_urls(text)[0]


@dataclass(slots=True)
class DownloadedVideo:
    """A downloaded video and the metadata needed to present it."""

    file_path: Path
    workdir: Path
    title: str = ""
    uploader: str = ""
    uploader_url: str = ""
    webpage_url: str = ""
    duration: int | None = None
    width: int | None = None
    height: int | None = None
    file_size: int = 0
    format_id: str = ""
    format_note: str = ""
    has_watermark: bool = False

    def cleanup(self) -> None:
        """Delete this download's temporary working directory."""
        shutil.rmtree(self.workdir, ignore_errors=True)


@dataclass(slots=True)
class DownloadedPhotos:
    """One or more downloaded TikTok slideshow/photo images and metadata."""

    files: list[Path]
    workdir: Path
    title: str = ""
    uploader: str = ""
    uploader_url: str = ""
    webpage_url: str = ""
    file_size: int = 0
    source: str = ""

    def cleanup(self) -> None:
        """Delete this download's temporary working directory."""
        shutil.rmtree(self.workdir, ignore_errors=True)


DownloadedMedia = DownloadedVideo | DownloadedPhotos


@dataclass(slots=True)
class PhotoPost:
    """Parsed metadata and image URLs for a TikTok photo/slideshow post."""

    image_urls: list[str] = field(default_factory=list)
    title: str = ""
    uploader: str = ""
    uploader_url: str = ""
    webpage_url: str = ""
    source: str = ""


class DownloadError(RuntimeError):
    """A download failure with a user-safe message and a machine-readable code."""

    def __init__(self, code: str, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def default_ytdlp_bin() -> str:
    """Find yt-dlp, preferring the one installed beside the running Python."""
    sibling = Path(sys.executable).with_name("yt-dlp")
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    return shutil.which("yt-dlp") or "yt-dlp"


def format_size(num_bytes: int | float) -> str:
    """Format a byte count like '8.2 MB'."""
    try:
        size = float(num_bytes)
    except (TypeError, ValueError):
        return "0 B"
    if size < 1024:
        return f"{max(0, int(size))} B"
    for unit in ("KB", "MB", "GB"):
        size /= 1024.0
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}"
    return f"{int(num_bytes)} B"


def _mb_label(max_bytes: int) -> str:
    mb = max_bytes / (1024 * 1024)
    return str(int(mb)) if mb == int(mb) else f"{mb:.1f}"


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _as_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _pick_image_url(url_list: Any) -> str | None:
    """Select the best Telegram-compatible image URL from TikTok's urlList.

    Prefers JPEG/PNG over WebP/HEIC/AVIF so Telegram accepts the photo directly.
    """
    if not isinstance(url_list, list):
        return None
    valid = [u.strip() for u in url_list if isinstance(u, str) and _is_safe_http_url(u)]
    if not valid:
        return None

    def _rank(candidate: str) -> int:
        lower = candidate.lower()
        path = urlsplit(lower).path
        if path.endswith((".jpg", ".jpeg")) or "format=jpeg" in lower or "format=jpg" in lower:
            return 0
        if path.endswith(".png") or "format=png" in lower:
            return 1
        if "jpeg" in lower or ".jpg" in lower:
            return 2
        if "webp" in lower or "heic" in lower or "avif" in lower:
            return 5
        return 3

    return min(valid, key=_rank)


def _is_webp_url(url: str) -> bool:
    lower = url.lower()
    path = urlsplit(lower).path
    return path.endswith(".webp") or "format=webp" in lower or "tplv-photomode-image.webp" in lower


def detect_image_extension(
    data: bytes, content_type: str = "", url: str = ""
) -> str | None:
    """Detect image format from magic bytes; return None for non-image payloads."""
    if not data or len(data) < 12:
        return None
    head = data[:16]
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if head[4:8] == b"ftyp":
        brand = head[8:12].lower()
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return ".heic"
        if brand in (b"avif", b"avis"):
            return ".avif"

    # Reject obvious HTML/JSON error pages regardless of Content-Type.
    stripped = data[:128].lstrip().lower()
    if stripped.startswith((b"<!doctype", b"<html", b"<script", b"{", b"[")):
        return None

    ctype = content_type.split(";", 1)[0].strip().lower()
    if ctype == "image/jpeg":
        return ".jpg"
    if ctype == "image/png":
        return ".png"
    if ctype == "image/webp":
        return ".webp"
    if ctype == "image/gif":
        return ".gif"

    path = urlsplit(url.lower()).path if url else ""
    if path.endswith((".jpg", ".jpeg")):
        return ".jpg"
    if path.endswith(".png"):
        return ".png"
    if path.endswith(".webp"):
        return ".webp"
    return None


def _item_struct_to_photo_post(
    item: dict[str, Any], requested_url: str, source: str
) -> PhotoPost | None:
    image_post = item.get("imagePost")
    if not isinstance(image_post, dict):
        return None
    raw_images = image_post.get("images")
    if not isinstance(raw_images, list) or not raw_images:
        return None

    urls: list[str] = []
    for entry in raw_images:
        if not isinstance(entry, dict):
            continue
        image_url_obj = entry.get("imageURL")
        if not isinstance(image_url_obj, dict):
            continue
        picked = _pick_image_url(image_url_obj.get("urlList"))
        if picked:
            urls.append(picked)

    if not urls:
        return None

    author = item.get("author") if isinstance(item.get("author"), dict) else {}
    uploader = _as_str(author.get("uniqueId")) or _as_str(author.get("nickname"))
    uploader_url = f"https://www.tiktok.com/@{uploader}" if uploader else ""
    item_id = _as_str(item.get("id"))
    if uploader and item_id:
        webpage_url = f"https://www.tiktok.com/@{uploader}/photo/{item_id}"
    else:
        webpage_url = requested_url

    title = _as_str(item.get("desc")) or _as_str(image_post.get("title"))
    return PhotoPost(
        image_urls=urls[:MAX_PHOTOS],
        title=title,
        uploader=uploader,
        uploader_url=uploader_url,
        webpage_url=webpage_url,
        source=source,
    )


def extract_photo_post_from_html(
    html_text: str, requested_url: str
) -> PhotoPost | None:
    """Parse TikTok HTML for slideshow/photo images.

    Checks __UNIVERSAL_DATA_FOR_REHYDRATION__ first, then legacy SIGI_STATE.
    Returns None when the page lacks photo post data (e.g. challenge page).
    """
    if not isinstance(html_text, str) or not html_text:
        return None

    match = _UNIVERSAL_DATA_RE.search(html_text)
    if match:
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            scope = data.get("__DEFAULT_SCOPE__")
            if isinstance(scope, dict):
                detail = scope.get("webapp.video-detail")
                if isinstance(detail, dict):
                    item_info = detail.get("itemInfo")
                    if isinstance(item_info, dict):
                        item = item_info.get("itemStruct")
                        if isinstance(item, dict):
                            post = _item_struct_to_photo_post(
                                item, requested_url, "tiktok_html"
                            )
                            if post is not None:
                                return post

    sigi_match = _SIGI_STATE_RE.search(html_text)
    if sigi_match:
        try:
            sigi = json.loads(sigi_match.group(1))
        except json.JSONDecodeError:
            sigi = None
        if isinstance(sigi, dict):
            item_module = sigi.get("ItemModule")
            if isinstance(item_module, dict):
                photo_id_match = _PHOTO_PATH_RE.search(requested_url)
                target_id = photo_id_match.group(1) if photo_id_match else ""
                candidates: list[dict[str, Any]] = []
                if target_id and isinstance(item_module.get(target_id), dict):
                    candidates.append(item_module[target_id])
                else:
                    candidates.extend(
                        v for v in item_module.values() if isinstance(v, dict)
                    )
                for item in candidates:
                    post = _item_struct_to_photo_post(
                        item, requested_url, "tiktok_html"
                    )
                    if post is not None:
                        return post

    return None


def extract_photo_post_from_tikwm(
    payload: Any, requested_url: str
) -> PhotoPost:
    """Parse a tikwm.com API JSON response into a PhotoPost."""
    if not isinstance(payload, dict):
        raise DownloadError(
            "download_failed",
            "Couldn't read the photo post response. Please try again.",
            detail="tikwm returned non-object JSON",
        )

    code = payload.get("code")
    msg = _as_str(payload.get("msg"))
    if code != 0:
        lower = msg.lower()
        if any(
            marker in lower
            for marker in ("not found", "private", "deleted", "unavailable", "invalid")
        ):
            raise DownloadError(
                "unavailable",
                "This TikTok photo post isn't available. It may be private, "
                "removed, or region-restricted.",
                detail=f"tikwm code={code} msg={msg}",
            )
        raise DownloadError(
            "network",
            "TikTok didn't respond or refused the request. Please try again in "
            "a moment.",
            detail=f"tikwm code={code} msg={msg}",
        )

    data = payload.get("data")
    if not isinstance(data, dict):
        raise DownloadError(
            "empty_download",
            "TikTok didn't return any photos for that link.",
            detail="tikwm missing data object",
        )

    raw_images = data.get("images")
    if not isinstance(raw_images, list) or not raw_images:
        raise DownloadError(
            "unsupported",
            "No slideshow photos were found in that TikTok post.",
            detail="tikwm data.images empty or missing",
        )

    urls = [u.strip() for u in raw_images if isinstance(u, str) and _is_safe_http_url(u)]
    if not urls:
        raise DownloadError(
            "empty_download",
            "TikTok didn't return valid photo URLs for that link.",
            detail="tikwm had no valid image URLs",
        )

    author = data.get("author") if isinstance(data.get("author"), dict) else {}
    uploader = _as_str(author.get("unique_id")) or _as_str(author.get("nickname"))
    uploader_url = f"https://www.tiktok.com/@{uploader}" if uploader else ""
    item_id = _as_str(data.get("id"))
    if uploader and item_id:
        webpage_url = f"https://www.tiktok.com/@{uploader}/photo/{item_id}"
    else:
        webpage_url = requested_url

    return PhotoPost(
        image_urls=urls[:MAX_PHOTOS],
        title=_as_str(data.get("title")),
        uploader=uploader,
        uploader_url=uploader_url,
        webpage_url=webpage_url,
        source="tikwm",
    )


def build_ytdlp_command(
    ytdlp_bin: str,
    url: str,
    workdir: Path,
    *,
    max_filesize_bytes: int,
    format_selector: str = DEFAULT_FORMAT_SELECTOR,
    format_sort: str = DEFAULT_FORMAT_SORT,
    cookies_path: Path | str | None = None,
    user_agent: str | None = None,
) -> list[str]:
    """Build the yt-dlp argument list used for one video download."""
    args = [
        ytdlp_bin,
        "--ignore-config",
        "--no-playlist",
        "--no-warnings",
        "--no-progress",
        "--no-simulate",
        "--restrict-filenames",
        "--no-mtime",
        "--write-info-json",
        "--socket-timeout",
        "5",
        "--retries",
        "1",
        "--fragment-retries",
        "1",
        "--extractor-retries",
        "0",
        "--max-filesize",
        str(max_filesize_bytes),
        "--format",
        format_selector,
        "--format-sort",
        format_sort,
        "--output",
        str(workdir / "video.%(ext)s"),
        "--print",
        "after_move:filepath",
    ]
    if cookies_path:
        args.extend(["--cookies", str(cookies_path)])
    if user_agent:
        args.extend(["--user-agent", str(user_agent)])
    args.extend(["--", url])
    return args


def classify_ytdlp_error(
    stderr: str,
    returncode: int,
    max_upload_bytes: int = 50 * 1024 * 1024,
) -> DownloadError:
    """Turn yt-dlp's error output into a DownloadError with a friendly message."""
    raw = (stderr or "").strip()
    text = raw.lower()
    detail = raw[-1000:] if raw else f"yt-dlp exited with code {returncode}"
    label = _mb_label(max_upload_bytes)

    if "larger than max-filesize" in text:
        return DownloadError(
            "too_large",
            f"This video is larger than Telegram's {label} MB bot upload limit, "
            "so I can't send it.",
            detail=detail,
        )
    if "requested format is not available" in text:
        return DownloadError(
            "unsupported",
            "This TikTok post has no downloadable video or photos.",
            detail=detail,
        )
    if "unsupported url" in text or "is not a valid url" in text:
        return DownloadError(
            "unsupported",
            "That doesn't look like a supported TikTok link.",
            detail=detail,
        )
    if any(marker in text for marker in _NETWORK_MARKERS):
        return DownloadError(
            "network",
            "TikTok didn't respond or refused the request. Please try again in "
            "a moment.",
            detail=detail,
        )

    unavailable_markers = (
        "blocked from accessing this post",
        "video not available",
        "video currently unavailable",
        "video is unavailable",
        "video unavailable",
        "post is unavailable",
        "post is not available",
        "this post is unavailable",
        "private",
        "removed",
        "not available in your country",
        "login required",
        "sign in",
        "fresh cookies",
        "age-restricted",
        "age restricted",
        "http error 404",
        "http error 410",
    )
    if any(marker in text for marker in unavailable_markers):
        return DownloadError(
            "unavailable",
            "This TikTok post isn't available to the bot. It may be private, "
            "removed, or region-restricted.",
            detail=detail,
        )

    return DownloadError(
        "download_failed",
        "Couldn't download that TikTok post. Make sure it's public and try "
        "again.",
        detail=detail,
    )


class TikTokDownloader:
    """Download public TikTok videos and photo/slideshow posts to temp folders."""

    def __init__(
        self,
        *,
        ytdlp_bin: str | None = None,
        max_upload_bytes: int = 50 * 1024 * 1024,
        timeout: float = 180.0,
        work_dir: Path | str | None = None,
        attempts: int = 2,
        retry_delay: float = 0.4,
        format_selector: str = DEFAULT_FORMAT_SELECTOR,
        format_sort: str = DEFAULT_FORMAT_SORT,
        ytdlp_cookies: Path | str | None = None,
        enable_tikwm_fallback: bool = True,
        tikwm_api_url: str = DEFAULT_TIKWM_API_URL,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.ytdlp_bin = ytdlp_bin or default_ytdlp_bin()
        self.max_upload_bytes = int(max_upload_bytes)
        self.timeout = float(timeout)
        self.work_dir = (
            Path(work_dir).expanduser()
            if work_dir is not None
            else Path(tempfile.gettempdir())
        )
        self.attempts = max(1, int(attempts))
        self.retry_delay = max(0.0, float(retry_delay))
        self.format_selector = format_selector
        self.format_sort = format_sort
        self.ytdlp_cookies = Path(ytdlp_cookies).expanduser() if ytdlp_cookies else None
        self.enable_tikwm_fallback = bool(enable_tikwm_fallback)
        self.tikwm_api_url = tikwm_api_url
        self._http_transport = http_transport

    def _make_workdir(self) -> Path:
        try:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            return Path(tempfile.mkdtemp(prefix=WORKDIR_PREFIX, dir=str(self.work_dir)))
        except OSError as exc:
            raise DownloadError(
                "storage_error",
                "The bot couldn't create a temporary file on this device.",
                detail=str(exc),
            ) from exc

    def _http_client(self, timeout: float = PHOTO_HTTP_TIMEOUT) -> httpx.AsyncClient:
        effective = min(timeout, self.timeout) if self.timeout > 0 else timeout
        return httpx.AsyncClient(
            headers=BROWSER_HEADERS,
            timeout=httpx.Timeout(effective, connect=min(10.0, effective)),
            follow_redirects=True,
            transport=self._http_transport,
        )

    def cleanup_stale_workdirs(self, max_age_seconds: float = 6 * 3600) -> int:
        """Remove old temp folders left behind by a crashed/killed process."""
        base = self.work_dir
        if not base.is_dir():
            return 0
        cutoff = time.time() - max_age_seconds
        removed = 0
        try:
            entries = list(base.iterdir())
        except OSError:
            return 0
        for entry in entries:
            if not entry.name.startswith(WORKDIR_PREFIX):
                continue
            try:
                if entry.is_dir() and entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        return removed

    async def download(self, url: str) -> DownloadedMedia:
        """Download a validated TikTok video or photo URL."""
        if is_photo_url(url):
            return await self._download_photos(url)

        resolved_url = url
        if is_short_url(url):
            resolved_url = await self._resolve_short_url(url)
            if is_photo_url(resolved_url):
                return await self._download_photos(resolved_url)

        try:
            return await self._download_video(
                resolved_url if is_video_url(resolved_url) else url
            )
        except DownloadError as exc:
            detail_lower = (exc.detail or "").lower()
            looks_like_photo = exc.code == "unsupported" or "/photo/" in detail_lower
            if looks_like_photo and (
                "requested format is not available" in detail_lower
                or "/photo/" in detail_lower
            ):
                logger.info(
                    "Video download indicated a photo/slideshow post; "
                    "trying photo downloader for %s",
                    resolved_url,
                )
                try:
                    return await self._download_photos(resolved_url)
                except DownloadError as photo_exc:
                    logger.info(
                        "Photo fallback also failed for %s [%s]: %s",
                        resolved_url,
                        photo_exc.code,
                        photo_exc.detail or photo_exc.message,
                    )
                    raise exc from photo_exc
            raise

    async def _resolve_short_url(self, url: str) -> str:
        """Follow TikTok share redirects while staying on tiktok.com hosts."""
        current = url
        try:
            async with httpx.AsyncClient(
                headers=BROWSER_HEADERS,
                timeout=httpx.Timeout(min(REDIRECT_TIMEOUT, self.timeout)),
                follow_redirects=False,
                transport=self._http_transport,
            ) as client:
                for _ in range(MAX_REDIRECT_HOPS):
                    resp = await client.get(current)
                    location = resp.headers.get("location")
                    if not location or resp.status_code not in (301, 302, 303, 307, 308):
                        break
                    target = urljoin(current, location)
                    if not _is_safe_http_url(target):
                        break
                    target_host = (urlsplit(target).hostname or "").lower().rstrip(".")
                    if not _is_tiktok_host(target_host):
                        break
                    current = target
                    if is_photo_url(current) or is_video_url(current):
                        return current
        except httpx.HTTPError as exc:
            logger.debug("Short URL resolution failed for %s: %s", url, exc)
        return current

    async def _download_photos(self, url: str) -> DownloadedPhotos:
        """Download TikTok slideshow/photo images via direct HTML, with tikwm fallback."""
        workdir = self._make_workdir()
        try:
            direct_post: PhotoPost | None = None
            direct_error: DownloadError | None = None
            try:
                direct_post = await self._fetch_photo_post_direct(url)
            except DownloadError as exc:
                direct_error = exc
                logger.info(
                    "Direct TikTok photo fetch failed for %s [%s]: %s",
                    url,
                    exc.code,
                    exc.detail or exc.message,
                )

            used_tikwm = False
            post = direct_post

            # Prefer tikwm when direct fetch failed or returned only WebP URLs.
            direct_only_webp = bool(
                direct_post
                and direct_post.image_urls
                and all(_is_webp_url(u) for u in direct_post.image_urls)
            )
            if (post is None or direct_only_webp) and self.enable_tikwm_fallback:
                try:
                    tikwm_post = await self._fetch_photo_post_tikwm(url)
                    if post is None or not all(
                        _is_webp_url(u) for u in tikwm_post.image_urls
                    ):
                        post = tikwm_post
                        used_tikwm = True
                except DownloadError as tikwm_exc:
                    logger.info(
                        "tikwm photo fallback failed for %s [%s]: %s",
                        url,
                        tikwm_exc.code,
                        tikwm_exc.detail or tikwm_exc.message,
                    )
                    if post is None:
                        raise tikwm_exc

            if post is None:
                if direct_error is not None:
                    raise direct_error
                raise DownloadError(
                    "unavailable",
                    "Couldn't find photos in that TikTok post. Make sure it's "
                    "public and try again.",
                    detail="direct fetch returned no photo data",
                )

            try:
                files, total_size = await self._download_image_files(post, workdir)
            except DownloadError as dl_exc:
                if used_tikwm or not self.enable_tikwm_fallback or dl_exc.code == "too_large":
                    raise
                logger.info(
                    "Downloading direct TikTok image URLs failed (%s); "
                    "retrying via tikwm for %s",
                    dl_exc.detail or dl_exc.message,
                    url,
                )
                self._clear_workdir_files(workdir)
                post = await self._fetch_photo_post_tikwm(url)
                files, total_size = await self._download_image_files(post, workdir)

            photos = DownloadedPhotos(
                files=files,
                workdir=workdir,
                title=post.title,
                uploader=post.uploader,
                uploader_url=post.uploader_url,
                webpage_url=post.webpage_url or url,
                file_size=total_size,
                source=post.source,
            )
            logger.info(
                "Downloaded %s TikTok photo(s) from %s (%s, source=%s)",
                len(files),
                photos.webpage_url,
                format_size(total_size),
                photos.source or "?",
            )
            return photos
        except BaseException:
            shutil.rmtree(workdir, ignore_errors=True)
            raise

    @staticmethod
    def _clear_workdir_files(workdir: Path) -> None:
        try:
            for entry in workdir.iterdir():
                if entry.is_file():
                    entry.unlink(missing_ok=True)
        except OSError:
            pass

    async def _fetch_photo_post_direct(self, url: str) -> PhotoPost:
        try:
            async with self._http_client() as client:
                resp = await client.get(url)
        except httpx.TimeoutException as exc:
            raise DownloadError(
                "network",
                "TikTok timed out while loading the photo post. Please try again.",
                detail=str(exc),
            ) from exc
        except httpx.HTTPError as exc:
            raise DownloadError(
                "network",
                "TikTok didn't respond or refused the request. Please try again in "
                "a moment.",
                detail=str(exc),
            ) from exc

        if resp.status_code in (404, 410):
            raise DownloadError(
                "unavailable",
                "This TikTok photo post isn't available. It may be private or removed.",
                detail=f"HTTP {resp.status_code}",
            )
        if resp.status_code >= 400:
            raise DownloadError(
                "network",
                "TikTok didn't respond or refused the request. Please try again in "
                "a moment.",
                detail=f"HTTP {resp.status_code}",
            )

        final_url = str(resp.url)
        post = extract_photo_post_from_html(resp.text, final_url or url)
        if post is None:
            raise DownloadError(
                "network",
                "Couldn't extract photos directly from TikTok. Please try again.",
                detail="no imagePost data found in TikTok HTML",
            )
        return post

    async def _fetch_photo_post_tikwm(self, url: str) -> PhotoPost:
        try:
            async with self._http_client() as client:
                resp = await client.post(
                    self.tikwm_api_url,
                    data={"url": url, "hd": "1"},
                    headers={"Accept": "application/json"},
                )
        except httpx.TimeoutException as exc:
            raise DownloadError(
                "network",
                "The photo downloader timed out. Please try again in a moment.",
                detail=str(exc),
            ) from exc
        except httpx.HTTPError as exc:
            raise DownloadError(
                "network",
                "Couldn't reach the photo downloader. Please try again in a moment.",
                detail=str(exc),
            ) from exc

        if resp.status_code >= 400:
            raise DownloadError(
                "network",
                "The photo downloader returned an error. Please try again in a moment.",
                detail=f"tikwm HTTP {resp.status_code}",
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise DownloadError(
                "network",
                "Couldn't read the photo downloader response. Please try again.",
                detail=f"tikwm invalid JSON: {exc}",
            ) from exc

        return extract_photo_post_from_tikwm(payload, url)

    async def _download_image_files(
        self, post: PhotoPost, workdir: Path
    ) -> tuple[list[Path], int]:
        sem = asyncio.Semaphore(PHOTO_DOWNLOAD_CONCURRENCY)
        referer_headers = {**BROWSER_HEADERS, "Referer": "https://www.tiktok.com/"}

        async with self._http_client() as client:

            async def _fetch_one(index: int, img_url: str) -> tuple[int, Path, int]:
                if not _is_safe_http_url(img_url):
                    raise DownloadError(
                        "empty_download",
                        "TikTok returned an invalid image URL.",
                        detail=f"unsafe image URL at index {index}",
                    )
                async with sem:
                    chunks = bytearray()
                    content_type = ""
                    try:
                        async with client.stream(
                            "GET", img_url, headers=referer_headers
                        ) as resp:
                            if resp.status_code >= 400:
                                raise DownloadError(
                                    "network",
                                    "Failed to download one of the TikTok photos. Please try again.",
                                    detail=f"image {index}: HTTP {resp.status_code}",
                                )
                            content_type = resp.headers.get("content-type", "")
                            raw_length = resp.headers.get("content-length", "").strip()
                            if raw_length.isascii() and raw_length.isdigit():
                                declared_size = int(raw_length)
                                if declared_size > self.max_upload_bytes:
                                    label = _mb_label(self.max_upload_bytes)
                                    raise DownloadError(
                                        "too_large",
                                        f"A photo in this post is {format_size(declared_size)}, which "
                                        f"is over Telegram's {label} MB bot upload limit.",
                                        detail=f"image {index}: content-length {declared_size} > {self.max_upload_bytes}",
                                    )
                            async for part in resp.aiter_bytes():
                                chunks.extend(part)
                                if len(chunks) > self.max_upload_bytes:
                                    label = _mb_label(self.max_upload_bytes)
                                    raise DownloadError(
                                        "too_large",
                                        f"A photo in this post is over Telegram's {label} MB bot upload limit.",
                                        detail=f"image {index}: exceeded {self.max_upload_bytes} bytes",
                                    )
                    except httpx.HTTPError as exc:
                        raise DownloadError(
                            "network",
                            "Failed to download one of the TikTok photos. Please try again.",
                            detail=f"image {index}: {exc}",
                        ) from exc

                    data = bytes(chunks)
                    if not data:
                        raise DownloadError(
                            "empty_download",
                            "TikTok returned an empty photo file. Please try again.",
                            detail=f"image {index}: empty response",
                        )

                    ext = detect_image_extension(
                        data,
                        content_type,
                        img_url,
                    )
                    if ext is None:
                        raise DownloadError(
                            "empty_download",
                            "TikTok returned an unsupported or invalid image file.",
                            detail=f"image {index}: unrecognized format",
                        )

                    target = workdir / f"photo_{index:02d}{ext}"
                    target.write_bytes(data)
                    return index, target, len(data)

            results = await asyncio.gather(
                *[
                    _fetch_one(i, img_url)
                    for i, img_url in enumerate(post.image_urls[:MAX_PHOTOS], start=1)
                ]
            )

        results.sort(key=lambda item: item[0])
        files = [item[1] for item in results]
        total_size = sum(item[2] for item in results)
        if not files:
            raise DownloadError(
                "empty_download",
                "TikTok didn't return any downloadable photos for that link.",
            )
        return files, total_size

    async def _download_video(self, url: str) -> DownloadedVideo:
        """Download a validated TikTok video URL via yt-dlp, retrying transient errors."""
        last_error: DownloadError | None = None
        for attempt in range(1, self.attempts + 1):
            workdir = self._make_workdir()
            try:
                return await self._download_once(url, workdir)
            except DownloadError as exc:
                shutil.rmtree(workdir, ignore_errors=True)
                last_error = exc
                if exc.code == "network" and attempt < self.attempts:
                    delay = self.retry_delay * attempt
                    logger.warning(
                        "Temporary TikTok download failure (attempt %s/%s); "
                        "retrying in %.1fs: %s",
                        attempt,
                        self.attempts,
                        delay,
                        exc.detail or exc.message,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise
            except asyncio.CancelledError:
                shutil.rmtree(workdir, ignore_errors=True)
                raise
            except Exception as exc:
                shutil.rmtree(workdir, ignore_errors=True)
                logger.exception("Unexpected error while downloading %s", url)
                raise DownloadError(
                    "download_failed",
                    "Couldn't download that TikTok video. Please try again.",
                    detail=str(exc),
                ) from exc

        if last_error is not None:
            raise last_error
        raise DownloadError("download_failed", "Couldn't download that TikTok video.")

    async def _download_once(self, url: str, workdir: Path) -> DownloadedVideo:
        cmd = build_ytdlp_command(
            self.ytdlp_bin,
            url,
            workdir,
            max_filesize_bytes=self.max_upload_bytes,
            format_selector=self.format_selector,
            format_sort=self.format_sort,
            cookies_path=self.ytdlp_cookies,
        )
        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(workdir),
                env=env,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise DownloadError(
                "ytdlp_missing",
                "The downloader (yt-dlp) isn't installed on the bot.",
                detail=str(exc),
            ) from exc
        except OSError as exc:
            raise DownloadError(
                "download_failed",
                "Couldn't start the downloader. Please try again.",
                detail=str(exc),
            ) from exc

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=self.timeout
            )
        except asyncio.TimeoutError as exc:
            await self._kill_process(proc)
            raise DownloadError(
                "timeout",
                f"The download took longer than {int(self.timeout)} seconds and "
                "was stopped. Please try again.",
                detail="yt-dlp timed out",
            ) from exc
        except asyncio.CancelledError:
            await self._kill_process(proc)
            raise

        stdout = stdout_b.decode("utf-8", "replace").strip()
        stderr = stderr_b.decode("utf-8", "replace").strip()
        if stdout:
            logger.debug("yt-dlp stdout: %s", stdout[-1000:])
        if stderr:
            logger.debug("yt-dlp stderr: %s", stderr[-2000:])

        if proc.returncode != 0:
            raise classify_ytdlp_error(
                stderr or stdout,
                proc.returncode or 1,
                self.max_upload_bytes,
            )

        file_path = self._locate_file(stdout, workdir)
        if file_path is None:
            raise DownloadError(
                "empty_download",
                "TikTok didn't return a downloadable video for that link.",
                detail=f"no output file found; stdout={stdout[-400:]!r}",
            )

        try:
            size = file_path.stat().st_size
        except OSError as exc:
            raise DownloadError(
                "empty_download",
                "The downloaded video file disappeared. Please try again.",
                detail=str(exc),
            ) from exc

        if size <= 0:
            raise DownloadError(
                "empty_download",
                "TikTok returned an empty video file. Please try again.",
                detail=f"empty file: {file_path.name}",
            )
        if size > self.max_upload_bytes:
            label = _mb_label(self.max_upload_bytes)
            raise DownloadError(
                "too_large",
                f"This video is {format_size(size)}, which is over Telegram's "
                f"{label} MB bot upload limit, so I can't send it.",
                detail=f"downloaded {size} bytes > limit {self.max_upload_bytes}",
            )

        info = self._read_info_json(workdir)
        video = self._build_video(file_path, workdir, size, info, url)
        logger.info(
            "Downloaded TikTok video %s (%s, %s, format=%s, watermark=%s)",
            video.webpage_url or url,
            format_size(size),
            f"{video.width}x{video.height}"
            if video.width and video.height
            else "unknown size",
            video.format_id or "?",
            video.has_watermark,
        )
        return video

    def _locate_file(self, stdout: str, workdir: Path) -> Path | None:
        root = workdir.resolve()
        for line in reversed(stdout.splitlines()):
            candidate = line.strip()
            if not candidate:
                continue
            path = Path(candidate)
            if not path.is_absolute():
                path = workdir / path
            try:
                resolved = path.resolve()
                resolved.relative_to(root)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                return resolved

        # Fallback in case yt-dlp did not print the path on stdout.
        candidates = []
        try:
            entries = list(workdir.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_file():
                continue
            if entry.name.endswith(".json") or entry.name.endswith(
                (".part", ".ytdl", ".temp")
            ):
                continue
            try:
                candidates.append((entry.stat().st_size, entry.resolve()))
            except OSError:
                continue
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0], reverse=True)
        return candidates[0][1]

    @staticmethod
    def _read_info_json(workdir: Path) -> dict[str, Any]:
        for path in sorted(workdir.glob("*.info.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                return data
        return {}

    @staticmethod
    def _build_video(
        file_path: Path,
        workdir: Path,
        size: int,
        info: dict[str, Any],
        requested_url: str,
    ) -> DownloadedVideo:
        format_id = _as_str(info.get("format_id"))
        format_note = _as_str(info.get("format_note"))
        has_watermark = (
            "watermark" in format_note.lower() or "download" in format_id.lower()
        )
        duration = _as_int(info.get("duration"))
        if duration is not None and duration <= 0:
            duration = None
        return DownloadedVideo(
            file_path=file_path,
            workdir=workdir,
            title=_as_str(info.get("title")),
            uploader=_as_str(info.get("uploader")),
            uploader_url=_as_str(info.get("uploader_url")),
            webpage_url=_as_str(info.get("webpage_url")) or requested_url,
            duration=duration,
            width=_as_int(info.get("width")),
            height=_as_int(info.get("height")),
            file_size=size,
            format_id=format_id,
            format_note=format_note,
            has_watermark=has_watermark,
        )

    @staticmethod
    async def _kill_process(proc: asyncio.subprocess.Process) -> None:
        """Kill yt-dlp and any children, then reap it."""
        if proc.returncode is not None:
            return
        try:
            if hasattr(os, "killpg"):
                os.killpg(proc.pid, signal.SIGKILL)
            else:  # pragma: no cover - non-POSIX fallback
                proc.kill()
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except (asyncio.TimeoutError, ProcessLookupError):
            logger.warning("yt-dlp process %s did not exit after SIGKILL", proc.pid)

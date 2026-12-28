#!/usr/bin/env python3
"""Telegram bot that downloads public TikTok videos and photos and sends them back.

Setup:
    cp .env.example .env    # add your @BotFather token
    python3 bot.py
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram import (
    BotCommand,
    InputMediaDocument,
    InputMediaPhoto,
    LinkPreviewOptions,
    ReplyParameters,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from database import BotDatabase, DEFAULT_DB_PATH
from downloader import (
    DownloadError,
    DownloadedMedia,
    DownloadedPhotos,
    DownloadedVideo,
    NoTikTokLinkError,
    TikTokDownloader,
    UnsupportedTikTokLinkError,
    extract_tiktok_urls,
    is_photo_url,
    is_video_url,
)

logger = logging.getLogger(__name__)

MAX_CAPTION_LENGTH = 1024
MAX_MEDIA_GROUP_SIZE = 10
MAX_TELEGRAM_PHOTO_BYTES = 10 * 1024 * 1024
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm"}
TELEGRAM_PHOTO_SUFFIXES = {".jpg", ".jpeg", ".png"}
WHITESPACE_RE = re.compile(r"\s+")

LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

BOT_COMMANDS = [
    BotCommand("start", "Start and learn how to download"),
    BotCommand("help", "How to use this bot"),
    BotCommand("download", "Download a TikTok link: /download <link>"),
]

START_TEXT = """👋 Send me a <b>TikTok video or photo link</b> and I'll send it back.

/help for details"""

HELP_TEXT = """📖 <b>How to download a TikTok video or photo post</b>

<b>1.</b> Open TikTok and tap <b>Share → Copy link</b>.
<b>2.</b> Paste the link into this chat and send it.
<b>3.</b> Wait a few seconds — the bot replies with the video or photo album.

<b>Commands</b>
/start — welcome message
/help — this guide
/download &lt;link&gt; — download a link (works in groups too)
You can also reply to any message containing a TikTok link with /download.

<b>Supported links</b>
• <code>https://vt.tiktok.com/…</code>
• <code>https://vm.tiktok.com/…</code>
• <code>https://www.tiktok.com/t/…</code>
• <code>https://www.tiktok.com/@user/video/…</code>
• <code>https://www.tiktok.com/@user/photo/…</code>

<b>Limits</b>
• Public posts under 50 MB only (Telegram bot limit; photos over 10 MB are sent as files)
• Slideshows with more than 10 photos are sent as multiple albums of up to 10
• One link at a time

<b>If a post fails</b>
• Make sure the post is public and still exists
• Try the original post link instead of a share link
• Try again in a minute — TikTok sometimes blocks requests temporarily

<b>Using the bot in groups</b>
Add the bot to the group. For automatic link detection, an admin should open @BotFather → /setprivacy → select the bot → <b>Disable</b>. Without that, use <code>/download &lt;link&gt;</code> or reply to a link with <code>/download</code>."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class ConfigError(ValueError):
    """Raised when the bot's environment configuration is invalid."""


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    log_level: str = "INFO"
    max_upload_mb: int = 50
    max_concurrent_downloads: int = 4
    user_cooldown_seconds: float = 0.0
    download_timeout_seconds: float = 180.0
    work_dir: Path | None = None
    ytdlp_bin: str | None = None
    db_path: Path = DEFAULT_DB_PATH


def load_dotenv(path: Path) -> None:
    """Load simple KEY=VALUE lines from a .env file without overriding env vars."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _int_env(env: Any, name: str, default: int, minimum: int, maximum: int) -> int:
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a whole number.") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}.")
    return value


def _float_env(
    env: Any, name: str, default: float, minimum: float, maximum: float
) -> float:
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number.") from exc
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum:g} and {maximum:g}.")
    return value


def _resolve_db_path(raw_db: str, base_dir: Path | None = None) -> Path:
    if not raw_db:
        return DEFAULT_DB_PATH
    path = Path(raw_db).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return path.resolve()


def parse_settings(env: Any, *, base_dir: Path | None = None) -> Settings:
    """Read and validate settings from a mapping such as os.environ."""
    token = str(env.get("TELEGRAM_BOT_TOKEN", "") or "").strip()
    if not token:
        raise ConfigError(
            "TELEGRAM_BOT_TOKEN is not set. Copy .env.example to .env and paste "
            "the token from @BotFather."
        )
    if ":" not in token or any(ch.isspace() for ch in token) or len(token) < 20:
        raise ConfigError(
            "TELEGRAM_BOT_TOKEN doesn't look like a valid @BotFather token."
        )

    log_level = str(env.get("LOG_LEVEL", "") or "INFO").strip().upper()
    if log_level not in LOG_LEVELS:
        raise ConfigError(
            "LOG_LEVEL must be one of: " + ", ".join(LOG_LEVELS.keys()) + "."
        )

    max_upload_mb = _int_env(env, "MAX_UPLOAD_MB", 50, 1, 50)
    max_concurrent = _int_env(env, "MAX_CONCURRENT_DOWNLOADS", 4, 1, 10)
    cooldown = _float_env(env, "USER_COOLDOWN_SECONDS", 0.0, 0.0, 3600.0)
    timeout = _float_env(env, "DOWNLOAD_TIMEOUT_SECONDS", 180.0, 10.0, 1800.0)

    raw_work_dir = str(env.get("WORK_DIR", "") or "").strip()
    work_dir = Path(raw_work_dir).expanduser().resolve() if raw_work_dir else None
    raw_bin = str(env.get("YTDLP_BIN", "") or "").strip()
    ytdlp_bin = raw_bin or None
    raw_db = str(env.get("DB_PATH", "") or "").strip()
    db_path = _resolve_db_path(raw_db, base_dir)

    return Settings(
        token=token,
        log_level=log_level,
        max_upload_mb=max_upload_mb,
        max_concurrent_downloads=max_concurrent,
        user_cooldown_seconds=cooldown,
        download_timeout_seconds=timeout,
        work_dir=work_dir,
        ytdlp_bin=ytdlp_bin,
        db_path=db_path,
    )


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=LOG_LEVELS.get(level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs every request URL at INFO, which would include the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Runtime state
# ---------------------------------------------------------------------------


@dataclass
class _WaitingState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    message: Any = None
    active_count: int = 0
    start_time: float | None = None
    estimate_seconds: int = 12
    countdown_task: Any = None


@dataclass
class BotRuntime:
    downloader: TikTokDownloader
    gate: asyncio.Semaphore
    cooldown_seconds: float
    max_upload_mb: int
    db: BotDatabase | None = None
    last_requests: dict[int, float] = field(default_factory=dict)
    _waiting: dict[tuple[int, int], _WaitingState] = field(default_factory=dict)

    def track_user(self, user: Any) -> None:
        if self.db is None or user is None or getattr(user, "is_bot", False):
            return
        try:
            self.db.upsert_user(
                user_id=user.id,
                username=getattr(user, "username", "") or "",
                first_name=getattr(user, "first_name", "") or "",
                last_name=getattr(user, "last_name", "") or "",
                language_code=getattr(user, "language_code", "") or "",
            )
        except Exception:
            logger.debug("Failed to record user in database", exc_info=True)

    def check_blocked(self, user_id: int) -> tuple[bool, str]:
        if self.db is None or not user_id:
            return False, ""
        try:
            return self.db.is_user_blocked(user_id)
        except Exception:
            logger.debug("Failed to check block status", exc_info=True)
            return False, ""

    def is_maintenance(self) -> bool:
        if self.db is None:
            return False
        try:
            return self.db.is_maintenance_mode()
        except Exception:
            logger.debug("Failed to check maintenance mode", exc_info=True)
            return False

    def log_link(
        self,
        *,
        user_id: int,
        chat_id: int,
        chat_type: str,
        url: str,
        media_type: str = "unknown",
        status: str,
        error_code: str = "",
        file_size: int = 0,
        photo_count: int = 0,
        source: str = "",
    ) -> None:
        if self.db is None or not user_id:
            return
        try:
            self.db.record_download(
                user_id=user_id,
                chat_id=chat_id,
                chat_type=chat_type,
                url=url,
                media_type=media_type,
                status=status,
                error_code=error_code,
                file_size=file_size,
                photo_count=photo_count,
                source=source,
            )
        except Exception:
            logger.debug("Failed to record link in database", exc_info=True)

    def _get_waiting_state(self, key: tuple[int, int]) -> _WaitingState:
        state = self._waiting.get(key)
        if state is None:
            state = _WaitingState()
            self._waiting[key] = state
        return state

    async def _countdown_loop(self, key: tuple[int, int]) -> None:
        """Update the waiting message with remaining countdown every second."""
        state = self._waiting.get(key)
        if state is None:
            return
        while state.active_count > 0 and state.message is not None:
            elapsed = time.monotonic() - (state.start_time or time.monotonic())
            remaining = max(0, state.estimate_seconds - int(elapsed))
            try:
                await state.message.edit_text(
                    _waiting_text(
                        [], state.active_count, remaining=remaining
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except TelegramError:
                break
            await asyncio.sleep(1)

    async def begin_waiting(
        self,
        key: tuple[int, int],
        source_message: Any,
        urls: list[str],
    ) -> None:
        """Delete any previous waiting message for this user/chat and send one new one."""
        state = self._get_waiting_state(key)
        async with state.lock:
            state.active_count += len(urls)
            state.start_time = time.monotonic()
            # Photos from tikwm are fast; videos via yt-dlp are slower.
            photo_count = sum(1 for u in urls if is_photo_url(u))
            state.estimate_seconds = (
                8 if photo_count == len(urls) and len(urls) > 0 else 12
            )
            try:
                previous = state.message
                state.message = None
                await _delete_status(previous)
                text = _waiting_text(urls, state.active_count)
                try:
                    state.message = await _reply(
                        source_message,
                        text,
                        disable_notification=True,
                    )
                except TelegramError:
                    logger.debug("Couldn't send waiting message", exc_info=True)
                    return
                # Start the countdown timer after the message is sent
                state.countdown_task = asyncio.create_task(
                    self._countdown_loop(key)
                )
            except BaseException:
                state.active_count = max(0, state.active_count - len(urls))
                if state.active_count == 0:
                    status = state.message
                    state.message = None
                    self._waiting.pop(key, None)
                    await _delete_status(status)
                raise

    async def _stop_countdown(self, key: tuple[int, int]) -> None:
        """Stop and cancel the countdown task for a waiting state."""
        state = self._waiting.get(key)
        if state is None:
            return
        if state.countdown_task is not None:
            state.countdown_task.cancel()
            state.countdown_task = None

    async def delete_waiting_if_last(self, key: tuple[int, int]) -> None:
        """Remove the waiting message right before sending the last active download."""
        state = self._waiting.get(key)
        if state is None:
            return
        async with state.lock:
            await self._stop_countdown(key)
            if state.active_count <= 1 and state.message is not None:
                status = state.message
                state.message = None
                await _delete_status(status)

    async def release_waiting(self, key: tuple[int, int], count: int = 1) -> None:
        """Mark download(s) finished and remove the waiting message when none remain."""
        state = self._waiting.get(key)
        if state is None:
            return
        async with state.lock:
            await self._stop_countdown(key)
            state.active_count = max(0, state.active_count - count)
            if state.active_count == 0:
                status = state.message
                state.message = None
                self._waiting.pop(key, None)
                await _delete_status(status)

    def take_cooldown(self, user_id: int, now: float | None = None) -> float:
        """Return retry-after seconds, or 0 and mark a new request."""
        if self.cooldown_seconds <= 0:
            return 0.0
        current = time.monotonic() if now is None else now
        last = self.last_requests.get(user_id)
        if last is not None and current - last < self.cooldown_seconds:
            return max(0.0, self.cooldown_seconds - (current - last))
        self.last_requests[user_id] = current
        if len(self.last_requests) > 2048:
            cutoff = current - self.cooldown_seconds
            self.last_requests = {
                key: value for key, value in self.last_requests.items() if value > cutoff
            }
        return 0.0


def get_runtime(context: ContextTypes.DEFAULT_TYPE) -> BotRuntime:
    runtime = context.application.bot_data.get("runtime")
    if not isinstance(runtime, BotRuntime):
        raise RuntimeError("Bot runtime has not been configured.")
    return runtime


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def escape_html(value: Any) -> str:
    return html.escape(str(value), quote=False)


def _truncate_escaped(value: Any, limit: int, *, fallback: str = "") -> str:
    """Trim text so its HTML-escaped form is at most `limit` characters."""
    raw = WHITESPACE_RE.sub(" ", str(value or "")).strip()
    if not raw:
        return fallback
    pieces: list[str] = []
    used = 0
    truncated = False
    for char in raw:
        piece = html.escape(char, quote=False)
        if used + len(piece) > limit:
            truncated = True
            break
        pieces.append(piece)
        used += len(piece)
    if truncated and limit > 1:
        while pieces and used + 1 > limit:
            used -= len(pieces.pop())
        pieces.append("…")
    result = "".join(pieces).rstrip()
    return result or fallback


def format_duration(seconds: int | float | None) -> str:
    """Format seconds as M:SS or H:MM:SS; return '' when unknown."""
    if seconds is None:
        return ""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError, OverflowError):
        return ""
    if total <= 0:
        return ""
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_caption(media: DownloadedMedia) -> str:
    """Build the HTML caption for uploaded media: title and owner only."""
    if isinstance(media, DownloadedPhotos):
        icon = "🖼️"
        fallback = "TikTok photo" if len(media.files) == 1 else "TikTok photos"
    else:
        icon = "🎬"
        fallback = "TikTok video"

    title = _truncate_escaped(media.title, 900, fallback=fallback)
    lines = [f"{icon} <b>{title}</b>"]

    uploader_raw = str(media.uploader or "").strip().lstrip("@")
    if uploader_raw:
        handle = (
            f"@{uploader_raw}"
            if re.fullmatch(r"[A-Za-z0-9_.-]+", uploader_raw)
            else uploader_raw
        )
        uploader = _truncate_escaped(handle, 64)
        if uploader:
            lines.append(f"👤 {uploader}")

    caption = "\n".join(lines)
    if len(caption) > MAX_CAPTION_LENGTH:
        # Shrink the title budget instead of re-escaping HTML tags.
        header_overhead = len(caption) - len(title)
        allowed_title = max(1, MAX_CAPTION_LENGTH - header_overhead)
        title = _truncate_escaped(media.title, allowed_title, fallback=fallback)
        lines[0] = f"{icon} <b>{title}</b>"
        caption = "\n".join(lines)
        if len(caption) > MAX_CAPTION_LENGTH:
            caption = f"{icon} <b>{_truncate_escaped(fallback, MAX_CAPTION_LENGTH - 16)}</b>"
    return caption


def _is_photo_format_error(exc: TelegramError) -> bool:
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "image_process_failed",
            "photo_invalid_dimensions",
            "photo should be uploaded",
            "photo_ext_invalid",
            "wrong file identifier",
            "failed to get http url content",
        )
    )


def _can_send_as_photo(path: Path) -> bool:
    if path.suffix.lower() not in TELEGRAM_PHOTO_SUFFIXES:
        return False
    try:
        return path.stat().st_size <= MAX_TELEGRAM_PHOTO_BYTES
    except OSError:
        return False


def format_telegram_error(exc: TelegramError, max_upload_mb: int) -> str:
    text = str(exc).lower()
    if any(
        marker in text
        for marker in ("too large", "too big", "file must be", "request entity", "413")
    ):
        return (
            f"❌ Telegram rejected the file as too large. Bots can upload files "
            f"up to {max_upload_mb} MB."
        )
    if "timeout" in text or "timed out" in text:
        return "❌ Uploading to Telegram timed out. Please try again."
    if any(
        marker in text
        for marker in ("chat not found", "not enough rights", "forbidden", "bot was blocked")
    ):
        return "❌ I can't send messages in this chat. Check the bot's permissions and try again."
    return "❌ Telegram couldn't accept the media. Please try again in a moment."


# ---------------------------------------------------------------------------
# Telegram flow
# ---------------------------------------------------------------------------


def _reply_parameters(message: Any) -> ReplyParameters:
    return ReplyParameters(
        message_id=message.message_id,
        allow_sending_without_reply=True,
    )


async def _reply(
    message: Any,
    text: str,
    *,
    disable_notification: bool = False,
) -> Any:
    return await message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
        disable_notification=disable_notification,
        reply_parameters=_reply_parameters(message),
    )


async def _reply_error(message: Any, text: str) -> None:
    try:
        await _reply(message, text, disable_notification=True)
    except TelegramError:
        logger.debug("Couldn't send error reply", exc_info=True)


async def _delete_status(message: Any) -> None:
    """Remove the waiting message; a failure here must not stop the upload."""
    if message is None:
        return
    try:
        await message.delete()
    except TelegramError:
        logger.debug("Couldn't delete waiting message", exc_info=True)


async def _send_photo_chunk(
    source_message: Any,
    chunk: list[Path],
    caption: str | None,
    reply_params: ReplyParameters | None,
    *,
    as_documents: bool = False,
) -> None:
    if len(chunk) == 1:
        path = chunk[0]
        with path.open("rb") as fh:
            if not as_documents and _can_send_as_photo(path):
                await source_message.reply_photo(
                    photo=fh,
                    caption=caption,
                    parse_mode=ParseMode.HTML if caption else None,
                    reply_parameters=reply_params,
                    read_timeout=120,
                    write_timeout=120,
                )
            else:
                await source_message.reply_document(
                    document=fh,
                    caption=caption,
                    parse_mode=ParseMode.HTML if caption else None,
                    reply_parameters=reply_params,
                    read_timeout=120,
                    write_timeout=120,
                )
        return

    use_docs = as_documents or not all(_can_send_as_photo(p) for p in chunk)
    with contextlib.ExitStack() as stack:
        items = []
        for idx, path in enumerate(chunk):
            fh = stack.enter_context(path.open("rb"))
            item_caption = caption if idx == 0 and caption else None
            parse_mode = ParseMode.HTML if item_caption else None
            if use_docs:
                items.append(
                    InputMediaDocument(
                        media=fh,
                        caption=item_caption,
                        parse_mode=parse_mode,
                    )
                )
            else:
                items.append(
                    InputMediaPhoto(
                        media=fh,
                        caption=item_caption,
                        parse_mode=parse_mode,
                    )
                )
        await source_message.reply_media_group(
            media=items,
            reply_parameters=reply_params,
            read_timeout=120,
            write_timeout=120,
        )


async def _send_photos(
    source_message: Any,
    photos: DownloadedPhotos,
    caption: str,
    reply_params: ReplyParameters,
) -> None:
    chunks = [
        photos.files[i : i + MAX_MEDIA_GROUP_SIZE]
        for i in range(0, len(photos.files), MAX_MEDIA_GROUP_SIZE)
    ]
    for idx, chunk in enumerate(chunks):
        chunk_caption = caption if idx == 0 else None
        chunk_reply = reply_params if idx == 0 else None
        try:
            await _send_photo_chunk(
                source_message,
                chunk,
                chunk_caption,
                chunk_reply,
                as_documents=False,
            )
        except TelegramError as exc:
            if not _is_photo_format_error(exc):
                raise
            logger.info(
                "Telegram rejected photo chunk as compressed photos (%s); retrying as documents",
                exc,
            )
            await _send_photo_chunk(
                source_message,
                chunk,
                chunk_caption,
                chunk_reply,
                as_documents=True,
            )


async def _send_video(
    source_message: Any,
    video: DownloadedVideo,
    caption: str,
    reply_params: ReplyParameters,
) -> None:
    if video.file_path.suffix.lower() in VIDEO_SUFFIXES:
        await source_message.reply_video(
            video=str(video.file_path),
            caption=caption,
            parse_mode=ParseMode.HTML,
            duration=video.duration,
            width=video.width,
            height=video.height,
            supports_streaming=True,
            reply_parameters=reply_params,
            read_timeout=120,
            write_timeout=120,
        )
    else:
        await source_message.reply_document(
            document=str(video.file_path),
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_parameters=reply_params,
            read_timeout=120,
            write_timeout=120,
        )


def _waiting_text(
    urls: list[str], active_count: int, remaining: int | None = None
) -> str:
    if active_count > 1:
        base = f"⏳ Downloading {active_count} links"
    else:
        url = urls[0] if urls else ""
        if is_photo_url(url):
            base = "⏳ Downloading your photos"
        elif is_video_url(url):
            base = "⏳ Downloading your video"
        else:
            base = "⏳ Downloading from TikTok"
    if remaining is not None:
        return f"{base} — approx {remaining}s left…"
    return f"{base} — please wait…"


async def _process_one_url(
    runtime: BotRuntime,
    status_key: tuple[int, int],
    url: str,
    source_message: Any,
) -> None:
    """Download one TikTok URL and reply with the video or photo album."""
    chat_id, user_id = status_key
    chat_type = (
        str(source_message.chat.type)
        if getattr(source_message, "chat", None) is not None
        else "private"
    )
    guessed_type = (
        "photos" if is_photo_url(url) else ("video" if is_video_url(url) else "unknown")
    )
    media: DownloadedMedia | None = None
    try:
        async with runtime.gate:
            media = await runtime.downloader.download(url)
            caption = format_caption(media)
            reply_params = _reply_parameters(source_message)
            await runtime.delete_waiting_if_last(status_key)
            if isinstance(media, DownloadedPhotos):
                await _send_photos(source_message, media, caption, reply_params)
                runtime.log_link(
                    user_id=user_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    url=url,
                    media_type="photos",
                    status="success",
                    file_size=media.file_size,
                    photo_count=len(media.files),
                    source=media.source or "photos",
                )
            else:
                await _send_video(source_message, media, caption, reply_params)
                runtime.log_link(
                    user_id=user_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    url=url,
                    media_type="video",
                    status="success",
                    file_size=media.file_size,
                    source="ytdlp",
                )
    except DownloadError as exc:
        logger.info(
            "Download failed for %s [%s]: %s",
            url,
            exc.code,
            exc.detail or exc.message,
        )
        runtime.log_link(
            user_id=user_id,
            chat_id=chat_id,
            chat_type=chat_type,
            url=url,
            media_type=guessed_type,
            status="failed",
            error_code=exc.code,
        )
        await runtime.delete_waiting_if_last(status_key)
        await _reply_error(source_message, f"❌ {escape_html(exc.message)}")
    except TelegramError as exc:
        logger.warning("Telegram error while sending media for %s: %s", url, exc)
        runtime.log_link(
            user_id=user_id,
            chat_id=chat_id,
            chat_type=chat_type,
            url=url,
            media_type=(
                "photos"
                if isinstance(media, DownloadedPhotos)
                else ("video" if isinstance(media, DownloadedVideo) else guessed_type)
            ),
            status="failed",
            error_code="telegram_error",
        )
        await runtime.delete_waiting_if_last(status_key)
        await _reply_error(
            source_message, format_telegram_error(exc, runtime.max_upload_mb)
        )
    except Exception:
        logger.exception("Unexpected error while downloading %s", url)
        runtime.log_link(
            user_id=user_id,
            chat_id=chat_id,
            chat_type=chat_type,
            url=url,
            media_type=guessed_type,
            status="failed",
            error_code="unexpected_error",
        )
        await runtime.delete_waiting_if_last(status_key)
        await _reply_error(
            source_message,
            "❌ Something went wrong while processing that link. Please try again.",
        )
    finally:
        if media is not None:
            media.cleanup()
        await runtime.release_waiting(status_key, 1)


async def _download_and_send(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    urls: list[str],
    source_message: Any,
) -> None:
    """Keep a single waiting message per user/chat while downloading one or more links."""
    runtime = get_runtime(context)
    user = update.effective_user
    user_id = user.id if user is not None else 0
    chat_id = source_message.chat.id if source_message.chat is not None else user_id
    status_key = (chat_id, user_id)

    blocked, reason = runtime.check_blocked(user_id)
    if blocked:
        chat_type = (
            str(source_message.chat.type)
            if getattr(source_message, "chat", None) is not None
            else "private"
        )
        for url in urls:
            runtime.log_link(
                user_id=user_id,
                chat_id=chat_id,
                chat_type=chat_type,
                url=url,
                status="blocked",
                error_code="user_blocked",
            )
        msg = "🚫 You have been blocked from using this bot."
        if reason:
            msg += f"\nReason: {escape_html(reason)}"
        await _reply_error(source_message, msg)
        return

    if runtime.is_maintenance():
        await _reply_error(
            source_message,
            "🛠️ The bot is temporarily under maintenance. Please try again later.",
        )
        return

    retry_after = runtime.take_cooldown(user_id)
    if retry_after > 0:
        wait = max(1, math.ceil(retry_after))
        await _reply_error(
            source_message,
            f"⏳ Please wait {wait} more second{'s' if wait != 1 else ''} before "
            "sending another link.",
        )
        return

    await runtime.begin_waiting(status_key, source_message, urls)
    if len(urls) == 1:
        await _process_one_url(runtime, status_key, urls[0], source_message)
    else:
        await asyncio.gather(
            *(
                _process_one_url(runtime, status_key, url, source_message)
                for url in urls
            )
        )


async def _handle_request_text(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    explicit_command: bool,
) -> None:
    message = update.effective_message
    if message is None:
        return
    runtime = get_runtime(context)
    user = update.effective_user
    runtime.track_user(user)
    try:
        urls = extract_tiktok_urls(text)
    except NoTikTokLinkError:
        if explicit_command:
            await _reply(
                message,
                "🔗 Send a TikTok video or photo link with the command, for example:\n"
                "<code>/download https://vt.tiktok.com/…</code>\n\n"
                "Or reply to a message containing a TikTok link with /download.",
            )
        elif message.chat.type == ChatType.PRIVATE:
            await _reply(
                message,
                "🔗 Send me a <b>TikTok video or photo link</b> and I'll download "
                "it for you.\n\nTap /help for supported links and tips.",
            )
        return
    except UnsupportedTikTokLinkError as exc:
        if user is not None and not getattr(user, "is_bot", False):
            runtime.log_link(
                user_id=user.id,
                chat_id=message.chat.id,
                chat_type=str(message.chat.type),
                url=text.strip()[:500],
                status="unsupported",
                error_code=exc.code,
            )
        await _reply(message, f"❌ {escape_html(exc.message)}")
        return

    await _download_and_send(update, context, urls, message)




# Admin configuration (optional - requires ADMIN_BOT_TOKEN and ADMIN_IDS in .env)
ADMIN_BOT_TOKEN = os.environ.get("ADMIN_BOT_TOKEN", "")
ADMIN_IDS_str = os.environ.get("ADMIN_IDS", "")
if ADMIN_IDS_str:
    ADMIN_IDS = [int(x.strip()) for x in ADMIN_IDS_str.split(",") if x.strip()]
else:
    ADMIN_IDS = []

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
DB_PATH = os.environ.get("DB_PATH", "./bot_data.db")

def is_admin(user_id):
    """Check if user is an admin."""
    return user_id in ADMIN_IDS

def _ensure_admin(update):
    """Ensure only admins can access admin features."""
    user = update.effective_user
    if not is_admin(user.id):
        return False
    return True


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is not None:
        get_runtime(context).track_user(update.effective_user)
        await _reply(message, START_TEXT)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is not None:
        get_runtime(context).track_user(update.effective_user)
        await _reply(message, HELP_TEXT)


async def cmd_download(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    text = " ".join(context.args or []).strip()
    if not text and message.reply_to_message is not None:
        replied = message.reply_to_message
        text = replied.text or replied.caption or ""
    await _handle_request_text(update, context, text, explicit_command=True)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    user = update.effective_user
    if user is not None and user.is_bot:
        return
    text = message.text or message.caption or ""
    await _handle_request_text(update, context, text, explicit_command=False)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled error while processing an update", exc_info=context.error)


# ---------------------------------------------------------------------------
# Application wiring
# ---------------------------------------------------------------------------


async def _post_init(application: Application) -> None:
    try:
        await application.bot.set_my_commands(BOT_COMMANDS)
    except TelegramError as exc:
        logger.warning("Could not register bot commands: %s", exc)


def build_application(settings: Settings) -> Application:
    max_upload_bytes = settings.max_upload_mb * 1024 * 1024
    db = BotDatabase(settings.db_path)
    downloader = TikTokDownloader(
        ytdlp_bin=settings.ytdlp_bin,
        max_upload_bytes=max_upload_bytes,
        timeout=settings.download_timeout_seconds,
        work_dir=settings.work_dir,
    )
    runtime = BotRuntime(
        downloader=downloader,
        gate=asyncio.Semaphore(settings.max_concurrent_downloads),
        cooldown_seconds=settings.user_cooldown_seconds,
        max_upload_mb=settings.max_upload_mb,
        db=db,
    )

    application = (
        Application.builder()
        .token(settings.token)
        .concurrent_updates(True)
        .post_init(_post_init)
        .build()
    )
    application.bot_data["runtime"] = runtime

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("download", cmd_download))
    application.add_handler(
        MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_message)
    )
    application.add_error_handler(on_error)
    return application


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if any(arg in ("-h", "--help") for arg in args):
        print("Usage: python bot.py\nConfigure TELEGRAM_BOT_TOKEN in .env (see .env.example).")
        return 0
    script_dir = Path(__file__).resolve().parent
    load_dotenv(script_dir / ".env")
    try:
        settings = parse_settings(os.environ, base_dir=script_dir)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    setup_logging(settings.log_level)
    logger.info("Starting TikTok downloader bot…")
    application = build_application(settings)
    runtime: BotRuntime = application.bot_data["runtime"]
    removed = runtime.downloader.cleanup_stale_workdirs()
    if removed:
        logger.info("Cleaned up %s stale temporary download folder(s)", removed)
    logger.info(
        "yt-dlp: %s | max upload: %s MB | concurrent downloads: %s | cooldown: %gs | db: %s",
        runtime.downloader.ytdlp_bin,
        settings.max_upload_mb,
        settings.max_concurrent_downloads,
        settings.user_cooldown_seconds,
        settings.db_path,
    )

    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    except KeyboardInterrupt:
        pass
    finally:
        if runtime.db is not None:
            runtime.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())




# Admin command (basic)
async def cmd_admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show admin panel (basic)."""
    from telegram import Update
    from telegram.error import TelegramError
    user_id = update.effective_user.id if update.effective_user else 0
    from bot import is_admin, DB_PATH
    import sqlite3
    import os
    db_path = DB_PATH or "./bot_data.db"
    try:
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM users")
        user_count = c.fetchone()[0]
        c.execute("SELECT COUNT(*) FROM downloads")
        download_count = c.fetchone()[0]
        conn.close()
        msg = "Admin Panel:\nUsers: " + str(user_count) + "\nDownloads: " + str(download_count)
        if update.effective_user.id == 7027565891:
            await update.message.reply_text(msg)
        else:
            await update.message.reply_text("You are not authorized to use this command.")
    except Exception as e:
        await update.message.reply_text("Error: " + str(e))

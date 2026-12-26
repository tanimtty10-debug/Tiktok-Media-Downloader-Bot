#!/usr/bin/env python3
"""Telegram bot that downloads public TikTok videos and sends them back.

Setup:
    cp .env.example .env    # add your @BotFather token
    python3 bot.py
"""

from __future__ import annotations

import asyncio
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

from downloader import (
    DownloadError,
    DownloadedVideo,
    NoTikTokLinkError,
    TikTokDownloader,
    UnsupportedTikTokLinkError,
    extract_tiktok_url,
)

logger = logging.getLogger(__name__)

MAX_CAPTION_LENGTH = 1024
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm"}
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

START_TEXT = """👋 Send me a <b>TikTok video link</b> and I'll send the video back.

/help for details"""

HELP_TEXT = """📖 <b>How to download a TikTok video</b>

<b>1.</b> Open TikTok and tap <b>Share → Copy link</b>.
<b>2.</b> Paste the link into this chat and send it.
<b>3.</b> Wait a few seconds — the bot replies with the video.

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

<b>Limits</b>
• Public videos under 50 MB only (Telegram bot limit)
• Photo / slideshow posts aren't supported
• One link at a time; there is a short cooldown per user

<b>If a video fails</b>
• Make sure the post is public and still exists
• Try the original video link instead of a share link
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
    max_concurrent_downloads: int = 2
    user_cooldown_seconds: float = 5.0
    download_timeout_seconds: float = 180.0
    work_dir: Path | None = None
    ytdlp_bin: str | None = None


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


def parse_settings(env: Any) -> Settings:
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

    return Settings(
        token=token,
        log_level=log_level,
        max_upload_mb=max_upload_mb,
        max_concurrent_downloads=max_concurrent,
        user_cooldown_seconds=cooldown,
        download_timeout_seconds=timeout,
        work_dir=work_dir,
        ytdlp_bin=ytdlp_bin,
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
class BotRuntime:
    downloader: TikTokDownloader
    gate: asyncio.Semaphore
    cooldown_seconds: float
    max_upload_mb: int
    last_requests: dict[int, float] = field(default_factory=dict)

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


def format_caption(video: DownloadedVideo) -> str:
    """Build the HTML caption under the uploaded video: title and owner only."""
    title = _truncate_escaped(video.title, 900, fallback="TikTok video")
    lines = [f"🎬 <b>{title}</b>"]

    uploader_raw = str(video.uploader or "").strip().lstrip("@")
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
        # The per-field budgets above should make this unreachable, but never
        # send a caption that Telegram would reject.
        caption = _truncate_escaped(caption, MAX_CAPTION_LENGTH - 1)
    return caption


def format_telegram_error(exc: TelegramError, max_upload_mb: int) -> str:
    text = str(exc).lower()
    if any(
        marker in text
        for marker in ("too large", "too big", "file must be", "request entity", "413")
    ):
        return (
            f"❌ Telegram rejected the video as too large. Bots can upload files "
            f"up to {max_upload_mb} MB."
        )
    if "timeout" in text or "timed out" in text:
        return "❌ Uploading to Telegram timed out. Please try again."
    if any(
        marker in text
        for marker in ("chat not found", "not enough rights", "forbidden", "bot was blocked")
    ):
        return "❌ I can't send messages in this chat. Check the bot's permissions and try again."
    return "❌ Telegram couldn't accept the video. Please try again in a moment."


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


async def _download_and_send(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    source_message: Any,
) -> None:
    """Download and reply with the video directly, with no intermediate status messages."""
    runtime = get_runtime(context)
    user = update.effective_user
    user_id = user.id if user is not None else 0

    retry_after = runtime.take_cooldown(user_id)
    if retry_after > 0:
        wait = max(1, math.ceil(retry_after))
        await _reply_error(
            source_message,
            f"⏳ Please wait {wait} more second{'s' if wait != 1 else ''} before "
            "sending another link.",
        )
        return

    video: DownloadedVideo | None = None
    try:
        async with runtime.gate:
            video = await runtime.downloader.download(url)
            caption = format_caption(video)
            reply_params = _reply_parameters(source_message)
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
    except DownloadError as exc:
        logger.info(
            "Download failed for %s [%s]: %s",
            url,
            exc.code,
            exc.detail or exc.message,
        )
        await _reply_error(source_message, f"❌ {escape_html(exc.message)}")
        return
    except TelegramError as exc:
        logger.warning("Telegram error while sending video for %s: %s", url, exc)
        await _reply_error(
            source_message, format_telegram_error(exc, runtime.max_upload_mb)
        )
        return
    except Exception:
        logger.exception("Unexpected error while downloading %s", url)
        await _reply_error(
            source_message,
            "❌ Something went wrong while processing that link. Please try again.",
        )
        return
    finally:
        if video is not None:
            video.cleanup()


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
    try:
        url = extract_tiktok_url(text)
    except NoTikTokLinkError:
        if explicit_command:
            await _reply(
                message,
                "🔗 Send a TikTok video link with the command, for example:\n"
                "<code>/download https://vt.tiktok.com/…</code>\n\n"
                "Or reply to a message containing a TikTok link with /download.",
            )
        elif message.chat.type == ChatType.PRIVATE:
            await _reply(
                message,
                "🔗 Send me a <b>TikTok video link</b> and I'll download it for "
                "you.\n\nTap /help for supported links and tips.",
            )
        return
    except UnsupportedTikTokLinkError as exc:
        await _reply(message, f"❌ {escape_html(exc.message)}")
        return

    await _download_and_send(update, context, url, message)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is not None:
        await _reply(message, START_TEXT)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is not None:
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


def main() -> int:
    script_dir = Path(__file__).resolve().parent
    load_dotenv(script_dir / ".env")
    try:
        settings = parse_settings(os.environ)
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
        "yt-dlp: %s | max upload: %s MB | concurrent downloads: %s | cooldown: %gs",
        runtime.downloader.ytdlp_bin,
        settings.max_upload_mb,
        settings.max_concurrent_downloads,
        settings.user_cooldown_seconds,
    )

    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

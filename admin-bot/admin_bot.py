#!/usr/bin/env python3
"""Separate Telegram Admin Panel bot for the TikTok downloader bot.

Reads/writes the shared SQLite database (bot_data.db) and uses the main bot's
token (TELEGRAM_BOT_TOKEN) to fetch user profile photos and send broadcasts or
direct messages to users who interacted with the main bot.

Required environment variables (.env):
    ADMIN_BOT_TOKEN=123456:AA...   # token from @BotFather for the admin bot
    ADMIN_IDS=123456789            # comma-separated Telegram user IDs allowed in
    TELEGRAM_BOT_TOKEN=...         # main downloader bot token (for photos/DMs)
"""

from __future__ import annotations

import asyncio
import html
import io
import logging
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram import (
    Bot,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from database import BotDatabase, DEFAULT_DB_PATH

logger = logging.getLogger(__name__)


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


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=LOG_LEVELS.get(level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs every request URL at INFO, which would include the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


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

USERS_PER_PAGE = 8
LINKS_PER_PAGE = 8
MAX_MESSAGE_LEN = 3900
MAX_CAPTION_LEN = 1000

LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

ADMIN_COMMANDS = [
    BotCommand("panel", "Open admin dashboard"),
    BotCommand("stats", "Overview statistics"),
    BotCommand("analytics", "Daily, weekly & monthly analytics"),
    BotCommand("user", "Inspect user: /user <id|@username>"),
    BotCommand("links", "View links: /links [id|@username]"),
    BotCommand("block", "Block user: /block <id> [reason]"),
    BotCommand("unblock", "Unblock user: /unblock <id>"),
    BotCommand("broadcast", "Send message to all users"),
    BotCommand("maintenance", "Toggle maintenance: /maintenance on|off"),
    BotCommand("export", "Export users & links as CSV"),
    BotCommand("cancel", "Cancel current prompt"),
]


class AdminConfigError(ValueError):
    """Raised when admin bot environment configuration is invalid."""


@dataclass(frozen=True, slots=True)
class AdminSettings:
    admin_token: str
    admin_ids: frozenset[int]
    main_bot_token: str = ""
    db_path: Path = DEFAULT_DB_PATH
    log_level: str = "INFO"


def _parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in (raw or "").replace(";", ",").replace(" ", ",").split(","):
        item = part.strip()
        if not item:
            continue
        try:
            value = int(item)
        except ValueError as exc:
            raise AdminConfigError(
                f"Invalid ADMIN_IDS entry {item!r}; use numeric Telegram user IDs."
            ) from exc
        if value <= 0:
            raise AdminConfigError("ADMIN_IDS values must be positive integers.")
        ids.add(value)
    if not ids:
        raise AdminConfigError(
            "ADMIN_IDS is not set. Add your numeric Telegram user ID(s) to .env, "
            "e.g. ADMIN_IDS=123456789"
        )
    return frozenset(ids)


def _resolve_db_path(raw_db: str, base_dir: Path | None = None) -> Path:
    if not raw_db:
        return DEFAULT_DB_PATH
    path = Path(raw_db).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return path.resolve()


def parse_admin_settings(env: Any, *, base_dir: Path | None = None) -> AdminSettings:
    admin_token = str(env.get("ADMIN_BOT_TOKEN", "") or "").strip()
    if not admin_token:
        raise AdminConfigError(
            "ADMIN_BOT_TOKEN is not set. Create a separate bot via @BotFather "
            "and set ADMIN_BOT_TOKEN in .env."
        )
    if ":" not in admin_token or any(ch.isspace() for ch in admin_token) or len(admin_token) < 20:
        raise AdminConfigError(
            "ADMIN_BOT_TOKEN doesn't look like a valid @BotFather token."
        )

    admin_ids = _parse_admin_ids(str(env.get("ADMIN_IDS", "") or ""))
    main_bot_token = str(env.get("TELEGRAM_BOT_TOKEN", "") or "").strip()
    if main_bot_token and main_bot_token == admin_token:
        raise AdminConfigError(
            "ADMIN_BOT_TOKEN must be different from TELEGRAM_BOT_TOKEN (create a separate bot via @BotFather)."
        )
    raw_db = str(env.get("DB_PATH", "") or "").strip()
    db_path = _resolve_db_path(raw_db, base_dir)
    log_level = str(env.get("LOG_LEVEL", "") or "INFO").strip().upper()
    if log_level not in LOG_LEVELS:
        raise AdminConfigError(
            "LOG_LEVEL must be one of: " + ", ".join(LOG_LEVELS.keys()) + "."
        )

    return AdminSettings(
        admin_token=admin_token,
        admin_ids=admin_ids,
        main_bot_token=main_bot_token,
        db_path=db_path,
        log_level=log_level,
    )


@dataclass
class AdminRuntime:
    db: BotDatabase
    admin_ids: frozenset[int]
    main_bot: Bot | None = None
    pending_actions: dict[int, dict[str, Any]] = field(default_factory=dict)

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.admin_ids


def get_runtime(context: ContextTypes.DEFAULT_TYPE) -> AdminRuntime:
    runtime = context.application.bot_data.get("admin_runtime")
    if not isinstance(runtime, AdminRuntime):
        raise RuntimeError("Admin runtime has not been configured.")
    return runtime


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


_INT_RE = re.compile(r"^-?\d+$")
_VALID_USER_MODES = frozenset({"all", "active", "blocked", "top"})
_VALID_LINK_MODES = frozenset({"all", "success", "failed", "blocked", "video", "photos"})


def _truncate_html_lines(lines: list[str], limit: int, *, suffix: str = "") -> str:
    """Join lines without exceeding `limit` characters or cutting mid-HTML-tag."""
    budget = max(0, limit - len(suffix))
    kept: list[str] = []
    used = 0
    for line in lines:
        extra = len(line) + (1 if kept else 0)
        if used + extra > budget:
            break
        kept.append(line)
        used += extra
    text = "\n".join(kept)
    if suffix and (len(kept) < len(lines) or not text):
        return f"{text}{suffix}" if text else suffix.lstrip("\n")
    return text


def esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=False)


def full_name(user: dict[str, Any]) -> str:
    first = str(user.get("first_name") or "").strip()
    last = str(user.get("last_name") or "").strip()
    combined = f"{first} {last}".strip()
    if combined:
        return combined
    uname = str(user.get("username") or "").strip()
    if uname:
        return f"@{uname}"
    return f"User {user.get('user_id', '?')}"


def short_ts(iso_value: str | None) -> str:
    if not iso_value:
        return "—"
    return str(iso_value).replace("T", " ")[:16]


def short_url(url: str, limit: int = 58) -> str:
    clean = str(url or "").strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


def pct(part: int, total: int) -> str:
    if total <= 0:
        return "0%"
    return f"{round(part * 100 / total)}%"


def format_overview_text(stats: dict[str, Any]) -> str:
    total_attempts = stats["success_count"] + stats["failed_count"]
    maint = "🛠️ <b>ON</b>" if stats["maintenance_mode"] else "🟢 OFF"
    lines = [
        "📊 <b>TikTok Bot Admin Panel — Overview</b>",
        "",
        f"👥 <b>Users</b>",
        f"• Total: <b>{stats['total_users']}</b>  (🚫 Blocked: <b>{stats['blocked_users']}</b>)",
        f"• New — Today: <b>{stats['new_daily']}</b> | 7d: <b>{stats['new_weekly']}</b> | 30d: <b>{stats['new_monthly']}</b>",
        f"• Active — Today: <b>{stats['active_daily']}</b> | 7d: <b>{stats['active_weekly']}</b> | 30d: <b>{stats['active_monthly']}</b>",
        "",
        f"📥 <b>Downloads</b>",
        f"• Requests — Today: <b>{stats['dl_today']}</b> | 7d: <b>{stats['dl_week']}</b> | 30d: <b>{stats['dl_month']}</b>",
        f"• Total logged links: <b>{stats['total_links']}</b>",
        f"• Success: <b>{stats['success_count']}</b> ({pct(stats['success_count'], total_attempts)}) | Failed: <b>{stats['failed_count']}</b>",
        f"• Blocked attempts: <b>{stats['blocked_count']}</b> | Unsupported: <b>{stats['unsupported_count']}</b>",
        f"• Videos: <b>{stats['videos']}</b> | Photo posts: <b>{stats['photos']}</b> ({stats['total_photo_items']} pics)",
        f"• Data transferred: <b>{format_size(stats['total_bytes'])}</b>",
        "",
        f"⚙️ Maintenance mode: {maint}",
    ]
    return "\n".join(lines)


def format_analytics_text(stats: dict[str, Any], analytics: dict[str, Any]) -> str:
    lines = [
        "📈 <b>Analytics (UTC)</b>",
        "",
        "<b>User Count Summary</b>",
        f"• Daily (today):  +{stats['new_daily']} new | {stats['active_daily']} active",
        f"• Weekly (7d):    +{stats['new_weekly']} new | {stats['active_weekly']} active",
        f"• Monthly (30d):  +{stats['new_monthly']} new | {stats['active_monthly']} active",
        "",
        "<b>Last 7 Days</b>",
        "<pre>",
        "Date       New Act  OK Err Vid Pic",
    ]
    for row in analytics["daily"]:
        lines.append(
            f"{row['day']} {row['new_users']:>3} {row['active_users']:>3} "
            f"{row['success']:>3} {row['failed']:>3} {row['videos']:>3} {row['photos']:>3}"
        )
    lines.append("</pre>")

    if analytics["sources"]:
        lines.append("<b>Download Sources</b>")
        for s in analytics["sources"]:
            lines.append(f"• <code>{esc(s['source'])}</code>: {s['cnt']}")
        lines.append("")

    if analytics["top_errors"]:
        lines.append("<b>Top Failure Reasons</b>")
        for e in analytics["top_errors"]:
            lines.append(f"• <code>{esc(e['error_code'])}</code>: {e['cnt']}")
        lines.append("")

    if analytics["top_users"]:
        lines.append("<b>Top Active Users</b>")
        for i, u in enumerate(analytics["top_users"], start=1):
            label = esc(full_name(u))
            uname = f" (@{esc(u['username'])})" if u.get("username") else ""
            lines.append(
                f"{i}. {label}{uname} — <b>{u['total_requests']}</b> reqs "
                f"(✅ {u['total_success']} / ❌ {u['total_failed']})"
            )

    text = _truncate_html_lines(lines, MAX_MESSAGE_LEN)
    if "<pre>" in text and "</pre>" not in text:
        text += "\n</pre>"
    return text


def format_user_card(user: dict[str, Any], recent_links: list[dict[str, Any]]) -> str:
    status = "🚫 <b>Blocked</b>" if user.get("is_blocked") else "✅ Active"
    uname = f"@{esc(user['username'])}" if user.get("username") else "—"
    fname = esc(user.get("first_name")) or "—"
    lname = esc(user.get("last_name")) or "—"
    lang = esc(user.get("language_code")) or "—"

    lines = [
        f"👤 <b>User Details</b>",
        f"• ID: <code>{user['user_id']}</code>",
        f"• Username: {uname}",
        f"• First name: {fname}",
        f"• Last name: {lname}",
        f"• Language: {lang}",
        f"• Status: {status}",
    ]
    if user.get("is_blocked") and user.get("block_reason"):
        lines.append(f"• Block reason: {esc(user['block_reason'])}")
    lines.extend(
        [
            f"• First seen: <code>{short_ts(user.get('first_seen_at'))}</code>",
            f"• Last seen: <code>{short_ts(user.get('last_seen_at'))}</code>",
            f"• Requests: <b>{user.get('total_requests', 0)}</b> "
            f"(✅ {user.get('total_success', 0)} | ❌ {user.get('total_failed', 0)})",
            f"• Links logged: <b>{user.get('link_count', 0)}</b> | "
            f"Data: <b>{format_size(user.get('total_bytes', 0))}</b>",
        ]
    )
    if recent_links:
        lines.append("")
        lines.append("<b>Recent links:</b>")
        for row in recent_links[:5]:
            icon = _status_icon(row["status"])
            url_text = esc(short_url(row["url"], 46))
            lines.append(f"{icon} <code>{short_ts(row['created_at'])}</code> {url_text}")

    # Reserve space for the fallback "(No profile photo available)" suffix when sent as text.
    return _truncate_html_lines(lines, MAX_CAPTION_LEN - 40)


def _status_icon(status: str) -> str:
    return {
        "success": "✅",
        "failed": "❌",
        "blocked": "🚫",
        "unsupported": "⚠️",
    }.get(status, "•")


def _media_icon(media_type: str) -> str:
    return {"video": "🎬", "photos": "🖼️"}.get(media_type, "🔗")


def format_links_page(
    rows: list[dict[str, Any]],
    total: int,
    offset: int,
    *,
    title: str,
) -> str:
    page = (offset // LINKS_PER_PAGE) + 1
    pages = max(1, math.ceil(total / LINKS_PER_PAGE))
    lines = [f"{title} — Page {page}/{pages} ({total} total)", ""]
    if not rows:
        lines.append("<i>No links found.</i>")
        return "\n".join(lines)

    for row in rows:
        icon = _status_icon(row["status"])
        micon = _media_icon(row["media_type"])
        uname = f"@{esc(row['username'])}" if row.get("username") else esc(full_name(row))
        extra = ""
        if row["status"] == "success":
            if row["media_type"] == "photos" and row.get("photo_count"):
                extra = f" · {row['photo_count']} pics"
            if row.get("file_size"):
                extra += f" · {format_size(row['file_size'])}"
        elif row.get("error_code"):
            extra = f" · <code>{esc(row['error_code'])}</code>"

        url_raw = str(row["url"] or "")
        safe_href = html.escape(url_raw, quote=True)
        link_display = (
            f'<a href="{safe_href}">{esc(short_url(url_raw, 52))}</a>'
            if url_raw.startswith(("http://", "https://"))
            else f"<code>{esc(short_url(url_raw, 52))}</code>"
        )
        lines.append(
            f"{icon}{micon} <b>#{row['id']}</b> {uname} (<code>{row['user_id']}</code>){extra}\n"
            f"   {link_display}\n"
            f"   <i>{short_ts(row['created_at'])} · {esc(row.get('chat_type') or '')}</i>"
        )

    return _truncate_html_lines(lines, MAX_MESSAGE_LEN)


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------


def dashboard_keyboard(maintenance_mode: bool) -> InlineKeyboardMarkup:
    maint_label = "🛠️ Maintenance: ON" if maintenance_mode else "🛠️ Maintenance: OFF"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📊 Overview", callback_data="nav:overview"),
                InlineKeyboardButton("📈 Analytics", callback_data="nav:analytics"),
            ],
            [
                InlineKeyboardButton("👥 Users", callback_data="users:all:0"),
                InlineKeyboardButton("🚫 Blocked", callback_data="users:blocked:0"),
            ],
            [
                InlineKeyboardButton("🔗 All Links", callback_data="links:all:0"),
                InlineKeyboardButton("🔍 Search User", callback_data="act:search"),
            ],
            [
                InlineKeyboardButton("📢 Broadcast", callback_data="act:broadcast"),
                InlineKeyboardButton(maint_label, callback_data="act:toggle_maint"),
            ],
            [
                InlineKeyboardButton("📤 Export CSV", callback_data="act:export"),
                InlineKeyboardButton("🔄 Refresh", callback_data="nav:overview"),
            ],
        ]
    )


def users_keyboard(
    users: list[dict[str, Any]],
    mode: str,
    offset: int,
    total: int,
) -> InlineKeyboardMarkup:
    tabs = [
        InlineKeyboardButton(f"{'• ' if mode == 'all' else ''}All", callback_data="users:all:0"),
        InlineKeyboardButton(f"{'• ' if mode == 'active' else ''}Active", callback_data="users:active:0"),
        InlineKeyboardButton(f"{'• ' if mode == 'blocked' else ''}Blocked", callback_data="users:blocked:0"),
        InlineKeyboardButton(f"{'• ' if mode == 'top' else ''}Top", callback_data="users:top:0"),
    ]
    rows: list[list[InlineKeyboardButton]] = [tabs]
    for u in users:
        flag = "🚫 " if u.get("is_blocked") else ""
        uname = f"@{u['username']}" if u.get("username") else full_name(u)
        label = f"{flag}{uname} [{u['user_id']}] ({u.get('total_requests', 0)})"
        rows.append(
            [InlineKeyboardButton(label[:60], callback_data=f"user:{u['user_id']}")]
        )

    nav: list[InlineKeyboardButton] = []
    if offset > 0:
        nav.append(
            InlineKeyboardButton("⬅️ Prev", callback_data=f"users:{mode}:{max(0, offset - USERS_PER_PAGE)}")
        )
    if offset + USERS_PER_PAGE < total:
        nav.append(
            InlineKeyboardButton("Next ➡️", callback_data=f"users:{mode}:{offset + USERS_PER_PAGE}")
        )
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("🏠 Menu", callback_data="nav:overview")])
    return InlineKeyboardMarkup(rows)


def user_card_keyboard(user: dict[str, Any]) -> InlineKeyboardMarkup:
    uid = user["user_id"]
    if user.get("is_blocked"):
        block_btn = InlineKeyboardButton("✅ Unblock User", callback_data=f"unblock:{uid}")
    else:
        block_btn = InlineKeyboardButton("🚫 Block User", callback_data=f"block:{uid}")
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔗 View All Links", callback_data=f"ulinks:{uid}:0"),
                block_btn,
            ],
            [
                InlineKeyboardButton("💬 Send Message", callback_data=f"dm:{uid}"),
                InlineKeyboardButton("🔄 Refresh", callback_data=f"user:{uid}"),
            ],
            [
                InlineKeyboardButton("👥 Users List", callback_data="users:all:0"),
                InlineKeyboardButton("🏠 Menu", callback_data="nav:overview"),
            ],
        ]
    )


def links_keyboard(
    mode: str,
    offset: int,
    total: int,
    *,
    user_id: int | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if user_id is None:
        tabs = [
            InlineKeyboardButton(f"{'• ' if mode == 'all' else ''}All", callback_data="links:all:0"),
            InlineKeyboardButton(f"{'• ' if mode == 'success' else ''}OK", callback_data="links:success:0"),
            InlineKeyboardButton(f"{'• ' if mode == 'failed' else ''}Fail", callback_data="links:failed:0"),
            InlineKeyboardButton(f"{'• ' if mode == 'video' else ''}Vid", callback_data="links:video:0"),
            InlineKeyboardButton(f"{'• ' if mode == 'photos' else ''}Pic", callback_data="links:photos:0"),
        ]
        rows.append(tabs)
        prefix = f"links:{mode}"
    else:
        prefix = f"ulinks:{user_id}"

    nav: list[InlineKeyboardButton] = []
    if offset > 0:
        nav.append(
            InlineKeyboardButton("⬅️ Prev", callback_data=f"{prefix}:{max(0, offset - LINKS_PER_PAGE)}")
        )
    if offset + LINKS_PER_PAGE < total:
        nav.append(
            InlineKeyboardButton("Next ➡️", callback_data=f"{prefix}:{offset + LINKS_PER_PAGE}")
        )
    if nav:
        rows.append(nav)

    footer = [InlineKeyboardButton("🏠 Menu", callback_data="nav:overview")]
    if user_id is not None:
        footer.insert(0, InlineKeyboardButton("👤 Back to User", callback_data=f"user:{user_id}"))
    rows.append(footer)
    return InlineKeyboardMarkup(rows)


def _links_filter(mode: str) -> tuple[str | None, str | None, str]:
    if mode == "success":
        return "success", None, "🔗 <b>Successful Links</b>"
    if mode == "failed":
        return "failed", None, "🔗 <b>Failed Links</b>"
    if mode == "blocked":
        return "blocked", None, "🔗 <b>Blocked Link Attempts</b>"
    if mode == "video":
        return None, "video", "🔗 <b>Video Links</b>"
    if mode == "photos":
        return None, "photos", "🔗 <b>Photo / Slideshow Links</b>"
    return None, None, "🔗 <b>All Sent Links</b>"


# ---------------------------------------------------------------------------
# Authorization & Telegram helpers
# ---------------------------------------------------------------------------


async def _ensure_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    runtime = get_runtime(context)
    if user is not None and runtime.is_admin(user.id):
        return True
    if update.callback_query is not None:
        try:
            await update.callback_query.answer("Access denied.", show_alert=True)
        except TelegramError:
            pass
    elif update.effective_message is not None:
        try:
            await update.effective_message.reply_text("⛔ Unauthorized.")
        except TelegramError:
            pass
    return False


async def _fetch_profile_photo_bytes(runtime: AdminRuntime, user_id: int) -> bytes | None:
    if runtime.main_bot is None or user_id <= 0:
        return None
    try:
        photos = await runtime.main_bot.get_user_profile_photos(user_id=user_id, limit=1)
        if not photos.photos or not photos.photos[0]:
            return None
        largest = photos.photos[0][-1]
        tg_file = await runtime.main_bot.get_file(largest.file_id)
        data = await tg_file.download_as_bytearray()
        return bytes(data) if data else None
    except TelegramError as exc:
        logger.debug("Couldn't fetch profile photo for %s: %s", user_id, exc)
        return None


async def _send_or_edit(
    target_message: Any,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    *,
    edit: bool = False,
) -> Any:
    kwargs = {
        "parse_mode": ParseMode.HTML,
        "reply_markup": reply_markup,
        "link_preview_options": LinkPreviewOptions(is_disabled=True),
    }
    if edit:
        try:
            return await target_message.edit_text(text, **kwargs)
        except TelegramError as exc:
            if "message is not modified" in str(exc).lower():
                return target_message
            # If previous message was a photo card, send a fresh text message.
    return await target_message.reply_text(text, **kwargs)


async def _send_user_card(
    target_message: Any,
    runtime: AdminRuntime,
    user_id: int,
) -> None:
    user = runtime.db.get_user(user_id)
    if user is None:
        await _send_or_edit(
            target_message,
            f"❌ User <code>{user_id}</code> not found in database yet.",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("🏠 Menu", callback_data="nav:overview")]]
            ),
        )
        return

    recent, _ = runtime.db.list_links(user_id=user_id, offset=0, limit=5)
    caption = format_user_card(user, recent)
    markup = user_card_keyboard(user)
    photo_bytes = await _fetch_profile_photo_bytes(runtime, user_id)
    if photo_bytes:
        try:
            await target_message.reply_photo(
                photo=io.BytesIO(photo_bytes),
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
            return
        except TelegramError as exc:
            logger.debug("Failed to send profile photo for %s: %s", user_id, exc)

    await target_message.reply_text(
        caption + "\n\n<i>(No profile photo available)</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def _export_csv_to_chat(target_message: Any, runtime: AdminRuntime) -> None:
    users_csv = runtime.db.export_users_csv()
    links_csv = runtime.db.export_links_csv()
    await target_message.reply_document(
        document=io.BytesIO(users_csv),
        filename="users.csv",
        caption="📤 Exported users table (CSV)",
    )
    await target_message.reply_document(
        document=io.BytesIO(links_csv),
        filename="links.csv",
        caption="📤 Exported links history (CSV)",
    )


async def _run_broadcast(
    target_message: Any,
    runtime: AdminRuntime,
    text: str,
) -> None:
    if runtime.main_bot is None:
        await target_message.reply_text(
            "❌ <code>TELEGRAM_BOT_TOKEN</code> is not configured, so broadcasting isn't available.",
            parse_mode=ParseMode.HTML,
        )
        return
    user_ids = runtime.db.list_broadcast_user_ids()
    if not user_ids:
        await target_message.reply_text("ℹ️ No active users to broadcast to.")
        return

    status_msg = await target_message.reply_text(
        f"📢 Sending broadcast to <b>{len(user_ids)}</b> user(s)…",
        parse_mode=ParseMode.HTML,
    )
    sent = 0
    forbidden = 0
    failed = 0
    for uid in user_ids:
        try:
            await runtime.main_bot.send_message(
                chat_id=uid,
                text=text,
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            sent += 1
        except RetryAfter as exc:
            await asyncio.sleep(min(float(exc.retry_after) + 0.5, 10.0))
            try:
                await runtime.main_bot.send_message(
                    chat_id=uid,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
                sent += 1
            except TelegramError:
                failed += 1
        except Forbidden:
            forbidden += 1
        except TelegramError:
            failed += 1
        await asyncio.sleep(0.05)

    report = (
        f"📢 <b>Broadcast finished</b>\n"
        f"• Sent: <b>{sent}</b>\n"
        f"• Bot blocked by user: <b>{forbidden}</b>\n"
        f"• Failed: <b>{failed}</b>"
    )
    try:
        await status_msg.edit_text(report, parse_mode=ParseMode.HTML)
    except TelegramError:
        await target_message.reply_text(report, parse_mode=ParseMode.HTML)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


async def cmd_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    stats = runtime.db.get_overview_stats()
    await _send_or_edit(
        update.effective_message,
        format_overview_text(stats),
        dashboard_keyboard(stats["maintenance_mode"]),
    )


async def cmd_analytics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    stats = runtime.db.get_overview_stats()
    analytics = runtime.db.get_analytics(7)
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="nav:analytics"),
                InlineKeyboardButton("🏠 Menu", callback_data="nav:overview"),
            ]
        ]
    )
    await _send_or_edit(
        update.effective_message,
        format_analytics_text(stats, analytics),
        markup,
    )


async def cmd_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    query = " ".join(context.args or []).strip()
    if not query:
        await update.effective_message.reply_text(
            "Usage: <code>/user &lt;user_id | @username | name&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    found = runtime.db.find_user(query)
    if found is None:
        await update.effective_message.reply_text(
            f"❌ No user matching <code>{esc(query)}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    await _send_user_card(update.effective_message, runtime, int(found["user_id"]))


async def cmd_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    query = " ".join(context.args or []).strip()
    if query:
        found = runtime.db.find_user(query)
        if found is None:
            await update.effective_message.reply_text(
                f"❌ No user matching <code>{esc(query)}</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        uid = int(found["user_id"])
        rows, total = runtime.db.list_links(user_id=uid, offset=0, limit=LINKS_PER_PAGE)
        await _send_or_edit(
            update.effective_message,
            format_links_page(
                rows,
                total,
                0,
                title=f"🔗 <b>Links by {esc(full_name(found))}</b> (<code>{uid}</code>)",
            ),
            links_keyboard("all", 0, total, user_id=uid),
        )
        return

    rows, total = runtime.db.list_links(offset=0, limit=LINKS_PER_PAGE)
    await _send_or_edit(
        update.effective_message,
        format_links_page(rows, total, 0, title="🔗 <b>All Sent Links</b>"),
        links_keyboard("all", 0, total),
    )


async def cmd_block(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    args = context.args or []
    if not args:
        await update.effective_message.reply_text(
            "Usage: <code>/block &lt;user_id&gt; [reason]</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    raw_id = args[0].strip()
    if not _INT_RE.match(raw_id) or int(raw_id) == 0:
        await update.effective_message.reply_text("❌ User ID must be a valid non-zero number.")
        return
    uid = int(raw_id)
    reason = " ".join(args[1:]).strip()
    runtime.db.set_user_blocked(uid, True, reason)
    msg = f"🚫 User <code>{uid}</code> has been <b>blocked</b>."
    if reason:
        msg += f"\nReason: {esc(reason)}"
    await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_unblock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    args = context.args or []
    if not args or not _INT_RE.match(args[0].strip()) or int(args[0].strip()) == 0:
        await update.effective_message.reply_text(
            "Usage: <code>/unblock &lt;user_id&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    uid = int(args[0].strip())
    runtime.db.set_user_blocked(uid, False)
    await update.effective_message.reply_text(
        f"✅ User <code>{uid}</code> has been <b>unblocked</b>.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_maintenance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    arg = (context.args[0].strip().lower() if context.args else "")
    if arg in ("on", "1", "true", "enable"):
        runtime.db.set_maintenance_mode(True)
    elif arg in ("off", "0", "false", "disable"):
        runtime.db.set_maintenance_mode(False)
    elif not arg:
        current = runtime.db.is_maintenance_mode()
        runtime.db.set_maintenance_mode(not current)
    else:
        await update.effective_message.reply_text(
            "Usage: <code>/maintenance on|off</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    state = "ON 🛠️" if runtime.db.is_maintenance_mode() else "OFF 🟢"
    await update.effective_message.reply_text(
        f"Maintenance mode is now <b>{state}</b>.",
        parse_mode=ParseMode.HTML,
    )


async def _send_broadcast_preview(
    msg: Any,
    runtime: AdminRuntime,
    admin_id: int,
    text: str,
) -> None:
    count = len(runtime.db.list_broadcast_user_ids())
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"✅ Send to {count} user(s)", callback_data="act:bc_confirm"),
                InlineKeyboardButton("❌ Cancel", callback_data="act:cancel"),
            ]
        ]
    )
    try:
        await msg.reply_text(
            f"📢 <b>Broadcast preview</b> ({count} active user(s)):\n\n{text}",
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except TelegramError as exc:
        runtime.pending_actions.pop(admin_id, None)
        await msg.reply_text(
            f"❌ Invalid broadcast message or HTML formatting: {esc(exc)}\n"
            "Fix any unescaped <code>&lt;</code> / <code>&gt;</code> or unclosed tags and try /broadcast again.",
            parse_mode=ParseMode.HTML,
        )
        return
    runtime.pending_actions[admin_id] = {"action": "broadcast_confirm", "text": text}


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    raw_text = update.effective_message.text or ""
    parts = raw_text.split(None, 1)
    text = parts[1].strip() if len(parts) > 1 else ""
    admin_id = update.effective_user.id
    if not text:
        runtime.pending_actions[admin_id] = {"action": "broadcast"}
        await update.effective_message.reply_text(
            "📢 Send the message you want to broadcast to all active users (HTML supported).\n"
            "Send /cancel to abort."
        )
        return
    await _send_broadcast_preview(update.effective_message, runtime, admin_id, text)


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    await _export_csv_to_chat(update.effective_message, get_runtime(context))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    runtime.pending_actions.pop(update.effective_user.id, None)
    await update.effective_message.reply_text("✅ Cancelled.")


# ---------------------------------------------------------------------------
# Callback & text input handlers
# ---------------------------------------------------------------------------


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    query = update.callback_query
    if query is None or query.message is None:
        return
    await query.answer()

    runtime = get_runtime(context)
    admin_id = update.effective_user.id
    data = query.data or ""
    msg = query.message

    if data == "nav:overview":
        stats = runtime.db.get_overview_stats()
        await _send_or_edit(
            msg,
            format_overview_text(stats),
            dashboard_keyboard(stats["maintenance_mode"]),
            edit=True,
        )
        return

    if data == "nav:analytics":
        stats = runtime.db.get_overview_stats()
        analytics = runtime.db.get_analytics(7)
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("🔄 Refresh", callback_data="nav:analytics"),
                    InlineKeyboardButton("🏠 Menu", callback_data="nav:overview"),
                ]
            ]
        )
        await _send_or_edit(msg, format_analytics_text(stats, analytics), markup, edit=True)
        return

    if data.startswith("users:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, mode, raw_offset = parts
        if mode not in _VALID_USER_MODES:
            mode = "all"
        offset = max(0, int(raw_offset)) if raw_offset.isascii() and raw_offset.isdigit() else 0
        users, total = runtime.db.list_users(mode=mode, offset=offset, limit=USERS_PER_PAGE)
        page = (offset // USERS_PER_PAGE) + 1
        pages = max(1, math.ceil(total / USERS_PER_PAGE))
        titles = {
            "all": "👥 <b>All Users</b>",
            "active": "👥 <b>Active Users</b>",
            "blocked": "🚫 <b>Blocked Users</b>",
            "top": "🏆 <b>Top Users</b>",
        }
        text = f"{titles.get(mode, '👥 <b>Users</b>')} — Page {page}/{pages} ({total} total)\n\nTap a user to view their profile photo, info, and links:"
        await _send_or_edit(
            msg,
            text,
            users_keyboard(users, mode, offset, total),
            edit=True,
        )
        return

    if data.startswith("user:"):
        raw_uid = data.split(":", 1)[1]
        if not _INT_RE.match(raw_uid):
            return
        uid = int(raw_uid)
        await _send_user_card(msg, runtime, uid)
        return

    if data.startswith("block:"):
        raw_uid = data.split(":", 1)[1]
        if not _INT_RE.match(raw_uid):
            return
        uid = int(raw_uid)
        runtime.db.set_user_blocked(uid, True)
        await msg.reply_text(
            f"🚫 User <code>{uid}</code> is now <b>blocked</b>.",
            parse_mode=ParseMode.HTML,
        )
        await _send_user_card(msg, runtime, uid)
        return

    if data.startswith("unblock:"):
        raw_uid = data.split(":", 1)[1]
        if not _INT_RE.match(raw_uid):
            return
        uid = int(raw_uid)
        runtime.db.set_user_blocked(uid, False)
        await msg.reply_text(
            f"✅ User <code>{uid}</code> is now <b>unblocked</b>.",
            parse_mode=ParseMode.HTML,
        )
        await _send_user_card(msg, runtime, uid)
        return

    if data.startswith("links:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, mode, raw_offset = parts
        if mode not in _VALID_LINK_MODES:
            mode = "all"
        offset = max(0, int(raw_offset)) if raw_offset.isascii() and raw_offset.isdigit() else 0
        status_filter, media_filter, title = _links_filter(mode)
        rows, total = runtime.db.list_links(
            status=status_filter,
            media_type=media_filter,
            offset=offset,
            limit=LINKS_PER_PAGE,
        )
        await _send_or_edit(
            msg,
            format_links_page(rows, total, offset, title=title),
            links_keyboard(mode, offset, total),
            edit=True,
        )
        return

    if data.startswith("ulinks:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            return
        _, raw_uid, raw_offset = parts
        if not _INT_RE.match(raw_uid):
            return
        uid = int(raw_uid)
        offset = max(0, int(raw_offset)) if raw_offset.isascii() and raw_offset.isdigit() else 0
        user = runtime.db.get_user(uid)
        title = (
            f"🔗 <b>Links by {esc(full_name(user))}</b> (<code>{uid}</code>)"
            if user
            else f"🔗 <b>Links by <code>{uid}</code></b>"
        )
        rows, total = runtime.db.list_links(
            user_id=uid, offset=offset, limit=LINKS_PER_PAGE
        )
        await _send_or_edit(
            msg,
            format_links_page(rows, total, offset, title=title),
            links_keyboard("all", offset, total, user_id=uid),
            edit=True,
        )
        return

    if data.startswith("dm:"):
        raw_uid = data.split(":", 1)[1]
        if not _INT_RE.match(raw_uid):
            return
        uid = int(raw_uid)
        runtime.pending_actions[admin_id] = {"action": "dm", "user_id": uid}
        await msg.reply_text(
            f"💬 Send the message you want to deliver to user <code>{uid}</code>.\n"
            "Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "act:search":
        runtime.pending_actions[admin_id] = {"action": "search"}
        await msg.reply_text(
            "🔍 Send a user ID, <code>@username</code>, first name, or last name.\n"
            "Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )
        return

    if data == "act:broadcast":
        runtime.pending_actions[admin_id] = {"action": "broadcast"}
        await msg.reply_text(
            "📢 Send the broadcast message for all non-blocked users (HTML supported).\n"
            "Send /cancel to abort."
        )
        return

    if data == "act:bc_confirm":
        pending = runtime.pending_actions.pop(admin_id, None)
        if not pending or pending.get("action") != "broadcast_confirm":
            await msg.reply_text("ℹ️ No pending broadcast.")
            return
        await _run_broadcast(msg, runtime, str(pending["text"]))
        return

    if data == "act:cancel":
        runtime.pending_actions.pop(admin_id, None)
        await msg.reply_text("✅ Cancelled.")
        return

    if data == "act:toggle_maint":
        enabled = not runtime.db.is_maintenance_mode()
        runtime.db.set_maintenance_mode(enabled)
        stats = runtime.db.get_overview_stats()
        await _send_or_edit(
            msg,
            format_overview_text(stats),
            dashboard_keyboard(stats["maintenance_mode"]),
            edit=True,
        )
        return

    if data == "act:export":
        await _export_csv_to_chat(msg, runtime)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _ensure_admin(update, context):
        return
    runtime = get_runtime(context)
    admin_id = update.effective_user.id
    msg = update.effective_message
    text = (msg.text or "").strip()
    pending = runtime.pending_actions.pop(admin_id, None)
    if not pending:
        return
    if not text:
        await msg.reply_text("⚠️ Message can't be empty. Please try again.")
        return

    action = pending.get("action")
    if action == "search":
        matches = runtime.db.search_users(text, limit=10)
        if not matches:
            await msg.reply_text(
                f"❌ No users matching <code>{esc(text)}</code>.",
                parse_mode=ParseMode.HTML,
            )
            return
        if len(matches) == 1:
            await _send_user_card(msg, runtime, int(matches[0]["user_id"]))
            return
        buttons = [
            [
                InlineKeyboardButton(
                    f"{'🚫 ' if u.get('is_blocked') else ''}{full_name(u)} [{u['user_id']}]"[:60],
                    callback_data=f"user:{u['user_id']}",
                )
            ]
            for u in matches
        ]
        await msg.reply_text(
            f"🔍 Found <b>{len(matches)}</b> user(s) matching <code>{esc(text)}</code>:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if action == "dm":
        uid = int(pending["user_id"])
        if runtime.main_bot is None:
            await msg.reply_text(
                "❌ <code>TELEGRAM_BOT_TOKEN</code> is not set, so I can't send DMs.",
                parse_mode=ParseMode.HTML,
            )
            return
        try:
            await runtime.main_bot.send_message(chat_id=uid, text=text)
            await msg.reply_text(
                f"✅ Message sent to <code>{uid}</code>.",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as exc:
            await msg.reply_text(
                f"❌ Failed to message <code>{uid}</code>: {esc(exc)}",
                parse_mode=ParseMode.HTML,
            )
        return

    if action == "broadcast":
        await _send_broadcast_preview(msg, runtime, admin_id, text)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled error in admin bot", exc_info=context.error)


async def _post_init(application: Application) -> None:
    try:
        await application.bot.set_my_commands(ADMIN_COMMANDS)
    except TelegramError as exc:
        logger.warning("Could not register admin bot commands: %s", exc)


def build_admin_application(settings: AdminSettings) -> Application:
    db = BotDatabase(settings.db_path)
    main_bot = Bot(token=settings.main_bot_token) if settings.main_bot_token else None
    runtime = AdminRuntime(
        db=db,
        admin_ids=settings.admin_ids,
        main_bot=main_bot,
    )
    application = (
        Application.builder()
        .token(settings.admin_token)
        .concurrent_updates(True)
        .post_init(_post_init)
        .build()
    )
    application.bot_data["admin_runtime"] = runtime

    application.add_handler(CommandHandler(["start", "panel", "admin", "stats"], cmd_panel))
    application.add_handler(CommandHandler("analytics", cmd_analytics))
    application.add_handler(CommandHandler("user", cmd_user))
    application.add_handler(CommandHandler("links", cmd_links))
    application.add_handler(CommandHandler("block", cmd_block))
    application.add_handler(CommandHandler("unblock", cmd_unblock))
    application.add_handler(CommandHandler("maintenance", cmd_maintenance))
    application.add_handler(CommandHandler("broadcast", cmd_broadcast))
    application.add_handler(CommandHandler("export", cmd_export))
    application.add_handler(CommandHandler("cancel", cmd_cancel))
    application.add_handler(CallbackQueryHandler(handle_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_error_handler(on_error)
    return application


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if any(arg in ("-h", "--help") for arg in args):
        print(
            "Usage: python admin_bot.py\n"
            "Configure ADMIN_BOT_TOKEN, ADMIN_IDS (and optionally TELEGRAM_BOT_TOKEN) in .env."
        )
        return 0
    script_dir = Path(__file__).resolve().parent
    load_dotenv(script_dir / ".env")
    try:
        settings = parse_admin_settings(os.environ, base_dir=script_dir)
    except AdminConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    setup_logging(settings.log_level)
    logger.info("Starting TikTok Admin Panel bot…")
    application = build_admin_application(settings)
    runtime: AdminRuntime = application.bot_data["admin_runtime"]
    logger.info(
        "Admins: %s | db: %s | main bot link: %s",
        ", ".join(str(i) for i in sorted(settings.admin_ids)),
        settings.db_path,
        "enabled (photos/DMs/broadcast)" if runtime.main_bot else "disabled",
    )
    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    except KeyboardInterrupt:
        pass
    finally:
        runtime.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

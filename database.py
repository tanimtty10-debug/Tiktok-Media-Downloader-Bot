#!/usr/bin/env python3
"""Shared SQLite storage for the TikTok downloader bot and its admin panel bot.

Uses WAL mode and busy timeouts so both bot processes can safely read and write
the same database file concurrently.
"""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "BotDatabase",
    "DEFAULT_DB_PATH",
    "utc_now_iso",
]

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "bot_data.db"
_INT_RE = re.compile(r"^-?\d+$")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().replace(microsecond=0).isoformat()


def _iso_days_ago(days: int) -> str:
    return (utc_now() - timedelta(days=days)).replace(microsecond=0).isoformat()


def _start_of_utc_day_iso(days_ago: int = 0) -> str:
    day = utc_now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=days_ago
    )
    return day.isoformat()


class BotDatabase:
    """Thread-safe SQLite wrapper for users, link history, analytics, and settings."""

    def __init__(self, path: Path | str = DEFAULT_DB_PATH) -> None:
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path),
            timeout=10.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                first_name TEXT NOT NULL DEFAULT '',
                last_name TEXT NOT NULL DEFAULT '',
                language_code TEXT NOT NULL DEFAULT '',
                is_blocked INTEGER NOT NULL DEFAULT 0,
                block_reason TEXT NOT NULL DEFAULT '',
                blocked_at TEXT,
                first_seen_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                total_requests INTEGER NOT NULL DEFAULT 0,
                total_success INTEGER NOT NULL DEFAULT 0,
                total_failed INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                chat_type TEXT NOT NULL DEFAULT 'private',
                url TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'unknown',
                status TEXT NOT NULL,
                error_code TEXT NOT NULL DEFAULT '',
                file_size INTEGER NOT NULL DEFAULT 0,
                photo_count INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users (user_id)
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_users_last_seen ON users (last_seen_at DESC);
            CREATE INDEX IF NOT EXISTS idx_users_first_seen ON users (first_seen_at DESC);
            CREATE INDEX IF NOT EXISTS idx_users_blocked ON users (is_blocked);
            CREATE INDEX IF NOT EXISTS idx_downloads_user_time ON downloads (user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads (created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_downloads_status ON downloads (status);
            """
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    def upsert_user(
        self,
        *,
        user_id: int,
        username: str | None = "",
        first_name: str | None = "",
        last_name: str | None = "",
        language_code: str | None = "",
        now_iso: str | None = None,
    ) -> None:
        if not user_id:
            return
        ts = now_iso or utc_now_iso()
        uname = (username or "").strip().lstrip("@")
        fname = (first_name or "").strip()
        lname = (last_name or "").strip()
        lang = (language_code or "").strip()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO users (
                        user_id, username, first_name, last_name, language_code,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = excluded.username,
                        first_name = excluded.first_name,
                        last_name = excluded.last_name,
                        language_code = CASE
                            WHEN excluded.language_code != '' THEN excluded.language_code
                            ELSE users.language_code
                        END,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (user_id, uname, fname, lname, lang, ts, ts),
                )

    def is_user_blocked(self, user_id: int) -> tuple[bool, str]:
        if not user_id:
            return False, ""
        with self._lock:
            row = self._conn.execute(
                "SELECT is_blocked, block_reason FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return False, ""
        return bool(row["is_blocked"]), str(row["block_reason"] or "")

    def set_user_blocked(
        self,
        user_id: int,
        blocked: bool,
        reason: str = "",
        *,
        now_iso: str | None = None,
    ) -> bool:
        """Block or unblock a user (creates a minimal row if not seen yet)."""
        ts = now_iso or utc_now_iso()
        clean_reason = (reason or "").strip()[:200] if blocked else ""
        blocked_at = ts if blocked else None
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO users (
                        user_id, is_blocked, block_reason, blocked_at,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        is_blocked = excluded.is_blocked,
                        block_reason = excluded.block_reason,
                        blocked_at = excluded.blocked_at
                    """,
                    (user_id, 1 if blocked else 0, clean_reason, blocked_at, ts, ts),
                )
        return True

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT u.*,
                       COALESCE((
                           SELECT SUM(d.file_size) FROM downloads d
                           WHERE d.user_id = u.user_id AND d.status = 'success'
                       ), 0) AS total_bytes,
                       COALESCE((
                           SELECT COUNT(*) FROM downloads d
                           WHERE d.user_id = u.user_id
                       ), 0) AS link_count
                FROM users u
                WHERE u.user_id = ?
                """,
                (user_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def find_user(self, query: str) -> dict[str, Any] | None:
        """Find a single user by numeric ID or exact @username."""
        raw = (query or "").strip()
        if not raw:
            return None
        if _INT_RE.match(raw):
            return self.get_user(int(raw))
        username = raw.lstrip("@")
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id FROM users WHERE LOWER(username) = LOWER(?) LIMIT 1",
                (username,),
            ).fetchone()
        if row is not None:
            return self.get_user(int(row["user_id"]))
        matches = self.search_users(raw, limit=1)
        return matches[0] if matches else None

    def search_users(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        raw = (query or "").strip()
        if not raw:
            return []
        clean = raw.lstrip("@")
        like = f"%{clean}%"
        with self._lock:
            if raw.isascii() and raw.isdigit():
                rows = self._conn.execute(
                    """
                    SELECT * FROM users
                    WHERE user_id = ? OR CAST(user_id AS TEXT) LIKE ?
                    ORDER BY last_seen_at DESC
                    LIMIT ?
                    """,
                    (int(raw), like, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM users
                    WHERE LOWER(username) LIKE LOWER(?)
                       OR LOWER(first_name) LIKE LOWER(?)
                       OR LOWER(last_name) LIKE LOWER(?)
                       OR LOWER(TRIM(first_name || ' ' || last_name)) LIKE LOWER(?)
                    ORDER BY last_seen_at DESC
                    LIMIT ?
                    """,
                    (like, like, like, like, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def list_users(
        self,
        *,
        mode: str = "all",
        offset: int = 0,
        limit: int = 8,
    ) -> tuple[list[dict[str, Any]], int]:
        where = ""
        order = "last_seen_at DESC"
        if mode == "blocked":
            where = "WHERE is_blocked = 1"
        elif mode == "active":
            where = "WHERE is_blocked = 0"
        elif mode == "top":
            order = "total_requests DESC, last_seen_at DESC"

        with self._lock:
            total = int(
                self._conn.execute(f"SELECT COUNT(*) FROM users {where}").fetchone()[0]
            )
            rows = self._conn.execute(
                f"""
                SELECT * FROM users
                {where}
                ORDER BY {order}
                LIMIT ? OFFSET ?
                """,
                (limit, max(0, offset)),
            ).fetchall()
        return [dict(r) for r in rows], total

    def list_broadcast_user_ids(self) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id FROM users WHERE is_blocked = 0 AND user_id > 0 ORDER BY last_seen_at DESC"
            ).fetchall()
        return [int(r["user_id"]) for r in rows]

    # ------------------------------------------------------------------
    # Downloads / link logging
    # ------------------------------------------------------------------

    def record_download(
        self,
        *,
        user_id: int,
        chat_id: int,
        chat_type: str = "private",
        url: str,
        media_type: str = "unknown",
        status: str,
        error_code: str = "",
        file_size: int = 0,
        photo_count: int = 0,
        source: str = "",
        now_iso: str | None = None,
    ) -> None:
        ts = now_iso or utc_now_iso()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO users (user_id, first_seen_at, last_seen_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET last_seen_at = excluded.last_seen_at
                    """,
                    (user_id, ts, ts),
                )
                self._conn.execute(
                    """
                    INSERT INTO downloads (
                        user_id, chat_id, chat_type, url, media_type, status,
                        error_code, file_size, photo_count, source, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        chat_id,
                        chat_type or "private",
                        url,
                        media_type or "unknown",
                        status,
                        error_code or "",
                        max(0, int(file_size or 0)),
                        max(0, int(photo_count or 0)),
                        source or "",
                        ts,
                    ),
                )
                inc_req = 1 if status in ("success", "failed") else 0
                inc_ok = 1 if status == "success" else 0
                inc_fail = 1 if status == "failed" else 0
                if inc_req or inc_ok or inc_fail:
                    self._conn.execute(
                        """
                        UPDATE users
                        SET total_requests = total_requests + ?,
                            total_success = total_success + ?,
                            total_failed = total_failed + ?,
                            last_seen_at = ?
                        WHERE user_id = ?
                        """,
                        (inc_req, inc_ok, inc_fail, ts, user_id),
                    )

    def list_links(
        self,
        *,
        user_id: int | None = None,
        status: str | None = None,
        media_type: str | None = None,
        offset: int = 0,
        limit: int = 8,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = []
        params: list[Any] = []
        if user_id is not None:
            clauses.append("d.user_id = ?")
            params.append(user_id)
        if status:
            clauses.append("d.status = ?")
            params.append(status)
        if media_type:
            clauses.append("d.media_type = ?")
            params.append(media_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM downloads d {where}", params
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                f"""
                SELECT d.*, u.username, u.first_name, u.last_name
                FROM downloads d
                LEFT JOIN users u ON u.user_id = d.user_id
                {where}
                ORDER BY d.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, max(0, offset)],
            ).fetchall()
        return [dict(r) for r in rows], total

    # ------------------------------------------------------------------
    # Dynamic settings
    # ------------------------------------------------------------------

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO settings (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, str(value)),
                )

    def is_maintenance_mode(self) -> bool:
        return self.get_setting("maintenance_mode", "0") == "1"

    def set_maintenance_mode(self, enabled: bool) -> None:
        self.set_setting("maintenance_mode", "1" if enabled else "0")

    # ------------------------------------------------------------------
    # Statistics & analytics
    # ------------------------------------------------------------------

    def get_overview_stats(self) -> dict[str, Any]:
        day_cutoff = _start_of_utc_day_iso(0)
        week_cutoff = _iso_days_ago(7)
        month_cutoff = _iso_days_ago(30)

        with self._lock:
            total_users = int(
                self._conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            )
            blocked_users = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE is_blocked = 1"
                ).fetchone()[0]
            )
            new_daily = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE first_seen_at >= ?", (day_cutoff,)
                ).fetchone()[0]
            )
            new_weekly = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE first_seen_at >= ?",
                    (week_cutoff,),
                ).fetchone()[0]
            )
            new_monthly = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE first_seen_at >= ?",
                    (month_cutoff,),
                ).fetchone()[0]
            )
            active_daily = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE last_seen_at >= ?", (day_cutoff,)
                ).fetchone()[0]
            )
            active_weekly = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE last_seen_at >= ?", (week_cutoff,)
                ).fetchone()[0]
            )
            active_monthly = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM users WHERE last_seen_at >= ?",
                    (month_cutoff,),
                ).fetchone()[0]
            )

            dl_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_links,
                    COALESCE(SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END), 0) AS success_count,
                    COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed_count,
                    COALESCE(SUM(CASE WHEN status = 'blocked' THEN 1 ELSE 0 END), 0) AS blocked_count,
                    COALESCE(SUM(CASE WHEN status = 'unsupported' THEN 1 ELSE 0 END), 0) AS unsupported_count,
                    COALESCE(SUM(CASE WHEN status = 'success' AND media_type = 'video' THEN 1 ELSE 0 END), 0) AS videos,
                    COALESCE(SUM(CASE WHEN status = 'success' AND media_type = 'photos' THEN 1 ELSE 0 END), 0) AS photos,
                    COALESCE(SUM(CASE WHEN status = 'success' THEN photo_count ELSE 0 END), 0) AS total_photo_items,
                    COALESCE(SUM(CASE WHEN status = 'success' THEN file_size ELSE 0 END), 0) AS total_bytes
                FROM downloads
                """
            ).fetchone()

            dl_today = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM downloads WHERE created_at >= ? AND status IN ('success', 'failed')",
                    (day_cutoff,),
                ).fetchone()[0]
            )
            dl_week = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM downloads WHERE created_at >= ? AND status IN ('success', 'failed')",
                    (week_cutoff,),
                ).fetchone()[0]
            )
            dl_month = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM downloads WHERE created_at >= ? AND status IN ('success', 'failed')",
                    (month_cutoff,),
                ).fetchone()[0]
            )

        return {
            "total_users": total_users,
            "blocked_users": blocked_users,
            "new_daily": new_daily,
            "new_weekly": new_weekly,
            "new_monthly": new_monthly,
            "active_daily": active_daily,
            "active_weekly": active_weekly,
            "active_monthly": active_monthly,
            "total_links": int(dl_row["total_links"]),
            "success_count": int(dl_row["success_count"]),
            "failed_count": int(dl_row["failed_count"]),
            "blocked_count": int(dl_row["blocked_count"]),
            "unsupported_count": int(dl_row["unsupported_count"]),
            "videos": int(dl_row["videos"]),
            "photos": int(dl_row["photos"]),
            "total_photo_items": int(dl_row["total_photo_items"]),
            "total_bytes": int(dl_row["total_bytes"]),
            "dl_today": dl_today,
            "dl_week": dl_week,
            "dl_month": dl_month,
            "maintenance_mode": self.is_maintenance_mode(),
        }

    def get_analytics(self, days: int = 7) -> dict[str, Any]:
        days = max(1, min(30, int(days)))
        daily_rows: list[dict[str, Any]] = []
        with self._lock:
            for offset in range(days - 1, -1, -1):
                day_start = _start_of_utc_day_iso(offset)
                day_end = _start_of_utc_day_iso(offset - 1) if offset > 0 else "9999-12-31T23:59:59+00:00"
                label = day_start[:10]
                new_users = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM users WHERE first_seen_at >= ? AND first_seen_at < ?",
                        (day_start, day_end),
                    ).fetchone()[0]
                )
                active_users = int(
                    self._conn.execute(
                        """
                        SELECT COUNT(DISTINCT user_id) FROM downloads
                        WHERE created_at >= ? AND created_at < ?
                        """,
                        (day_start, day_end),
                    ).fetchone()[0]
                )
                row = self._conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END), 0) AS ok,
                        COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS fail,
                        COALESCE(SUM(CASE WHEN status = 'success' AND media_type = 'video' THEN 1 ELSE 0 END), 0) AS videos,
                        COALESCE(SUM(CASE WHEN status = 'success' AND media_type = 'photos' THEN 1 ELSE 0 END), 0) AS photos
                    FROM downloads
                    WHERE created_at >= ? AND created_at < ?
                    """,
                    (day_start, day_end),
                ).fetchone()
                daily_rows.append(
                    {
                        "day": label,
                        "new_users": new_users,
                        "active_users": active_users,
                        "success": int(row["ok"]),
                        "failed": int(row["fail"]),
                        "videos": int(row["videos"]),
                        "photos": int(row["photos"]),
                    }
                )

            top_errors = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT error_code, COUNT(*) AS cnt
                    FROM downloads
                    WHERE status = 'failed' AND error_code != ''
                    GROUP BY error_code
                    ORDER BY cnt DESC
                    LIMIT 5
                    """
                ).fetchall()
            ]
            sources = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT source, COUNT(*) AS cnt
                    FROM downloads
                    WHERE status = 'success' AND source != ''
                    GROUP BY source
                    ORDER BY cnt DESC
                    """
                ).fetchall()
            ]
            top_users = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT user_id, username, first_name, last_name, total_requests, total_success, total_failed
                    FROM users
                    WHERE total_requests > 0
                    ORDER BY total_requests DESC, last_seen_at DESC
                    LIMIT 5
                    """
                ).fetchall()
            ]

        return {
            "daily": daily_rows,
            "top_errors": top_errors,
            "sources": sources,
            "top_users": top_users,
        }

    # ------------------------------------------------------------------
    # CSV export
    # ------------------------------------------------------------------

    def export_users_csv(self) -> bytes:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "user_id",
                "username",
                "first_name",
                "last_name",
                "language_code",
                "is_blocked",
                "block_reason",
                "first_seen_at",
                "last_seen_at",
                "total_requests",
                "total_success",
                "total_failed",
            ]
        )
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM users ORDER BY last_seen_at DESC"
            ).fetchall()
        for r in rows:
            writer.writerow(
                [
                    r["user_id"],
                    r["username"],
                    r["first_name"],
                    r["last_name"],
                    r["language_code"],
                    r["is_blocked"],
                    r["block_reason"],
                    r["first_seen_at"],
                    r["last_seen_at"],
                    r["total_requests"],
                    r["total_success"],
                    r["total_failed"],
                ]
            )
        return buf.getvalue().encode("utf-8")

    def export_links_csv(self) -> bytes:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "id",
                "user_id",
                "username",
                "chat_id",
                "chat_type",
                "url",
                "media_type",
                "status",
                "error_code",
                "file_size",
                "photo_count",
                "source",
                "created_at",
            ]
        )
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT d.*, u.username
                FROM downloads d
                LEFT JOIN users u ON u.user_id = d.user_id
                ORDER BY d.id DESC
                """
            ).fetchall()
        for r in rows:
            writer.writerow(
                [
                    r["id"],
                    r["user_id"],
                    r["username"] or "",
                    r["chat_id"],
                    r["chat_type"],
                    r["url"],
                    r["media_type"],
                    r["status"],
                    r["error_code"],
                    r["file_size"],
                    r["photo_count"],
                    r["source"],
                    r["created_at"],
                ]
            )
        return buf.getvalue().encode("utf-8")

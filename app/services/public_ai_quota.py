"""Persistent sliding-window quota store for public (non-admin) RAG queries."""

from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from pathlib import Path

WINDOW_SECONDS = 24 * 60 * 60
DEVICE_LIMIT = 5
IP_LIMIT = 15
GLOBAL_LIMIT = 200
VISITOR_COOKIE_NAME = "xlb_visitor_id"
VISITOR_COOKIE_MAX_AGE = 365 * 24 * 60 * 60


class PublicAiQuotaStore:
    """SQLite-backed 24h sliding-window quota for unauthenticated AI search."""

    def __init__(
        self,
        path: str | Path,
        *,
        device_limit: int = DEVICE_LIMIT,
        ip_limit: int = IP_LIMIT,
        global_limit: int = GLOBAL_LIMIT,
        window_seconds: int = WINDOW_SECONDS,
        now_fn=None,
    ):
        self.path = Path(path)
        self.device_limit = device_limit
        self.ip_limit = ip_limit
        self.global_limit = global_limit
        self.window_seconds = window_seconds
        self._now = now_fn or time.time
        self._lock = threading.RLock()
        self._ensure_schema()
        self._secret = self._load_or_create_secret()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_quota_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ai_quota_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL,
                        visitor_id TEXT NOT NULL,
                        ip TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ai_quota_ts ON ai_quota_events(ts)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ai_quota_visitor ON ai_quota_events(visitor_id, ts)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ai_quota_ip ON ai_quota_events(ip, ts)"
                )

    def _load_or_create_secret(self) -> bytes:
        with self._lock, closing(self._connect()) as conn:
            with conn:
                row = conn.execute(
                    "SELECT value FROM ai_quota_meta WHERE key = 'cookie_secret'"
                ).fetchone()
                if row and row["value"]:
                    return row["value"].encode("utf-8")
                value = secrets.token_hex(32)
                conn.execute(
                    "INSERT INTO ai_quota_meta(key, value) VALUES('cookie_secret', ?)",
                    (value,),
                )
                return value.encode("utf-8")

    def _sign(self, raw_id: str) -> str:
        sig = hmac.new(self._secret, raw_id.encode("utf-8"), hashlib.sha256).hexdigest()[:24]
        return f"{raw_id}.{sig}"

    def resolve_visitor_id(self, cookie_value: str | None) -> tuple[str, str | None]:
        """Validate signed cookie; return (visitor_id, new_cookie_value_if_created)."""
        if cookie_value and "." in cookie_value:
            raw_id, sig = cookie_value.rsplit(".", 1)
            if 12 <= len(raw_id) <= 64 and all(c in "0123456789abcdef" for c in raw_id):
                expected = hmac.new(
                    self._secret, raw_id.encode("utf-8"), hashlib.sha256
                ).hexdigest()[:24]
                if hmac.compare_digest(sig, expected):
                    return raw_id, None
        raw_id = secrets.token_hex(16)
        return raw_id, self._sign(raw_id)

    def _prune(self, conn: sqlite3.Connection, now: float) -> None:
        cutoff = now - max(self.window_seconds * 2, 48 * 60 * 60)
        conn.execute("DELETE FROM ai_quota_events WHERE ts < ?", (cutoff,))

    def _snapshot(self, conn: sqlite3.Connection, visitor_id: str, ip: str, now: float) -> dict:
        cutoff = now - self.window_seconds
        device_rows = conn.execute(
            "SELECT ts FROM ai_quota_events WHERE visitor_id = ? AND ts >= ? ORDER BY ts ASC",
            (visitor_id, cutoff),
        ).fetchall()
        ip_rows = conn.execute(
            "SELECT ts FROM ai_quota_events WHERE ip = ? AND ts >= ? ORDER BY ts ASC",
            (ip, cutoff),
        ).fetchall()
        global_rows = conn.execute(
            "SELECT ts FROM ai_quota_events WHERE ts >= ? ORDER BY ts ASC",
            (cutoff,),
        ).fetchall()

        device_used = len(device_rows)
        ip_used = len(ip_rows)
        global_used = len(global_rows)

        device_remaining = max(0, self.device_limit - device_used)
        ip_remaining = max(0, self.ip_limit - ip_used)
        global_remaining = max(0, self.global_limit - global_used)

        effective_remaining = min(device_remaining, ip_remaining, global_remaining)
        allowed = effective_remaining > 0

        limit_reason = None
        reset_in_seconds = 0
        if device_used >= self.device_limit:
            limit_reason = "device"
            reset_in_seconds = max(1, int(device_rows[0]["ts"] + self.window_seconds - now))
        elif ip_used >= self.ip_limit:
            limit_reason = "ip"
            reset_in_seconds = max(1, int(ip_rows[0]["ts"] + self.window_seconds - now))
        elif global_used >= self.global_limit:
            limit_reason = "global"
            reset_in_seconds = max(1, int(global_rows[0]["ts"] + self.window_seconds - now))
        elif device_rows:
            reset_in_seconds = max(1, int(device_rows[0]["ts"] + self.window_seconds - now))

        return {
            "allowed": allowed,
            "used": device_used,
            "limit": self.device_limit,
            "remaining": min(device_remaining, ip_remaining, global_remaining),
            "device_remaining": device_remaining,
            "window_hours": int(self.window_seconds // 3600),
            "reset_in_seconds": reset_in_seconds,
            "limit_reason": limit_reason,
            "global_remaining": global_remaining,
        }

    def status(self, visitor_id: str, ip: str) -> dict:
        now = float(self._now())
        with self._lock, closing(self._connect()) as conn:
            with conn:
                self._prune(conn, now)
                return self._snapshot(conn, visitor_id, str(ip or "unknown"), now)

    def consume(self, visitor_id: str, ip: str) -> dict:
        now = float(self._now())
        clean_ip = str(ip or "unknown")
        with self._lock, closing(self._connect()) as conn:
            with conn:
                self._prune(conn, now)
                conn.execute(
                    "INSERT INTO ai_quota_events(ts, visitor_id, ip) VALUES(?, ?, ?)",
                    (now, visitor_id, clean_ip),
                )
                return self._snapshot(conn, visitor_id, clean_ip, now)

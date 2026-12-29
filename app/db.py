"""SQLite persistence layer for settings, recipients, and push logs."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from app.config import TZ

VALID_CHANNELS = ("chat", "notice", "webhook")
DEFAULT_RETENTION_DAYS = 90
DEFAULT_CRON_EXPR = "0 9 * * *"
DEFAULT_DETAIL_LINK_TEXT = "查看各表详情"


@dataclass(frozen=True)
class Settings:
    enabled: bool
    cron_expr: str
    day_start: str
    night_start: str
    channel: str
    updated_at: str
    detail_url: str = ""
    detail_link_text: str = DEFAULT_DETAIL_LINK_TEXT


@dataclass(frozen=True)
class Recipient:
    id: int
    mobile: str
    userid: str
    name: str
    enabled: bool
    created_at: str


@dataclass(frozen=True)
class PushLog:
    id: int
    sent_at: str
    trigger_type: str
    channel: str
    success_count: int
    fail_count: int
    error_message: str


@dataclass(frozen=True)
class DingTalkSettings:
    app_key: str
    app_secret: str
    robot_code: str
    agent_id: int
    updated_at: str
    webhook_url: str = ""
    webhook_secret: str = ""


@dataclass(frozen=True)
class MySQLSettings:
    host: str
    port: int
    database: str
    user: str
    password: str
    table: str
    updated_at: str


def now_str() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


class Database:
    """Thread-safe SQLite store for application state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.init()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def init(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    enabled INTEGER NOT NULL DEFAULT 1,
                    cron_expr TEXT NOT NULL DEFAULT '0 9 * * *',
                    day_start TEXT NOT NULL DEFAULT '08:30',
                    night_start TEXT NOT NULL DEFAULT '20:30',
                    channel TEXT NOT NULL DEFAULT 'chat',
                    detail_url TEXT NOT NULL DEFAULT '',
                    detail_link_text TEXT NOT NULL DEFAULT '查看各表详情',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recipients (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mobile TEXT NOT NULL UNIQUE,
                    userid TEXT NOT NULL,
                    name TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS push_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sent_at TEXT NOT NULL,
                    trigger_type TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    success_count INTEGER NOT NULL,
                    fail_count INTEGER NOT NULL,
                    error_message TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_push_logs_sent_at ON push_logs(sent_at);

                CREATE TABLE IF NOT EXISTS dingtalk_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    app_key TEXT NOT NULL,
                    app_secret TEXT NOT NULL,
                    robot_code TEXT NOT NULL,
                    agent_id INTEGER NOT NULL,
                    webhook_url TEXT NOT NULL DEFAULT '',
                    webhook_secret TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mysql_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL,
                    database TEXT NOT NULL,
                    user TEXT NOT NULL,
                    password TEXT NOT NULL,
                    table_name TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                INSERT OR IGNORE INTO settings (id, enabled, cron_expr, day_start, night_start, channel, detail_url, detail_link_text, updated_at)
                VALUES (1, 1, ?, '08:30', '20:30', 'chat', '', ?, ?)
                """,
                (DEFAULT_CRON_EXPR, DEFAULT_DETAIL_LINK_TEXT, now_str()),
            )
            self._conn.commit()

    def get_settings(self) -> Settings:
        with self._lock:
            row = self._conn.execute("SELECT * FROM settings WHERE id = 1").fetchone()
            return Settings(
                enabled=bool(row["enabled"]),
                cron_expr=str(row["cron_expr"]),
                day_start=str(row["day_start"]),
                night_start=str(row["night_start"]),
                channel=str(row["channel"]),
                detail_url=str(row["detail_url"]),
                detail_link_text=str(row["detail_link_text"]) or DEFAULT_DETAIL_LINK_TEXT,
                updated_at=str(row["updated_at"]),
            )

    def update_settings(
        self,
        *,
        enabled: bool,
        cron_expr: str,
        day_start: str,
        night_start: str,
        channel: str,
        detail_url: str = "",
        detail_link_text: str = DEFAULT_DETAIL_LINK_TEXT,
    ) -> Settings:
        if channel not in VALID_CHANNELS:
            raise ValueError(f"不支持的发送渠道: {channel}")
        link_text = detail_link_text.strip() or DEFAULT_DETAIL_LINK_TEXT
        updated_at = now_str()
        with self._lock:
            self._conn.execute(
                """
                UPDATE settings
                SET enabled = ?, cron_expr = ?, day_start = ?, night_start = ?, channel = ?, detail_url = ?, detail_link_text = ?, updated_at = ?
                WHERE id = 1
                """,
                (int(enabled), cron_expr, day_start, night_start, channel, detail_url, link_text, updated_at),
            )
            self._conn.commit()
        return self.get_settings()

    def list_recipients(self, *, only_enabled: bool = False) -> list[Recipient]:
        sql = "SELECT * FROM recipients"
        if only_enabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id ASC"
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        return [self._row_to_recipient(r) for r in rows]

    def get_recipient(self, recipient_id: int) -> Recipient | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM recipients WHERE id = ?", (recipient_id,)).fetchone()
        return self._row_to_recipient(row) if row else None

    def add_recipient(self, *, mobile: str, userid: str, name: str, enabled: bool = True) -> Recipient:
        created_at = now_str()
        with self._lock:
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO recipients (mobile, userid, name, enabled, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (mobile, userid, name, int(enabled), created_at),
                )
                self._conn.commit()
                rid = int(cur.lastrowid)
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"手机号 {mobile} 已存在") from exc
        return Recipient(id=rid, mobile=mobile, userid=userid, name=name, enabled=enabled, created_at=created_at)

    def update_recipient_enabled(self, recipient_id: int, enabled: bool) -> Recipient | None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE recipients SET enabled = ? WHERE id = ?",
                (int(enabled), recipient_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
        return self.get_recipient(recipient_id)

    def update_recipient_identity(self, recipient_id: int, *, userid: str, name: str) -> Recipient | None:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE recipients SET userid = ?, name = ? WHERE id = ?",
                (userid, name, recipient_id),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
        return self.get_recipient(recipient_id)

    def delete_recipient(self, recipient_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM recipients WHERE id = ?", (recipient_id,))
            self._conn.commit()
            return cur.rowcount > 0

    def add_push_log(
        self,
        *,
        trigger_type: str,
        channel: str,
        success_count: int,
        fail_count: int,
        error_message: str = "",
        sent_at: str | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> PushLog:
        ts = sent_at or now_str()
        cutoff = (datetime.now(TZ) - timedelta(days=retention_days)).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO push_logs (sent_at, trigger_type, channel, success_count, fail_count, error_message)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, trigger_type, channel, success_count, fail_count, error_message),
            )
            self._conn.execute("DELETE FROM push_logs WHERE sent_at < ?", (cutoff,))
            self._conn.commit()
            log_id = int(cur.lastrowid)
        return PushLog(
            id=log_id,
            sent_at=ts,
            trigger_type=trigger_type,
            channel=channel,
            success_count=success_count,
            fail_count=fail_count,
            error_message=error_message,
        )

    def list_push_logs(self, limit: int = 100) -> list[PushLog]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM push_logs ORDER BY sent_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            PushLog(
                id=int(r["id"]),
                sent_at=str(r["sent_at"]),
                trigger_type=str(r["trigger_type"]),
                channel=str(r["channel"]),
                success_count=int(r["success_count"]),
                fail_count=int(r["fail_count"]),
                error_message=str(r["error_message"]),
            )
            for r in rows
        ]

    def get_dingtalk_config(self) -> DingTalkSettings | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM dingtalk_config WHERE id = 1").fetchone()
        if not row:
            return None
        return DingTalkSettings(
            app_key=str(row["app_key"]),
            app_secret=str(row["app_secret"]),
            robot_code=str(row["robot_code"]),
            agent_id=int(row["agent_id"]),
            webhook_url=str(row["webhook_url"]),
            webhook_secret=str(row["webhook_secret"]),
            updated_at=str(row["updated_at"]),
        )

    def save_dingtalk_config(
        self,
        *,
        app_key: str,
        app_secret: str,
        robot_code: str,
        agent_id: int,
        webhook_url: str = "",
        webhook_secret: str = "",
    ) -> DingTalkSettings:
        updated_at = now_str()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO dingtalk_config (id, app_key, app_secret, robot_code, agent_id, webhook_url, webhook_secret, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    app_key = excluded.app_key,
                    app_secret = excluded.app_secret,
                    robot_code = excluded.robot_code,
                    agent_id = excluded.agent_id,
                    webhook_url = excluded.webhook_url,
                    webhook_secret = excluded.webhook_secret,
                    updated_at = excluded.updated_at
                """,
                (app_key, app_secret, robot_code, agent_id, webhook_url, webhook_secret, updated_at),
            )
            self._conn.commit()
        return DingTalkSettings(
            app_key=app_key,
            app_secret=app_secret,
            robot_code=robot_code,
            agent_id=agent_id,
            webhook_url=webhook_url,
            webhook_secret=webhook_secret,
            updated_at=updated_at,
        )

    def get_mysql_config(self) -> MySQLSettings | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM mysql_config WHERE id = 1").fetchone()
        if not row:
            return None
        return MySQLSettings(
            host=str(row["host"]),
            port=int(row["port"]),
            database=str(row["database"]),
            user=str(row["user"]),
            password=str(row["password"]),
            table=str(row["table_name"]),
            updated_at=str(row["updated_at"]),
        )

    def save_mysql_config(
        self,
        *,
        host: str,
        port: int,
        database: str,
        user: str,
        password: str,
        table: str,
    ) -> MySQLSettings:
        updated_at = now_str()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO mysql_config (id, host, port, database, user, password, table_name, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    host = excluded.host,
                    port = excluded.port,
                    database = excluded.database,
                    user = excluded.user,
                    password = excluded.password,
                    table_name = excluded.table_name,
                    updated_at = excluded.updated_at
                """,
                (host, port, database, user, password, table, updated_at),
            )
            self._conn.commit()
        return MySQLSettings(
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            table=table,
            updated_at=updated_at,
        )

    def cleanup_old_logs(self, retention_days: int = DEFAULT_RETENTION_DAYS) -> int:
        cutoff = (datetime.now(TZ) - timedelta(days=retention_days)).strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            cur = self._conn.execute("DELETE FROM push_logs WHERE sent_at < ?", (cutoff,))
            self._conn.commit()
            return cur.rowcount

    @staticmethod
    def _row_to_recipient(row: sqlite3.Row) -> Recipient:
        return Recipient(
            id=int(row["id"]),
            mobile=str(row["mobile"]),
            userid=str(row["userid"]),
            name=str(row["name"]),
            enabled=bool(row["enabled"]),
            created_at=str(row["created_at"]),
        )

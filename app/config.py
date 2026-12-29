"""Shared configuration types and runtime data directory helper."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class DingTalkConfig:
    app_key: str
    app_secret: str
    robot_code: str
    agent_id: int
    webhook_url: str = ""
    webhook_secret: str = ""


@dataclass(frozen=True)
class MySQLConfig:
    host: str
    port: int
    database: str
    user: str
    password: str
    table: str


def get_data_dir() -> Path:
    """Return persistent SQLite data directory (overridable via APP_DATA_DIR)."""
    return Path(os.environ.get("APP_DATA_DIR", "data"))

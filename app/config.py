"""Configuration loading for iot-meter-notifier."""

from __future__ import annotations

import os
import tomllib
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


@dataclass(frozen=True)
class MySQLConfig:
    host: str
    port: int
    database: str
    user: str
    password: str
    table: str


@dataclass(frozen=True)
class WebConfig:
    password: str = ""

    @property
    def auth_enabled(self) -> bool:
        return bool(self.password)


@dataclass(frozen=True)
class AppConfig:
    dingtalk: DingTalkConfig
    mysql: MySQLConfig
    web: WebConfig
    config_path: Path
    data_dir: Path


def load_config(path: Path | None = None) -> AppConfig:
    """Load application configuration from config.toml."""
    config_path = path or Path(os.environ.get("APP_CONFIG_PATH", "config.toml"))
    data_dir = Path(os.environ.get("APP_DATA_DIR", "data"))

    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    dt = raw.get("dingtalk") or {}
    my = raw["mysql"]
    web = raw.get("web") or {}

    raw_agent_id = dt.get("agent_id", 0)
    return AppConfig(
        dingtalk=DingTalkConfig(
            app_key=str(dt.get("app_key", "")).strip(),
            app_secret=str(dt.get("app_secret", "")).strip(),
            robot_code=str(dt.get("robot_code", "")).strip(),
            agent_id=int(raw_agent_id) if str(raw_agent_id).strip() else 0,
        ),
        mysql=MySQLConfig(
            host=str(my["host"]).strip(),
            port=int(my["port"]),
            database=str(my["database"]).strip(),
            user=str(my["user"]).strip(),
            password=str(my["password"]),
            table=str(my["table"]).strip(),
        ),
        web=WebConfig(password=str(web.get("password", "")).strip()),
        config_path=config_path,
        data_dir=data_dir,
    )

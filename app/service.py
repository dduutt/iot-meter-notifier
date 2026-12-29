"""Push execution orchestrator combining MySQL query, rendering, DingTalk send, and log persistence."""

from __future__ import annotations

import logging
import threading
from datetime import datetime

from app.config import MySQLConfig
from app.db import Database, PushLog
from app.dingtalk import DingTalkClient, DingTalkError
from app.meter import build_report, calc_shift_window, fetch_readings, render_markdown

logger = logging.getLogger(__name__)


class PushService:
    """Runs a complete meter-report push cycle and records the summary log."""

    def __init__(self, db: Database, dingtalk: DingTalkClient) -> None:
        self.db = db
        self.dingtalk = dingtalk
        self._lock = threading.Lock()

    def run_push(self, trigger_type: str, *, now: datetime | None = None) -> PushLog:
        with self._lock:
            settings = self.db.get_settings()
            is_webhook = settings.channel == "webhook"
            recipients = [] if is_webhook else self.db.list_recipients(only_enabled=True)
            if not is_webhook and not recipients:
                logger.warning("Push skipped (%s): no enabled recipients.", trigger_type)
                return self.db.add_push_log(
                    trigger_type=trigger_type,
                    channel=settings.channel,
                    success_count=0,
                    fail_count=0,
                    error_message="未配置或未启用任何接收人",
                )

            target_count = 1 if is_webhook else len(recipients)
            mysql_saved = self.db.get_mysql_config()
            if mysql_saved is None:
                logger.warning("Push skipped (%s): MySQL config missing.", trigger_type)
                return self.db.add_push_log(
                    trigger_type=trigger_type,
                    channel=settings.channel,
                    success_count=0,
                    fail_count=target_count,
                    error_message="请先在后台配置 MySQL 连接",
                )

            mysql_cfg = MySQLConfig(
                host=mysql_saved.host,
                port=mysql_saved.port,
                database=mysql_saved.database,
                user=mysql_saved.user,
                password=mysql_saved.password,
                table=mysql_saved.table,
            )

            try:
                period = calc_shift_window(now, settings.day_start, settings.night_start)
                meters, readings = fetch_readings(mysql_cfg, period)
                report = build_report(period, meters, readings)
                title, body = render_markdown(
                    report,
                    detail_url=settings.detail_url,
                    detail_link_text=settings.detail_link_text,
                )
            except Exception as exc:
                logger.exception("Push failed during MySQL query/build (%s)", trigger_type)
                return self.db.add_push_log(
                    trigger_type=trigger_type,
                    channel=settings.channel,
                    success_count=0,
                    fail_count=target_count,
                    error_message=f"查询电表数据失败: {exc}",
                )

            try:
                if is_webhook:
                    result = self.dingtalk.send_webhook_markdown(title, body)
                else:
                    user_ids = [r.userid for r in recipients]
                    result = self.dingtalk.send_markdown(settings.channel, user_ids, title, body)
            except DingTalkError as exc:
                logger.error("Push failed during DingTalk send (%s): %s", trigger_type, exc)
                return self.db.add_push_log(
                    trigger_type=trigger_type,
                    channel=settings.channel,
                    success_count=0,
                    fail_count=target_count,
                    error_message=str(exc),
                )
            except Exception as exc:
                logger.exception("Unexpected error during DingTalk send (%s)", trigger_type)
                return self.db.add_push_log(
                    trigger_type=trigger_type,
                    channel=settings.channel,
                    success_count=0,
                    fail_count=target_count,
                    error_message=f"钉钉推送异常: {exc}",
                )

            return self.db.add_push_log(
                trigger_type=trigger_type,
                channel=settings.channel,
                success_count=result.success_count,
                fail_count=result.fail_count,
                error_message=result.error_message,
            )

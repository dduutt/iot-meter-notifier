"""APScheduler wrapper bound explicitly to Asia/Shanghai."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import TZ
from app.db import Settings

logger = logging.getLogger(__name__)

JOB_ID = "daily_meter_push"
_UNIX_DOW = {
    "0": "sun",
    "1": "mon",
    "2": "tue",
    "3": "wed",
    "4": "thu",
    "5": "fri",
    "6": "sat",
    "7": "sun",
}


def _normalize_unix_dow(field: str) -> str:
    """Convert standard Unix crontab weekday numbers (0/7=Sun, 1=Mon..6=Sat) to names for APScheduler 3.x."""
    out: list[str] = []
    for part in field.split(","):
        if "/" in part:
            base, step = part.split("/", 1)
        else:
            base, step = part, None
        if base != "*":
            base = re.sub(r"\b([0-7])\b", lambda m: _UNIX_DOW[m.group(1)], base)
        out.append(f"{base}/{step}" if step is not None else base)
    return ",".join(out)


def parse_cron_trigger(expr: str) -> CronTrigger:
    """Validate and build a standard 5-field Unix crontab trigger bound to Asia/Shanghai."""
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Cron 表达式必须为 5 段（分 时 日 月 星期），例如：0 9 * * *，当前值：{expr}")
    minute, hour, day, month, dow = parts
    normalized = f"{minute} {hour} {day} {month} {_normalize_unix_dow(dow)}"
    try:
        return CronTrigger.from_crontab(normalized, timezone=TZ)
    except ValueError as exc:
        raise ValueError(f"无效的 Cron 表达式：{exc}") from exc


def preview_cron_runs(
    expr: str,
    *,
    count: int = 5,
    now: datetime | None = None,
) -> list[str]:
    """Return the next ``count`` scheduled execution times using APScheduler's native trigger."""
    trigger = parse_cron_trigger(expr)
    ref = now.astimezone(TZ) if (now and now.tzinfo) else (now.replace(tzinfo=TZ) if now else datetime.now(TZ))
    runs: list[str] = []
    prev: datetime | None = None
    for _ in range(max(1, count)):
        nxt = trigger.get_next_fire_time(prev, ref)
        if nxt is None:
            break
        nxt_local = nxt.astimezone(TZ)
        runs.append(nxt_local.strftime("%Y-%m-%d %H:%M:%S"))
        prev = nxt_local
        ref = nxt_local + timedelta(seconds=1)
    return runs


class SchedulerManager:
    """Manages a single crontab-scheduled push job with live rescheduling."""

    def __init__(self, job_func: Callable[[], None]) -> None:
        self._job_func = job_func
        self._scheduler = BackgroundScheduler(timezone=TZ)
        self._started = False

    def start(self, settings: Settings) -> None:
        if not self._started:
            self._scheduler.start()
            self._started = True
        self.apply_settings(settings)

    def shutdown(self) -> None:
        if self._started:
            self._scheduler.shutdown(wait=False)
            self._started = False

    def apply_settings(self, settings: Settings) -> None:
        if not self._started:
            return
        if not settings.enabled:
            if self._scheduler.get_job(JOB_ID) is not None:
                self._scheduler.remove_job(JOB_ID)
                logger.info("Scheduled push disabled.")
            return

        trigger = parse_cron_trigger(settings.cron_expr)
        self._scheduler.add_job(
            self._job_func,
            trigger=trigger,
            id=JOB_ID,
            replace_existing=True,
            coalesce=True,
            misfire_grace_time=300,
            max_instances=1,
        )
        logger.info("Scheduled push updated to cron '%s' (%s).", settings.cron_expr.strip(), TZ.key)

    def get_next_run_time(self) -> str | None:
        if not self._started:
            return None
        job = self._scheduler.get_job(JOB_ID)
        if not job or not job.next_run_time:
            return None
        return job.next_run_time.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")

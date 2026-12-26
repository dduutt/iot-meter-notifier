"""MySQL read-only meter query, shift consumption calculation, and Markdown rendering."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal

import pymysql

from app.config import TZ, MySQLConfig

_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_TABLE_RE = re.compile(r"^[A-Za-z0-9_]+$")
MAX_ANOMALY_NAMES = 10

UsageStatus = Literal["ok", "missing", "negative"]


@dataclass(frozen=True)
class ShiftPeriod:
    report_date: str
    t1: datetime  # yesterday day_start
    t2: datetime  # yesterday night_start
    t3: datetime  # today day_start


@dataclass(frozen=True)
class UsageValue:
    value: int | None
    status: UsageStatus

    def format(self) -> str:
        if self.status == "missing":
            return "缺失"
        if self.status == "negative":
            return f"异常({self.value})"
        return str(self.value)


@dataclass(frozen=True)
class MeterUsage:
    meter_no: str
    meter_name: str
    day: UsageValue
    night: UsageValue
    total: UsageValue
    v1: int | None = None
    v2: int | None = None
    v3: int | None = None

    @property
    def is_normal(self) -> bool:
        return self.day.status == "ok" and self.night.status == "ok"


@dataclass(frozen=True)
class MeterReport:
    period: ShiftPeriod
    meters: list[MeterUsage]
    day_total: int | None
    day_ok_count: int
    night_total: int | None
    night_ok_count: int
    grand_total: int | None
    full_ok_count: int
    has_issues: bool


def parse_hhmm(value: str, label: str = "时间") -> time:
    s = value.strip()
    if not _TIME_RE.match(s):
        raise ValueError(f"{label}格式错误（应为 HH:MM）：{value}")
    hour, minute = s.split(":")
    return time(int(hour), int(minute))


def validate_shift_times(day_start: str, night_start: str) -> None:
    ds = parse_hhmm(day_start, "白班开始时间")
    ns = parse_hhmm(night_start, "夜班开始时间")
    if ds >= ns:
        raise ValueError("白班开始时间必须早于夜班开始时间")


def calc_shift_window(now: datetime | None, day_start: str, night_start: str) -> ShiftPeriod:
    """Calculate the three exact boundary timestamps (naive Asia/Shanghai datetimes)."""
    current = now.astimezone(TZ) if (now and now.tzinfo) else (now or datetime.now(TZ))
    ds = parse_hhmm(day_start, "白班开始时间")
    ns = parse_hhmm(night_start, "夜班开始时间")
    if ds >= ns:
        raise ValueError("白班开始时间必须早于夜班开始时间")

    today = current.date()
    yesterday = today - timedelta(days=1)
    t1 = datetime.combine(yesterday, ds)
    t2 = datetime.combine(yesterday, ns)
    t3 = datetime.combine(today, ds)
    return ShiftPeriod(report_date=today.strftime("%Y-%m-%d"), t1=t1, t2=t2, t3=t3)


def _calc_diff(start: int | None, end: int | None) -> UsageValue:
    if start is None or end is None:
        return UsageValue(value=None, status="missing")
    diff = end - start
    if diff < 0:
        return UsageValue(value=diff, status="negative")
    return UsageValue(value=diff, status="ok")


def build_report(
    period: ShiftPeriod,
    meters: list[tuple[str, str]],
    readings: dict[tuple[str, datetime], int],
) -> MeterReport:
    """Compute day/night/24h usage per meter using strict exact timestamp matches."""
    usages: list[MeterUsage] = []
    day_sum = 0
    day_ok = 0
    night_sum = 0
    night_ok = 0
    grand_sum = 0
    full_ok = 0
    has_issues = len(meters) == 0

    for meter_no, meter_name in meters:
        v1 = readings.get((meter_no, period.t1))
        v2 = readings.get((meter_no, period.t2))
        v3 = readings.get((meter_no, period.t3))

        day = _calc_diff(v1, v2)
        night = _calc_diff(v2, v3)

        valid_shifts = [s.value for s in (day, night) if s.status == "ok" and s.value is not None]
        if valid_shifts:
            total = UsageValue(value=sum(valid_shifts), status="ok")
        else:
            total = UsageValue(value=None, status="missing")

        if day.status == "ok":
            day_sum += day.value  # type: ignore[operator]
            day_ok += 1
        else:
            has_issues = True

        if night.status == "ok":
            night_sum += night.value  # type: ignore[operator]
            night_ok += 1
        else:
            has_issues = True

        if day.status == "ok" and night.status == "ok":
            full_ok += 1

        usages.append(
            MeterUsage(
                meter_no=meter_no,
                meter_name=meter_name or meter_no,
                day=day,
                night=night,
                total=total,
                v1=v1,
                v2=v2,
                v3=v3,
            )
        )

    grand_sum = day_sum + night_sum
    return MeterReport(
        period=period,
        meters=usages,
        day_total=day_sum if day_ok > 0 else None,
        day_ok_count=day_ok,
        night_total=night_sum if night_ok > 0 else None,
        night_ok_count=night_ok,
        grand_total=grand_sum if (day_ok + night_ok) > 0 else None,
        full_ok_count=full_ok,
        has_issues=has_issues,
    )


def validate_table_name(table: str) -> str:
    cleaned = table.strip()
    if not cleaned or not _TABLE_RE.match(cleaned):
        raise ValueError(f"非法表名：{table}")
    return cleaned


def test_mysql_connection(mysql_cfg: MySQLConfig) -> int:
    """Verify MySQL connectivity and table access using a read-only COUNT query."""
    table = validate_table_name(mysql_cfg.table)
    conn = pymysql.connect(
        host=mysql_cfg.host,
        port=mysql_cfg.port,
        user=mysql_cfg.user,
        password=mysql_cfg.password,
        database=mysql_cfg.database,
        connect_timeout=10,
        read_timeout=10,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) AS cnt FROM `{table}`")
            return int(cur.fetchone()["cnt"])
    finally:
        conn.close()


def fetch_readings(
    mysql_cfg: MySQLConfig,
    period: ShiftPeriod,
) -> tuple[list[tuple[str, str]], dict[tuple[str, datetime], int]]:
    """Read all meters and exact boundary readings from MySQL."""
    table = validate_table_name(mysql_cfg.table)

    conn = pymysql.connect(
        host=mysql_cfg.host,
        port=mysql_cfg.port,
        user=mysql_cfg.user,
        password=mysql_cfg.password,
        database=mysql_cfg.database,
        connect_timeout=10,
        read_timeout=10,
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )
    table = mysql_cfg.table
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT meter_no, MAX(meter_name) AS meter_name FROM `{table}` "
                "GROUP BY meter_no ORDER BY meter_no ASC"
            )
            meter_rows = cur.fetchall()
            meters = [(str(r["meter_no"]), str(r["meter_name"])) for r in meter_rows]

            cur.execute(
                f"SELECT meter_no, read_time, read_value FROM `{table}` "
                "WHERE read_time IN (%s, %s, %s)",
                (period.t1, period.t2, period.t3),
            )
            readings: dict[tuple[str, datetime], int] = {}
            for r in cur.fetchall():
                rt = r["read_time"]
                if isinstance(rt, datetime) and rt.tzinfo is not None:
                    rt = rt.replace(tzinfo=None)
                readings[(str(r["meter_no"]), rt)] = int(r["read_value"])
            return meters, readings
    finally:
        conn.close()


def _fmt_shift_summary(value: int | None, ok_count: int, total_count: int) -> str:
    abnormal_count = total_count - ok_count
    val_str = "缺失" if value is None else f"{value} kWh"
    return f"{val_str}（正常 {ok_count} / 异常 {abnormal_count}）"


def _fmt_name_list(names: list[str], *, limit: int = MAX_ANOMALY_NAMES) -> str:
    if len(names) <= limit:
        return "、".join(names)
    return f"{'、'.join(names[:limit])} 等 {len(names)} 块"


def _format_anomaly_lines(report: MeterReport) -> list[str]:
    groups = [
        ("白班数据缺失", [m.meter_name for m in report.meters if m.day.status == "missing"]),
        ("白班读数异常", [m.meter_name for m in report.meters if m.day.status == "negative"]),
        ("夜班数据缺失", [m.meter_name for m in report.meters if m.night.status == "missing"]),
        ("夜班读数异常", [m.meter_name for m in report.meters if m.night.status == "negative"]),
    ]
    return [f"- {label}：{_fmt_name_list(names)}" for label, names in groups if names]


def render_markdown(
    report: MeterReport,
    *,
    detail_url: str = "",
    detail_link_text: str = "查看各表详情",
) -> tuple[str, str]:
    """Render concise summary report into DingTalk-safe Markdown with optional external detail link."""
    p = report.period
    title = f"电耗日报 {p.report_date}"
    total_count = len(report.meters)
    grand_str = "缺失" if report.grand_total is None else f"{report.grand_total} kWh"

    lines = [
        f"### 电耗日报 · {p.report_date}",
        "",
        f"**总耗电：{grand_str}**",
        "",
        f"- 统计周期：{p.t1.strftime('%m-%d %H:%M')} ～ {p.t3.strftime('%m-%d %H:%M')}",
        f"- 白班：{_fmt_shift_summary(report.day_total, report.day_ok_count, total_count)}",
        f"- 夜班：{_fmt_shift_summary(report.night_total, report.night_ok_count, total_count)}",
    ]

    if not report.meters:
        lines.extend(["", "- 暂无电表数据"])
    else:
        anomaly_lines = _format_anomaly_lines(report)
        if anomaly_lines:
            lines.extend(["", "**异常说明**（未纳入合计）", "", *anomaly_lines])

    cleaned_url = detail_url.strip()
    if cleaned_url:
        target = cleaned_url.replace("{date}", p.report_date)
        link_text = detail_link_text.strip() or "查看各表详情"
        lines.extend(["", f"[{link_text}]({target})"])

    return title, "\n".join(lines)

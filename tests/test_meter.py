from datetime import datetime

import pytest

from app.config import TZ
from app.meter import (
    build_report,
    calc_shift_window,
    render_markdown,
    validate_shift_times,
)
from app.scheduler import parse_cron_trigger, preview_cron_runs


def test_calc_shift_window_exact_boundaries():
    now = datetime(2026, 12, 25, 9, 0, 0)
    period = calc_shift_window(now, "08:30", "20:30")
    assert period.report_date == "2026-12-25"
    assert period.t1 == datetime(2026, 12, 24, 8, 30)
    assert period.t2 == datetime(2026, 12, 24, 20, 30)
    assert period.t3 == datetime(2026, 12, 25, 8, 30)


def test_validate_shift_and_cron_expr():
    validate_shift_times("08:30", "20:30")
    with pytest.raises(ValueError):
        validate_shift_times("20:30", "08:30")
    with pytest.raises(ValueError):
        validate_shift_times("25:00", "20:30")

    t1 = parse_cron_trigger("0 9 * * *")
    assert t1 is not None
    t2 = parse_cron_trigger("30 8 * * 1-5")
    assert t2 is not None
    with pytest.raises(ValueError):
        parse_cron_trigger("0 0 9 * * *")  # 6 fields rejected
    with pytest.raises(ValueError):
        parse_cron_trigger("99 9 * * *")  # invalid minute

    # 2026-12-26 is Saturday; next 5 weekday 09:00 runs skip Sat/Sun
    runs = preview_cron_runs("0 9 * * 1-5", count=5, now=datetime(2026, 12, 26, 10, 0, tzinfo=TZ))
    assert runs == [
        "2026-12-28 09:00:00",
        "2026-12-29 09:00:00",
        "2026-12-30 09:00:00",
        "2026-12-31 09:00:00",
        "2027-01-01 09:00:00",
    ]


def test_render_summary_with_grouped_anomalies_and_detail_url():
    period = calc_shift_window(datetime(2026, 12, 26, 9, 0), "08:30", "20:30")
    meters = [
        ("DB_1", "电表_冷冲冲床01"),
        ("DB_2", "电表_抛丸01"),
        ("DB_3", "电表_生计办公室01"),
        ("DB_4", "电表_打包机01"),
    ]
    readings = {
        # Normal: day 120, night 45
        ("DB_1", period.t1): 1000,
        ("DB_1", period.t2): 1120,
        ("DB_1", period.t3): 1165,
        # Missing t2 (nearby 20:00 ignored): day missing, night missing
        ("DB_2", period.t1): 500,
        ("DB_2", datetime(2026, 12, 25, 20, 0)): 550,
        ("DB_2", period.t3): 600,
        # Missing t1: day missing, night 12
        ("DB_3", period.t2): 43806,
        ("DB_3", period.t3): 43818,
        # Negative diff in night shift: day 50, night negative
        ("DB_4", period.t1): 200,
        ("DB_4", period.t2): 250,
        ("DB_4", period.t3): 10,
    }

    report = build_report(period, meters, readings)
    assert report.day_total == 170
    assert report.night_total == 57
    assert report.grand_total == 227

    title, md = render_markdown(report, detail_url="https://other-system/report?date={date}")
    assert title == "电耗日报 2026-12-26"
    assert "### 电耗日报 · 2026-12-26" in md
    assert "**总耗电：227 kWh**" in md
    assert "- 统计周期：12-25 08:30 ～ 12-26 08:30" in md
    assert "- 白班：170 kWh（正常 2 / 异常 2）" in md
    assert "- 夜班：57 kWh（正常 2 / 异常 2）" in md
    assert "**异常说明**（未纳入合计）" in md
    assert "- 白班数据缺失：电表_抛丸01、电表_生计办公室01" in md
    assert "- 夜班数据缺失：电表_抛丸01" in md
    assert "- 夜班读数异常：电表_打包机01" in md
    assert "[查看各表详情](https://other-system/report?date=2026-12-26)" in md
    # Summary only: no per-meter consumption/reading detail lines
    assert "电表_冷冲冲床01" not in md

    # Custom link text and blank fallback
    _, md_custom = render_markdown(
        report,
        detail_url="https://other-system/report",
        detail_link_text="进入能耗看板",
    )
    assert "[进入能耗看板](https://other-system/report)" in md_custom
    _, md_fallback = render_markdown(
        report,
        detail_url="https://other-system/report",
        detail_link_text="   ",
    )
    assert "[查看各表详情](https://other-system/report)" in md_fallback


def test_render_summary_all_ok_and_no_url():
    period = calc_shift_window(datetime(2026, 12, 26, 9, 0), "08:30", "20:30")
    meters = [("DB_1", "电表_冷冲冲床01")]
    readings = {
        ("DB_1", period.t1): 10,
        ("DB_1", period.t2): 35,
        ("DB_1", period.t3): 50,
    }
    report = build_report(period, meters, readings)
    _, md = render_markdown(report, detail_url="")
    assert "**总耗电：40 kWh**" in md
    assert "异常说明" not in md
    assert "查看各表详情" not in md


def test_render_summary_collapses_more_than_10_anomalies():
    period = calc_shift_window(datetime(2026, 12, 26, 9, 0), "08:30", "20:30")
    meters = [(f"DB_{i:03d}", f"电表_{i:03d}") for i in range(1, 16)]
    report = build_report(period, meters, {})
    _, md = render_markdown(report)
    assert "- 白班数据缺失：电表_001、电表_002、" in md
    assert "等 15 块" in md

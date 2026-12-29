from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.db import Database
from app.dingtalk import DingTalkError, SendResult
from app.main import create_app


def test_db_log_retention_cleanup(tmp_path: Path):
    db = Database(tmp_path / "app.db")
    db.add_push_log(
        trigger_type="scheduled",
        channel="chat",
        success_count=1,
        fail_count=0,
        sent_at="2020-01-01 09:00:00",
    )
    db.add_push_log(trigger_type="manual", channel="chat", success_count=2, fail_count=0)
    logs = db.list_push_logs()
    assert len(logs) == 1
    assert logs[0].success_count == 2
    db.close()


def test_api_recipients_settings_and_push(tmp_path: Path, monkeypatch):
    db = Database(tmp_path / "data" / "app.db")
    dt = MagicMock()
    dt.lookup_user_by_mobile.return_value = ("u-1", "李四")
    dt.send_markdown.return_value = SendResult(success_count=1, fail_count=0)

    monkeypatch.setattr(
        "app.service.fetch_readings",
        lambda _cfg, period: (
            [("DB_1", "一号表")],
            {("DB_1", period.t1): 100, ("DB_1", period.t2): 150, ("DB_1", period.t3): 190},
        ),
    )

    app = create_app(db=db, dingtalk=dt, start_scheduler=False)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200

        r_add = client.post("/api/recipients", json={"mobile": "13800138000"})
        assert r_add.status_code == 200
        rec = r_add.json()
        assert rec["name"] == "李四"
        assert rec["userid"] == "u-1"

        # Duplicate blocked
        assert client.post("/api/recipients", json={"mobile": "13800138000"}).status_code == 400

        # Lookup failure rejected
        dt.lookup_user_by_mobile.side_effect = DingTalkError("缺少 qyapi_get_member 权限")
        r_fail = client.post("/api/recipients", json={"mobile": "13900139000"})
        assert r_fail.status_code == 400
        assert "qyapi_get_member" in r_fail.json()["detail"]

        # Push fails cleanly when MySQL not yet configured
        r_no_mysql = client.post("/api/push/test")
        assert r_no_mysql.status_code == 200
        assert "MySQL" in r_no_mysql.json()["error_message"]

        # Configure MySQL via API
        r_my = client.put(
            "/api/mysql",
            json={
                "host": "127.0.0.1",
                "port": 3306,
                "database": "demo",
                "user": "reader",
                "password": "db-password-4321",
                "table": "iot_meter_reading",
            },
        )
        assert r_my.status_code == 200
        assert r_my.json()["configured"] is True

        # Preview valid and invalid cron expressions
        r_prev = client.post("/api/cron/preview", json={"cron_expr": "0 9 * * 1-5", "count": 5})
        assert r_prev.status_code == 200
        assert len(r_prev.json()["next_runs"]) == 5
        assert client.post("/api/cron/preview", json={"cron_expr": "bad"}).status_code == 400

        # Reject invalid cron expression and invalid detail_url scheme
        assert (
            client.put(
                "/api/settings",
                json={
                    "enabled": True,
                    "cron_expr": "bad cron",
                    "day_start": "08:30",
                    "night_start": "20:30",
                    "channel": "notice",
                    "detail_url": "",
                },
            ).status_code
            == 400
        )
        assert (
            client.put(
                "/api/settings",
                json={
                    "enabled": True,
                    "cron_expr": "15 9 * * 1-5",
                    "day_start": "08:30",
                    "night_start": "20:30",
                    "channel": "notice",
                    "detail_url": "javascript:alert(1)",
                },
            ).status_code
            == 400
        )

        # Update settings with cron_expr, detail_url and custom link text
        r_set = client.put(
            "/api/settings",
            json={
                "enabled": True,
                "cron_expr": "15 9 * * 1-5",
                "day_start": "08:30",
                "night_start": "20:30",
                "channel": "notice",
                "detail_url": "https://other.local/report?date={date}",
                "detail_link_text": "打开电表看板",
            },
        )
        assert r_set.status_code == 200
        assert r_set.json()["settings"]["cron_expr"] == "15 9 * * 1-5"
        assert r_set.json()["settings"]["channel"] == "notice"
        assert r_set.json()["settings"]["detail_url"] == "https://other.local/report?date={date}"
        assert r_set.json()["settings"]["detail_link_text"] == "打开电表看板"

        # Manual test push forwards rendered link
        r_push = client.post("/api/push/test")
        assert r_push.status_code == 200
        assert r_push.json()["success_count"] == 1
        assert r_push.json()["channel"] == "notice"
        sent_body = dt.send_markdown.call_args.args[3]
        assert "[打开电表看板](https://other.local/report?date=" in sent_body

        logs = client.get("/api/logs").json()
        assert len(logs) == 2
        assert logs[0]["trigger_type"] == "manual"
    db.close()


def test_api_mysql_config_mask_validation_and_test(tmp_path: Path, monkeypatch):
    db = Database(tmp_path / "data" / "app.db")
    dt = MagicMock()
    monkeypatch.setattr("app.main.test_mysql_connection", lambda _cfg: 42)
    app = create_app(db=db, dingtalk=dt, start_scheduler=False)

    with TestClient(app) as client:
        # Initially unconfigured
        empty = client.get("/api/mysql").json()
        assert empty["configured"] is False
        assert empty["has_password"] is False
        assert "password" not in empty
        assert client.post("/api/mysql/test").status_code == 400

        # First save requires password; invalid port/table rejected
        base = {"host": "127.0.0.1", "port": 3306, "database": "d", "user": "u", "password": "pw", "table": "t"}
        assert client.put("/api/mysql", json={**base, "password": ""}).status_code == 400
        assert client.put("/api/mysql", json={**base, "port": 70000}).status_code == 400
        assert client.put("/api/mysql", json={**base, "table": "bad;drop"}).status_code == 400

        # Save initial credentials
        r_init = client.put("/api/mysql", json={**base, "password": "secret-mysql-1234"})
        assert r_init.status_code == 200
        view = r_init.json()
        assert view["configured"] is True
        assert view["password_masked"] == "****1234"
        assert "password" not in view

        # Update leaving password blank keeps existing password
        r_upd = client.put("/api/mysql", json={**base, "host": "10.0.0.2", "password": ""})
        assert r_upd.status_code == 200
        assert r_upd.json()["host"] == "10.0.0.2"
        assert r_upd.json()["password_masked"] == "****1234"
        saved = db.get_mysql_config()
        assert saved is not None
        assert saved.password == "secret-mysql-1234"

        # Test connection endpoint
        r_test = client.post("/api/mysql/test")
        assert r_test.status_code == 200
        assert r_test.json()["row_count"] == 42
    db.close()


def test_api_dingtalk_config_mask_update_and_test(tmp_path: Path):
    db = Database(tmp_path / "data" / "app.db")
    dt = MagicMock()
    dt.get_token.return_value = "tok-ok"
    app = create_app(db=db, dingtalk=dt, start_scheduler=False)

    with TestClient(app) as client:
        # Initially unconfigured
        empty = client.get("/api/dingtalk").json()
        assert empty["configured"] is False
        assert empty["has_app_secret"] is False
        assert "app_secret" not in empty

        # First save requires app_secret
        assert (
            client.put(
                "/api/dingtalk",
                json={"app_key": "k", "app_secret": "", "robot_code": "r", "agent_id": 111},
            ).status_code
            == 400
        )

        # Save initial credentials
        r_init = client.put(
            "/api/dingtalk",
            json={
                "app_key": "init-key",
                "app_secret": "super-secret-9876",
                "robot_code": "r1",
                "agent_id": 111,
            },
        )
        assert r_init.status_code == 200
        view = r_init.json()
        assert view["configured"] is True
        assert view["app_key"] == "init-key"
        assert view["app_secret_masked"] == "****9876"
        assert "app_secret" not in view

        # Update leaving app_secret blank keeps existing secret
        r_upd = client.put(
            "/api/dingtalk",
            json={
                "app_key": "new-key",
                "app_secret": "",
                "robot_code": "new-robot",
                "agent_id": 222,
            },
        )
        assert r_upd.status_code == 200
        data = r_upd.json()
        assert data["configured"] is True
        assert data["app_key"] == "new-key"
        assert data["app_secret_masked"] == "****9876"
        saved = db.get_dingtalk_config()
        assert saved is not None
        assert saved.app_secret == "super-secret-9876"
        assert dt.update_config.call_count == 2

        # Invalid agent_id rejected
        assert (
            client.put(
                "/api/dingtalk",
                json={"app_key": "k", "app_secret": "s", "robot_code": "r", "agent_id": 0},
            ).status_code
            == 400
        )

        # Test token endpoint
        r_test = client.post("/api/dingtalk/test")
        assert r_test.status_code == 200
        assert r_test.json()["ok"] is True
        dt.get_token.assert_called_with(force_refresh=True)
    db.close()


def test_api_webhook_only_config_and_push_without_recipients(tmp_path: Path, monkeypatch):
    db = Database(tmp_path / "data" / "app.db")
    dt = MagicMock()
    dt.send_webhook_markdown.return_value = SendResult(success_count=1, fail_count=0)
    monkeypatch.setattr(
        "app.service.fetch_readings",
        lambda _cfg, period: (
            [("DB_1", "一号表")],
            {("DB_1", period.t1): 100, ("DB_1", period.t2): 150, ("DB_1", period.t3): 190},
        ),
    )

    app = create_app(db=db, dingtalk=dt, start_scheduler=False)
    with TestClient(app) as client:
        # Invalid webhook URL rejected
        assert (
            client.put(
                "/api/dingtalk",
                json={"webhook_url": "ftp://invalid"},
            ).status_code
            == 400
        )
        # Webhook-only config succeeds without app credentials
        r_wh = client.put(
            "/api/dingtalk",
            json={
                "webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=abc",
                "webhook_secret": "SEC-12345678",
            },
        )
        assert r_wh.status_code == 200
        assert r_wh.json()["webhook_secret_masked"] == "****5678"
        assert "webhook_secret" not in r_wh.json()

        # Blank webhook_secret preserves existing secret
        r_wh2 = client.put(
            "/api/dingtalk",
            json={"webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=def", "webhook_secret": ""},
        )
        assert r_wh2.status_code == 200
        assert db.get_dingtalk_config().webhook_secret == "SEC-12345678"

        # Configure MySQL & switch channel to webhook (no recipients added!)
        assert (
            client.put(
                "/api/mysql",
                json={
                    "host": "127.0.0.1",
                    "port": 3306,
                    "database": "demo",
                    "user": "reader",
                    "password": "pw",
                    "table": "iot_meter_reading",
                },
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/settings",
                json={
                    "enabled": True,
                    "cron_expr": "0 9 * * *",
                    "day_start": "08:30",
                    "night_start": "20:30",
                    "channel": "webhook",
                },
            ).status_code
            == 200
        )

        # Manual push works with zero recipients
        r_push = client.post("/api/push/test")
        assert r_push.status_code == 200
        assert r_push.json()["channel"] == "webhook"
        assert r_push.json()["success_count"] == 1
        dt.send_webhook_markdown.assert_called_once()
    db.close()

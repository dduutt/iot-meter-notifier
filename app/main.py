"""FastAPI web application and embedded single-page configuration console."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from app.config import TZ, AppConfig, DingTalkConfig, load_config
from app.db import Database
from app.dingtalk import DingTalkClient, DingTalkError
from app.meter import validate_shift_times
from app.scheduler import SchedulerManager, parse_cron_trigger, preview_cron_runs
from app.service import PushService

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "meter_notifier_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600


class LoginRequest(BaseModel):
    password: str


class SettingsUpdateRequest(BaseModel):
    enabled: bool
    cron_expr: str = Field(..., examples=["0 9 * * *"])
    day_start: str = Field(..., examples=["08:30"])
    night_start: str = Field(..., examples=["20:30"])
    channel: Literal["chat", "notice"]
    detail_url: str = ""
    detail_link_text: str = "查看各表详情"


class CronPreviewRequest(BaseModel):
    cron_expr: str
    count: int = 5


class RecipientCreateRequest(BaseModel):
    mobile: str


class RecipientToggleRequest(BaseModel):
    enabled: bool


class DingTalkConfigUpdateRequest(BaseModel):
    app_key: str
    app_secret: str = ""
    robot_code: str
    agent_id: int


def _mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 4:
        return "****"
    return f"****{secret[-4:]}"


def _make_session_token(password: str, *, ttl_seconds: int = SESSION_TTL_SECONDS) -> str:
    exp = int(time.time()) + ttl_seconds
    payload = str(exp).encode("ascii")
    key = hashlib.sha256(f"iot-meter-notifier:{password}".encode("utf-8")).digest()
    sig = hmac.new(key, payload, hashlib.sha256).digest()
    raw = f"{exp}.{base64.urlsafe_b64encode(sig).decode('ascii')}"
    return raw


def _verify_session_token(token: str | None, password: str) -> bool:
    if not token:
        return False
    parts = token.split(".", 1)
    if len(parts) != 2:
        return False
    exp_str, sig_b64 = parts
    if not exp_str.isdigit():
        return False
    if int(exp_str) < int(time.time()):
        return False
    key = hashlib.sha256(f"iot-meter-notifier:{password}".encode("utf-8")).digest()
    expected_sig = hmac.new(key, exp_str.encode("ascii"), hashlib.sha256).digest()
    expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii")
    return hmac.compare_digest(sig_b64, expected_b64)


def create_app(
    cfg: AppConfig | None = None,
    *,
    db: Database | None = None,
    dingtalk: DingTalkClient | None = None,
    start_scheduler: bool = True,
) -> FastAPI:
    """Create and wire the FastAPI application."""
    app_cfg = cfg or load_config()
    database = db or Database(app_cfg.data_dir / "app.db")
    saved_dt = database.get_dingtalk_config()
    initial_dt_cfg = (
        DingTalkConfig(
            app_key=saved_dt.app_key,
            app_secret=saved_dt.app_secret,
            robot_code=saved_dt.robot_code,
            agent_id=saved_dt.agent_id,
        )
        if saved_dt
        else app_cfg.dingtalk
    )
    dt_client = dingtalk or DingTalkClient(initial_dt_cfg)
    push_service = PushService(database, app_cfg.mysql, dt_client)
    scheduler = SchedulerManager(lambda: push_service.run_push("scheduled"))

    owns_db = db is None
    owns_dt = dingtalk is None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        database.cleanup_old_logs()
        if start_scheduler:
            scheduler.start(database.get_settings())
        try:
            yield
        finally:
            if start_scheduler:
                scheduler.shutdown()
            if owns_dt:
                dt_client.close()
            if owns_db:
                database.close()

    app = FastAPI(title="电表数据定时钉钉推送服务", lifespan=lifespan)
    app.state.cfg = app_cfg
    app.state.db = database
    app.state.dingtalk = dt_client
    app.state.push_service = push_service
    app.state.scheduler = scheduler

    def is_authenticated(request: Request) -> bool:
        if not app_cfg.web.auth_enabled:
            return True
        token = request.cookies.get(SESSION_COOKIE_NAME)
        return _verify_session_token(token, app_cfg.web.password)

    def require_auth(request: Request) -> None:
        if not is_authenticated(request):
            raise HTTPException(status_code=401, detail="请先登录后台")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(content=INDEX_HTML)

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict[str, bool]:
        return {
            "auth_enabled": app_cfg.web.auth_enabled,
            "authenticated": is_authenticated(request),
        }

    @app.post("/api/auth/login")
    def login(body: LoginRequest, response: Response) -> dict[str, Any]:
        if not app_cfg.web.auth_enabled:
            return {"ok": True, "auth_enabled": False}
        if not hmac.compare_digest(body.password, app_cfg.web.password):
            raise HTTPException(status_code=401, detail="密码错误")
        token = _make_session_token(app_cfg.web.password)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return {"ok": True, "auth_enabled": True}

    @app.post("/api/auth/logout")
    def logout(response: Response) -> dict[str, bool]:
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/status", dependencies=[Depends(require_auth)])
    def get_status() -> dict[str, Any]:
        settings = database.get_settings()
        return {
            "settings": asdict(settings),
            "next_run_time": scheduler.get_next_run_time(),
            "auth_enabled": app_cfg.web.auth_enabled,
            "now": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "timezone": TZ.key,
        }

    @app.put("/api/settings", dependencies=[Depends(require_auth)])
    def update_settings(body: SettingsUpdateRequest) -> dict[str, Any]:
        try:
            cron_expr = body.cron_expr.strip()
            parse_cron_trigger(cron_expr)
            validate_shift_times(body.day_start, body.night_start)
            detail_url = body.detail_url.strip()
            if detail_url and not (detail_url.startswith("http://") or detail_url.startswith("https://")):
                raise ValueError("明细跳转 URL 必须以 http:// 或 https:// 开头")
            settings = database.update_settings(
                enabled=body.enabled,
                cron_expr=cron_expr,
                day_start=body.day_start.strip(),
                night_start=body.night_start.strip(),
                channel=body.channel,
                detail_url=detail_url,
                detail_link_text=body.detail_link_text,
            )
            scheduler.apply_settings(settings)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "settings": asdict(settings),
            "next_run_time": scheduler.get_next_run_time(),
        }

    @app.post("/api/cron/preview", dependencies=[Depends(require_auth)])
    def preview_cron_api(body: CronPreviewRequest) -> dict[str, Any]:
        safe_count = max(1, min(20, body.count))
        try:
            runs = preview_cron_runs(body.cron_expr, count=safe_count)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"cron_expr": body.cron_expr.strip(), "next_runs": runs}

    @app.post("/api/push/test", dependencies=[Depends(require_auth)])
    def trigger_test_push() -> dict[str, Any]:
        log = push_service.run_push("manual")
        return asdict(log)

    def _current_dingtalk_view() -> dict[str, Any]:
        saved = database.get_dingtalk_config()
        if saved is not None:
            return {
                "app_key": saved.app_key,
                "has_app_secret": bool(saved.app_secret),
                "app_secret_masked": _mask_secret(saved.app_secret),
                "robot_code": saved.robot_code,
                "agent_id": saved.agent_id,
                "source": "db",
                "updated_at": saved.updated_at,
            }
        base = app_cfg.dingtalk
        return {
            "app_key": base.app_key,
            "has_app_secret": bool(base.app_secret),
            "app_secret_masked": _mask_secret(base.app_secret),
            "robot_code": base.robot_code,
            "agent_id": base.agent_id,
            "source": "config",
            "updated_at": None,
        }

    @app.get("/api/dingtalk", dependencies=[Depends(require_auth)])
    def get_dingtalk_config_api() -> dict[str, Any]:
        return _current_dingtalk_view()

    @app.put("/api/dingtalk", dependencies=[Depends(require_auth)])
    def update_dingtalk_config_api(body: DingTalkConfigUpdateRequest) -> dict[str, Any]:
        app_key = body.app_key.strip()
        robot_code = body.robot_code.strip()
        existing = database.get_dingtalk_config()
        current_secret = existing.app_secret if existing is not None else app_cfg.dingtalk.app_secret
        app_secret = body.app_secret.strip() or current_secret

        if not app_key:
            raise HTTPException(status_code=400, detail="App Key 不能为空")
        if not app_secret:
            raise HTTPException(status_code=400, detail="App Secret 不能为空")
        if not robot_code:
            raise HTTPException(status_code=400, detail="Robot Code 不能为空")
        if body.agent_id <= 0:
            raise HTTPException(status_code=400, detail="Agent ID 必须为正整数")

        database.save_dingtalk_config(
            app_key=app_key,
            app_secret=app_secret,
            robot_code=robot_code,
            agent_id=body.agent_id,
        )
        dt_client.update_config(
            DingTalkConfig(
                app_key=app_key,
                app_secret=app_secret,
                robot_code=robot_code,
                agent_id=body.agent_id,
            )
        )
        return _current_dingtalk_view()

    @app.post("/api/dingtalk/test", dependencies=[Depends(require_auth)])
    def test_dingtalk_token_api() -> dict[str, Any]:
        try:
            dt_client.get_token(force_refresh=True)
        except DingTalkError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "message": "Token 获取成功，凭证有效"}

    @app.get("/api/recipients", dependencies=[Depends(require_auth)])
    def list_recipients() -> list[dict[str, Any]]:
        return [asdict(r) for r in database.list_recipients()]

    @app.post("/api/recipients", dependencies=[Depends(require_auth)])
    def add_recipient(body: RecipientCreateRequest) -> dict[str, Any]:
        mobile = body.mobile.strip()
        if not mobile or not mobile.isdigit() or len(mobile) < 6:
            raise HTTPException(status_code=400, detail="请输入有效的手机号")

        # Fail fast on duplicates before hitting DingTalk API.
        existing = [r for r in database.list_recipients() if r.mobile == mobile]
        if existing:
            raise HTTPException(status_code=400, detail=f"手机号 {mobile} 已存在")

        try:
            userid, name = dt_client.lookup_user_by_mobile(mobile)
        except DingTalkError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            recipient = database.add_recipient(mobile=mobile, userid=userid, name=name, enabled=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return asdict(recipient)

    @app.patch("/api/recipients/{recipient_id}", dependencies=[Depends(require_auth)])
    def toggle_recipient(recipient_id: int, body: RecipientToggleRequest) -> dict[str, Any]:
        updated = database.update_recipient_enabled(recipient_id, body.enabled)
        if not updated:
            raise HTTPException(status_code=404, detail="接收人不存在")
        return asdict(updated)

    @app.post("/api/recipients/{recipient_id}/refresh", dependencies=[Depends(require_auth)])
    def refresh_recipient(recipient_id: int) -> dict[str, Any]:
        existing = database.get_recipient(recipient_id)
        if not existing:
            raise HTTPException(status_code=404, detail="接收人不存在")
        try:
            userid, name = dt_client.lookup_user_by_mobile(existing.mobile)
        except DingTalkError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        updated = database.update_recipient_identity(recipient_id, userid=userid, name=name)
        assert updated is not None
        return asdict(updated)

    @app.delete("/api/recipients/{recipient_id}", dependencies=[Depends(require_auth)])
    def delete_recipient(recipient_id: int) -> dict[str, bool]:
        ok = database.delete_recipient(recipient_id)
        if not ok:
            raise HTTPException(status_code=404, detail="接收人不存在")
        return {"ok": True}

    @app.get("/api/logs", dependencies=[Depends(require_auth)])
    def list_logs(limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(500, limit))
        return [asdict(item) for item in database.list_push_logs(limit=safe_limit)]

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error: %s", exc)
        return JSONResponse(status_code=500, content={"detail": "服务器内部错误"})

    return app


def get_app() -> FastAPI:
    """Factory entrypoint for uvicorn (`uvicorn app.main:get_app --factory`)."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    return create_app()


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>电表数据定时钉钉推送后台</title>
<style>
  :root {
    --bg: #f4f6f9;
    --card: #ffffff;
    --border: #e5e7eb;
    --text: #111827;
    --muted: #6b7280;
    --primary: #1677ff;
    --primary-hover: #0958d9;
    --danger: #dc2626;
    --danger-bg: #fef2f2;
    --ok: #15803d;
    --ok-bg: #f0fdf4;
    --warn: #b45309;
    --warn-bg: #fffbeb;
    --radius: 10px;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }
  .hidden { display: none !important; }
  .container { max-width: 960px; margin: 0 auto; padding: 24px 16px 48px; }
  .header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 12px; margin-bottom: 20px;
  }
  .header h1 { margin: 0; font-size: 20px; font-weight: 600; }
  .status-pills { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; font-size: 13px; }
  .pill {
    padding: 4px 10px; border-radius: 999px; background: var(--card);
    border: 1px solid var(--border); color: var(--muted);
  }
  .pill.on { background: var(--ok-bg); color: var(--ok); border-color: #bbf7d0; }
  .pill.off { background: var(--warn-bg); color: var(--warn); border-color: #fde68a; }

  .tabs { display: flex; gap: 8px; margin-bottom: 16px; border-bottom: 1px solid var(--border); }
  .tab-btn {
    border: none; background: transparent; padding: 10px 16px; cursor: pointer;
    font-size: 14px; font-weight: 500; color: var(--muted);
    border-bottom: 2px solid transparent; margin-bottom: -1px;
  }
  .tab-btn.active { color: var(--primary); border-bottom-color: var(--primary); }

  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius);
    padding: 20px; box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
  }
  .card h2 { margin: 0 0 16px; font-size: 16px; font-weight: 600; }

  .form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 16px; }
  .schedule-row { display: flex; flex-wrap: wrap; gap: 16px 28px; align-items: flex-end; }
  .link-row { display: grid; grid-template-columns: minmax(260px, 2fr) minmax(160px, 1fr); gap: 16px; }
  @media (max-width: 640px) { .link-row { grid-template-columns: 1fr; } }
  .field label { display: block; font-size: 13px; font-weight: 500; margin-bottom: 6px; color: #374151; }
  .field .hint { font-size: 12px; color: var(--muted); margin-top: 4px; }
  input[type="time"], input[type="text"], input[type="password"], select {
    width: 100%; padding: 8px 10px; border: 1px solid #d1d5db; border-radius: 6px;
    font-size: 14px; background: #fff; color: var(--text);
  }
  input[type="time"] { width: auto; min-width: 130px; max-width: 160px; }
  input:focus, select:focus { outline: 2px solid #bfdbfe; border-color: var(--primary); }

  .switch-row { display: flex; align-items: center; gap: 10px; height: 38px; }
  .radio-group { display: flex; gap: 16px; align-items: center; height: 38px; font-size: 14px; }
  .radio-group label { display: inline-flex; align-items: center; gap: 6px; margin: 0; font-weight: 400; cursor: pointer; }

  .actions { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 20px; align-items: center; }
  .btn {
    padding: 8px 16px; border-radius: 6px; font-size: 14px; font-weight: 500;
    cursor: pointer; border: 1px solid var(--border); background: #fff; color: var(--text);
  }
  .btn:hover:not(:disabled) { background: #f9fafb; }
  .btn:disabled { opacity: 0.6; cursor: not-allowed; }
  .btn-primary { background: var(--primary); color: #fff; border-color: var(--primary); }
  .btn-primary:hover:not(:disabled) { background: var(--primary-hover); }
  .btn-danger { color: var(--danger); border-color: #fecaca; background: #fff; }
  .btn-danger:hover:not(:disabled) { background: var(--danger-bg); }
  .btn-sm { padding: 4px 10px; font-size: 12px; }

  .add-bar { display: flex; gap: 10px; margin-bottom: 16px; flex-wrap: wrap; }
  .add-bar input { max-width: 260px; flex: 1; }

  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 14px; }
  th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); vertical-align: middle; }
  th { font-size: 12px; color: var(--muted); font-weight: 600; background: #f9fafb; white-space: nowrap; }
  td.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 13px; color: #374151; }
  td.err-cell { max-width: 320px; word-break: break-word; color: var(--danger); font-size: 13px; }
  .empty { text-align: center; padding: 28px; color: var(--muted); font-size: 14px; }

  .badge {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 500;
  }
  .badge-ok { background: var(--ok-bg); color: var(--ok); }
  .badge-err { background: var(--danger-bg); color: var(--danger); }
  .badge-info { background: #eff6ff; color: #1d4ed8; }

  .login-wrap {
    max-width: 360px; margin: 120px auto; background: var(--card); border: 1px solid var(--border);
    border-radius: var(--radius); padding: 28px 24px; box-shadow: 0 2px 10px rgba(0, 0, 0, 0.05);
  }
  .login-wrap h1 { margin: 0 0 8px; font-size: 18px; }
  .login-wrap p { margin: 0 0 18px; font-size: 13px; color: var(--muted); }

  .toast {
    position: fixed; right: 20px; bottom: 20px; z-index: 1000; max-width: 420px;
    padding: 12px 16px; border-radius: 8px; font-size: 14px; color: #fff;
    background: #1f2937; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.16);
    word-break: break-word;
  }
  .toast.ok { background: #15803d; }
  .toast.err { background: #dc2626; }
</style>
</head>
<body>

<div id="login-view" class="login-wrap hidden">
  <h1>电表推送配置后台</h1>
  <p>请输入后台访问密码以继续</p>
  <form id="login-form">
    <div class="field" style="margin-bottom: 14px;">
      <label for="login-password">访问密码</label>
      <input id="login-password" type="password" autocomplete="current-password" required />
    </div>
    <button type="submit" class="btn btn-primary" style="width: 100%;">登录</button>
  </form>
</div>

<div id="app-view" class="container hidden">
  <header class="header">
    <h1>电表数据定时钉钉推送后台</h1>
    <div class="status-pills">
      <span id="pill-enabled" class="pill">加载中...</span>
      <span id="pill-next" class="pill">下次推送：-</span>
      <span id="pill-channel" class="pill">渠道：-</span>
      <button id="btn-logout" class="btn btn-sm hidden" type="button">退出登录</button>
    </div>
  </header>

  <nav class="tabs">
    <button class="tab-btn active" data-tab="settings" type="button">推送设置</button>
    <button class="tab-btn" data-tab="recipients" type="button">接收人管理</button>
    <button class="tab-btn" data-tab="dingtalk" type="button">钉钉配置</button>
    <button class="tab-btn" data-tab="logs" type="button">推送日志</button>
  </nav>

  <section id="tab-settings" class="card">
    <h2>调度与渠道设置</h2>
    <form id="settings-form">
      <div class="schedule-row">
        <div class="field">
          <label>每日定时推送</label>
          <div class="switch-row">
            <input id="set-enabled" type="checkbox" style="width: 18px; height: 18px;" />
            <label for="set-enabled" style="margin: 0; font-weight: 400; cursor: pointer;">启用定时任务</label>
          </div>
        </div>
        <div class="field">
          <label for="set-cron-expr">执行周期（Cron 表达式）</label>
          <div style="display: flex; gap: 8px; align-items: center;">
            <input id="set-cron-expr" type="text" placeholder="0 9 * * *" style="width: 165px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;" required />
            <button id="btn-preview-cron" class="btn" type="button" style="padding: 8px 12px;">测试</button>
          </div>
        </div>
        <div class="field">
          <label for="set-day-start">白班开始时间</label>
          <input id="set-day-start" type="time" required />
        </div>
        <div class="field">
          <label for="set-night-start">夜班开始时间</label>
          <input id="set-night-start" type="time" required />
        </div>
      </div>
      <div class="hint" style="font-size: 12px; color: var(--muted); margin-top: 6px; margin-bottom: 12px;">
        5 段 Crontab（分 时 日 月 星期，Asia/Shanghai），如 <code>0 9 * * *</code> 每天 09:00、<code>0 9 * * 1-5</code> 工作日 09:00 ｜ 白班：昨白班起～昨夜班起 ｜ 夜班：昨夜班起～今白班起
      </div>
      <div id="cron-preview-result" class="hidden" style="font-size: 13px; margin-bottom: 16px; padding: 8px 12px; border-radius: 6px; background: #f9fafb; border: 1px solid var(--border);"></div>
      <div class="field" style="margin-bottom: 16px;">
        <label>全局发送方式（所有启用接收人共用）</label>
        <div class="radio-group">
          <label><input type="radio" name="channel" value="chat" /> 机器人单聊</label>
          <label><input type="radio" name="channel" value="notice" /> 工作通知</label>
        </div>
      </div>
      <div class="link-row">
        <div class="field">
          <label for="set-detail-url">明细跳转 URL（可选）</label>
          <input id="set-detail-url" type="text" placeholder="https://other-system/report?date={date}" />
          <div class="hint">支持 <code>{date}</code> 替换为报告日期；留空则不显示。</div>
        </div>
        <div class="field">
          <label for="set-detail-link-text">链接显示文字</label>
          <input id="set-detail-link-text" type="text" placeholder="查看各表详情" />
          <div class="hint">留空默认显示「查看各表详情」。</div>
        </div>
      </div>
      <div class="actions">
        <button id="btn-save-settings" class="btn btn-primary" type="submit">保存设置</button>
        <button id="btn-test-push" class="btn" type="button">立即测试发送</button>
        <span style="font-size: 12px; color: var(--muted);">提示：时间点严格精确匹配 MySQL 读数，缺失将标记「缺失」。</span>
      </div>
    </form>
  </section>

  <section id="tab-recipients" class="card hidden">
    <h2>接收人管理</h2>
    <form id="add-recipient-form" class="add-bar">
      <input id="new-mobile" type="text" placeholder="输入钉钉绑定手机号" inputmode="numeric" required />
      <button id="btn-add-recipient" class="btn btn-primary" type="submit">添加接收人</button>
    </form>
    <div style="font-size: 12px; color: var(--muted); margin-bottom: 12px;">
      添加时自动通过钉钉接口获取专属账号 userid 与成员姓名，任一获取失败将直接报错。
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>姓名</th>
            <th>手机号</th>
            <th>钉钉 userid</th>
            <th>启用</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody id="recipients-body">
          <tr><td colspan="5" class="empty">加载中...</td></tr>
        </tbody>
      </table>
    </div>
  </section>

  <section id="tab-dingtalk" class="card hidden">
    <h2>钉钉应用配置</h2>
    <div id="dt-source-hint" style="font-size: 13px; color: var(--muted); margin-bottom: 16px;">加载中...</div>
    <form id="dingtalk-form">
      <div class="form-grid">
        <div class="field">
          <label for="dt-app-key">App Key</label>
          <input id="dt-app-key" type="text" required />
        </div>
        <div class="field">
          <label for="dt-app-secret">App Secret</label>
          <input id="dt-app-secret" type="password" autocomplete="new-password" placeholder="留空表示不修改当前密钥" />
          <div id="dt-secret-hint" class="hint"></div>
        </div>
        <div class="field">
          <label for="dt-robot-code">Robot Code（机器人单聊）</label>
          <input id="dt-robot-code" type="text" required />
        </div>
        <div class="field">
          <label for="dt-agent-id">Agent ID（工作通知）</label>
          <input id="dt-agent-id" type="text" inputmode="numeric" required />
        </div>
      </div>
      <div class="actions">
        <button id="btn-save-dingtalk" class="btn btn-primary" type="submit">保存配置</button>
        <button id="btn-test-dingtalk" class="btn" type="button">验证 Token</button>
        <span style="font-size: 12px; color: var(--muted);">保存后立即清空旧 Token 缓存并生效。</span>
      </div>
    </form>
  </section>

  <section id="tab-logs" class="card hidden">
    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
      <h2 style="margin: 0;">推送日志（自动保留近 90 天）</h2>
      <button id="btn-refresh-logs" class="btn btn-sm" type="button">刷新</button>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>发送时间</th>
            <th>触发方式</th>
            <th>渠道</th>
            <th>成功 / 失败</th>
            <th>错误信息</th>
          </tr>
        </thead>
        <tbody id="logs-body">
          <tr><td colspan="5" class="empty">加载中...</td></tr>
        </tbody>
      </table>
    </div>
  </section>
</div>

<div id="toast" class="toast hidden"></div>

<script>
  const $ = (id) => document.getElementById(id);
  let toastTimer = null;

  function esc(val) {
    return String(val ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
  }

  function showToast(msg, type = "ok") {
    const el = $("toast");
    el.textContent = msg;
    el.className = `toast ${type}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 4500);
  }

  async function api(url, options = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    if (res.status === 401 && url !== "/api/auth/login") {
      showLogin();
      throw new Error("登录已失效，请重新登录");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `请求失败 (${res.status})`);
    }
    return data;
  }

  function channelLabel(ch) {
    return ch === "notice" ? "工作通知" : "机器人单聊";
  }

  function showLogin() {
    $("app-view").classList.add("hidden");
    $("login-view").classList.remove("hidden");
    $("login-password").focus();
  }

  function showApp(authEnabled) {
    $("login-view").classList.add("hidden");
    $("app-view").classList.remove("hidden");
    $("btn-logout").classList.toggle("hidden", !authEnabled);
  }

  function renderStatus(data) {
    const s = data.settings;
    const pillEnabled = $("pill-enabled");
    pillEnabled.textContent = s.enabled ? "定时已开启" : "定时已关闭";
    pillEnabled.className = `pill ${s.enabled ? "on" : "off"}`;
    $("pill-next").textContent = `下次推送：${data.next_run_time || "未调度"}`;
    $("pill-channel").textContent = `渠道：${channelLabel(s.channel)}`;

    $("set-enabled").checked = s.enabled;
    $("set-cron-expr").value = s.cron_expr;
    $("set-day-start").value = s.day_start;
    $("set-night-start").value = s.night_start;
    $("set-detail-url").value = s.detail_url || "";
    $("set-detail-link-text").value = s.detail_link_text || "查看各表详情";
    const radio = document.querySelector(`input[name="channel"][value="${s.channel}"]`);
    if (radio) radio.checked = true;
  }

  async function loadStatus() {
    const data = await api("/api/status");
    renderStatus(data);
  }

  async function loadRecipients() {
    const rows = await api("/api/recipients");
    const tbody = $("recipients-body");
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty">暂无接收人，请在上方输入手机号添加</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((r) => `
      <tr>
        <td>${esc(r.name)}</td>
        <td class="mono">${esc(r.mobile)}</td>
        <td class="mono">${esc(r.userid)}</td>
        <td>
          <input type="checkbox" data-toggle="${r.id}" ${r.enabled ? "checked" : ""} style="width:16px;height:16px;cursor:pointer;" />
        </td>
        <td style="white-space:nowrap;">
          <button class="btn btn-sm" type="button" data-refresh="${r.id}">刷新</button>
          <button class="btn btn-sm btn-danger" type="button" data-delete="${r.id}" data-name="${esc(r.name)}">删除</button>
        </td>
      </tr>
    `).join("");
  }

  async function loadLogs() {
    const rows = await api("/api/logs?limit=100");
    const tbody = $("logs-body");
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty">暂无推送记录</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((l) => {
      const trigger = l.trigger_type === "scheduled"
        ? '<span class="badge badge-info">定时</span>'
        : '<span class="badge" style="background:#f3f4f6;color:#374151;">手动</span>';
      const countBadge = l.fail_count > 0 || (l.success_count === 0 && l.error_message)
        ? `<span class="badge badge-err">${l.success_count} / ${l.fail_count}</span>`
        : `<span class="badge badge-ok">${l.success_count} / ${l.fail_count}</span>`;
      return `
        <tr>
          <td class="mono">${esc(l.sent_at)}</td>
          <td>${trigger}</td>
          <td>${esc(channelLabel(l.channel))}</td>
          <td>${countBadge}</td>
          <td class="err-cell">${esc(l.error_message || "-")}</td>
        </tr>
      `;
    }).join("");
  }

  async function loadDingTalkConfig() {
    const data = await api("/api/dingtalk");
    $("dt-app-key").value = data.app_key || "";
    $("dt-app-secret").value = "";
    $("dt-robot-code").value = data.robot_code || "";
    $("dt-agent-id").value = data.agent_id ? String(data.agent_id) : "";
    $("dt-source-hint").textContent = data.source === "db"
      ? `当前来源：Web 后台已覆盖（更新于 ${data.updated_at || "-"}）`
      : "当前来源：config.toml 默认值";
    $("dt-secret-hint").textContent = data.has_app_secret
      ? `已配置密钥（${data.app_secret_masked}），留空表示不修改。`
      : "尚未配置密钥，请填写 App Secret。";
  }

  async function boot() {
    try {
      const auth = await api("/api/auth/status");
      if (auth.auth_enabled && !auth.authenticated) {
        showLogin();
        return;
      }
      showApp(auth.auth_enabled);
      await Promise.all([loadStatus(), loadRecipients(), loadDingTalkConfig(), loadLogs()]);
    } catch (e) {
      showToast(e.message, "err");
    }
  }

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const target = btn.dataset.tab;
      ["settings", "recipients", "dingtalk", "logs"].forEach((t) => {
        $(`tab-${t}`).classList.toggle("hidden", t !== target);
      });
      if (target === "logs") loadLogs().catch((e) => showToast(e.message, "err"));
      if (target === "recipients") loadRecipients().catch((e) => showToast(e.message, "err"));
      if (target === "dingtalk") loadDingTalkConfig().catch((e) => showToast(e.message, "err"));
    });
  });

  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const pw = $("login-password").value;
      await api("/api/auth/login", { method: "POST", body: JSON.stringify({ password: pw }) });
      $("login-password").value = "";
      await boot();
    } catch (err) {
      showToast(err.message, "err");
    }
  });

  $("btn-logout").addEventListener("click", async () => {
    await api("/api/auth/logout", { method: "POST" });
    showLogin();
  });

  $("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const ch = document.querySelector('input[name="channel"]:checked')?.value || "chat";
    const btn = $("btn-save-settings");
    btn.disabled = true;
    try {
      const data = await api("/api/settings", {
        method: "PUT",
        body: JSON.stringify({
          enabled: $("set-enabled").checked,
          cron_expr: $("set-cron-expr").value.trim(),
          day_start: $("set-day-start").value,
          night_start: $("set-night-start").value,
          channel: ch,
          detail_url: $("set-detail-url").value.trim(),
          detail_link_text: $("set-detail-link-text").value.trim(),
        }),
      });
      renderStatus(data);
      showToast("设置已保存并生效", "ok");
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  $("btn-preview-cron").addEventListener("click", async () => {
    const expr = $("set-cron-expr").value.trim();
    const box = $("cron-preview-result");
    const btn = $("btn-preview-cron");
    btn.disabled = true;
    try {
      const res = await api("/api/cron/preview", {
        method: "POST",
        body: JSON.stringify({ cron_expr: expr, count: 5 }),
      });
      box.style.color = "#374151";
      box.style.borderColor = "var(--border)";
      box.style.background = "#f9fafb";
      if (!res.next_runs.length) {
        box.textContent = "未计算出未来执行时间。";
      } else {
        box.innerHTML = `<span style="color:var(--muted);">最近 ${res.next_runs.length} 次预计执行：</span>` +
          res.next_runs.map((t) => `<span class="mono" style="margin-right:12px;display:inline-block;">${esc(t)}</span>`).join("");
      }
      box.classList.remove("hidden");
    } catch (err) {
      box.style.color = "var(--danger)";
      box.style.borderColor = "#fecaca";
      box.style.background = "var(--danger-bg)";
      box.textContent = err.message;
      box.classList.remove("hidden");
    } finally {
      btn.disabled = false;
    }
  });

  $("btn-test-push").addEventListener("click", async () => {
    if (!confirm("确认立即向所有启用的接收人发送一次测试推送？")) return;
    const btn = $("btn-test-push");
    btn.disabled = true;
    btn.textContent = "发送中...";
    try {
      const log = await api("/api/push/test", { method: "POST" });
      if (log.fail_count > 0 || (log.success_count === 0 && log.error_message)) {
        showToast(`发送完成：成功 ${log.success_count}，失败 ${log.fail_count}。${log.error_message}`, "err");
      } else {
        showToast(`测试发送成功：共 ${log.success_count} 人`, "ok");
      }
      await loadLogs();
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "立即测试发送";
    }
  });

  $("add-recipient-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const mobile = $("new-mobile").value.trim();
    const btn = $("btn-add-recipient");
    btn.disabled = true;
    btn.textContent = "查询中...";
    try {
      const rec = await api("/api/recipients", {
        method: "POST",
        body: JSON.stringify({ mobile }),
      });
      $("new-mobile").value = "";
      showToast(`已添加：${rec.name}（${rec.userid}）`, "ok");
      await loadRecipients();
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "添加接收人";
    }
  });

  $("recipients-body").addEventListener("change", async (e) => {
    const id = e.target.dataset.toggle;
    if (!id) return;
    try {
      await api(`/api/recipients/${id}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled: e.target.checked }),
      });
      showToast(e.target.checked ? "已启用" : "已停用", "ok");
    } catch (err) {
      e.target.checked = !e.target.checked;
      showToast(err.message, "err");
    }
  });

  $("recipients-body").addEventListener("click", async (e) => {
    const refreshId = e.target.dataset.refresh;
    if (refreshId) {
      e.target.disabled = true;
      try {
        const rec = await api(`/api/recipients/${refreshId}/refresh`, { method: "POST" });
        showToast(`已刷新：${rec.name}（${rec.userid}）`, "ok");
        await loadRecipients();
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        e.target.disabled = false;
      }
      return;
    }
    const delId = e.target.dataset.delete;
    if (delId) {
      const name = e.target.dataset.name || "";
      if (!confirm(`确定删除接收人「${name}」？`)) return;
      try {
        await api(`/api/recipients/${delId}`, { method: "DELETE" });
        showToast("已删除", "ok");
        await loadRecipients();
      } catch (err) {
        showToast(err.message, "err");
      }
    }
  });

  $("dingtalk-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const agentId = Number($("dt-agent-id").value.trim());
    if (!Number.isInteger(agentId) || agentId <= 0) {
      showToast("Agent ID 必须为正整数", "err");
      return;
    }
    const btn = $("btn-save-dingtalk");
    btn.disabled = true;
    try {
      await api("/api/dingtalk", {
        method: "PUT",
        body: JSON.stringify({
          app_key: $("dt-app-key").value.trim(),
          app_secret: $("dt-app-secret").value.trim(),
          robot_code: $("dt-robot-code").value.trim(),
          agent_id: agentId,
        }),
      });
      showToast("钉钉配置已保存并清空旧 Token 缓存", "ok");
      await loadDingTalkConfig();
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });

  $("btn-test-dingtalk").addEventListener("click", async () => {
    const btn = $("btn-test-dingtalk");
    btn.disabled = true;
    btn.textContent = "验证中...";
    try {
      const res = await api("/api/dingtalk/test", { method: "POST" });
      showToast(res.message || "Token 获取成功", "ok");
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "验证 Token";
    }
  });

  $("btn-refresh-logs").addEventListener("click", () => {
    loadLogs().catch((e) => showToast(e.message, "err"));
  });

  boot();
</script>
</body>
</html>
"""

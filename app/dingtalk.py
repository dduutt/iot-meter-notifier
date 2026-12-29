"""DingTalk API client with in-memory accessToken cache, exclusive-account lookup, and batch sending."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.config import DingTalkConfig

API_BASE = "https://api.dingtalk.com"
OAPI_BASE = "https://oapi.dingtalk.com"
TOKEN_REFRESH_MARGIN_SECONDS = 60
CHAT_BATCH_SIZE = 20
NOTICE_BATCH_SIZE = 100


class DingTalkError(RuntimeError):
    """User-facing DingTalk API error."""


@dataclass(frozen=True)
class SendResult:
    success_count: int
    fail_count: int
    errors: list[str] = field(default_factory=list)

    @property
    def error_message(self) -> str:
        return "；".join(self.errors)


def chunked(items: list[str], size: int) -> Iterator[list[str]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _append_webhook_sign(url: str, secret: str) -> str:
    """Append DingTalk HmacSHA256 timestamp and sign parameters while preserving existing query args."""
    timestamp = str(int(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode("utf-8")
    parsed = urlsplit(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["timestamp"] = timestamp
    query["sign"] = sign
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))


class DingTalkClient:
    """Thread-safe DingTalk client supporting token caching, user lookup, and Markdown pushes."""

    def __init__(self, cfg: DingTalkConfig, *, http_client: httpx.Client | None = None) -> None:
        self.cfg = cfg
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=10.0)
        self._token_lock = threading.Lock()
        self._access_token: str | None = None
        self._token_expire_at: float = 0.0

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def update_config(self, cfg: DingTalkConfig) -> None:
        """Replace active DingTalk credentials and invalidate cached accessToken."""
        with self._token_lock:
            self.cfg = cfg
            self._access_token = None
            self._token_expire_at = 0.0

    def get_token(self, *, force_refresh: bool = False) -> str:
        with self._token_lock:
            now = time.monotonic()
            if not force_refresh and self._access_token and now < self._token_expire_at:
                return self._access_token

            if not self.cfg.app_key or not self.cfg.app_secret:
                raise DingTalkError("请先在后台配置钉钉 App Key 和 App Secret")

            try:
                resp = self._client.post(
                    f"{API_BASE}/v1.0/oauth2/accessToken",
                    json={"appKey": self.cfg.app_key, "appSecret": self.cfg.app_secret},
                )
            except httpx.HTTPError as exc:
                raise DingTalkError(f"请求钉钉 Token 接口失败: {exc}") from exc

            if resp.is_error:
                raise DingTalkError(f"获取钉钉 Token 失败 ({resp.status_code}): {resp.text}")

            data = resp.json()
            token = data.get("accessToken")
            if not token:
                raise DingTalkError(f"获取钉钉 Token 异常，响应缺少 accessToken: {data}")
            expire_in = int(data.get("expireIn", 7200))
            ttl = max(60, expire_in - TOKEN_REFRESH_MARGIN_SECONDS)
            self._access_token = str(token)
            self._token_expire_at = now + ttl
            return self._access_token

    def lookup_user_by_mobile(self, mobile: str) -> tuple[str, str]:
        """Resolve exclusive-account userid and fetch member display name."""
        cleaned = mobile.strip()
        if not cleaned or not cleaned.isdigit() or len(cleaned) < 6:
            raise DingTalkError("请输入有效的手机号")

        token = self.get_token()
        userid = self._get_userid_by_mobile(token, cleaned)
        name = self._get_user_name(token, userid)
        return userid, name

    def _get_userid_by_mobile(self, token: str, mobile: str) -> str:
        try:
            resp = self._client.post(
                f"{OAPI_BASE}/topapi/v2/user/getbymobile",
                params={"access_token": token},
                json={"mobile": mobile, "support_exclusive_account_search": True},
            )
        except httpx.HTTPError as exc:
            raise DingTalkError(f"查询手机号失败: {exc}") from exc

        data = resp.json()
        if resp.is_error or data.get("errcode") != 0:
            raise DingTalkError(
                f"手机号 {mobile} 查询 userid 失败: {data.get('errmsg') or resp.text} (errcode={data.get('errcode')})"
            )

        result = data.get("result") or {}
        exclusive_list = result.get("exclusive_account_userid_list") or []
        if exclusive_list:
            return str(exclusive_list[0])
        fallback = result.get("userid")
        if fallback:
            return str(fallback)
        raise DingTalkError(f"手机号 {mobile} 未匹配到钉钉专属账号 userid")

    def _get_user_name(self, token: str, userid: str) -> str:
        try:
            resp = self._client.post(
                f"{OAPI_BASE}/topapi/v2/user/get",
                params={"access_token": token},
                json={"userid": userid},
            )
        except httpx.HTTPError as exc:
            raise DingTalkError(f"查询成员姓名失败: {exc}") from exc

        data = resp.json()
        if resp.is_error or data.get("errcode") != 0:
            errmsg = str(data.get("errmsg") or resp.text)
            if "qyapi_get_member" in errmsg or "60011" in errmsg:
                raise DingTalkError(
                    f"获取成员姓名失败：应用尚未开通权限 qyapi_get_member，请先在钉钉开放平台开通后重试（{errmsg}）"
                )
            raise DingTalkError(f"获取成员姓名失败 (userid={userid}): {errmsg}")

        name = str((data.get("result") or {}).get("name") or "").strip()
        if not name:
            raise DingTalkError(f"成员详情中未返回姓名 (userid={userid})")
        return name

    def send_markdown(self, channel: str, user_ids: list[str], title: str, text: str) -> SendResult:
        unique_ids = list(dict.fromkeys(uid.strip() for uid in user_ids if uid.strip()))
        if not unique_ids:
            return SendResult(success_count=0, fail_count=0, errors=["未提供有效的接收人 userid"])

        token = self.get_token()
        if channel == "chat":
            return self._send_chat_batches(token, unique_ids, title, text)
        if channel == "notice":
            return self._send_notice_batches(token, unique_ids, title, text)
        raise DingTalkError(f"不支持的发送渠道: {channel}")

    def _send_chat_batches(self, token: str, user_ids: list[str], title: str, text: str) -> SendResult:
        msg_param = json.dumps({"title": title, "text": text}, ensure_ascii=False)
        success = 0
        failed = 0
        errors: list[str] = []

        for batch in chunked(user_ids, CHAT_BATCH_SIZE):
            try:
                resp = self._client.post(
                    f"{API_BASE}/v1.0/robot/oToMessages/batchSend",
                    headers={"x-acs-dingtalk-access-token": token},
                    json={
                        "robotCode": self.cfg.robot_code,
                        "userIds": batch,
                        "msgKey": "sampleMarkdown",
                        "msgParam": msg_param,
                    },
                )
            except httpx.HTTPError as exc:
                failed += len(batch)
                errors.append(f"单聊请求异常: {exc}")
                continue

            if resp.is_error:
                failed += len(batch)
                errors.append(f"单聊发送失败 ({resp.status_code}): {resp.text}")
                continue

            data = resp.json()
            invalid_ids = list(data.get("invalidStaffIdList") or [])
            throttled_ids = list(data.get("flowControlledStaffIdList") or [])
            batch_failed_ids = list(dict.fromkeys(invalid_ids + throttled_ids))
            if batch_failed_ids:
                failed += len(batch_failed_ids)
                success += max(0, len(batch) - len(batch_failed_ids))
                errors.append(f"部分单聊未送达: {','.join(batch_failed_ids)}")
            else:
                success += len(batch)

        return SendResult(success_count=success, fail_count=failed, errors=errors)

    def send_webhook_markdown(self, title: str, text: str) -> SendResult:
        """Send a Markdown message to a DingTalk custom group robot Webhook."""
        webhook_url = self.cfg.webhook_url.strip()
        if not webhook_url:
            raise DingTalkError("请先在后台配置群机器人 Webhook URL")

        target_url = (
            _append_webhook_sign(webhook_url, self.cfg.webhook_secret)
            if self.cfg.webhook_secret
            else webhook_url
        )
        try:
            resp = self._client.post(
                target_url,
                json={"msgtype": "markdown", "markdown": {"title": title, "text": text}},
            )
        except httpx.HTTPError as exc:
            return SendResult(success_count=0, fail_count=1, errors=[f"群机器人请求异常: {exc}"])

        try:
            data = resp.json()
        except ValueError:
            return SendResult(
                success_count=0,
                fail_count=1,
                errors=[f"群机器人响应非 JSON ({resp.status_code}): {resp.text}"],
            )

        if resp.is_error or data.get("errcode") != 0:
            return SendResult(
                success_count=0,
                fail_count=1,
                errors=[f"群机器人发送失败: {data.get('errmsg') or resp.text} (errcode={data.get('errcode')})"],
            )
        return SendResult(success_count=1, fail_count=0)

    def _send_notice_batches(self, token: str, user_ids: list[str], title: str, text: str) -> SendResult:
        success = 0
        failed = 0
        errors: list[str] = []

        for batch in chunked(user_ids, NOTICE_BATCH_SIZE):
            try:
                resp = self._client.post(
                    f"{OAPI_BASE}/topapi/message/corpconversation/asyncsend_v2",
                    params={"access_token": token},
                    json={
                        "agent_id": self.cfg.agent_id,
                        "userid_list": ",".join(batch),
                        "msg": {
                            "msgtype": "markdown",
                            "markdown": {"title": title, "text": text},
                        },
                    },
                )
            except httpx.HTTPError as exc:
                failed += len(batch)
                errors.append(f"工作通知请求异常: {exc}")
                continue

            try:
                data = resp.json()
            except ValueError:
                failed += len(batch)
                errors.append(f"工作通知响应非 JSON ({resp.status_code}): {resp.text}")
                continue

            if resp.is_error or data.get("errcode") != 0:
                failed += len(batch)
                errors.append(
                    f"工作通知发送失败: {data.get('errmsg') or resp.text} (errcode={data.get('errcode')})"
                )
            else:
                success += len(batch)

        return SendResult(success_count=success, fail_count=failed, errors=errors)

    def send_webhook_markdown(self, title: str, text: str) -> SendResult:
        """Send a Markdown message to a DingTalk custom group robot Webhook."""
        webhook_url = self.cfg.webhook_url.strip()
        if not webhook_url:
            raise DingTalkError("请先在后台配置群机器人 Webhook URL")

        target_url = (
            _append_webhook_sign(webhook_url, self.cfg.webhook_secret)
            if self.cfg.webhook_secret
            else webhook_url
        )
        try:
            resp = self._client.post(
                target_url,
                json={"msgtype": "markdown", "markdown": {"title": title, "text": text}},
            )
        except httpx.HTTPError as exc:
            return SendResult(success_count=0, fail_count=1, errors=[f"群机器人请求异常: {exc}"])

        try:
            data = resp.json()
        except ValueError:
            return SendResult(
                success_count=0,
                fail_count=1,
                errors=[f"群机器人响应非 JSON ({resp.status_code}): {resp.text}"],
            )

        if resp.is_error or data.get("errcode") != 0:
            return SendResult(
                success_count=0,
                fail_count=1,
                errors=[f"群机器人发送失败: {data.get('errmsg') or resp.text} (errcode={data.get('errcode')})"],
            )
        return SendResult(success_count=1, fail_count=0)

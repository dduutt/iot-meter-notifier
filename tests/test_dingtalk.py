import json

import httpx
import pytest

from app.config import DingTalkConfig
from app.dingtalk import DingTalkClient, DingTalkError


def _cfg() -> DingTalkConfig:
    return DingTalkConfig(
        app_key="key",
        app_secret="secret",
        robot_code="robot",
        agent_id=12345,
    )


def test_token_caching_and_lookup_success():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, json={"accessToken": "tok-1", "expireIn": 7200})
        if request.url.path == "/topapi/v2/user/getbymobile":
            body = json.loads(request.content)
            assert body["support_exclusive_account_search"] is True
            return httpx.Response(
                200,
                json={"errcode": 0, "errmsg": "ok", "result": {"exclusive_account_userid_list": ["u123"]}},
            )
        if request.url.path == "/topapi/v2/user/get":
            body = json.loads(request.content)
            assert body["userid"] == "u123"
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok", "result": {"name": "张三"}})
        raise AssertionError(f"unexpected path: {request.url.path}")

    client = DingTalkClient(_cfg(), http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    uid, name = client.lookup_user_by_mobile("13800138000")
    assert (uid, name) == ("u123", "张三")
    # Second lookup should reuse cached token
    client.lookup_user_by_mobile("13800138000")
    assert calls.count("/v1.0/oauth2/accessToken") == 1


def test_lookup_missing_member_permission_error():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, json={"accessToken": "tok-1", "expireIn": 7200})
        if request.url.path == "/topapi/v2/user/getbymobile":
            return httpx.Response(
                200,
                json={"errcode": 0, "result": {"exclusive_account_userid_list": ["u123"]}},
            )
        return httpx.Response(
            200,
            json={"errcode": 88, "errmsg": "subcode=60011, requiredScopes=[qyapi_get_member]"},
        )

    client = DingTalkClient(_cfg(), http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(DingTalkError, match="qyapi_get_member"):
        client.lookup_user_by_mobile("13800138000")


def test_send_chat_batching_20_and_notice_batching_100():
    chat_sizes: list[int] = []
    notice_sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, json={"accessToken": "tok-1", "expireIn": 7200})
        if request.url.path == "/v1.0/robot/oToMessages/batchSend":
            body = json.loads(request.content)
            assert body["msgKey"] == "sampleMarkdown"
            chat_sizes.append(len(body["userIds"]))
            return httpx.Response(200, json={"processQueryKey": "k"})
        if request.url.path == "/topapi/message/corpconversation/asyncsend_v2":
            body = json.loads(request.content)
            assert body["msg"]["msgtype"] == "markdown"
            notice_sizes.append(len(body["userid_list"].split(",")))
            return httpx.Response(200, json={"errcode": 0, "task_id": 1})
        raise AssertionError(request.url.path)

    client = DingTalkClient(_cfg(), http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    res_chat = client.send_markdown("chat", [f"u{i}" for i in range(45)], "标题", "内容")
    assert chat_sizes == [20, 20, 5]
    assert res_chat.success_count == 45
    assert res_chat.fail_count == 0

    res_notice = client.send_markdown("notice", [f"u{i}" for i in range(120)], "标题", "内容")
    assert notice_sizes == [100, 20]
    assert res_notice.success_count == 120
    assert res_notice.fail_count == 0


def test_update_config_invalidates_cached_token():
    seen_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_keys.append(body["appKey"])
        return httpx.Response(200, json={"accessToken": f"tok-{len(seen_keys)}", "expireIn": 7200})

    client = DingTalkClient(_cfg(), http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert client.get_token() == "tok-1"
    assert client.get_token() == "tok-1"

    client.update_config(
        DingTalkConfig(app_key="key-2", app_secret="secret-2", robot_code="robot-2", agent_id=67890)
    )
    assert client.get_token() == "tok-2"
    assert seen_keys == ["key", "key-2"]


def test_empty_credentials_raise_clear_error():
    client = DingTalkClient(DingTalkConfig(app_key="", app_secret="", robot_code="", agent_id=0))
    with pytest.raises(DingTalkError, match="App Key"):
        client.get_token()
    with pytest.raises(DingTalkError, match="Webhook"):
        client.send_webhook_markdown("标题", "内容")
    client.close()


def test_send_webhook_markdown_with_and_without_sign():
    captured_urls: list[str] = []
    captured_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        captured_bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

    # Without secret
    c1 = DingTalkClient(
        DingTalkConfig(
            app_key="",
            app_secret="",
            robot_code="",
            agent_id=0,
            webhook_url="https://oapi.dingtalk.com/robot/send?access_token=abc",
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res1 = c1.send_webhook_markdown("日报", "内容")
    assert res1.success_count == 1
    assert res1.fail_count == 0
    assert captured_bodies[0] == {"msgtype": "markdown", "markdown": {"title": "日报", "text": "内容"}}
    assert "sign=" not in captured_urls[0]
    assert "access_token=abc" in captured_urls[0]

    # With secret: preserves access_token and appends timestamp + sign
    c2 = DingTalkClient(
        DingTalkConfig(
            app_key="",
            app_secret="",
            robot_code="",
            agent_id=0,
            webhook_url="https://oapi.dingtalk.com/robot/send?access_token=xyz",
            webhook_secret="SECtestsecret",
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res2 = c2.send_webhook_markdown("日报", "内容")
    assert res2.success_count == 1
    assert "access_token=xyz" in captured_urls[1]
    assert "timestamp=" in captured_urls[1]
    assert "sign=" in captured_urls[1]


def test_send_webhook_markdown_error_response():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errcode": 310000, "errmsg": "sign not match"})

    client = DingTalkClient(
        DingTalkConfig(
            app_key="",
            app_secret="",
            robot_code="",
            agent_id=0,
            webhook_url="https://oapi.dingtalk.com/robot/send?access_token=abc",
        ),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    res = client.send_webhook_markdown("日报", "内容")
    assert res.success_count == 0
    assert res.fail_count == 1
    assert "sign not match" in res.error_message

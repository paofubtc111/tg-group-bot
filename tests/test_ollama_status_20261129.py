# -*- coding: utf-8 -*-
"""v4.9 只读端点 GET /api/ollama-status。

覆盖（探测层用 mock，不联网、不调真 Ollama）：
  1. 未认证 → 401（initData 与 X-Admin-Token 都没有）；
  2. 全局地址未设置/为空 → url/ok/status 均为 null，且不做探测；
  3. 探测到 200 → ok true，status 200，url 为全局地址；
  4. 探测到 403 → ok false，status 403（trycloudflare 对机房网络常回 403）；
  5. 探测层失败（返回 None，对应超时/连接异常）→ ok false，status null；
  6. 探测函数本身：真调 _probe_ollama_tags，假 httpx 客户端抛
     asyncio.TimeoutError / httpx.ConnectError 时返回 None，不抛异常；
     正常时返回状态码且请求的 URL 是 {base_url}/api/tags；
  7. 只读：多次调用后全局地址原值不变；checked_at 是 UTC ISO 时间。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_ollama_status_20261129.py
"""

import asyncio
import hashlib
import hmac
import json
import os
import sys
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

os.environ["DATABASE_PATH"] = "/tmp/test_ollama_status_20261129.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token-20261129"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx
from fastapi.testclient import TestClient

from app.api import routes as routes_mod
from app.database.db import (
    close_db,
    get_global_ollama_base_url,
    init_db,
    set_global_ollama_base_url,
)

SUPER = 8449446199
TEST_BOT_TOKEN = "123456:TESTTOKEN"
GLOBAL_URL = "https://global-tunnel-abc.trycloudflare.com"

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name} {detail}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")
    return cond


def sign_init_data(uid):
    user = json.dumps(
        {"id": uid, "first_name": "T", "username": "t"}, separators=(",", ":")
    )
    params = {"auth_date": "1700000000", "user": user}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode({**params, "hash": digest})


def _checked_at_is_utc_iso(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return parsed.tzinfo is not None and parsed.utcoffset().total_seconds() == 0


# ---------------- 端点（探测层 mock） ----------------

async def test_endpoints():
    from app.main import app

    ok = True
    client = TestClient(app)
    anon = TestClient(app)
    client.headers.update({"X-Telegram-Init-Data": sign_init_data(SUPER)})

    # 未认证 401
    r = anon.get("/api/ollama-status")
    ok &= check("GET /api/ollama-status 未认证 401", r.status_code == 401)

    # 全局地址为空 → url/ok/status 均为 null，且不做探测
    await set_global_ollama_base_url("")
    probe = AsyncMock(return_value=200)
    with patch.object(routes_mod, "_probe_ollama_tags", probe):
        r = client.get("/api/ollama-status")
    body = r.json()
    ok &= check("无全局地址时 200", r.status_code == 200, str(r.status_code))
    ok &= check("无全局地址时 url 为 null", body.get("url") is None, str(body))
    ok &= check("无全局地址时 ok 为 null", body.get("ok") is None, str(body))
    ok &= check("无全局地址时 status 为 null", body.get("status") is None, str(body))
    ok &= check("无全局地址时 checked_at 是 UTC ISO 时间",
                _checked_at_is_utc_iso(body.get("checked_at")),
                str(body.get("checked_at")))
    ok &= check("无全局地址时不做探测", probe.call_count == 0,
                f"calls={probe.call_count}")

    # 恢复全局地址，供后面用例使用
    await set_global_ollama_base_url(GLOBAL_URL)

    # 探测到 200 → ok true
    probe = AsyncMock(return_value=200)
    with patch.object(routes_mod, "_probe_ollama_tags", probe):
        r = client.get("/api/ollama-status")
    body = r.json()
    ok &= check("探测 200 时 200", r.status_code == 200)
    ok &= check("探测 200 时 url 为全局地址",
                body.get("url") == GLOBAL_URL, str(body))
    ok &= check("探测 200 时 ok 为 true", body.get("ok") is True, str(body))
    ok &= check("探测 200 时 status 为 200", body.get("status") == 200, str(body))
    ok &= check("探测 200 时 checked_at 是 UTC ISO 时间",
                _checked_at_is_utc_iso(body.get("checked_at")))
    ok &= check("探测 200 时只探测一次且传全局地址",
                probe.call_count == 1
                and probe.call_args.args == (GLOBAL_URL,),
                str(probe.call_args))

    # 探测到 403 → ok false，status 403
    probe = AsyncMock(return_value=403)
    with patch.object(routes_mod, "_probe_ollama_tags", probe):
        r = client.get("/api/ollama-status")
    body = r.json()
    ok &= check("探测 403 时 ok 为 false", body.get("ok") is False, str(body))
    ok &= check("探测 403 时 status 为 403", body.get("status") == 403, str(body))
    ok &= check("探测 403 时 url 仍为全局地址",
                body.get("url") == GLOBAL_URL, str(body))

    # 探测层失败（返回 None，对应超时/连接异常）→ ok false，status null
    probe = AsyncMock(return_value=None)
    with patch.object(routes_mod, "_probe_ollama_tags", probe):
        r = client.get("/api/ollama-status")
    body = r.json()
    ok &= check("探测失败时 ok 为 false", body.get("ok") is False, str(body))
    ok &= check("探测失败时 status 为 null", body.get("status") is None, str(body))
    ok &= check("探测失败时 url 仍为全局地址",
                body.get("url") == GLOBAL_URL, str(body))

    # X-Admin-Token 也能调通
    probe = AsyncMock(return_value=200)
    with patch.object(routes_mod, "_probe_ollama_tags", probe):
        r = client.get("/api/ollama-status",
                       headers={"X-Admin-Token": "test-admin-token-20261129"})
    ok &= check("X-Admin-Token 鉴权 200 且 ok true",
                r.status_code == 200 and r.json().get("ok") is True,
                str(r.status_code))
    return ok


# ---------------- 探测函数本身（假 httpx 客户端） ----------------

class _FakeResp:
    def __init__(self, status_code):
        self.status_code = status_code


class _FakeClient:
    """只 mock httpx.AsyncClient：get 返回指定状态码或抛指定异常。"""

    def __init__(self, status_code=None, exc=None):
        self.status_code = status_code
        self.exc = exc
        self.got_url = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url):
        self.got_url = url
        if self.exc is not None:
            raise self.exc
        return _FakeResp(self.status_code)


async def test_probe_function():
    ok = True

    # 正常：返回状态码，请求的 URL 是 {base_url}/api/tags
    fake = _FakeClient(status_code=200)
    with patch.object(httpx, "AsyncClient",
                      lambda *args, **kwargs: fake):
        status = await routes_mod._probe_ollama_tags(GLOBAL_URL + "/")
    ok &= check("探测函数：200 返回 200", status == 200, str(status))
    ok &= check("探测函数：请求的是 {base_url}/api/tags",
                fake.got_url == GLOBAL_URL + "/api/tags", str(fake.got_url))

    fake = _FakeClient(status_code=403)
    with patch.object(httpx, "AsyncClient",
                      lambda *args, **kwargs: fake):
        status = await routes_mod._probe_ollama_tags(GLOBAL_URL)
    ok &= check("探测函数：403 返回 403", status == 403, str(status))

    # 超时：返回 None，不抛异常
    fake = _FakeClient(exc=asyncio.TimeoutError())
    with patch.object(httpx, "AsyncClient",
                      lambda *args, **kwargs: fake):
        status = await routes_mod._probe_ollama_tags(GLOBAL_URL)
    ok &= check("探测函数：超时返回 None 不抛异常", status is None, str(status))

    # 连接异常：返回 None，不抛异常
    fake = _FakeClient(
        exc=httpx.ConnectError("boom",
                               request=httpx.Request("GET", GLOBAL_URL)))
    with patch.object(httpx, "AsyncClient",
                      lambda *args, **kwargs: fake):
        status = await routes_mod._probe_ollama_tags(GLOBAL_URL)
    ok &= check("探测函数：连接异常返回 None 不抛异常", status is None, str(status))
    return ok


async def main():
    await close_db()
    if os.path.exists("/tmp/test_ollama_status_20261129.db"):
        os.remove("/tmp/test_ollama_status_20261129.db")
    await init_db()
    await set_global_ollama_base_url(GLOBAL_URL)

    ok = True
    ok &= await test_probe_function()
    ok &= await test_endpoints()
    # 只读：多次调用后全局地址原值不变
    ok &= check("只读：调用后全局地址原值不变",
                await get_global_ollama_base_url() == GLOBAL_URL,
                await get_global_ollama_base_url())

    print(f"TOTAL {passed} passed, {failed} failed")
    print("ALL PASS" if ok else "SOME FAILED")
    await close_db()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

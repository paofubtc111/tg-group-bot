# -*- coding: utf-8 -*-
"""_dual_auth 读写权限收紧（v5.12）回归测试。

背景：审计发现 POST /api/ollama-tunnel 漏了写权限校验，任意 Telegram
用户（有效 initData 即可）能改全局 Ollama 地址；GET /api/ollama-tunnel、
/api/ollama-status、/api/llm-allowlist 也对任意 Telegram 用户可读，
隧道地址外露。其余 _dual_auth 写接口（欢迎语/菜单/白名单/面板文字/
图标上传）本来就有 _require_bot_settings_editor。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python -u tests/test_v512_dual_auth_20261204.py

覆盖：
1. 无凭证：4 个端点全部 401。
2. 伪造普通用户（999999999，有效签名）：3 个 GET 与 POST /api/ollama-tunnel
   全部 403，且 POST 不改库里已存的全局地址。
3. 白名单两号（8449446199、5853665560）：3 个 GET 与 POST 全部 200，
   POST 写入的值能再读出来。
4. X-Admin-Token：3 个 GET 与 POST 全部 200。
5. 对照：POST /api/bot-welcome 伪造普通用户仍 403（旧检查没丢）。
6. 看门狗路径：伪造 8449446199 的 initData 写隧道地址 200（看门狗就
   是用这个号签名，不会被新检查拦住）。
"""
import asyncio
import hashlib
import hmac
import json
import os
import sys
from urllib.parse import urlencode

os.environ["DATABASE_PATH"] = "/tmp/test_v512_dual_auth_20261204.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token"
os.environ["WEBAPP_BASE_URL"] = "https://zeustg.xyz"
os.environ["DEV_MODE"] = "false"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.database.db import close_db, get_db, init_db

SUPER = 8449446199
SMALL = 5853665560
STRANGER = 999999999
ADMIN_TOKEN = "test-admin-token"
TEST_BOT_TOKEN = "123456:TESTTOKEN"
G1 = -1001111111111

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    if not cond:
        failures.append(name)
    return cond


def sign_init_data(uid):
    """按 Telegram WebApp 规则给 uid 签一份 X-Telegram-Init-Data。"""
    user = json.dumps(
        {"id": uid, "first_name": "T", "username": "t"}, separators=(",", ":")
    )
    params = {"auth_date": "1700000000", "user": user}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode({**params, "hash": digest})


def auth_headers(uid):
    return {"X-Telegram-Init-Data": sign_init_data(uid)}


ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_v512_dual_auth_20261204.db"):
        os.remove("/tmp/test_v512_dual_auth_20261204.db")
    await init_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (G1, "拥抱A i"),
        )


def run_checks():
    from app.main import app

    client = TestClient(app, raise_server_exceptions=False)
    ok = True

    # 1. 无凭证：全部 401
    ok &= check("无凭证 GET /api/ollama-tunnel 401",
                client.get("/api/ollama-tunnel").status_code == 401)
    ok &= check("无凭证 GET /api/ollama-status 401",
                client.get("/api/ollama-status").status_code == 401)
    ok &= check("无凭证 GET /api/llm-allowlist 401",
                client.get("/api/llm-allowlist").status_code == 401)
    ok &= check("无凭证 POST /api/ollama-tunnel 401",
                client.post("/api/ollama-tunnel",
                            json={"base_url": "https://evil.example"}).status_code == 401)

    # 2. 伪造普通用户：3 个 GET 与 POST 全部 403
    stranger = auth_headers(STRANGER)
    ok &= check("陌生用户 GET /api/ollama-tunnel 403",
                client.get("/api/ollama-tunnel", headers=stranger).status_code == 403)
    ok &= check("陌生用户 GET /api/ollama-status 403",
                client.get("/api/ollama-status", headers=stranger).status_code == 403)
    ok &= check("陌生用户 GET /api/llm-allowlist 403",
                client.get("/api/llm-allowlist", headers=stranger).status_code == 403)
    r = client.post("/api/ollama-tunnel", headers=stranger,
                    json={"base_url": "https://evil.example"})
    ok &= check("陌生用户 POST /api/ollama-tunnel 403", r.status_code == 403)
    # POST 没改库：管理员读出来仍是空
    r = client.get("/api/ollama-tunnel", headers=auth_headers(SUPER))
    ok &= check("陌生用户 POST 后全局地址未变（仍空）",
                r.status_code == 200 and r.json().get("base_url") == "")

    # 3. 白名单两号：全部 200；POST 写入能读出
    for uid in (SUPER, SMALL):
        h = auth_headers(uid)
        ok &= check(f"白名单 {uid} GET /api/ollama-tunnel 200",
                    client.get("/api/ollama-tunnel", headers=h).status_code == 200)
        ok &= check(f"白名单 {uid} GET /api/ollama-status 200",
                    client.get("/api/ollama-status", headers=h).status_code == 200)
        ok &= check(f"白名单 {uid} GET /api/llm-allowlist 200",
                    client.get("/api/llm-allowlist", headers=h).status_code == 200)
    r = client.post("/api/ollama-tunnel", headers=auth_headers(SUPER),
                    json={"base_url": "https://tunnel.example"})
    ok &= check("白名单主号 POST /api/ollama-tunnel 200", r.status_code == 200)
    r = client.get("/api/ollama-tunnel", headers=auth_headers(SUPER))
    ok &= check("POST 写入的地址能再读出来",
                r.status_code == 200 and r.json().get("base_url") == "https://tunnel.example")
    r = client.post("/api/ollama-tunnel", headers=auth_headers(SMALL),
                    json={"base_url": "https://tunnel2.example"})
    ok &= check("白名单小号 POST /api/ollama-tunnel 200（看门狗同号段）",
                r.status_code == 200)

    # 4. X-Admin-Token：全部 200
    ok &= check("admin token GET /api/ollama-tunnel 200",
                client.get("/api/ollama-tunnel", headers=ADMIN_HEADERS).status_code == 200)
    ok &= check("admin token GET /api/ollama-status 200",
                client.get("/api/ollama-status", headers=ADMIN_HEADERS).status_code == 200)
    ok &= check("admin token GET /api/llm-allowlist 200",
                client.get("/api/llm-allowlist", headers=ADMIN_HEADERS).status_code == 200)
    r = client.post("/api/ollama-tunnel", headers=ADMIN_HEADERS,
                    json={"base_url": "https://tunnel3.example"})
    ok &= check("admin token POST /api/ollama-tunnel 200", r.status_code == 200)

    # 5. 对照：旧检查没丢
    r = client.post("/api/bot-welcome", headers=stranger,
                    json={"text": "hi", "buttons": []})
    ok &= check("对照：陌生用户 POST /api/bot-welcome 仍 403", r.status_code == 403)

    # 6. 非法地址仍 400（校验逻辑没被检查盖住）
    r = client.post("/api/ollama-tunnel", headers=auth_headers(SUPER),
                    json={"base_url": "not-a-url"})
    ok &= check("白名单主号 POST 非法地址 400", r.status_code == 400)
    return ok


async def main():
    await fresh_db()
    try:
        ok = run_checks()
    finally:
        await close_db()
    print(f"\n{'ALL PASS' if ok and not failures else 'FAILURES: ' + str(failures)}",
          flush=True)
    sys.exit(0 if ok and not failures else 1)


if __name__ == "__main__":
    asyncio.run(main())

# -*- coding: utf-8 -*-
"""机器人欢迎语/底部菜单接口支持 X-Admin-Token（v4.5）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_bot_settings_admin_token_20261128.py

覆盖：
- GET/POST /api/bot-welcome 与 /api/bot-menu 在 X-Admin-Token 下可读可写；
- 无任何凭证时 401（DEV_MODE 关掉后测）；错 token 时 401；
- ADMIN_SYNC_TOKEN 未配置时 admin 路径不通过（带 token 也 401）；
- 非白名单面板用户写 403（欢迎语/菜单都测），白名单两号写仍通过；
- 校验逻辑对 admin token 调用同样生效：标签未闭合/多余闭合 400、
  url 按钮无链接 400；
- admin token 读与 initData 读返回一致；admin token 写完 initData 读得到新内容。
"""
import asyncio
import hashlib
import hmac
import json
import os
import sys
from urllib.parse import urlencode

os.environ["DATABASE_PATH"] = "/tmp/test_bot_settings_admin_token.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.config import settings
from app.database.db import close_db, get_db, init_db

SUPER = 8449446199
SMALL = 5853665560
OTHER = 333333
ADMIN_TOKEN = "test-admin-token"
TEST_BOT_TOKEN = "123456:TESTTOKEN"

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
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


async def main():
    await close_db()
    if os.path.exists("/tmp/test_bot_settings_admin_token.db"):
        os.remove("/tmp/test_bot_settings_admin_token.db")
    await init_db()

    from app.main import app

    client = TestClient(app)

    # ---------- 1. X-Admin-Token 可读：与 initData 读返回一致 ----------
    r_admin = client.get("/api/bot-welcome", headers=ADMIN_HEADERS)
    check("GET 欢迎语 X-Admin-Token 可读 200", r_admin.status_code == 200)
    r_init = client.get("/api/bot-welcome", headers=auth_headers(SUPER))
    check("GET 欢迎语 initData 可读 200", r_init.status_code == 200)
    check("欢迎语 admin token 读与 initData 读返回一致",
          r_admin.json() == r_init.json())
    r_admin = client.get("/api/bot-menu", headers=ADMIN_HEADERS)
    check("GET 菜单 X-Admin-Token 可读 200", r_admin.status_code == 200)
    r_init = client.get("/api/bot-menu", headers=auth_headers(SUPER))
    check("菜单 admin token 读与 initData 读返回一致",
          r_admin.json() == r_init.json())

    # ---------- 2. X-Admin-Token 可写：写完两边读到同一新内容 ----------
    r = client.post("/api/bot-welcome", headers=ADMIN_HEADERS,
                    json={"text": "admin token 改的欢迎语 <b>粗体</b>",
                          "buttons": [[{"text": "面板", "kind": "webapp"}]]})
    check("POST 欢迎语 X-Admin-Token 可写 200", r.status_code == 200)
    r_admin = client.get("/api/bot-welcome", headers=ADMIN_HEADERS)
    r_init = client.get("/api/bot-welcome", headers=auth_headers(SMALL))
    check("admin token 写欢迎语后 admin 读得到新内容",
          r_admin.json()["bot_welcome"]["text"] == "admin token 改的欢迎语 <b>粗体</b>")
    check("admin token 写欢迎语后 initData 读到同一新内容",
          r_init.json() == r_admin.json())
    r = client.post("/api/bot-menu", headers=ADMIN_HEADERS,
                    json={"enabled": False, "buttons": [[
                        {"text": "➕ Bot 加入群组", "action": "add_to_group",
                         "payload": ""}]]})
    check("POST 菜单 X-Admin-Token 可写 200", r.status_code == 200)
    r_admin = client.get("/api/bot-menu", headers=ADMIN_HEADERS)
    r_init = client.get("/api/bot-menu", headers=auth_headers(SUPER))
    check("admin token 写菜单后读到 enabled=0",
          r_admin.json()["bot_menu"]["enabled"] == 0)
    check("admin token 写菜单后 initData 读到同一内容",
          r_init.json() == r_admin.json())
    # 改回启用，避免影响后续
    r = client.post("/api/bot-menu", headers=ADMIN_HEADERS,
                    json={"enabled": True, "buttons": [[
                        {"text": "➕ Bot 加入群组", "action": "add_to_group",
                         "payload": ""}]]})
    check("POST 菜单 X-Admin-Token 改回启用 200", r.status_code == 200)

    # ---------- 3. 无凭证 / 错 token / 未配置 ADMIN_SYNC_TOKEN 时 401 ----------
    settings.DEV_MODE = False
    try:
        r = client.get("/api/bot-welcome")
        check("GET 欢迎语无凭证时 401", r.status_code == 401)
        r = client.get("/api/bot-menu")
        check("GET 菜单无凭证时 401", r.status_code == 401)
        r = client.post("/api/bot-welcome",
                        json={"text": "x", "buttons": []})
        check("POST 欢迎语无凭证时 401", r.status_code == 401)
        r = client.post("/api/bot-menu",
                        json={"enabled": True, "buttons": []})
        check("POST 菜单无凭证时 401", r.status_code == 401)
        r = client.get("/api/bot-welcome",
                       headers={"X-Admin-Token": "wrong-token"})
        check("GET 欢迎语错 token 时 401", r.status_code == 401)
        r = client.post("/api/bot-welcome",
                        headers={"X-Admin-Token": "wrong-token"},
                        json={"text": "x", "buttons": []})
        check("POST 欢迎语错 token 时 401", r.status_code == 401)
        # ADMIN_SYNC_TOKEN 未配置：admin 路径不通过
        saved_token = settings.ADMIN_SYNC_TOKEN
        settings.ADMIN_SYNC_TOKEN = ""
        try:
            r = client.get("/api/bot-welcome", headers=ADMIN_HEADERS)
            check("ADMIN_SYNC_TOKEN 未配置时带 token 读也 401",
                  r.status_code == 401)
            r = client.post("/api/bot-menu", headers=ADMIN_HEADERS,
                            json={"enabled": True, "buttons": []})
            check("ADMIN_SYNC_TOKEN 未配置时带 token 写也 401",
                  r.status_code == 401)
        finally:
            settings.ADMIN_SYNC_TOKEN = saved_token
    finally:
        settings.DEV_MODE = True
    check("ADMIN_SYNC_TOKEN 恢复后 admin token 又能读",
          client.get("/api/bot-welcome",
                     headers=ADMIN_HEADERS).status_code == 200)

    # ---------- 4. 写权限不放宽：非白名单 403，白名单仍通过 ----------
    r = client.post("/api/bot-welcome", headers=auth_headers(OTHER),
                    json={"text": "别人想改", "buttons": []})
    check("POST 欢迎语非白名单用户 403", r.status_code == 403)
    r = client.post("/api/bot-menu", headers=auth_headers(OTHER),
                    json={"enabled": False, "buttons": []})
    check("POST 菜单非白名单用户 403", r.status_code == 403)
    r = client.get("/api/bot-welcome", headers=ADMIN_HEADERS)
    check("403 后欢迎语内容没被改掉",
          r.json()["bot_welcome"]["text"] == "admin token 改的欢迎语 <b>粗体</b>")
    for uid in (SUPER, SMALL):
        r = client.post("/api/bot-welcome", headers=auth_headers(uid),
                        json={"text": f"用户 {uid} 改的欢迎语",
                              "buttons": []})
        check(f"POST 欢迎语白名单用户 {uid} 仍通过 200",
              r.status_code == 200)
        r = client.post("/api/bot-menu", headers=auth_headers(uid),
                        json={"enabled": True, "buttons": [[
                            {"text": "➕ Bot 加入群组",
                             "action": "add_to_group", "payload": ""}]]})
        check(f"POST 菜单白名单用户 {uid} 仍通过 200", r.status_code == 200)

    # ---------- 5. 校验逻辑对 admin token 调用同样生效 ----------
    r = client.post("/api/bot-welcome", headers=ADMIN_HEADERS,
                    json={"text": "你好 <b>世界", "buttons": []})
    check("admin token 未闭合 <b> 返回 400", r.status_code == 400)
    r = client.post("/api/bot-welcome", headers=ADMIN_HEADERS,
                    json={"text": "你好世界</b>", "buttons": []})
    check("admin token 多余闭合 </b> 返回 400", r.status_code == 400)
    r = client.post("/api/bot-welcome", headers=ADMIN_HEADERS,
                    json={"text": "x", "buttons": [[
                        {"text": "外链", "kind": "url", "url": ""}]]})
    check("admin token url 按钮没填链接返回 400", r.status_code == 400)
    r = client.post("/api/bot-welcome", headers=ADMIN_HEADERS,
                    json={"text": "看 <a href=\"https://t.me/x\">链接</a> 配对",
                          "buttons": [[{"text": "官网", "kind": "url",
                                       "url": "https://example.com",
                                       "style": "success"}]]})
    check("admin token 配对标签 + url 按钮保存 200", r.status_code == 200)
    r = client.get("/api/bot-welcome", headers=auth_headers(SUPER))
    check("admin token 校验通过的保存能被 initData 读到",
          r.json()["bot_welcome"]["text"] == "看 <a href=\"https://t.me/x\">链接</a> 配对")

    await close_db()
    print()
    if failures:
        print(f"FAILED: {len(failures)} 项: {failures}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    asyncio.run(main())

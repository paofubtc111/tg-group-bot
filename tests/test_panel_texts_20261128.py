# -*- coding: utf-8 -*-
"""面板全局文字修改 v4.4（bot 侧）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_panel_texts_20261128.py

覆盖：
- 种子覆盖 HUB_MODULES 全部 title/desc（无遗漏、无重复 key，文案与面板一字不差）；
- GET /api/panel-texts 首次调用自动播种并返回全量（key/text/group_label）；
- POST upsert 生效（改完 GET 能读到新文案，种子占位符保留）；
- POST 拒绝：未知 key 400、空 text 400、占位符缺失 400，且不合法的那条不落库；
- POST 鉴权：8449446199 和 5853665560 放行，其他人 403；
- X-Admin-Token 可读可写，错 token + 无签名时 401；
- 前端 tx() 回退：取不到 key 返回 key 本身不抛错；取得到返回默认文案；
  占位符替换 {xxx} 正常工作（node 实跑 index.html 里抽出的 tx 函数）。
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlencode

os.environ["DATABASE_PATH"] = "/tmp/test_panel_texts.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token-xyz"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.config import settings
from app.database.db import close_db, get_db, init_db
from app.panel_texts import DEFAULT_PANEL_TEXTS, panel_text_placeholders

SUPER = 8449446199
SMALL = 5853665560
OTHER = 333333
ADMIN_TOKEN = "test-admin-token-xyz"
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


async def main():
    await close_db()
    if os.path.exists("/tmp/test_panel_texts.db"):
        os.remove("/tmp/test_panel_texts.db")
    await init_db()

    from app.main import app

    client = TestClient(app)

    # ---------- 1. 种子覆盖 HUB_MODULES ----------
    html_path = os.path.join(
        os.path.dirname(__file__), "..", "app", "web", "templates", "index.html"
    )
    html = open(html_path, encoding="utf-8").read()
    hm = re.search(r"const HUB_MODULES = \[(.*?)\n    \];", html, re.S)
    assert hm, "index.html 里找不到 HUB_MODULES"
    entries = re.findall(
        r"\{\s*id: '([^']+)',\s*icon: '([^']*)',\s*titleKey: '([^']*)',\s*"
        r"descKey: '([^']*)',\s*keywords: '([^']*)',\s*badgeKey: '([^']+)',\s*"
        r"category: '([^']+)'\s*\}",
        hm.group(1),
    )
    check("HUB_MODULES 共 28 个模块（v5.19 起面板去掉机器人欢迎语）", len(entries) == 28)
    ok = True
    for mid, icon, title_key, desc_key, kw, badge, cat in entries:
        if title_key != f"mod.{mid}.title" or desc_key != f"mod.{mid}.desc":
            ok = False
        elif title_key not in DEFAULT_PANEL_TEXTS:
            ok = False
        elif desc_key not in DEFAULT_PANEL_TEXTS:
            ok = False
        elif DEFAULT_PANEL_TEXTS[title_key]["group_label"] != cat:
            ok = False
    check("种子覆盖全部 29 模块 title/desc（titleKey/descKey 指向种子）", ok)
    check("模块名种子抽查：AI 新闻早报 / 积分管理 / 验证黑名单",
          DEFAULT_PANEL_TEXTS["mod.ai-news.title"]["text"] == "AI 新闻早报"
          and DEFAULT_PANEL_TEXTS["mod.points.title"]["text"] == "积分管理"
          and DEFAULT_PANEL_TEXTS["mod.blacklist.title"]["text"] == "验证黑名单")
    check("模块说明种子抽查与 v4.3 原文一字不差",
          DEFAULT_PANEL_TEXTS["mod.ai-news.desc"]["text"]
          == "每日 09:00 昨日 AI 大事件 + 新模型/突发快讯自动推送到群"
          and DEFAULT_PANEL_TEXTS["mod.points.desc"]["text"]
          == "发言/签到积分规则、积分设置、余额排行与 30 天流水"
          and DEFAULT_PANEL_TEXTS["mod.blacklist.desc"]["text"]
          == "验证超时被永久禁言的用户列表，可一键解除禁言")
    check("种子 key 无重复", len(DEFAULT_PANEL_TEXTS) == len(set(DEFAULT_PANEL_TEXTS)))
    check("种子条目数 > 500", len(DEFAULT_PANEL_TEXTS) > 500)
    check("中枢标题种子与线上一致",
          DEFAULT_PANEL_TEXTS["hub.title"]["text"] == "群管与 AI 控制中枢")
    check("搜索 placeholder 种子与线上一致（v5.15 泛匹配说明）",
          DEFAULT_PANEL_TEXTS["hub.search_placeholder"]["text"]
          == "搜索功能模块（可以泛匹配关键词，如验证进群、娱乐功能等）...")
    check("占位符种子齐全（{mention}/{group_title}）",
          panel_text_placeholders(
              DEFAULT_PANEL_TEXTS["ui.templates.ph03"]["text"])
          == {"mention", "group_title"})

    # init_db 已播种：库里条数 == 种子条数
    async with get_db() as db:
        row = await db.fetchrow("SELECT COUNT(*) AS cnt FROM panel_texts")
    check("init_db 播种后库里条数 == 种子条数",
          int(row["cnt"]) == len(DEFAULT_PANEL_TEXTS))

    # ---------- 2. GET 首次调用自动播种 ----------
    async with get_db() as db:
        await db.execute("DELETE FROM panel_texts")
        row = await db.fetchrow("SELECT COUNT(*) AS cnt FROM panel_texts")
    check("清空后表为空", int(row["cnt"]) == 0)
    r = client.get("/api/panel-texts", headers=auth_headers(SUPER))
    check("GET /api/panel-texts 200", r.status_code == 200)
    items = r.json().get("items", [])
    check("GET 表空时自动播种并返回全量", len(items) == len(DEFAULT_PANEL_TEXTS))
    by_key = {it["key"]: it for it in items}
    check("GET 返回条目含 key/text/group_label",
          all(set(("key", "text", "group_label")) <= set(it) for it in items))
    check("GET hub.title 文案正确",
          by_key.get("hub.title", {}).get("text") == "群管与 AI 控制中枢")
    check("GET mod.ai-news.title 文案正确",
          by_key.get("mod.ai-news.title", {}).get("text") == "AI 新闻早报")
    async with get_db() as db:
        row = await db.fetchrow("SELECT COUNT(*) AS cnt FROM panel_texts")
    check("GET 播种后库里条数恢复", int(row["cnt"]) == len(DEFAULT_PANEL_TEXTS))

    # X-Admin-Token 可读
    r = client.get("/api/panel-texts", headers={"X-Admin-Token": ADMIN_TOKEN})
    check("GET X-Admin-Token 可读 200", r.status_code == 200)
    # 未认证：DEV_MODE 关掉时 401
    settings.DEV_MODE = False
    try:
        r = client.get("/api/panel-texts")
        check("GET 无签名无 token 时 401", r.status_code == 401)
    finally:
        settings.DEV_MODE = True

    # ---------- 3. POST upsert / 校验 / 鉴权 ----------
    r = client.post("/api/panel-texts", headers=auth_headers(SUPER),
                    json={"items": [{"key": "hub.title", "text": "群管中枢·测试"}]})
    check("POST 超级管理员放行 200", r.status_code == 200)
    check("POST 返回更新条数 1", r.json().get("updated") == 1)
    r = client.get("/api/panel-texts", headers=auth_headers(SUPER))
    check("POST upsert 生效，GET 读到新文案",
          {it["key"]: it for it in r.json()["items"]}.get("hub.title", {}).get("text")
          == "群管中枢·测试")
    r = client.post("/api/panel-texts", headers=auth_headers(SMALL),
                    json={"items": [{"key": "hub.title", "text": "群管与 AI 控制中枢"}]})
    check("POST 小号放行 200 且改回原文案", r.status_code == 200)

    r = client.post("/api/panel-texts", headers=auth_headers(OTHER),
                    json={"items": [{"key": "hub.title", "text": "别人想改"}]})
    check("POST 其他人 403", r.status_code == 403)
    r = client.get("/api/panel-texts", headers=auth_headers(SUPER))
    check("403 后文案没被改掉",
          {it["key"]: it for it in r.json()["items"]}.get("hub.title", {}).get("text")
          == "群管与 AI 控制中枢")

    r = client.post("/api/panel-texts", headers=auth_headers(SUPER),
                    json={"items": [{"key": "no.such.key", "text": "x"}]})
    check("POST 未知 key 400", r.status_code == 400)
    r = client.post("/api/panel-texts", headers=auth_headers(SUPER),
                    json={"items": [{"key": "hub.title", "text": "   "}]})
    check("POST 空 text 400", r.status_code == 400)
    r = client.post("/api/panel-texts", headers=auth_headers(SUPER),
                    json={"items": [{"key": "ui.templates.ph03",
                                     "text": "欢迎加入！"}]})
    check("POST 占位符缺失 400", r.status_code == 400)
    r = client.post("/api/panel-texts", headers=auth_headers(SUPER),
                    json={"items": [{"key": "ui.templates.ph03",
                                     "text": "欢迎 {mention} 加入 <b>{group_title}</b>！"}]})
    check("POST 占位符齐全可保存 200", r.status_code == 200)
    # 不合法的那条不落库：先写一条合法的，再混一条非法的整包拒绝
    r = client.post("/api/panel-texts", headers=auth_headers(SUPER),
                    json={"items": [{"key": "hub.subtitle", "text": "改过的副标题"},
                                    {"key": "no.such.key", "text": "x"}]})
    check("POST 整包有一条非法就 400", r.status_code == 400)
    r = client.get("/api/panel-texts", headers=auth_headers(SUPER))
    check("POST 整包拒绝后合法那条也不落库",
          {it["key"]: it for it in r.json()["items"]}.get("hub.subtitle", {}).get("text")
          == "验证 · 欢迎 · 拦截 · 自动回复 · 定时 · 订阅 · 统计 · Ollama")

    # X-Admin-Token 可写；错 token 403/401
    r = client.post("/api/panel-texts", headers={"X-Admin-Token": ADMIN_TOKEN},
                    json={"items": [{"key": "hub.title", "text": "群管与 AI 控制中枢"}]})
    check("POST X-Admin-Token 可写 200", r.status_code == 200)
    settings.DEV_MODE = False
    try:
        r = client.post("/api/panel-texts", headers={"X-Admin-Token": "wrong"},
                        json={"items": [{"key": "hub.title", "text": "x"}]})
        check("POST 错 token 无签名时 401", r.status_code == 401)
    finally:
        settings.DEV_MODE = True

    # ---------- 4. 前端 tx() 回退（node 实跑 index.html 里的 tx） ----------
    m = re.search(r"const DEFAULT_PANEL_TEXTS = (\{.*?\});\n", html)
    assert m, "index.html 里找不到内嵌 DEFAULT_PANEL_TEXTS"
    js_defaults = json.loads(m.group(1))
    check("前端内嵌默认字典与 Python 种子一字不差",
          js_defaults == {k: v["text"] for k, v in DEFAULT_PANEL_TEXTS.items()})
    tx_src = re.search(
        r"function tx\(key, vars\) \{(.*?)\n    \}\n", html, re.S)
    assert tx_src, "index.html 里找不到 tx()"
    node_script = (
        "const DEFAULT_PANEL_TEXTS = " + json.dumps(js_defaults, ensure_ascii=False) + ";\n"
        "let panelTexts = { ...DEFAULT_PANEL_TEXTS };\n"
        "function tx(key, vars) {" + tx_src.group(1) + "\n    }\n"
        "const assert = require('assert');\n"
        "assert.strictEqual(tx('hub.title'), '群管与 AI 控制中枢');\n"
        "assert.strictEqual(tx('mod.ai-news.title'), 'AI 新闻早报');\n"
        "assert.strictEqual(tx('no.such.key'), 'no.such.key');\n"
        "assert.strictEqual(tx('ui.templates.ph03', {mention: '@x', group_title: 'G'}), "
        "'欢迎 @x 加入 <b>G</b>！');\n"
        "panelTexts['hub.title'] = '库里改过的标题';\n"
        "assert.strictEqual(tx('hub.title'), '库里改过的标题');\n"
        "delete panelTexts['hub.title'];\n"
        "assert.strictEqual(tx('hub.title'), '群管与 AI 控制中枢');\n"
        "console.log('TX_OK');\n"
    )
    proc = subprocess.run(["node", "-e", node_script],
                          capture_output=True, text=True, timeout=30)
    check("前端 tx() 回退逻辑 node 实跑通过",
          proc.returncode == 0 and "TX_OK" in proc.stdout)
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)

    await close_db()
    print()
    if failures:
        print(f"FAILED: {len(failures)} 项: {failures}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    asyncio.run(main())

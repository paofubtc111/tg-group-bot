# -*- coding: utf-8 -*-
"""v4.8 全局 Ollama 隧道地址 + 早报集中生成 + 邀请链接自动拉取 + 本地模型白名单。

覆盖：
  A. 回退链（白名单版）：本群单独地址 → 白名单群走全局地址 → 默认值；
     全局地址启动播种（拥抱A i 那行 https trycloudflare 地址，仅全局为空时）；
     白名单种子（三个群）与表非空不覆盖；
  A2. 白名单门（聊天 LLM）：白名单+enabled=1 才回；不在白名单+enabled=1
     不回；白名单+enabled=0 不回；移除后立即失效；私聊不受限；
  A3. 端点：/api/ollama-tunnel（GET/POST、非法地址 400、未认证 401）；
     /api/llm-allowlist（GET 带群名、POST 写权限 403、未知群 404）；
     GET /api/admin/groups 带 invite_link 字段；
  B. 早报只生成一次：2 个开了早报的群（不在白名单，证明白名单不管早报），
     mock Ollama 只被调一次，文本相同；Ollama 失败时 fallback 也只生成一次；
  C. 邀请辅助函数：已有存值 → 零 Telegram 调用；getChat 有链接 → 存入且
     不调 export；getChat 无链接 → export 只调一次；第二次调用 → 不再调
     export；非管理员 → None；get_chat_member 异常 → None；启动回填。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_global_ollama_digest_invite_20261129.py
全是本地逻辑，不联网、不调真 Ollama（query_ollama_chat 用假函数替掉，
Telegram 调用全用 FakeBot）。
"""

import asyncio
import hashlib
import hmac
import json
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

os.environ["DATABASE_PATH"] = "/tmp/test_global_ollama_digest_invite_20261129.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token-20261129"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.bot.handlers import ai_news
from app.bot.handlers.invite_link import (
    backfill_missing_invite_links,
    refresh_group_invite_link,
)
from app.bot.handlers.llm_chat import _is_llm_chat_allowed
from app.config import settings
from app.database.db import (
    LLM_ALLOWLIST_SEED_GROUPS,
    _ensure_llm_allowlist_seed,
    close_db,
    ensure_group_initialized,
    get_db,
    get_global_ollama_base_url,
    get_group_llm,
    get_llm_allowlist,
    init_db,
    is_group_llm_allowed,
    set_global_ollama_base_url,
    set_llm_allowlist,
)

SUPER = 8449446199
SMALL = 5853665560
OTHER = 333333
TEST_BOT_TOKEN = "123456:TESTTOKEN"

# 种子白名单群
G_A = -1004496842671  # 拥抱A i（也是全局地址播种来源群）
G_B = -1003110171844  # FoxAI
G_C = -1006044345690  # Ant.AI
G_OTHER = -100999888777  # 不在白名单的群
D1 = -100222333444  # 早报群 1（不在白名单）
D2 = -100222333445  # 早报群 2（不在白名单）
I1 = -100333444555  # 邀请链接群 1（bot 是管理员）
I2 = -100333444556  # 邀请链接群 2（bot 是普通成员）

GLOBAL_URL = "https://global-tunnel-abc.trycloudflare.com"
CUSTOM_URL = "https://custom-llm.example.com:11434"
SEED_URL = "https://seed-tunnel-xyz.trycloudflare.com"

CST = ZoneInfo("Asia/Shanghai")

CHINESE_DIGEST = (
    "📰 昨日 AI 大事件（11月28日）\n\n"
    "<b>GPT-5 发布新版本</b>\n"
    "OpenAI 发布了新版本，推理能力明显提升，开发者可以直接调用。\n"
    "<a href=\"https://example.com/a\">原文</a>\n\n"
    "<b>Qwen 开源新模型</b>\n"
    "新模型在多个榜单上超过了同尺寸的开源模型，适合本地部署。\n"
    "<a href=\"https://example.com/b\">原文</a>"
)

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


async def _set_llm_base_url(group_id, base_url):
    async with get_db() as db:
        await db.execute(
            "UPDATE group_llm_settings SET base_url = ? WHERE group_id = ?",
            (base_url, group_id),
        )


async def _set_invite_link(group_id, link):
    async with get_db() as db:
        await db.execute(
            "UPDATE group_settings SET invite_link = ? WHERE group_id = ?",
            (link, group_id),
        )


async def _get_invite_link(group_id):
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT invite_link FROM group_settings WHERE group_id = ?",
            (group_id,),
        )
    return (row.get("invite_link") or "") if row else ""


# ---------------- A. 白名单种子 ----------------

async def test_allowlist_seed():
    ok = True
    ids = await get_llm_allowlist()
    ok &= check("init_db 后白名单种子就是三个群",
                sorted(ids) == sorted(LLM_ALLOWLIST_SEED_GROUPS), str(ids))
    # 表非空时再跑种子不覆盖：加一个群后仍保留
    await set_llm_allowlist(G_OTHER, True)
    await _ensure_llm_allowlist_seed()
    ids = await get_llm_allowlist()
    ok &= check("表非空时种子不覆盖（后加的群还在）",
                G_OTHER in ids and len(ids) == 4, str(ids))
    await set_llm_allowlist(G_OTHER, False)
    return ok


# ---------------- A. 全局地址启动播种 ----------------

async def test_global_seed():
    ok = True
    await set_global_ollama_base_url("")
    await _set_llm_base_url(G_A, SEED_URL)
    await ai_news.ensure_global_ollama_seed()
    ok &= check("全局为空时从拥抱A i 那行播种 https 隧道地址",
                await get_global_ollama_base_url() == SEED_URL)
    # 已有全局值时绝不覆盖
    await set_global_ollama_base_url("https://keep.example.com")
    await _set_llm_base_url(G_A, "https://other-tunnel.trycloudflare.com")
    await ai_news.ensure_global_ollama_seed()
    ok &= check("已有全局值时播种不覆盖",
                await get_global_ollama_base_url() == "https://keep.example.com")
    # 播种源不是 https 隧道地址时不播种
    await set_global_ollama_base_url("")
    await _set_llm_base_url(G_A, settings.OLLAMA_BASE_URL)
    await ai_news.ensure_global_ollama_seed()
    ok &= check("播种源是默认占位地址时不播种",
                await get_global_ollama_base_url() == "")
    return ok


# ---------------- A3. 端点 ----------------

def test_endpoints():
    from app.main import app

    ok = True
    client = TestClient(app)
    anon = TestClient(app)

    def as_user(uid):
        client.headers.update({"X-Telegram-Init-Data": sign_init_data(uid)})

    # /api/ollama-tunnel
    r = anon.get("/api/ollama-tunnel")
    ok &= check("GET /api/ollama-tunnel 未认证 401", r.status_code == 401)
    as_user(SUPER)
    r = client.get("/api/ollama-tunnel")
    ok &= check("GET /api/ollama-tunnel 200 且初始为空",
                r.status_code == 200 and r.json().get("base_url") == "")
    r = client.post("/api/ollama-tunnel", json={"base_url": "not a url"})
    ok &= check("POST 隧道地址非法字符串 400", r.status_code == 400)
    r = client.post("/api/ollama-tunnel", json={"base_url": "ftp://x.example.com"})
    ok &= check("POST 隧道地址非 http(s) 400", r.status_code == 400)
    r = client.post("/api/ollama-tunnel", json={"base_url": GLOBAL_URL})
    ok &= check("POST 隧道地址合法 200",
                r.status_code == 200 and r.json().get("base_url") == GLOBAL_URL)
    r = client.get("/api/ollama-tunnel")
    ok &= check("GET 隧道地址返回刚写入的值",
                r.json().get("base_url") == GLOBAL_URL)

    # /api/llm-allowlist
    r = client.get("/api/llm-allowlist")
    got = r.json().get("allowed_groups", [])
    got_ids = sorted(g["group_id"] for g in got)
    ok &= check("GET 白名单 200 且是三个种子群",
                r.status_code == 200 and got_ids == sorted(LLM_ALLOWLIST_SEED_GROUPS),
                str(got_ids))
    titles = {g["group_id"]: g.get("group_title") for g in got}
    ok &= check("GET 白名单带群名",
                titles.get(G_A) == "拥抱A i" and titles.get(G_B) == "FoxAI",
                str(titles))
    as_user(OTHER)
    r = client.post("/api/llm-allowlist", json={"group_id": G_A, "allowed": False})
    ok &= check("POST 白名单非两个号写 403", r.status_code == 403)
    as_user(SUPER)
    r = client.post("/api/llm-allowlist",
                    json={"group_id": -100000000999, "allowed": True})
    ok &= check("POST 白名单未知群 404", r.status_code == 404)
    r = client.post("/api/llm-allowlist", json={"group_id": G_OTHER, "allowed": True})
    ok &= check("POST 白名单加群 200",
                r.status_code == 200 and r.json().get("allowed") is True)
    r = client.get("/api/llm-allowlist")
    ok &= check("加群后 GET 白名单里有它",
                G_OTHER in [g["group_id"] for g in r.json().get("allowed_groups", [])])
    r = client.post("/api/llm-allowlist", json={"group_id": G_OTHER, "allowed": False})
    ok &= check("POST 白名单移除 200",
                r.status_code == 200 and r.json().get("allowed") is False)

    # GET /api/admin/groups 带 invite_link
    r = client.get("/api/admin/groups",
                   headers={"X-Admin-Token": "test-admin-token-20261129"})
    groups = r.json().get("groups", []) if r.status_code == 200 else []
    ok &= check("GET /api/admin/groups 200", r.status_code == 200)
    ok &= check("admin/groups 每个群都有 invite_link 字段",
                groups and all("invite_link" in g for g in groups))
    ok &= check("admin/groups invite_link 初始为空字符串",
                all(g.get("invite_link") == "" for g in groups))
    return ok


# ---------------- A. 回退链（白名单版） ----------------

async def test_fallback_chain():
    ok = True
    await set_global_ollama_base_url(GLOBAL_URL)
    # 本群单独地址优先（即使全局已设置）
    await _set_llm_base_url(G_A, CUSTOM_URL)
    url, _ = await get_group_llm(G_A)
    ok &= check("回退链：本群单独地址优先", url == CUSTOM_URL, url)
    # 白名单群 + 默认占位地址 → 全局地址
    await _set_llm_base_url(G_B, settings.OLLAMA_BASE_URL)
    url, _ = await get_group_llm(G_B)
    ok &= check("回退链：白名单群走全局地址", url == GLOBAL_URL, url)
    # 不在白名单的群 + 默认占位地址 → 默认地址（不跟全局）
    await _set_llm_base_url(G_OTHER, settings.OLLAMA_BASE_URL)
    url, _ = await get_group_llm(G_OTHER)
    ok &= check("回退链：不在白名单的群不走全局地址",
                url == settings.OLLAMA_BASE_URL, url)
    # 不在白名单的群，自己配了单独地址仍生效
    await _set_llm_base_url(G_OTHER, CUSTOM_URL)
    url, _ = await get_group_llm(G_OTHER)
    ok &= check("回退链：不在白名单但配了单独地址仍用自己的", url == CUSTOM_URL, url)
    # 白名单群 + 全局为空 → 默认地址
    await set_global_ollama_base_url("")
    await _set_llm_base_url(G_B, settings.OLLAMA_BASE_URL)
    url, _ = await get_group_llm(G_B)
    ok &= check("回退链：全局为空时白名单群回默认地址",
                url == settings.OLLAMA_BASE_URL, url)
    # 从白名单移除后立即失效
    await set_global_ollama_base_url(GLOBAL_URL)
    url, _ = await get_group_llm(G_B)
    ok &= check("移除白名单前白名单群走全局地址", url == GLOBAL_URL, url)
    await set_llm_allowlist(G_B, False)
    url, _ = await get_group_llm(G_B)
    ok &= check("从白名单移除后立即不再走全局地址",
                url == settings.OLLAMA_BASE_URL, url)
    await set_llm_allowlist(G_B, True)
    await _set_llm_base_url(G_OTHER, settings.OLLAMA_BASE_URL)
    return ok


# ---------------- A2. 白名单门（聊天 LLM） ----------------

async def test_chat_gate():
    ok = True
    cfg_on = {"enabled": 1}
    cfg_off = {"enabled": 0}
    ok &= check("白名单门：白名单+enabled=1 回",
                await _is_llm_chat_allowed(G_B, cfg_on, True) is True)
    ok &= check("白名单门：不在白名单+enabled=1 不回",
                await _is_llm_chat_allowed(G_OTHER, cfg_on, True) is False)
    ok &= check("白名单门：白名单+enabled=0 不回",
                await _is_llm_chat_allowed(G_B, cfg_off, True) is False)
    ok &= check("白名单门：私聊不受白名单限制",
                await _is_llm_chat_allowed(12345, cfg_on, False) is True)
    await set_llm_allowlist(G_B, False)
    ok &= check("白名单门：从白名单移除后立即失效",
                await _is_llm_chat_allowed(G_B, cfg_on, True) is False)
    await set_llm_allowlist(G_B, True)
    ok &= check("白名单门：加回白名单后恢复",
                await _is_llm_chat_allowed(G_B, cfg_on, True) is True)
    return ok


# ---------------- B. 早报只生成一次 ----------------

class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, disable_web_page_preview=None, **kw):
        self.sent.append({"chat_id": chat_id, "text": text})


async def _seed_digest_data():
    yesterday = (datetime.now(CST).date() - timedelta(days=1)).isoformat()
    async with get_db() as db:
        for gid in (D1, D2):
            await db.execute(
                "INSERT OR REPLACE INTO ai_news_settings "
                "(group_id, daily_enabled, daily_time, breaking_enabled, last_digest_date) "
                "VALUES (?, 1, '00:00', 0, '')",
                (gid,),
            )
        await db.execute("DELETE FROM ai_news_items")
        for i, title in enumerate(("GPT-5 发布新版本", "Qwen 开源新模型")):
            await db.execute(
                "INSERT INTO ai_news_items "
                "(source, title, link, published_at, fetched_at, summary) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("TechCrunch AI", title, f"https://example.com/{i}",
                 yesterday, yesterday + "T10:00:00", "摘要"),
            )


async def test_digest_once():
    ok = True
    await _seed_digest_data()
    await set_global_ollama_base_url(GLOBAL_URL)

    def make_fake(results):
        calls = []

        async def fake(base_url, model_name, system_prompt, history, user_prompt):
            calls.append(base_url)
            return results[len(calls) - 1]

        fake.calls = calls
        return fake

    # 正常：中文摘要只生成一次，两群收到同一份文本
    fake = make_fake([CHINESE_DIGEST])
    bot = FakeBot()
    with patch.object(ai_news, "query_ollama_chat", fake):
        await ai_news.send_daily_digest(bot)
    ok &= check("早报：2 个群只调一次 Ollama", len(fake.calls) == 1,
                f"calls={len(fake.calls)}")
    ok &= check("早报：Ollama 走全局隧道地址",
                fake.calls and fake.calls[0] == GLOBAL_URL, str(fake.calls))
    ok &= check("早报：两群都收到", len(bot.sent) == 2, str(len(bot.sent)))
    ok &= check("早报：两群文本完全相同",
                len(bot.sent) == 2 and bot.sent[0]["text"] == bot.sent[1]["text"])
    ok &= check("早报：文本就是生成的那份摘要",
                len(bot.sent) == 2 and bot.sent[0]["text"] == CHINESE_DIGEST)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT group_id, last_digest_date FROM ai_news_settings "
            "WHERE group_id IN (?, ?)", (D1, D2)
        )
    today = datetime.now(CST).date().isoformat()
    ok &= check("早报：两群 last_digest_date 都已记",
                len(rows) == 2 and all(r["last_digest_date"] == today for r in rows))

    # Ollama 失败：fallback 也只生成一次（一次调用返回 None），两群同文
    await _seed_digest_data()
    fake2 = make_fake([None])
    bot2 = FakeBot()
    with patch.object(ai_news, "query_ollama_chat", fake2):
        await ai_news.send_daily_digest(bot2)
    ok &= check("早报 fallback：Ollama 只调一次", len(fake2.calls) == 1)
    ok &= check("早报 fallback：两群都收到同一份标题清单",
                len(bot2.sent) == 2 and bot2.sent[0]["text"] == bot2.sent[1]["text"]
                and "AI 摘要服务暂未就绪" in bot2.sent[0]["text"])
    return ok


# ---------------- C. 邀请链接 ----------------

class FakeTgBot:
    """按群返回不同行为的假 Bot：member_by_chat / link_by_chat / export_by_chat。"""

    def __init__(self, member_by_chat=None, link_by_chat=None,
                 export_by_chat=None, raise_member=False):
        self.id = 123456
        self.member_by_chat = member_by_chat or {}
        self.link_by_chat = link_by_chat or {}
        self.export_by_chat = export_by_chat or {}
        self.raise_member = raise_member
        self.member_calls = 0
        self.chat_calls = 0
        self.export_calls = 0

    async def get_me(self):
        return SimpleNamespace(id=self.id)

    async def get_chat_member(self, chat_id, user_id):
        self.member_calls += 1
        if self.raise_member:
            raise RuntimeError("getChatMember boom")
        return SimpleNamespace(
            status=self.member_by_chat.get(chat_id, "administrator"))

    async def get_chat(self, chat_id):
        self.chat_calls += 1
        return SimpleNamespace(invite_link=self.link_by_chat.get(chat_id))

    async def export_chat_invite_link(self, chat_id):
        self.export_calls += 1
        return self.export_by_chat.get(chat_id)


async def test_invite_link():
    ok = True
    # 已有存值 → 零 Telegram 调用
    await _set_invite_link(I1, "https://t.me/+stored")
    bot = FakeTgBot()
    out = await refresh_group_invite_link(bot, I1)
    ok &= check("邀请：已有存值直接返回",
                out == "https://t.me/+stored", str(out))
    ok &= check("邀请：已有存值零 Telegram 调用",
                bot.member_calls == 0 and bot.chat_calls == 0
                and bot.export_calls == 0)

    # getChat 有链接 → 存入且不调 export
    await _set_invite_link(I1, "")
    bot = FakeTgBot(link_by_chat={I1: "https://t.me/+fromchat"})
    out = await refresh_group_invite_link(bot, I1)
    ok &= check("邀请：getChat 有链接返回它", out == "https://t.me/+fromchat")
    ok &= check("邀请：getChat 有链接已存入",
                await _get_invite_link(I1) == "https://t.me/+fromchat")
    ok &= check("邀请：getChat 有链接不调 export", bot.export_calls == 0)

    # getChat 无链接 → export 只调一次；第二次调用不再调
    await _set_invite_link(I1, "")
    bot = FakeTgBot(link_by_chat={I1: None},
                    export_by_chat={I1: "https://t.me/+exported"})
    out = await refresh_group_invite_link(bot, I1)
    ok &= check("邀请：getChat 无链接时 export 一次返回链接",
                out == "https://t.me/+exported")
    ok &= check("邀请：export 的链接已存入",
                await _get_invite_link(I1) == "https://t.me/+exported")
    ok &= check("邀请：export 只调了一次", bot.export_calls == 1)
    out = await refresh_group_invite_link(bot, I1)
    ok &= check("邀请：第二次调用直接返回存值",
                out == "https://t.me/+exported")
    ok &= check("邀请：第二次调用不再调 export", bot.export_calls == 1)

    # 非管理员 → None，且不调 getChat/export
    await _set_invite_link(I2, "")
    bot = FakeTgBot(member_by_chat={I2: "member"})
    out = await refresh_group_invite_link(bot, I2)
    ok &= check("邀请：非管理员返回 None", out is None)
    ok &= check("邀请：非管理员不调 getChat/export",
                bot.chat_calls == 0 and bot.export_calls == 0)
    ok &= check("邀请：非管理员不写库", await _get_invite_link(I2) == "")

    # get_chat_member 异常 → None（按非管理员处理）
    bot = FakeTgBot(raise_member=True)
    out = await refresh_group_invite_link(bot, I2)
    ok &= check("邀请：查身份异常返回 None", out is None)

    # 启动回填：I1 有链接（跳过）、I2 非管理员（留空）
    await _set_invite_link(I1, "")
    bot = FakeTgBot(member_by_chat={I1: "administrator", I2: "member"},
                    link_by_chat={I1: "https://t.me/+backfill"})
    res = await backfill_missing_invite_links(bot)
    ok &= check("邀请回填：管理员群拿到链接",
                await _get_invite_link(I1) == "https://t.me/+backfill")
    ok &= check("邀请回填：非管理员群仍为空",
                await _get_invite_link(I2) == "")
    ok &= check("邀请回填：返回计数合理",
                res["filled"] >= 1 and res["skipped"] >= 1, str(res))

    # 回填后 admin/groups 能看到链接
    from app.main import app
    client = TestClient(app)
    r = client.get("/api/admin/groups",
                   headers={"X-Admin-Token": "test-admin-token-20261129"})
    groups = {g["group_id"]: g for g in r.json().get("groups", [])}
    ok &= check("admin/groups 能看到回填的邀请链接",
                groups.get(I1, {}).get("invite_link") == "https://t.me/+backfill")
    return ok


async def main():
    await close_db()
    if os.path.exists("/tmp/test_global_ollama_digest_invite_20261129.db"):
        os.remove("/tmp/test_global_ollama_digest_invite_20261129.db")
    await init_db()
    for gid, title in ((G_A, "拥抱A i"), (G_B, "FoxAI"), (G_C, "Ant.AI"),
                       (G_OTHER, "其他群"), (D1, "早报群1"), (D2, "早报群2"),
                       (I1, "邀请群1"), (I2, "邀请群2")):
        await ensure_group_initialized(gid, title)

    ok = True
    ok &= await test_allowlist_seed()
    ok &= await test_global_seed()
    ok &= test_endpoints()
    ok &= await test_fallback_chain()
    ok &= await test_chat_gate()
    ok &= await test_digest_once()
    ok &= await test_invite_link()

    print(f"TOTAL {passed} passed, {failed} failed")
    print("ALL PASS" if ok else "SOME FAILED")
    await close_db()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

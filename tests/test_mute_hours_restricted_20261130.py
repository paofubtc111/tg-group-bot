# -*- coding: utf-8 -*-
"""禁言按小时 + 禁言/封禁名单 + 管理员 @禁言（v5.0）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_mute_hours_restricted_20261130.py

覆盖：
1. MemberActionPayload / SensitiveRuleItem duration 上限：
   60 通过、31622400 通过、31622401 拒绝（pydantic le=31622400）；
2. 成员操作端点（HTTP）：mute 60 秒 → 200、审计 label“禁言 1 分钟”；
   mute 31622400 秒 → 200、restrict until_date ≈ now+31622400、
   审计 label“禁言 8784 小时”；mute 31622401 秒 → 422；
3. 钳制逻辑（直接调端点函数 + model_construct 绕过 pydantic 上限）：
   duration=99999999 → restrict until_date ≈ now+31622400、
   审计 label“禁言 8784 小时”（API 层 le 已拦住超限值，钳制是兜底）；
4. 管理员 @禁言解析（check_admin_mention_mute）：
   "@bob 禁言24"、"禁言48 @bob"、"禁言99999 @bob"→钳制 8784 并注明上限、
   "禁言0 @bob"→按 1 小时、text_mention 直取 user.id、@大小写不敏感、
   无数字不触发、非管理员不触发、开关关不触发、私聊不触发、
   @查不到回“找不到 …”并返回 True、目标是管理员回“不能禁言管理员”；
5. GET /restricted 扫描分流（v5.2 语义：只列本机器人禁言的人，须有审计/黑名单
   记录）：restricted + 禁言记录（含 until_date / 永久）→ muted，
   kicked → banned，left / member / 查询异常 / TG 受限但无机器人记录 → 两边
   都不进；bot 为 None → 503；
6. moderation 接线：Payload 默认 admin_mention_mute=True、_NEW_COLUMNS 迁移列、
   schema.sql / schema_pg.sql 列、GET moderation 含该字段、POST 保存生效、
   导出 SELECT 含该字段；
7. 422 detail 数组格式化：从 index.html 抽出 formatApiErrorDetail 用 node 实跑
   （数组拼句、字符串原样、message 回退、无 detail 回退）；
8. PANEL_TEXT_SAFE_UPDATES 安全改写（临时库）：
   现值“分钟”→改写为“小时”，现值是自定义文字→不动；
9. 面板接线：member-mute-hours 输入框（min=1 max=8784 value=1）、
   ui.members.text01=“小时”、10 个新 panel text 键（种子与内嵌字典一致）、
   memberAction 读小时×3600 且钳制 8784、mod-admin-mention-mute 开关
   （populate/save/mock 同步）、restricted 两个抽屉（首次展开才请求）、
   llm_chat 管道第 1.5 步位置；
10. 面板主 <script> 块按行号抽取后 node --check 通过；
11. get_group_llm 回退链（v5.0 FoxAI 根因修复）：占位判断只跟
    DEAD_DEFAULT_OLLAMA_URL 比，不跟 settings.OLLAMA_BASE_URL 比
    （settings 先 monkeypatch 成假的真实隧道地址再现 VPS 条件）：
    ① own=占位 + 白名单 + 全局已设置 → 全局；② own=活隧道 → own；
    ③ own=占位 + 不在白名单 → settings 默认；④ own 为空 + 白名单 → 全局。
"""
import asyncio
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ["DATABASE_PATH"] = "/tmp/test_mute_hours_restricted_20261130.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from aiogram.types import Chat, Message, MessageEntity, User
from pydantic import ValidationError

from app.api.routes import (
    MemberActionPayload,
    ModerationConfigPayload,
    SensitiveRuleItem,
    api_member_action,
)
from app.bot.handlers.moderation import (
    MAX_ADMIN_MENTION_MUTE_HOURS,
    check_admin_mention_mute,
)
from app.config import settings
import app.database.db as dbmod
from app.database.db import (
    DEAD_DEFAULT_OLLAMA_URL,
    _NEW_COLUMNS,
    close_db,
    ensure_default_panel_texts,
    get_db,
    get_group_llm,
    init_db,
)
from app.panel_texts import DEFAULT_PANEL_TEXTS, PANEL_TEXT_SAFE_UPDATES

GROUP = -1004496842671
ADMIN = 111222333
BOB = 444555666
GHOST = 777888999

REPLIES = []


async def _fake_reply(self, text, **kwargs):
    """aiogram 3.31 的 Message.reply 需挂 bot 才能 await；测试里直接打桩记回复。"""
    REPLIES.append(text)
    return SimpleNamespace(message_id=999)


Message.reply = _fake_reply

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)
    return cond


class FakeBot:
    def __init__(self):
        self.statuses = {}
        self.until_dates = {}
        self.errors = {}
        self.restrict_calls = []
        self.sent = []

    async def __call__(self, method, **kwargs):
        return SimpleNamespace(message_id=999)

    async def get_chat_member(self, chat_id, user_id):
        if user_id in self.errors:
            raise self.errors[user_id]
        return SimpleNamespace(
            status=self.statuses.get(user_id, "member"),
            until_date=self.until_dates.get(user_id),
        )

    async def get_chat_administrators(self, chat_id):
        return []

    async def restrict_chat_member(self, chat_id, user_id, permissions=None,
                                   until_date=None, **kwargs):
        self.restrict_calls.append(
            {"chat_id": chat_id, "user_id": user_id, "until_date": until_date}
        )
        return True

    async def ban_chat_member(self, chat_id, user_id, **kwargs):
        return True

    async def unban_chat_member(self, chat_id, user_id, **kwargs):
        return True

    async def delete_message(self, chat_id, message_id, **kwargs):
        return True

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=998)


def make_msg(text=None, entities=None, sender=ADMIN, msg_id=1,
             chat_type="supergroup"):
    return Message(
        message_id=msg_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=GROUP, type=chat_type, title="拥抱A i"),
        from_user=User(id=sender, is_bot=False, first_name="小明",
                       username="xiaoming"),
        text=text,
        entities=entities,
    )


def mention_msg(text, username, sender=ADMIN):
    """text 里 @username 所在位置自动算 mention entity（UTF-16 码元与字符同宽，BMP 内一致）。"""
    offset = text.index("@" + username)
    return make_msg(
        text=text,
        entities=[MessageEntity(type="mention", offset=offset,
                                length=len(username) + 1)],
        sender=sender,
    )


def text_mention_msg(text, target_id, target_username, sender=ADMIN):
    return make_msg(
        text=text,
        entities=[MessageEntity(
            type="text_mention", offset=0, length=2,
            user=User(id=target_id, is_bot=False, first_name="小明",
                      username=target_username))],
        sender=sender,
    )


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_mute_hours_restricted_20261130.db"):
        os.remove("/tmp/test_mute_hours_restricted_20261130.db")
    await init_db()
    # admin_audit_logs.group_id 外键引用 group_settings：不插群行，
    # record_audit_log 会报 FOREIGN KEY constraint failed。
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (GROUP, "拥抱A i"),
        )


async def seed_moderation(admin_mention_mute=1):
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_moderation_settings"
            " (group_id, admin_mention_mute) VALUES (?, ?)",
            (GROUP, admin_mention_mute),
        )


async def seed_member(user_id, username):
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_members"
            " (group_id, user_id, username, first_name) VALUES (?, ?, ?, ?)",
            (GROUP, user_id, username, username),
        )


async def last_audit_action():
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT action_type, detail FROM admin_audit_logs"
            " WHERE group_id = ? ORDER BY log_id DESC LIMIT 1",
            (GROUP,),
        )
    return row


def test_payload_bounds():
    ok = True
    ok &= check("MemberActionPayload duration=60 通过",
                MemberActionPayload(action="mute", duration=60).duration == 60)
    ok &= check("MemberActionPayload duration=31622400 通过",
                MemberActionPayload(action="mute",
                                    duration=31622400).duration == 31622400)
    try:
        MemberActionPayload(action="mute", duration=31622401)
        ok &= check("MemberActionPayload duration=31622401 拒绝", False)
    except ValidationError:
        ok &= check("MemberActionPayload duration=31622401 拒绝", True)
    try:
        MemberActionPayload(action="mute", duration=59)
        ok &= check("MemberActionPayload duration=59（低于下限）拒绝", False)
    except ValidationError:
        ok &= check("MemberActionPayload duration=59（低于下限）拒绝", True)
    ok &= check("SensitiveRuleItem mute_duration=31622400 通过",
                SensitiveRuleItem(pattern="x",
                                  mute_duration=31622400).mute_duration == 31622400)
    try:
        SensitiveRuleItem(pattern="x", mute_duration=31622401)
        ok &= check("SensitiveRuleItem mute_duration=31622401 拒绝", False)
    except ValidationError:
        ok &= check("SensitiveRuleItem mute_duration=31622401 拒绝", True)
    ok &= check("ModerationConfigPayload 默认 admin_mention_mute=True",
                ModerationConfigPayload().admin_mention_mute is True)
    ok &= check("ModerationConfigPayload 接受 admin_mention_mute=False",
                ModerationConfigPayload(
                    admin_mention_mute=False).admin_mention_mute is False)
    ok &= check("MAX_ADMIN_MENTION_MUTE_HOURS=8784",
                MAX_ADMIN_MENTION_MUTE_HOURS == 8784)
    ok &= check("31622400 秒 == 8784 小时", 31622400 == 8784 * 3600)
    return ok


def test_migration_and_schema():
    ok = True
    ok &= check("_NEW_COLUMNS 含 admin_mention_mute 迁移列",
                ("group_moderation_settings", "admin_mention_mute",
                 "INTEGER DEFAULT 1") in _NEW_COLUMNS)
    root = os.path.join(os.path.dirname(__file__), "..")
    for name in ("app/database/schema.sql", "app/database/schema_pg.sql"):
        with open(os.path.join(root, name), encoding="utf-8") as f:
            src = f.read()
        ok &= check(f"{name} 有 admin_mention_mute 列",
                    "admin_mention_mute INTEGER DEFAULT 1" in src)
    with open(os.path.join(root, "app/api/routes.py"), encoding="utf-8") as f:
        routes_src = f.read()
    ok &= check("GET moderation 用 SELECT *（自动包含新字段）",
                "SELECT * FROM group_moderation_settings WHERE group_id = ?"
                in routes_src)
    ok &= check("moderation 导出 SELECT 已接上 admin_mention_mute",
                "delete_external_mentions, admin_mention_mute"
                " FROM group_moderation_settings" in routes_src)
    ok &= check("mute 分支有 31622400 钳制",
                "duration = min(payload.duration, 31622400)" in routes_src)
    ok &= check("mute label 小时制/分钟制分界 3600",
                'if duration >= 3600:' in routes_src
                and 'label = f"禁言 {duration // 3600} 小时"' in routes_src
                and 'label = f"禁言 {duration // 60} 分钟"' in routes_src)
    return ok


def _test_client():
    from app.main import app
    from fastapi.testclient import TestClient
    return app, TestClient(app)


async def test_member_action_http():
    await fresh_db()
    app, client = _test_client()
    bot = FakeBot()
    app.state.bot = bot
    ok = True

    r = client.post(f"/api/group/{GROUP}/members/{BOB}/action",
                    json={"action": "mute", "duration": 60})
    ok &= check("HTTP mute 60 秒 → 200", r.status_code == 200)
    row = await last_audit_action()
    ok &= check("HTTP mute 60 秒审计 label“禁言 1 分钟”",
                row is not None and row["action_type"] == "member_mute"
                and "禁言 1 分钟" in (row["detail"] or ""))

    r = client.post(f"/api/group/{GROUP}/members/{BOB}/action",
                    json={"action": "mute", "duration": 3600})
    ok &= check("HTTP mute 3600 秒 → 200", r.status_code == 200)
    row = await last_audit_action()
    ok &= check("HTTP mute 3600 秒审计 label“禁言 1 小时”",
                row is not None and "禁言 1 小时" in (row["detail"] or ""))

    now = int(time.time())
    r = client.post(f"/api/group/{GROUP}/members/{BOB}/action",
                    json={"action": "mute", "duration": 31622400})
    ok &= check("HTTP mute 31622400 秒（上限）→ 200", r.status_code == 200)
    ok &= check("HTTP mute 上限 restrict until_date ≈ now+31622400",
                len(bot.restrict_calls) == 3
                and abs(bot.restrict_calls[-1]["until_date"]
                        - (now + 31622400)) <= 15)
    row = await last_audit_action()
    ok &= check("HTTP mute 上限审计 label“禁言 8784 小时”",
                row is not None and "禁言 8784 小时" in (row["detail"] or ""))

    r = client.post(f"/api/group/{GROUP}/members/{BOB}/action",
                    json={"action": "mute", "duration": 31622401})
    ok &= check("HTTP mute 31622401 秒 → 422", r.status_code == 422)
    detail = r.json().get("detail")
    ok &= check("422 detail 是数组（含 msg 字段，可供前端格式化）",
                isinstance(detail, list) and detail
                and all(isinstance(d, dict) and "msg" in d for d in detail))
    ok &= check("422 后没多调 restrict", len(bot.restrict_calls) == 3)

    app.state.bot = None
    r = client.post(f"/api/group/{GROUP}/members/{BOB}/action",
                    json={"action": "mute", "duration": 60})
    ok &= check("bot 为 None 时成员操作 → 503", r.status_code == 503)
    app.state.bot = bot
    return ok


async def test_member_action_clamp_direct():
    """API 层 le=31622400 已拦住超限值；钳制是兜底，用 model_construct 绕过
    pydantic 校验后直接调端点函数验证。"""
    await fresh_db()
    bot = FakeBot()
    fake_request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(bot=bot)))
    user = {"id": 8449446199, "first_name": "Admin"}
    payload = MemberActionPayload.model_construct(action="mute",
                                                  duration=99999999)
    now = int(time.time())
    res = await api_member_action(GROUP, BOB, payload, fake_request, user)
    ok = True
    ok &= check("直接调端点：超限 duration 也返回 ok",
                res.get("status") == "ok" and res.get("action") == "mute")
    ok &= check("直接调端点：restrict until_date 被钳制为 ≈ now+31622400",
                len(bot.restrict_calls) == 1
                and abs(bot.restrict_calls[0]["until_date"]
                        - (now + 31622400)) <= 15)
    row = await last_audit_action()
    ok &= check("直接调端点：审计 label 是“禁言 8784 小时”不是永久禁言",
                row is not None and "禁言 8784 小时" in (row["detail"] or ""))
    return ok


async def _admin_mute_case(bot_statuses, msg, seed_switch=1, seed_bob=True):
    """跑一次 check_admin_mention_mute，返回 (返回值, bot, replies 快照)。"""
    await fresh_db()
    await seed_moderation(seed_switch)
    if seed_bob:
        await seed_member(BOB, "bob")
    bot = FakeBot()
    bot.statuses.update(bot_statuses)
    REPLIES.clear()
    ret = await check_admin_mention_mute(msg, bot)
    return ret, bot, list(REPLIES)


async def test_admin_mention_mute():
    ok = True
    now = int(time.time())

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("@bob 禁言24", "bob"))
    ok &= check("@bob 禁言24 → 返回 True", ret is True)
    ok &= check("@bob 禁言24 → restrict 目标是 bob",
                len(bot.restrict_calls) == 1
                and bot.restrict_calls[0]["user_id"] == BOB)
    ok &= check("@bob 禁言24 → until_date ≈ now+24h",
                abs(bot.restrict_calls[0]["until_date"] - (now + 24 * 3600)) <= 15)
    ok &= check("@bob 禁言24 → 回“已禁言 @bob 24 小时”",
                replies == ["已禁言 @bob 24 小时"])
    row = await last_audit_action()
    ok &= check("@bob 禁言24 → 审计动作 admin_mention_mute",
                row is not None and row["action_type"] == "admin_mention_mute"
                and "@bob" in (row["detail"] or ""))

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("禁言48 @bob", "bob"))
    ok &= check("禁言48 @bob（@ 在后）→ 返回 True",
                ret is True)
    ok &= check("禁言48 @bob → until_date ≈ now+48h",
                len(bot.restrict_calls) == 1
                and abs(bot.restrict_calls[0]["until_date"]
                        - (now + 48 * 3600)) <= 15)
    ok &= check("禁言48 @bob → 回“已禁言 @bob 48 小时”",
                replies == ["已禁言 @bob 48 小时"])

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("禁言99999 @bob", "bob"))
    ok &= check("禁言99999 @bob → 返回 True", ret is True)
    ok &= check("禁言99999 @bob → 钳制到 8784 小时",
                len(bot.restrict_calls) == 1
                and abs(bot.restrict_calls[0]["until_date"]
                        - (now + 8784 * 3600)) <= 15)
    ok &= check("禁言99999 @bob → 回复注明已按上限 8784 小时执行",
                replies == ["已禁言 @bob 8784 小时（已按上限 8784 小时执行）"])

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("禁言0 @bob", "bob"))
    ok &= check("禁言0 @bob → <1 按 1 小时",
                ret is True and len(bot.restrict_calls) == 1
                and abs(bot.restrict_calls[0]["until_date"]
                        - (now + 3600)) <= 15
                and replies == ["已禁言 @bob 1 小时"])

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"},
        text_mention_msg("小明 禁言6", BOB, "bob"))
    ok &= check("text_mention 直取 user.id → 返回 True 且禁言 6 小时",
                ret is True and len(bot.restrict_calls) == 1
                and bot.restrict_calls[0]["user_id"] == BOB
                and replies == ["已禁言 @bob 6 小时"])

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("@BOB 禁言3", "BOB"))
    ok &= check("@BOB 大写 → 按本地名单不区分大小写查到 bob",
                ret is True and len(bot.restrict_calls) == 1
                and bot.restrict_calls[0]["user_id"] == BOB)

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("@bob 你好", "bob"))
    ok &= check("无数字（@bob 你好）→ 不触发返回 False",
                ret is False and bot.restrict_calls == [] and replies == [])

    ret, bot, replies = await _admin_mute_case(
        {}, mention_msg("@bob 禁言24", "bob"))
    ok &= check("非管理员发送 → 不触发返回 False",
                ret is False and bot.restrict_calls == [] and replies == [])

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("@bob 禁言24", "bob"),
        seed_switch=0)
    ok &= check("开关关 → 不触发返回 False",
                ret is False and bot.restrict_calls == [] and replies == [])

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"},
        make_msg(text="@bob 禁言24",
                 entities=[MessageEntity(type="mention", offset=0, length=4)],
                 chat_type="private"))
    ok &= check("私聊 → 不触发返回 False",
                ret is False and bot.restrict_calls == [] and replies == [])

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("@ghost 禁言5", "ghost"),
        seed_bob=False)
    ok &= check("@查不到 → 返回 True 且不禁言",
                ret is True and bot.restrict_calls == [])
    ok &= check("@查不到 → 回“找不到 @ghost，让他先在群里说句话，或用面板按 ID 禁言”",
                replies == ["找不到 @ghost，让他先在群里说句话，或用面板按 ID 禁言"])

    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator", BOB: "administrator"},
        mention_msg("@bob 禁言24", "bob"))
    ok &= check("目标是管理员 → 返回 True 且不禁言",
                ret is True and bot.restrict_calls == [])
    ok &= check("目标是管理员 → 回“不能禁言管理员”",
                replies == ["不能禁言管理员"])
    return ok


async def test_restricted_endpoint():
    await fresh_db()
    app, client = _test_client()
    bot = FakeBot()
    MUTED_UNTIL = 111111111
    MUTED_PERM = 222222222
    BANNED = 333333333
    LEFT = 444444444
    MEMBER = 555555555
    ERR_USER = 666666666
    for uid, name in ((MUTED_UNTIL, "muted_until"), (MUTED_PERM, "muted_perm"),
                      (BANNED, "banned"), (LEFT, "left"),
                      (MEMBER, "member"), (ERR_USER, "err")):
        await seed_member(uid, name)
    bot.statuses = {
        MUTED_UNTIL: "restricted", MUTED_PERM: "restricted",
        BANNED: "kicked", LEFT: "left", MEMBER: "member",
    }
    bot.until_dates = {
        MUTED_UNTIL: datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
    }
    bot.errors = {ERR_USER: RuntimeError("network down")}
    # v5.2：/restricted 只列本机器人禁言的人——被禁言的两位须有机器人自己的
    # 禁言记录（这里用面板禁言 member_mute 的真实 detail 格式），否则不列入。
    async with get_db() as db:
        for uid in (MUTED_UNTIL, MUTED_PERM):
            await db.execute(
                "INSERT INTO admin_audit_logs"
                " (group_id, operator_id, operator_name, action_type, detail)"
                " VALUES (?, ?, ?, 'member_mute', ?)",
                (GROUP, ADMIN, "小明", f"管理员对用户 {uid} 执行禁言 1 小时"),
            )
    app.state.bot = bot

    r = client.get(f"/api/group/{GROUP}/restricted")
    ok = True
    ok &= check("GET /restricted → 200", r.status_code == 200)
    data = r.json()
    muted = {u["user_id"]: u for u in data.get("muted", [])}
    banned = {u["user_id"]: u for u in data.get("banned", [])}
    ok &= check("restricted 有 until_date → muted，until_date 是 ISO、is_permanent=false",
                MUTED_UNTIL in muted
                and muted[MUTED_UNTIL]["until_date"] == "2026-12-01T10:00:00+00:00"
                and muted[MUTED_UNTIL]["is_permanent"] is False)
    ok &= check("restricted 无 until_date → muted，until_date=null、is_permanent=true",
                MUTED_PERM in muted
                and muted[MUTED_PERM]["until_date"] is None
                and muted[MUTED_PERM]["is_permanent"] is True)
    ok &= check("muted 条目带 username/first_name",
                muted[MUTED_UNTIL].get("username") == "muted_until")
    ok &= check("kicked → banned", BANNED in banned
                and banned[BANNED].get("username") == "banned")
    ok &= check("left → 两边都不进", LEFT not in muted and LEFT not in banned)
    ok &= check("member → 两边都不进", MEMBER not in muted and MEMBER not in banned)
    ok &= check("查询异常 → 两边都不进", ERR_USER not in muted and ERR_USER not in banned)
    ok &= check("muted/banned 总数正确",
                len(data.get("muted", [])) == 2
                and len(data.get("banned", [])) == 1)

    app.state.bot = None
    r = client.get(f"/api/group/{GROUP}/restricted")
    ok &= check("bot 为 None 时 GET /restricted → 503", r.status_code == 503)
    app.state.bot = bot
    return ok


async def test_moderation_get_post_export():
    await fresh_db()
    app, client = _test_client()
    app.state.bot = FakeBot()
    ok = True
    r = client.get(f"/api/group/{GROUP}/moderation")
    ok &= check("GET moderation → 200", r.status_code == 200)
    mod = r.json().get("moderation") or {}
    ok &= check("GET moderation 含 admin_mention_mute（默认开）",
                mod.get("admin_mention_mute") in (1, True))
    r = client.post(f"/api/group/{GROUP}/moderation",
                    json={"admin_mention_mute": False})
    ok &= check("POST moderation 关 admin_mention_mute → 200",
                r.status_code == 200)
    r = client.get(f"/api/group/{GROUP}/moderation")
    mod = r.json().get("moderation") or {}
    ok &= check("POST 后 GET 读到 admin_mention_mute 关",
                mod.get("admin_mention_mute") in (0, False))
    r = client.get(f"/api/group/{GROUP}/export")
    ok &= check("GET export → 200", r.status_code == 200)
    exp_mod = r.json().get("moderation") or {}
    ok &= check("导出 moderation 含 admin_mention_mute 且与保存值一致",
                exp_mod.get("admin_mention_mute") in (0, False))
    return ok


PLACEHOLDER_URL = "http://host.docker.internal:11434"
LIVE_TUNNEL_URL = "https://live-tunnel-abc.trycloudflare.com"
GLOBAL_TUNNEL_URL = "https://global-tunnel-xyz.trycloudflare.com"
REAL_SETTINGS_URL = "https://vps-env-tunnel.trycloudflare.com"  # 模拟 VPS .env 里的真实隧道地址


class _FakeLLMDB:
    """只 mock get_group_llm 读的那一次 fetchrow。"""

    def __init__(self, row):
        self._row = row

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def fetchrow(self, *args, **kwargs):
        return self._row


async def test_get_group_llm_fallback():
    """get_group_llm 回退链（v5.0 FoxAI 根因修复）：占位判断只跟
    DEAD_DEFAULT_OLLAMA_URL 比，不跟 settings.OLLAMA_BASE_URL 比。
    settings.OLLAMA_BASE_URL 先 monkeypatch 成假的真实隧道地址再现 VPS 条件
    （本地默认值本身就是占位地址，不改就测不出这个 bug）。"""
    ok = True
    ok &= check("DEAD_DEFAULT_OLLAMA_URL 常量值正确",
                DEAD_DEFAULT_OLLAMA_URL == "http://host.docker.internal:11434")
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/api/routes.py"),
              encoding="utf-8") as f:
        routes_src = f.read()
    ok &= check("LLM GET 端点 base_url_source 比较也用该常量",
                'own.rstrip("/") != DEAD_DEFAULT_OLLAMA_URL.rstrip("/")'
                in routes_src)

    orig_get_db = dbmod.get_db
    orig_allowed = dbmod.is_group_llm_allowed
    orig_global = dbmod.get_global_ollama_base_url
    orig_settings_url = settings.OLLAMA_BASE_URL
    settings.OLLAMA_BASE_URL = REAL_SETTINGS_URL
    try:
        async def run_case(row, allowed, glob):
            def fake_get_db():
                return _FakeLLMDB(row)

            async def fake_allowed(gid):
                return allowed

            async def fake_global():
                return glob

            dbmod.get_db = fake_get_db
            dbmod.is_group_llm_allowed = fake_allowed
            dbmod.get_global_ollama_base_url = fake_global
            return await get_group_llm(GROUP)

        url, model = await run_case(
            {"base_url": PLACEHOLDER_URL, "model_name": "qwen2.5:7b"},
            True, GLOBAL_TUNNEL_URL)
        ok &= check("① own=占位地址 + 白名单 + 全局已设置 → 返回全局地址",
                    url == GLOBAL_TUNNEL_URL)
        ok &= check("① 模型仍取本群配置",
                    model == "qwen2.5:7b")

        url, model = await run_case(
            {"base_url": LIVE_TUNNEL_URL, "model_name": "qwen2.5:14b"},
            True, GLOBAL_TUNNEL_URL)
        ok &= check("② own=活隧道地址 → 返回 own",
                    url == LIVE_TUNNEL_URL)
        ok &= check("② 模型取本群配置 qwen2.5:14b",
                    model == "qwen2.5:14b")

        url, model = await run_case(
            {"base_url": PLACEHOLDER_URL, "model_name": "qwen2.5:7b"},
            False, GLOBAL_TUNNEL_URL)
        ok &= check("③ own=占位地址 + 不在白名单 → 返回 settings 默认（VPS 真实隧道地址）",
                    url == REAL_SETTINGS_URL)

        url, model = await run_case(
            {"base_url": "", "model_name": "qwen2.5:7b"},
            True, GLOBAL_TUNNEL_URL)
        ok &= check("④ own 为空 + 白名单 → 返回全局地址",
                    url == GLOBAL_TUNNEL_URL)

        url, model = await run_case(
            {"base_url": PLACEHOLDER_URL + "/", "model_name": "qwen2.5:7b"},
            True, GLOBAL_TUNNEL_URL)
        ok &= check("附加：占位地址带尾斜杠 → 仍判为占位，返回全局地址",
                    url == GLOBAL_TUNNEL_URL)
    finally:
        dbmod.get_db = orig_get_db
        dbmod.is_group_llm_allowed = orig_allowed
        dbmod.get_global_ollama_base_url = orig_global
        settings.OLLAMA_BASE_URL = orig_settings_url
    ok &= check("monkeypatch 已还原（settings.OLLAMA_BASE_URL 恢复）",
                settings.OLLAMA_BASE_URL == orig_settings_url)
    return ok


async def test_panel_text_safe_updates():
    ok = True
    # v5.3 起有两条（v5.0 的 ui.members.text01 + v5.3 的 view.messages.subtitle）；
    # 之前断言只剩一条是 v5.3 没同步测试，2026-12-01 在此修正。
    # v5.15 再加一条 hub.search_placeholder（搜索框提示语改泛匹配说明）。
    ok &= check("PANEL_TEXT_SAFE_UPDATES 有三条（含 v5.15 占位符）",
                PANEL_TEXT_SAFE_UPDATES
                == {'ui.members.text01': ("分钟", "小时"),
                    'view.messages.subtitle': ("最近群消息归档（每群保留最新 500 条），可搜索、一键撤回、导出 Excel",
                                               "最近群消息归档（每群最多 1 万条，存满自动清空重存），可搜索、一键撤回、导出 Excel"),
                    'hub.search_placeholder': ("搜索功能模块（如：敏感词、算术验证、欢迎模板、Ollama、锁群、导出）...",
                                               "搜索功能模块（可以泛匹配关键词，如验证进群、娱乐功能等）...")})
    await fresh_db()
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT text FROM panel_texts WHERE key = 'ui.members.text01'")
    ok &= check("新库种子 ui.members.text01 已是“小时”",
                row is not None and row["text"] == "小时")
    async with get_db() as db:
        await db.execute(
            "UPDATE panel_texts SET text = '分钟' WHERE key = 'ui.members.text01'")
    await ensure_default_panel_texts()
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT text FROM panel_texts WHERE key = 'ui.members.text01'")
    ok &= check("现值仍是旧默认“分钟”→ 安全改写为“小时”",
                row is not None and row["text"] == "小时")
    async with get_db() as db:
        await db.execute(
            "UPDATE panel_texts SET text = '自定义单位' WHERE key = 'ui.members.text01'")
    await ensure_default_panel_texts()
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT text FROM panel_texts WHERE key = 'ui.members.text01'")
    ok &= check("现值是自定义文字 → 安全改写不动它",
                row is not None and row["text"] == "自定义单位")
    return ok


def _read_html():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        return f.read()


def test_format_api_error_detail_node():
    html = _read_html()
    m = re.search(
        r"function formatApiErrorDetail\(data, status\) \{(.*?)\n    \}\n",
        html, re.S)
    ok = True
    ok &= check("index.html 里找得到 formatApiErrorDetail",
                m is not None)
    if not m:
        return False
    ok &= check("apiRequest 用 formatApiErrorDetail 抛错",
                "throw new Error(formatApiErrorDetail(data, resp.status))"
                in html)
    node_script = (
        "function tx(k){return k==='toast.request_failed'?'请求失败':k;}\n"
        "function formatApiErrorDetail(data, status) {" + m.group(1) + "\n    }\n"
        "const assert = require('assert');\n"
        "assert.strictEqual(formatApiErrorDetail({detail: [{msg: '字段 A 错误'}, {msg: '字段 B 错误'}]}, 422), '字段 A 错误；字段 B 错误');\n"
        "assert.strictEqual(formatApiErrorDetail({detail: 'Bot 未在线'}, 503), 'Bot 未在线');\n"
        "assert.strictEqual(formatApiErrorDetail({message: '服务异常'}, 502), '服务异常');\n"
        "assert.strictEqual(formatApiErrorDetail({detail: []}, 422), '请求失败 (422)');\n"
        "assert.strictEqual(formatApiErrorDetail({detail: [{loc: [], type: 'x'}]}, 422), '请求失败 (422)');\n"
        "assert.strictEqual(formatApiErrorDetail({}, 500), '请求失败 (500)');\n"
        "assert.strictEqual(formatApiErrorDetail(null, 500), '请求失败 (500)');\n"
        "assert.strictEqual(formatApiErrorDetail('not json', 500), '请求失败 (500)');\n"
        "console.log('FMT_OK');\n"
    )
    proc = subprocess.run(["node", "-e", node_script],
                          capture_output=True, text=True, timeout=30)
    ok &= check("formatApiErrorDetail node 实跑通过（数组拼句/字符串原样/回退）",
                proc.returncode == 0 and "FMT_OK" in proc.stdout)
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)
    return ok


def test_panel_wiring():
    html = _read_html()
    ok = True
    ok &= check("面板禁言输入框 id=member-mute-hours，min=1 max=8784 value=1",
                'id="member-mute-hours" type="number" min="1" max="8784" value="1"'
                in html)
    ok &= check("面板禁言单位文案是“小时”",
                '<span data-tx="ui.members.text01">小时</span>' in html)
    ok &= check("种子 ui.members.text01=“小时”",
                DEFAULT_PANEL_TEXTS["ui.members.text01"]["text"] == "小时")
    new_keys = {
        "ui.members.restricted_muted_title": "🔇 禁言名单（{count} 人）",
        "ui.members.restricted_banned_title": "🚫 封禁名单（{count} 人）",
        "ui.members.restricted_empty_muted": "暂无被禁言的成员",
        "ui.members.restricted_empty_banned": "暂无被封禁的成员",
        "ui.members.restricted_search_ph": "搜索名字 / @用户名 / ID…",
        "ui.members.restricted_permanent": "永久",
        "ui.members.restricted_until_prefix": "解禁",
        "ui.members.restricted_banned_label": "封禁",
        "ui.moderation.text16": "管理员 @禁言快捷命令",
        "ui.moderation.text17": "群里管理员发「@某人 禁言24」直接禁言那人 24 小时；超过 8784 小时按上限执行",
    }
    ok &= check("10 个新 panel text 键种子值正确",
                all(DEFAULT_PANEL_TEXTS.get(k, {}).get("text") == v
                    for k, v in new_keys.items()))
    ok &= check("10 个新键在 index.html 内嵌字典里与种子一致",
                all(f'"{k}": "{v}"' in html for k, v in new_keys.items()))
    ok &= check("memberAction 读小时、duration=小时*3600、钳制 8784",
                "Math.min(8784, Math.max(1, Number(document.getElementById('member-mute-hours').value || 1)))"
                in html
                and "duration: hours * 3600" in html)
    ok &= check("memberAction 有 try/catch（失败 toast，不静默）",
                "async function memberAction(userId, action) {" in html
                and "catch (err)" in html)
    ok &= check("面板有 mod-admin-mention-mute 开关",
                'id="mod-admin-mention-mute"' in html)
    ok &= check("面板开关接 data-tx ui.moderation.text16/text17",
                'data-tx="ui.moderation.text16"' in html
                and 'data-tx="ui.moderation.text17"' in html)
    ok &= check("populate 读 admin_mention_mute（缺省默认开）",
                "document.getElementById('mod-admin-mention-mute').checked = m.admin_mention_mute !== undefined ? !!m.admin_mention_mute : true;"
                in html)
    ok &= check("save 提交 admin_mention_mute",
                "admin_mention_mute: document.getElementById('mod-admin-mention-mute').checked"
                in html)
    ok &= check("mock 预览默认值含 admin_mention_mute: true（两群）",
                html.count("admin_mention_mute: true") >= 2)
    ok &= check("mock POST 存 admin_mention_mute",
                "admin_mention_mute: body.admin_mention_mute ? 1 : 0"
                in html)
    ok &= check("mock restricted 示例与 /restricted 返回结构一致",
                "{ user_id: 111111111, username: 'noisy_user', first_name: '吵闹用户', until_date: '2026-12-01T10:00:00', is_permanent: false }"
                in html
                and "{ user_id: 222222222, username: '', first_name: '永久禁言示例', until_date: null, is_permanent: true }"
                in html)
    ok &= check("view-members 有禁言/封禁两个抽屉",
                'id="restricted-muted-toggle"' in html
                and 'id="restricted-banned-toggle"' in html)
    ok &= check("抽屉首次展开才请求 /restricted（loaded 标志）",
                "if (!restrictedDrawers.muted.loaded && !restrictedDrawers.banned.loaded) return;"
                in html
                and "restrictedDrawers.muted.loaded = true;" in html
                and "`/api/group/${appState.activeGroupId}/restricted`" in html)
    ok &= check("抽屉渲染用新 text 键（标题/空态/永久/解禁/封禁）",
                "tx('ui.members.restricted_muted_title', { count: muted.length })"
                in html
                and "tx('ui.members.restricted_permanent')" in html
                and "tx('ui.members.restricted_banned_label')" in html)
    return ok


def test_llm_pipeline_order():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/bot/handlers/llm_chat.py"),
              encoding="utf-8") as f:
        src = f.read()
    ok = True
    ok &= check("llm_chat 管道有第 1.5 步注释",
                "第 1.5 步" in src)
    i_lock = src.index("check_lockdown_keyword")
    i_mute = src.index("check_admin_mention_mute")
    i_mod = src.index("inspect_and_moderate_message")
    ok &= check("第 1.5 步在第 1 步之后、第 2 步之前",
                i_lock < i_mute < i_mod)
    return ok


def test_main_script_node_check():
    """按行号抽取主 <script> 块（1673 行 <script> 至 6379 行 </script> 之间，v5.13 图片回退与预加载后移位）
    跑 node --check；不按 <script> 标签行匹配，避免把标签本身带进去误报。
    行号随 v5.2 成员列表抽屉加入而移动（v5.1 是 1687/6542，v5.0 是 1675/6427）。"""
    html_path = os.path.join(os.path.dirname(__file__), "..",
                             "app/web/templates/index.html")
    with open(html_path, encoding="utf-8") as f:
        lines = f.readlines()
    script_opens = [i for i, ln in enumerate(lines)
                    if ln.strip() == "<script>"]
    script_closes = [i for i, ln in enumerate(lines)
                     if ln.strip() == "</script>"]
    ok = True
    ok &= check("主 <script> 块行号定位：最后一个 <script> 在 1673 行",
                script_opens and script_opens[-1] + 1 == 1673)
    ok &= check("主 </script> 在 6379 行",
                script_closes and script_closes[-1] + 1 == 6379)
    if not ok:
        return False
    js_path = "/tmp/test_mute_hours_main_script.js"
    with open(js_path, "w", encoding="utf-8") as f:
        f.writelines(lines[script_opens[-1] + 1:script_closes[-1]])
    proc = subprocess.run(["node", "--check", js_path],
                          capture_output=True, text=True, timeout=60)
    ok &= check("主 <script> 块 node --check 通过",
                proc.returncode == 0)
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)
    return ok


async def main():
    results = []
    results.append(test_payload_bounds())
    results.append(test_migration_and_schema())
    results.append(await test_member_action_http())
    results.append(await test_member_action_clamp_direct())
    results.append(await test_admin_mention_mute())
    results.append(await test_restricted_endpoint())
    results.append(await test_moderation_get_post_export())
    results.append(await test_get_group_llm_fallback())
    results.append(await test_panel_text_safe_updates())
    results.append(test_format_api_error_detail_node())
    results.append(test_panel_wiring())
    results.append(test_llm_pipeline_order())
    results.append(test_main_script_node_check())
    total = sum(1 for r in results if r)
    print(f"\n{total}/{len(results)} 组测试通过")
    await close_db()
    if failures:
        print(f"FAILED: {len(failures)} 项: {failures}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

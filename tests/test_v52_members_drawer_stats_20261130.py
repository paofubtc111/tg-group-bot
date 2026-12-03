# -*- coding: utf-8 -*-
"""禁言名单只列本机器人禁言的人 + @禁言删最近一条 + 成员抽屉 + 统计（v5.2）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v52_members_drawer_stats_20261130.py

覆盖：
1. _audit_target_user_id：9 种 action_type 全部用各写入点的真实 detail 格式
   逐一核对（含 admin_mention_mute 带空格 full_name 标签——v5.2 实现曾用
   @\\S+ 正则解析不到，已修为锚定结尾“({target}) {hours} 小时”；
   violation 名字里自带“(数字)”时只取冒号前的 (id):；解析不到/空 detail → None）；
2. GET /restricted：只列本机器人禁言的人，三种 source 各至少一例
   （timeout：超时审计 / 仅黑名单；admin：面板禁言 / @禁言；
   keyword：violation_mute / violation_mute_permanent）；
   TG 上受限但机器人无记录的人不列入；验证进行中（pending）的人不列入；
   不在本地花名册的被禁言人用 TG 资料兜底列入；封禁名单行为不动；
   until_date 为 0（epoch）→ is_permanent=true 且 until_date=null，
   正常 until_date 照常返回 ISO、is_permanent=false；
3. 最近一条是解禁（member_unmute / blacklist_unmute / captcha_passed /
   captcha_admin_approved）的用户不再列入，即使 TG 上还显示受限；
   先解禁后又禁言（最近一条是禁言）则重新列入；
4. @禁言删最近一条（check_admin_mention_mute）：
   有记录 → 删该条且回复含“已删除其最近一条消息”；无记录 → 只禁言不报错；
   delete 抛错 → 不影响禁言和回复；text_mention 无 username（full_name 含空格）
   的真实写入审计 detail 能被解析回目标（端到端回归）；
   remember/pop 语义（只记最新一条、取走即删）与 20000 上限剪枝；
   llm_chat 管道第零步在群聊且有 text/caption 时记录；
5. GET /dashboard kicks_today 只算真踢出（7 种踢出类计入，
   member_mute/member_unmute/captcha_passed/violation_mute 不算）；
6. GET /stats：存档关 → store_chat_data=false，存档开 → true；
   deletions 新口径（violation% + external_mention_deleted + delete_group_message）；
7. 面板：成员列表抽屉首次展开才加载（loaded 标志）、切视图只重置不加载、
   切群重置；禁言时长输入框与按 ID 补录行在抽屉外面；禁言行来源小标签
   （三种 tx 键、source 缺失不显示）；统计页存档关闭提示仅 store_chat_data
   === false 时显示；5 个新 panel text 键两边一致（各 685 个 key（v5.5 新增 18 个 key，v5.7 新增 2 个 key，v5.8 新增 30 个 icon key））；
   成员页顶部“共 N 位成员”文案未动；
8. 面板主 <script> 块按新行号（1744–6845，v5.10 新增 hub.icon CSS 与 hubIconHtml 后移位）抽取后 node --check 通过。
"""
import asyncio
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ["DATABASE_PATH"] = "/tmp/test_v52_members_drawer_stats_20261130.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from aiogram.types import Chat, Message, MessageEntity, User

from app.api.routes import _audit_target_user_id
from app.bot.handlers.moderation import (
    _LAST_MESSAGE_IDS,
    check_admin_mention_mute,
    pop_last_message_id,
    remember_last_message,
)
from app.database.db import close_db, get_db, init_db
from app.panel_texts import DEFAULT_PANEL_TEXTS

GROUP = -1004496842671
OTHER_GROUP = -1003110171844
ADMIN = 111222333
BOB = 444555666

REPLIES = []


async def _fake_reply(self, text, **kwargs):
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
        self.users = {}
        self.errors = {}
        self.restrict_calls = []
        self.delete_calls = []
        self.delete_errors = set()
        self.member_count = 243

    async def __call__(self, method, **kwargs):
        return SimpleNamespace(message_id=999)

    async def get_chat_member(self, chat_id, user_id):
        if user_id in self.errors:
            raise self.errors[user_id]
        return SimpleNamespace(
            status=self.statuses.get(user_id, "member"),
            until_date=self.until_dates.get(user_id),
            user=self.users.get(user_id),
        )

    async def get_chat_member_count(self, chat_id, **kwargs):
        return self.member_count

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
        if message_id in self.delete_errors:
            raise RuntimeError("message to delete not found")
        self.delete_calls.append((chat_id, message_id))
        return True

    async def send_message(self, chat_id, text, **kwargs):
        return SimpleNamespace(message_id=998)


def _test_client():
    from app.main import app
    from fastapi.testclient import TestClient
    return app, TestClient(app)


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_v52_members_drawer_stats_20261130.db"):
        os.remove("/tmp/test_v52_members_drawer_stats_20261130.db")
    await init_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active,"
            " store_chat_data) VALUES (?, ?, 1, 0)",
            (GROUP, "拥抱A i"),
        )
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active,"
            " store_chat_data) VALUES (?, ?, 1, 1)",
            (OTHER_GROUP, "FoxAI"),
        )


async def seed_member(user_id, username, first_name=None):
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_members"
            " (group_id, user_id, username, first_name) VALUES (?, ?, ?, ?)",
            (GROUP, user_id, username, first_name or username),
        )


async def seed_audit(action_type, detail, group_id=GROUP):
    """直接写 admin_audit_logs：detail 必须用各写入点的真实格式（见各测试）。"""
    async with get_db() as db:
        await db.execute(
            "INSERT INTO admin_audit_logs"
            " (group_id, operator_id, operator_name, action_type, detail)"
            " VALUES (?, ?, ?, ?, ?)",
            (group_id, ADMIN, "小明", action_type, detail),
        )


async def seed_blacklist(user_id, user_name="超时用户"):
    async with get_db() as db:
        await db.execute(
            "INSERT INTO group_blacklist"
            " (group_id, user_id, user_name, reason) VALUES (?, ?, ?, 'captcha_timeout')",
            (GROUP, user_id, user_name),
        )


async def seed_moderation(admin_mention_mute=1):
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_moderation_settings"
            " (group_id, admin_mention_mute) VALUES (?, ?)",
            (GROUP, admin_mention_mute),
        )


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
    offset = text.index("@" + username)
    return make_msg(
        text=text,
        entities=[MessageEntity(type="mention", offset=offset,
                                length=len(username) + 1)],
        sender=sender,
    )


def test_audit_target_user_id():
    """各写入点真实 detail 格式逐一核对（格式来源：写代码行本身）。"""
    ok = True
    cases = [
        # member_*：routes.py api_member_action："管理员对用户 {id} 执行{label}"
        ("member_mute", "管理员对用户 777001 执行禁言 1 小时", 777001),
        ("member_mute", "管理员对用户 777002 执行禁言 8784 小时", 777002),
        ("member_unmute", "管理员对用户 777003 执行解除禁言", 777003),
        # blacklist_unmute：routes.py api_blacklist_unmute：
        # "管理员解除验证黑名单用户 {id} 的禁言"
        ("blacklist_unmute", "管理员解除验证黑名单用户 777004 的禁言", 777004),
        # captcha_timeout_*：captcha.py："用户 {id} 入群验证超时，已执行 {action}"
        ("captcha_timeout_mute_permanent",
         "用户 777005 入群验证超时，已执行 mute_permanent", 777005),
        ("captcha_timeout_kick", "用户 777006 入群验证超时，已执行 kick", 777006),
        # captcha_passed：captcha.py："用户 {id} 通过入群验证"
        ("captcha_passed", "用户 777007 通过入群验证", 777007),
        # captcha_admin_approved：captcha.py：
        # "管理员 {admin_id} 代为通过用户 {id} 的入群验证"
        ("captcha_admin_approved",
         "管理员 111222333 代为通过用户 777008 的入群验证", 777008),
        # admin_mention_mute：moderation.py：
        # "管理员 {admin名} ({admin_id}) 通过 @提及禁言 @{label} ({id}) {hours} 小时"
        ("admin_mention_mute",
         "管理员 小明 (111222333) 通过 @提及禁言 @bob (777009) 24 小时", 777009),
        # label 是无 username 用户的 full_name（含空格）：旧正则 @\S+ 解析不到
        ("admin_mention_mute",
         "管理员 小明 (111222333) 通过 @提及禁言 @张三 李四 (777010) 24 小时",
         777010),
        # 管理员名本身也含空格 + 目标 full_name 含空格 + 8784 上限
        ("admin_mention_mute",
         "管理员 王小 明 (111222333) 通过 @提及禁言 @张三 李四 (777011) 8784 小时",
         777011),
        # violation_*：moderation.py："拦截用户 {name} ({id}): {原因} -> {动作}"
        ("violation_mute",
         "拦截用户 捣乱者 (777012): 命中敏感词规则 -> 禁言 1 小时", 777012),
        ("violation_mute_permanent",
         "拦截用户 捣乱者 (777013): 命中敏感词规则 -> 永久禁言", 777013),
        ("violation_kick",
         "拦截用户 捣乱者 (777014): 命中敏感词规则 -> 移出群聊", 777014),
        # 名字里自带“(数字)”：只取冒号前的 (id):，不能错取名字里的数字
        ("violation_mute",
         "拦截用户 小明 (999) (777015): 命中敏感词规则 -> 禁言 1 小时", 777015),
        # 解析不到 → None（该条审计被忽略，不进候选集）
        ("admin_mention_mute",
         "管理员 小明 (111222333) 通过 @提及禁言 @bob 24 小时", None),
        ("member_mute", "", None),
        ("violation_mute", "拦截用户 捣乱者：命中敏感词规则", None),
    ]
    for action_type, detail, want in cases:
        got = _audit_target_user_id(action_type, detail)
        ok &= check(f"_audit_target_user_id {action_type} 解析"
                    + (f"带空格标签 {want}" if "张三" in detail else "")
                    + (f"名字含(数字) {want}" if "(999)" in detail else "")
                    + (f" → {want}" if want else " → None"),
                    got == want)
    return ok


async def test_restricted_sources():
    await fresh_db()
    app, client = _test_client()
    bot = FakeBot()
    # 三种来源各至少一例（detail 均用真实写入格式）
    U_TIMEOUT_AUDIT = 777101   # 超时审计 → timeout
    U_TIMEOUT_LIST = 777102    # 仅黑名单、无审计 → timeout
    U_ADMIN_MUTE = 777103      # 面板禁言 member_mute → admin
    U_ADMIN_MENTION = 777104   # @禁言（username 标签）→ admin
    U_ADMIN_SPACE = 777105     # @禁言（full_name 含空格标签）→ admin
    U_KEYWORD = 777106         # violation_mute → keyword
    U_KEYWORD_PERM = 777107    # violation_mute_permanent → keyword
    U_NO_RECORD = 777108       # TG 受限、机器人无记录 → 不列入
    U_PENDING = 777109         # 验证进行中 → 不列入
    U_NOT_IN_MEMBERS = 777110  # 不在花名册、审计禁言 → TG 资料兜底列入
    U_EPOCH = 777111           # until_date=0 → 永久
    U_NORMAL = 777112          # 正常 until_date → ISO
    U_BANNED = 777113          # kicked → banned（行为不动）
    for uid, name in (
            (U_TIMEOUT_AUDIT, "timeout_audit"), (U_TIMEOUT_LIST, "timeout_list"),
            (U_ADMIN_MUTE, "admin_mute"), (U_ADMIN_MENTION, "admin_mention"),
            (U_ADMIN_SPACE, "admin_space"), (U_KEYWORD, "keyword"),
            (U_KEYWORD_PERM, "keyword_perm"), (U_NO_RECORD, "no_record"),
            (U_PENDING, "pending"), (U_EPOCH, "epoch"),
            (U_NORMAL, "normal"), (U_BANNED, "banned")):
        await seed_member(uid, name)
    await seed_audit("captcha_timeout_mute_permanent",
                     f"用户 {U_TIMEOUT_AUDIT} 入群验证超时，已执行 mute_permanent")
    await seed_blacklist(U_TIMEOUT_LIST)
    await seed_audit("member_mute", f"管理员对用户 {U_ADMIN_MUTE} 执行禁言 1 小时")
    await seed_audit("admin_mention_mute",
                     f"管理员 小明 ({ADMIN}) 通过 @提及禁言 @admin_mention ({U_ADMIN_MENTION}) 24 小时")
    await seed_audit("admin_mention_mute",
                     f"管理员 小明 ({ADMIN}) 通过 @提及禁言 @张三 李四 ({U_ADMIN_SPACE}) 24 小时")
    await seed_audit("violation_mute",
                     f"拦截用户 捣乱者 ({U_KEYWORD}): 命中敏感词规则 -> 禁言 1 小时")
    await seed_audit("violation_mute_permanent",
                     f"拦截用户 捣乱者 ({U_KEYWORD_PERM}): 命中敏感词规则 -> 永久禁言")
    await seed_audit("member_mute", f"管理员对用户 {U_EPOCH} 执行禁言 1 小时")
    await seed_audit("member_mute", f"管理员对用户 {U_NORMAL} 执行禁言 1 小时")
    await seed_audit("member_mute",
                     f"管理员对用户 {U_NOT_IN_MEMBERS} 执行禁言 1 小时")
    async with get_db() as db:
        await db.execute(
            "INSERT INTO pending_verifications"
            " (group_id, user_id, message_id, expected_answer, expire_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (GROUP, U_PENDING, 123, "1+1=2", "2026-12-01 00:00:00"),
        )
    bot.statuses = {
        U_TIMEOUT_AUDIT: "restricted", U_TIMEOUT_LIST: "restricted",
        U_ADMIN_MUTE: "restricted", U_ADMIN_MENTION: "restricted",
        U_ADMIN_SPACE: "restricted", U_KEYWORD: "restricted",
        U_KEYWORD_PERM: "restricted", U_NO_RECORD: "restricted",
        U_PENDING: "restricted", U_NOT_IN_MEMBERS: "restricted",
        U_EPOCH: "restricted", U_NORMAL: "restricted",
        U_BANNED: "kicked",
    }
    bot.until_dates = {
        U_NORMAL: datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc),
        U_EPOCH: 0,
    }
    bot.users = {U_NOT_IN_MEMBERS: SimpleNamespace(username="ghost_tg",
                                                   first_name="TG幽灵")}
    app.state.bot = bot

    r = client.get(f"/api/group/{GROUP}/restricted")
    ok = True
    ok &= check("GET /restricted → 200", r.status_code == 200)
    data = r.json()
    muted = {u["user_id"]: u for u in data.get("muted", [])}
    banned = {u["user_id"]: u for u in data.get("banned", [])}
    ok &= check("超时审计 → muted 且 source=timeout",
                muted.get(U_TIMEOUT_AUDIT, {}).get("source") == "timeout")
    ok &= check("仅黑名单、无审计 → muted 且 source=timeout",
                muted.get(U_TIMEOUT_LIST, {}).get("source") == "timeout")
    ok &= check("面板禁言 member_mute → muted 且 source=admin",
                muted.get(U_ADMIN_MUTE, {}).get("source") == "admin")
    ok &= check("@禁言（username 标签）→ muted 且 source=admin",
                muted.get(U_ADMIN_MENTION, {}).get("source") == "admin")
    ok &= check("@禁言（full_name 含空格标签）→ muted 且 source=admin（解析修复回归）",
                muted.get(U_ADMIN_SPACE, {}).get("source") == "admin")
    ok &= check("violation_mute → muted 且 source=keyword",
                muted.get(U_KEYWORD, {}).get("source") == "keyword")
    ok &= check("violation_mute_permanent → muted 且 source=keyword",
                muted.get(U_KEYWORD_PERM, {}).get("source") == "keyword")
    ok &= check("TG 受限但机器人无记录 → 不列入 muted",
                U_NO_RECORD not in muted)
    ok &= check("验证进行中（pending）→ 不列入 muted",
                U_PENDING not in muted)
    ok &= check("不在花名册的被禁言人 → 用 TG 资料兜底列入",
                muted.get(U_NOT_IN_MEMBERS, {}).get("username") == "ghost_tg"
                and muted.get(U_NOT_IN_MEMBERS, {}).get("first_name") == "TG幽灵")
    ok &= check("until_date=0（epoch）→ is_permanent=true 且 until_date=null",
                muted.get(U_EPOCH, {}).get("is_permanent") is True
                and muted.get(U_EPOCH, {}).get("until_date") is None)
    ok &= check("正常 until_date → ISO 原样返回、is_permanent=false",
                muted.get(U_NORMAL, {}).get("until_date")
                == "2026-12-01T10:00:00+00:00"
                and muted.get(U_NORMAL, {}).get("is_permanent") is False)
    ok &= check("muted 每行都带 source 字段",
                all("source" in u for u in data.get("muted", [])))
    ok &= check("muted 总数正确（10 人）", len(data.get("muted", [])) == 10)
    ok &= check("kicked → banned（行为不动）",
                U_BANNED in banned
                and banned[U_BANNED].get("username") == "banned")
    ok &= check("banned 行不带 source 字段",
                all("source" not in u for u in data.get("banned", [])))

    app.state.bot = None
    r = client.get(f"/api/group/{GROUP}/restricted")
    ok &= check("bot 为 None 时 GET /restricted → 503", r.status_code == 503)
    app.state.bot = bot
    return ok


async def test_restricted_unmute_exclusion():
    """最近一条是解禁 → 不再列入，哪怕 TG 上还显示受限。"""
    await fresh_db()
    app, client = _test_client()
    bot = FakeBot()
    U_MUTE_UNMUTE = 777201      # member_mute → member_unmute
    U_TIMEOUT_UNMUTE = 777202   # captcha 超时禁言 → blacklist_unmute（黑名单行仍在）
    U_VIOLATION_PASSED = 777203  # violation_mute → captcha_passed
    U_MENTION_APPROVED = 777204  # admin_mention_mute → captcha_admin_approved
    U_REMUTED = 777205          # mute → unmute → mute（最近一条是禁言）→ 列入
    for uid, name in (
            (U_MUTE_UNMUTE, "mute_unmute"),
            (U_TIMEOUT_UNMUTE, "timeout_unmute"),
            (U_VIOLATION_PASSED, "violation_passed"),
            (U_MENTION_APPROVED, "mention_approved"),
            (U_REMUTED, "remuted")):
        await seed_member(uid, name)
    await seed_audit("member_mute", f"管理员对用户 {U_MUTE_UNMUTE} 执行禁言 1 小时")
    await seed_audit("member_unmute", f"管理员对用户 {U_MUTE_UNMUTE} 执行解除禁言")
    await seed_audit("captcha_timeout_mute_permanent",
                     f"用户 {U_TIMEOUT_UNMUTE} 入群验证超时，已执行 mute_permanent")
    await seed_blacklist(U_TIMEOUT_UNMUTE)
    await seed_audit("blacklist_unmute",
                     f"管理员解除验证黑名单用户 {U_TIMEOUT_UNMUTE} 的禁言")
    await seed_audit("violation_mute",
                     f"拦截用户 捣乱者 ({U_VIOLATION_PASSED}): 命中敏感词规则 -> 禁言 1 小时")
    await seed_audit("captcha_passed", f"用户 {U_VIOLATION_PASSED} 通过入群验证")
    await seed_audit("admin_mention_mute",
                     f"管理员 小明 ({ADMIN}) 通过 @提及禁言 @bob ({U_MENTION_APPROVED}) 24 小时")
    await seed_audit("captcha_admin_approved",
                     f"管理员 {ADMIN} 代为通过用户 {U_MENTION_APPROVED} 的入群验证")
    await seed_audit("member_mute", f"管理员对用户 {U_REMUTED} 执行禁言 1 小时")
    await seed_audit("member_unmute", f"管理员对用户 {U_REMUTED} 执行解除禁言")
    await seed_audit("member_mute", f"管理员对用户 {U_REMUTED} 执行禁言 2 小时")
    bot.statuses = {
        U_MUTE_UNMUTE: "restricted", U_TIMEOUT_UNMUTE: "restricted",
        U_VIOLATION_PASSED: "restricted", U_MENTION_APPROVED: "restricted",
        U_REMUTED: "restricted",
    }
    app.state.bot = bot
    r = client.get(f"/api/group/{GROUP}/restricted")
    ok = True
    ok &= check("GET /restricted → 200", r.status_code == 200)
    muted = {u["user_id"]: u for u in r.json().get("muted", [])}
    ok &= check("最近一条 member_unmute → 不列入（TG 仍 restricted）",
                U_MUTE_UNMUTE not in muted)
    ok &= check("最近一条 blacklist_unmute → 不列入（黑名单行仍在也排除）",
                U_TIMEOUT_UNMUTE not in muted)
    ok &= check("最近一条 captcha_passed → 不列入",
                U_VIOLATION_PASSED not in muted)
    ok &= check("最近一条 captcha_admin_approved → 不列入",
                U_MENTION_APPROVED not in muted)
    ok &= check("先解禁后又禁言（最近一条是禁言）→ 重新列入且 source=admin",
                muted.get(U_REMUTED, {}).get("source") == "admin")
    ok &= check("解禁排除后 muted 只剩重新禁言的 1 人",
                len(r.json().get("muted", [])) == 1)
    app.state.bot = None
    return ok


async def _admin_mute_case(bot_statuses, msg, seed_switch=1, seed_bob=True,
                           remembered=None):
    """跑一次 check_admin_mention_mute，返回 (返回值, bot, replies 快照)。"""
    await fresh_db()
    await seed_moderation(seed_switch)
    if seed_bob:
        await seed_member(BOB, "bob")
    _LAST_MESSAGE_IDS.clear()
    if remembered is not None:
        remember_last_message(GROUP, BOB, remembered)
    bot = FakeBot()
    bot.statuses.update(bot_statuses)
    REPLIES.clear()
    ret = await check_admin_mention_mute(msg, bot)
    return ret, bot, list(REPLIES)


async def test_admin_mention_delete_last():
    ok = True
    now = int(time.time())

    # 有记录 → 删该条，回复追加后缀
    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("@bob 禁言24", "bob"),
        remembered=777)
    ok &= check("@禁言有记录 → 返回 True", ret is True)
    ok &= check("@禁言有记录 → restrict 目标是 bob",
                len(bot.restrict_calls) == 1
                and bot.restrict_calls[0]["user_id"] == BOB
                and abs(bot.restrict_calls[0]["until_date"]
                        - (now + 24 * 3600)) <= 15)
    ok &= check("@禁言有记录 → delete_message 删了记录里的最新一条 777",
                bot.delete_calls == [(GROUP, 777)])
    ok &= check("@禁言有记录 → 回复含“已删除其最近一条消息”",
                replies == ["已禁言 @bob 24 小时，已删除其最近一条消息"])
    ok &= check("@禁言有记录 → 记录已取走（pop 掉，不会重复删）",
                pop_last_message_id(GROUP, BOB) is None)

    # 无记录 → 只禁言不报错，回复原样
    ret, bot, replies = await _admin_mute_case(
        {ADMIN: "administrator"}, mention_msg("@bob 禁言24", "bob"))
    ok &= check("@禁言无记录 → 返回 True 且禁言成功",
                ret is True and len(bot.restrict_calls) == 1)
    ok &= check("@禁言无记录 → 没调 delete_message",
                bot.delete_calls == [])
    ok &= check("@禁言无记录 → 回复原样无后缀",
                replies == ["已禁言 @bob 24 小时"])

    # delete 抛错 → 不影响禁言和回复
    await fresh_db()
    await seed_moderation(1)
    await seed_member(BOB, "bob")
    _LAST_MESSAGE_IDS.clear()
    remember_last_message(GROUP, BOB, 778)
    bot = FakeBot()
    bot.statuses.update({ADMIN: "administrator"})
    bot.delete_errors = {778}
    REPLIES.clear()
    ret = await check_admin_mention_mute(mention_msg("@bob 禁言24", "bob"), bot)
    ok &= check("delete 抛错 → 仍返回 True 且禁言成功",
                ret is True and len(bot.restrict_calls) == 1)
    ok &= check("delete 抛错 → 回复无后缀（当作没删掉）",
                REPLIES == ["已禁言 @bob 24 小时"])

    # text_mention 无 username：full_name 含空格，真实写入的审计 detail 能解析回目标
    await fresh_db()
    await seed_moderation(1)
    _LAST_MESSAGE_IDS.clear()
    bot = FakeBot()
    bot.statuses.update({ADMIN: "administrator"})
    REPLIES.clear()
    target = User(id=BOB, is_bot=False, first_name="张三", last_name="李四")
    msg = make_msg(
        text="张三 李四 禁言6",
        entities=[MessageEntity(type="text_mention", offset=0, length=5,
                                user=target)],
    )
    ret = await check_admin_mention_mute(msg, bot)
    ok &= check("text_mention 无 username（full_name 含空格）→ 禁言成功",
                ret is True and len(bot.restrict_calls) == 1
                and bot.restrict_calls[0]["user_id"] == BOB)
    ok &= check("text_mention 无 username → 回复用 full_name",
                REPLIES == ["已禁言 @张三 李四 6 小时"])
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT action_type, detail FROM admin_audit_logs"
            " WHERE group_id = ? ORDER BY log_id DESC LIMIT 1",
            (GROUP,),
        )
    ok &= check("真实写入的审计 detail 含“@张三 李四 (444555666) 6 小时”",
                row is not None
                and "@张三 李四 (444555666) 6 小时" in (row["detail"] or ""))
    ok &= check("真实写入的审计 detail 能解析回目标用户（端到端回归）",
                row is not None
                and _audit_target_user_id(row["action_type"],
                                          row["detail"] or "") == BOB)

    # remember/pop 语义
    _LAST_MESSAGE_IDS.clear()
    remember_last_message(GROUP, BOB, 111)
    remember_last_message(GROUP, BOB, 222)
    ok &= check("remember 两次 → 只记最新一条 222",
                pop_last_message_id(GROUP, BOB) == 222)
    ok &= check("pop 取走后 → 再取是 None",
                pop_last_message_id(GROUP, BOB) is None)
    remember_last_message(GROUP, BOB, 333)
    remember_last_message(OTHER_GROUP, BOB, 444)
    ok &= check("不同群的记录互不干扰",
                pop_last_message_id(OTHER_GROUP, BOB) == 444
                and pop_last_message_id(GROUP, BOB) == 333)

    # 20000 上限剪枝：超了删最旧 5000
    _LAST_MESSAGE_IDS.clear()
    for i in range(20001):
        remember_last_message(GROUP, 1000000 + i, 5000 + i)
    ok &= check("记 20001 条后长度为 15001（超限剪掉最旧 5000）",
                len(_LAST_MESSAGE_IDS) == 15001)
    ok &= check("剪枝后最旧的 key 已删、最新的 key 还在",
                (GROUP, 1000000) not in _LAST_MESSAGE_IDS
                and (GROUP, 1000000 + 20000) in _LAST_MESSAGE_IDS)
    _LAST_MESSAGE_IDS.clear()

    # llm_chat 管道第零步接线（源码检查）
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/bot/handlers/llm_chat.py"),
              encoding="utf-8") as f:
        src = f.read()
    ok &= check("llm_chat 导入了 remember_last_message",
                "remember_last_message" in src)
    step0 = src[src.index("第零步"):src.index("第一步：话术关群关键词")]
    ok &= check("第零步在群聊且有 text/caption 时才记录",
                "if is_group and message.from_user and (message.text or message.caption):"
                in step0)
    ok &= check("第零步调用 remember_last_message(chat.id, from_user.id, message_id)",
                "remember_last_message(\n            message.chat.id, message.from_user.id, message.message_id\n        )"
                in step0)
    ok &= check("记录发生在 track_member_message 之前",
                step0.index("remember_last_message")
                < step0.index("await track_member_message"))
    return ok


async def test_dashboard_kicks():
    await fresh_db()
    app, client = _test_client()
    app.state.bot = FakeBot()
    ok = True
    # 真踢出 7 种（detail 用真实格式写，内容不影响计数，只求 action_type 真实）
    kick_cases = [
        ("member_kick", "管理员对用户 777301 执行移出群聊"),
        ("member_ban", "管理员对用户 777302 执行永久封禁"),
        ("captcha_timeout_kick", "用户 777303 入群验证超时，已执行 kick"),
        ("captcha_timeout_ban", "用户 777304 入群验证超时，已执行 ban"),
        ("raid_kick", "防爆群模式生效，自动移出新入群用户 捣乱者 (777305)"),
        ("violation_kick", "拦截用户 捣乱者 (777306): 命中敏感词规则 -> 移出群聊"),
        ("violation_ban", "拦截用户 捣乱者 (777307): 命中敏感词规则 -> 永久封禁"),
    ]
    for action_type, detail in kick_cases:
        await seed_audit(action_type, detail)
    # 不是踢出：禁言/解禁/验证通过/敏感词禁言/退群（旧口径 LIKE 'member_%' 会误算 member_mute）
    non_kick_cases = [
        ("member_mute", "管理员对用户 777311 执行禁言 1 小时"),
        ("member_unmute", "管理员对用户 777312 执行解除禁言"),
        ("captcha_passed", "用户 777313 通过入群验证"),
        ("violation_mute", "拦截用户 捣乱者 (777314): 命中敏感词规则 -> 禁言 1 小时"),
        ("member_leave", "成员 777315 退群"),
    ]
    for action_type, detail in non_kick_cases:
        await seed_audit(action_type, detail)
    # 别群的踢出不计入本群
    await seed_audit("member_kick", "管理员对用户 777321 执行移出群聊",
                     group_id=OTHER_GROUP)
    r = client.get(f"/api/group/{GROUP}/dashboard")
    ok &= check("GET /dashboard → 200", r.status_code == 200)
    data = r.json()
    ok &= check("kicks_today 只算 7 种真踢出 = 7",
                data.get("kicks_today") == 7)
    ok &= check("member_mute/member_unmute 不算踢出（旧 LIKE 'member_%' 会误算）",
                data.get("kicks_today") == 7)
    app.state.bot = None
    return ok


async def test_stats_store_chat_data():
    await fresh_db()
    app, client = _test_client()
    app.state.bot = None  # 成员总数回落本地花名册，不干扰 store 断言
    ok = True
    await seed_member(100000001, "user1")
    await seed_member(100000002, "user2")
    async with get_db() as db:
        for i in range(3):
            await db.execute(
                "INSERT INTO group_messages"
                " (group_id, message_id, user_id, username, text)"
                " VALUES (?, ?, ?, ?, ?)",
                (GROUP, 600 + i, 100000001, "user1", f"消息{i + 1}"),
            )
    # deletions 新口径：violation% + external_mention_deleted + delete_group_message
    await seed_audit("violation_deleted", "违规删除1")
    await seed_audit("violation_mute",
                     "拦截用户 捣乱者 (777401): 命中敏感词规则 -> 禁言 1 小时")
    await seed_audit("external_mention_deleted",
                     "自动删除 @群外用户消息（用户 捣乱者 (777402) @了 @ghost）")
    await seed_audit("delete_group_message", "管理员在面板撤回群消息 ID=601")
    await seed_audit("member_mute", "管理员对用户 777403 执行禁言 1 小时")
    await seed_audit("captcha_passed", "用户 777404 通过入群验证")
    await seed_audit("captcha_passed", "用户 777405 通过入群验证")

    r = client.get(f"/api/group/{GROUP}/stats")
    ok &= check("GET /stats → 200", r.status_code == 200)
    data = r.json()
    ok &= check("存档关（store_chat_data=0）→ /stats 返回 store_chat_data=false",
                data.get("store_chat_data") is False)
    ok &= check("deletions 新口径 = 4（violation×2 + 外部@删除 + 面板撤回）",
                data.get("deletions") == 4)
    ok &= check("member_mute 不计入 deletions",
                data.get("deletions") == 4)
    ok &= check("其余字段不受 store 改动影响",
                data.get("total_messages") == 3
                and data.get("verifications") == 2
                and data.get("total_members") == 2)

    r = client.get(f"/api/group/{OTHER_GROUP}/stats")
    ok &= check("存档开（store_chat_data=1）→ /stats 返回 store_chat_data=true",
                r.status_code == 200 and r.json().get("store_chat_data") is True)
    return ok


def _read_html():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        return f.read()


def test_members_drawer_panel():
    html = _read_html()
    lines = html.splitlines()
    ok = True
    # 5 个新 panel text 键：种子值正确、内嵌字典一致、两边各 685 个 key（v5.5 新增 18 个 key，v5.7 新增 2 个 key，v5.8 新增 30 个 icon key）
    new_keys = {
        "ui.members.restricted_source_timeout": "验证超时",
        "ui.members.restricted_source_admin": "管理员禁言",
        "ui.members.restricted_source_keyword": "敏感词禁言",
        "ui.members.list_drawer_title": "👥 成员列表",
        "ui.stats.storage_off_hint": "本群消息存档已关闭，消息统计不可用",
    }
    ok &= check("5 个新 panel text 键种子值正确",
                all(DEFAULT_PANEL_TEXTS.get(k, {}).get("text") == v
                    for k, v in new_keys.items()))
    ok &= check("5 个新键在 index.html 内嵌字典里与种子一致",
                all(f'"{k}": "{v}"' in html for k, v in new_keys.items()))
    ok &= check("DEFAULT_PANEL_TEXTS 共 685 个 key",
                len(DEFAULT_PANEL_TEXTS) == 685)
    inline_keys = re.findall(r'"([A-Za-z0-9_.\-]+)": "',
                             html[html.index("const DEFAULT_PANEL_TEXTS = {"):
                                  html.index("};", html.index(
                                      "const DEFAULT_PANEL_TEXTS = {"))])
    ok &= check("index.html 内嵌字典共 685 个 key 且与种子集合一致",
                len(inline_keys) == 685
                and set(inline_keys) == set(DEFAULT_PANEL_TEXTS))

    # 成员列表抽屉结构
    ok &= check("抽屉开关按钮 id=members-list-toggle，默认收起 aria-expanded=false",
                'onclick="toggleMembersListDrawer()" aria-expanded="false" id="members-list-toggle"'
                in html)
    ok &= check("抽屉标题走 ui.members.list_drawer_title",
                'data-tx="ui.members.list_drawer_title">👥 成员列表</span>' in html)
    ok &= check("抽屉 body 默认 hidden，caret 是 ▸",
                'id="members-list-body" class="hidden space-y-2 pt-1"' in html
                and 'id="members-list-caret">▸</span>' in html)
    idx_body = next(i for i, ln in enumerate(lines) if 'id="members-list-body"' in ln)
    idx_search = next(i for i, ln in enumerate(lines) if 'id="member-search-input"' in ln)
    idx_list = next(i for i, ln in enumerate(lines) if 'id="members-list"' in ln)
    idx_total = next(i for i, ln in enumerate(lines) if 'id="members-total-label"' in ln)
    idx_mute_hours = next(i for i, ln in enumerate(lines) if 'id="member-mute-hours"' in ln)
    idx_backfill = next(i for i, ln in enumerate(lines) if 'id="member-backfill-id"' in ln)
    idx_restricted = next(i for i, ln in enumerate(lines) if 'id="restricted-muted-toggle"' in ln)
    ok &= check("搜索框 + 列表 + 分页行都在抽屉 body 里（在 body 之后、禁言抽屉之前）",
                idx_body < idx_search < idx_list < idx_total < idx_restricted)
    ok &= check("禁言时长输入框在抽屉外面（body 之前）",
                idx_mute_hours < idx_body)
    ok &= check("按 ID 补录行在抽屉外面（body 之前）",
                idx_backfill < idx_body)
    ok &= check("成员页顶部“共 N 位成员”文案未动",
                'id="members-total-label"' in html and "共 0 位成员" in html)

    # 首次展开才加载：toggle/load/loaded 标志
    ok &= check("membersListDrawer 初始 { open: false, loaded: false }",
                "const membersListDrawer = { open: false, loaded: false };" in html)
    ok &= check("toggle 先翻 open、改 caret/body，收起时直接 return",
                "membersListDrawer.open = !membersListDrawer.open;" in html
                and "if (!membersListDrawer.open) return;" in html)
    ok &= check("toggle 展开时仅 loaded=false 才调 loadMembers",
                "if (!membersListDrawer.loaded) await loadMembers(appState.membersPage);"
                in html)
    ok &= check("loadMembers 成功后置 loaded=true",
                "membersListDrawer.loaded = true;" in html)
    # 切视图只重置不加载（只取 loadCurrentViewModule 函数体本身，不含后续函数）
    _v_start = html.index("function loadCurrentViewModule()")
    _v_end = html.index("\n    }\n", _v_start)
    view_fn = html[_v_start:_v_end]
    ok &= check("切到 members 视图调 resetMembersListDrawer()",
                "else if (v === 'members') resetMembersListDrawer();" in view_fn)
    ok &= check("切视图分支里不调 loadMembers（只重置，不自动加载）",
                "loadMembers" not in view_fn)
    # 切群重置
    ok &= check("切群 selectActiveGroup 调 resetMembersListDrawer()",
                "resetMembersListDrawer();" in html
                and html.index("async function selectActiveGroup")
                < html.index("resetMembersListDrawer();",
                             html.index("async function selectActiveGroup")))
    reset_fn = html[html.index("function resetMembersListDrawer()"):
                    html.index("function resetMembersListDrawer()") + 800]
    ok &= check("reset 清 open/loaded、清成员数据、收起 body",
                "membersListDrawer.open = false;" in reset_fn
                and "membersListDrawer.loaded = false;" in reset_fn
                and "appState.members = [];" in reset_fn
                and "body.classList.add('hidden');" in reset_fn)
    # refreshAllGroupData 不拉成员列表
    refresh_fn = html[html.index("async function refreshAllGroupData()"):
                      html.index("appState.overview = ov;")]
    ok &= check("refreshAllGroupData 不请求成员列表（不进整包刷新）",
                "loadMembers" not in refresh_fn
                and "/members?" not in refresh_fn)

    # 禁言行来源小标签
    ok &= check("来源映射三种 tx 键齐全（timeout/admin/keyword）",
                "{ timeout: 'ui.members.restricted_source_timeout', admin: 'ui.members.restricted_source_admin', keyword: 'ui.members.restricted_source_keyword' }[u.source]"
                in html)
    ok &= check("来源标签只在 muted 行算（banned 行不显示）",
                "const sourceKey = kind === 'muted'" in html)
    ok &= check("source 缺失/未知值时不显示标签",
                "const sourceBadge = sourceKey" in html)
    ok &= check("来源标签渲染进禁言行（displayName/handle 旁）",
                "${sourceBadge}" in html)

    # 统计页存档关闭提示
    ok &= check("统计页有 #stats-storage-off-hint，默认 hidden、走 storage_off_hint 文案",
                'id="stats-storage-off-hint" class="hidden' in html
                and 'data-tx="ui.stats.storage_off_hint"' in html)
    ok &= check("仅 store_chat_data === false 时显示提示（字段缺失按不显示）",
                "if (storageHint) storageHint.classList.toggle('hidden', s.store_chat_data !== false);"
                in html)
    return ok


def test_main_script_node_check():
    """按新行号抽取主 <script> 块（1744 行 <script> 至 6845 行 </script> 之间）
    跑 node --check；行号随 v5.2 成员抽屉加入而移动（v5.1 是 1687/6542）。"""
    html_path = os.path.join(os.path.dirname(__file__), "..",
                             "app/web/templates/index.html")
    with open(html_path, encoding="utf-8") as f:
        lines = f.readlines()
    script_opens = [i for i, ln in enumerate(lines)
                    if ln.strip() == "<script>"]
    script_closes = [i for i, ln in enumerate(lines)
                     if ln.strip() == "</script>"]
    ok = True
    ok &= check("主 <script> 块行号定位：最后一个 <script> 在 1744 行",
                script_opens and script_opens[-1] + 1 == 1744)
    ok &= check("主 </script> 在 6845 行",
                script_closes and script_closes[-1] + 1 == 6845)
    if not ok:
        return False
    js_path = "/tmp/test_v52_main_script.js"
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
    results.append(test_audit_target_user_id())
    results.append(await test_restricted_sources())
    results.append(await test_restricted_unmute_exclusion())
    results.append(await test_admin_mention_delete_last())
    results.append(await test_dashboard_kicks())
    results.append(await test_stats_store_chat_data())
    results.append(test_members_drawer_panel())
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

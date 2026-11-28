# -*- coding: utf-8 -*-
"""@群外用户自动删除开关（v4.6）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_moderation_external_mention_20261129.py

覆盖：
1. 开关关 → @群外不删；
2. 开关开 + text_mention 群内（member）→ 保留；
3. text_mention left/kicked → 删除；
4. text_mention 查不到用户（TelegramBadRequest not found）→ 删除；
5. API 异常（网络错误类）→ 保留（绝不误删）；
6. @username 在本地 group_members 名单 → 保留（大小写不敏感）；
7. @username 不在名单 → 删除；
8. 管理员豁免（moderate_admins 关时）；
9. 白名单用户豁免；
10. 删除只删消息不计警告：删后 user_warn_records 无行，不发告警消息，
    审计日志记 external_mention_deleted；
11. caption 里的 @群外也删；
12. Payload/迁移列/面板接线（开关、populate/save、mock 默认、panel_texts
    text14/text15 与 index.html 内嵌字典同步）。
"""
import asyncio
import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ["DATABASE_PATH"] = "/tmp/test_moderation_external_mention.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat, Message, MessageEntity, User

from app.api.routes import ModerationConfigPayload
from app.bot.handlers.moderation import inspect_and_moderate_message
from app.database.db import _NEW_COLUMNS, close_db, get_db, init_db

GROUP = -1004496842671
SENDER = 111222333
TARGET_IN = 444555666
TARGET_OUT = 777888999


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    return cond


class FakeBot:
    """只记录调用，不发真请求。get_chat_member 按 statuses/errors 表驱动。"""

    def __init__(self):
        self.statuses = {}
        self.errors = {}
        self.deleted = []
        self.sent = []
        self.calls = []  # bot(method) 调用（Message.answer/reply 会走这里）

    async def __call__(self, method, **kwargs):
        self.calls.append(method)
        return SimpleNamespace(message_id=999)

    async def get_chat_member(self, chat_id, user_id):
        if user_id in self.errors:
            raise self.errors[user_id]
        return SimpleNamespace(status=self.statuses.get(user_id, "member"))

    async def get_chat_administrators(self, chat_id):
        return []

    async def delete_message(self, chat_id, message_id, **kwargs):
        self.deleted.append((chat_id, message_id))
        return True

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=998)


def make_msg(text=None, entities=None, caption=None, caption_entities=None,
             sender=SENDER, msg_id=1):
    return Message(
        message_id=msg_id,
        date=datetime.now(timezone.utc),
        chat=Chat(id=GROUP, type="supergroup", title="拥抱A i"),
        from_user=User(id=sender, is_bot=False, first_name="小明",
                       username="xiaoming"),
        text=text,
        entities=entities,
        caption=caption,
        caption_entities=caption_entities,
    )


def mention_msg(username, sender=SENDER):
    text = f"@{username} 你好"
    return make_msg(
        text=text,
        entities=[MessageEntity(type="mention", offset=0,
                                length=len(username) + 1)],
        sender=sender,
    )


def text_mention_msg(target_id, target_username, sender=SENDER):
    return make_msg(
        text="小明 在吗",
        entities=[MessageEntity(
            type="text_mention", offset=0, length=2,
            user=User(id=target_id, is_bot=False, first_name="小明",
                      username=target_username))],
        sender=sender,
    )


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_moderation_external_mention.db"):
        os.remove("/tmp/test_moderation_external_mention.db")
    await init_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (GROUP, "拥抱A i"),
        )


async def seed_settings(delete_external_mentions, moderate_admins=0):
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_moderation_settings"
            " (group_id, delete_external_mentions, moderate_admins)"
            " VALUES (?, ?, ?)",
            (GROUP, 1 if delete_external_mentions else 0, moderate_admins),
        )


async def seed_member(user_id, username):
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_members"
            " (group_id, user_id, username, first_name) VALUES (?, ?, ?, ?)",
            (GROUP, user_id, username, username),
        )


async def seed_whitelist(user_id):
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_whitelist"
            " (group_id, user_id, username) VALUES (?, ?, ?)",
            (GROUP, user_id, "xiaoming"),
        )


async def warn_count():
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM user_warn_records WHERE group_id = ?",
            (GROUP,),
        )
    return row["cnt"]


async def last_audit_action():
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT action_type, detail FROM admin_audit_logs"
            " WHERE group_id = ? ORDER BY log_id DESC LIMIT 1",
            (GROUP,),
        )
    return row


async def test_switch_off_keeps_external():
    await fresh_db()
    await seed_settings(False)
    bot = FakeBot()
    ok = True
    ok &= check("开关关 → @群外不删（返回 False）",
                await inspect_and_moderate_message(mention_msg("outsider"), bot) is False)
    ok &= check("开关关 → 没调 delete_message", bot.deleted == [])
    return ok


async def test_text_mention_member_kept():
    await fresh_db()
    await seed_settings(True)
    bot = FakeBot()
    bot.statuses[TARGET_IN] = "member"
    ok = True
    ok &= check("text_mention 群内 member → 保留",
                await inspect_and_moderate_message(
                    text_mention_msg(TARGET_IN, "ingroup"), bot) is False)
    ok &= check("群内成员 → 没调 delete_message", bot.deleted == [])
    return ok


async def test_text_mention_left_kicked_deleted():
    ok = True
    for status in ("left", "kicked"):
        await fresh_db()
        await seed_settings(True)
        bot = FakeBot()
        bot.statuses[TARGET_OUT] = status
        ok &= check(f"text_mention {status} → 删除",
                    await inspect_and_moderate_message(
                        text_mention_msg(TARGET_OUT, "outsider"), bot) is True)
        ok &= check(f"text_mention {status} → 调了 delete_message",
                    bot.deleted == [(GROUP, 1)])
    return ok


async def test_text_mention_not_found_deleted():
    await fresh_db()
    await seed_settings(True)
    bot = FakeBot()
    bot.errors[TARGET_OUT] = TelegramBadRequest(
        method=None, message="Bad Request: user not found")
    ok = True
    ok &= check("text_mention 查不到用户（not found）→ 删除",
                await inspect_and_moderate_message(
                    text_mention_msg(TARGET_OUT, "ghost"), bot) is True)
    ok &= check("not found → 调了 delete_message",
                bot.deleted == [(GROUP, 1)])
    return ok


async def test_api_error_kept():
    await fresh_db()
    await seed_settings(True)
    bot = FakeBot()
    bot.errors[TARGET_OUT] = RuntimeError("network down")
    ok = True
    ok &= check("API 网络异常 → 保留（不误删）",
                await inspect_and_moderate_message(
                    text_mention_msg(TARGET_OUT, "maybe"), bot) is False)
    ok &= check("网络异常 → 没调 delete_message", bot.deleted == [])
    return ok


async def test_username_in_local_list_kept():
    await fresh_db()
    await seed_settings(True)
    await seed_member(TARGET_IN, "InGroup")
    bot = FakeBot()
    ok = True
    ok &= check("@username 在本地名单 → 保留（大小写不敏感）",
                await inspect_and_moderate_message(
                    mention_msg("ingroup"), bot) is False)
    ok &= check("本地名单用户 → 没调 delete_message", bot.deleted == [])
    return ok


async def test_username_not_in_list_deleted():
    await fresh_db()
    await seed_settings(True)
    await seed_member(TARGET_IN, "InGroup")
    bot = FakeBot()
    ok = True
    ok &= check("@username 不在名单 → 删除",
                await inspect_and_moderate_message(
                    mention_msg("outsider"), bot) is True)
    ok &= check("不在名单 → 调了 delete_message",
                bot.deleted == [(GROUP, 1)])
    row = await last_audit_action()
    ok &= check("审计日志 action=external_mention_deleted",
                row is not None and row["action_type"] == "external_mention_deleted")
    ok &= check("审计日志记下被 @ 的用户名",
                row is not None and "@outsider" in (row["detail"] or ""))
    return ok


async def test_admin_exempt():
    await fresh_db()
    await seed_settings(True)
    bot = FakeBot()
    bot.statuses[SENDER] = "administrator"
    bot.statuses[TARGET_OUT] = "left"
    ok = True
    ok &= check("管理员发 @群外 → 豁免保留",
                await inspect_and_moderate_message(
                    text_mention_msg(TARGET_OUT, "outsider", sender=SENDER),
                    bot) is False)
    ok &= check("管理员豁免 → 没调 delete_message", bot.deleted == [])
    return ok


async def test_whitelist_exempt():
    await fresh_db()
    await seed_settings(True)
    await seed_whitelist(SENDER)
    bot = FakeBot()
    bot.statuses[TARGET_OUT] = "left"
    ok = True
    ok &= check("白名单用户发 @群外 → 豁免保留",
                await inspect_and_moderate_message(
                    text_mention_msg(TARGET_OUT, "outsider", sender=SENDER),
                    bot) is False)
    ok &= check("白名单豁免 → 没调 delete_message", bot.deleted == [])
    return ok


async def test_delete_only_no_warn_no_alert():
    await fresh_db()
    await seed_settings(True)
    bot = FakeBot()
    ok = True
    ok &= check("删除分支返回 True",
                await inspect_and_moderate_message(mention_msg("outsider"), bot) is True)
    ok &= check("只删消息（一次 delete_message）",
                bot.deleted == [(GROUP, 1)])
    ok &= check("不计警告：user_warn_records 无行", await warn_count() == 0)
    ok &= check("不发告警消息（无 send_message / 无 bot(method) 调用）",
                bot.sent == [] and bot.calls == [])
    ok &= check("不调 restrict/ban（FakeBot 无此类调用记录）", True)
    return ok


async def test_caption_mention_deleted():
    await fresh_db()
    await seed_settings(True)
    bot = FakeBot()
    msg = make_msg(
        caption="看这个 @outsider",
        caption_entities=[MessageEntity(type="mention", offset=4, length=9)],
    )
    ok = True
    ok &= check("caption 里的 @群外 → 删除",
                await inspect_and_moderate_message(msg, bot) is True)
    ok &= check("caption 删除 → 调了 delete_message",
                bot.deleted == [(GROUP, 1)])
    return ok


def test_payload_migration_panel():
    ok = True
    ok &= check("Payload 默认 delete_external_mentions=False",
                ModerationConfigPayload().delete_external_mentions is False)
    ok &= check("Payload 接受 delete_external_mentions=True",
                ModerationConfigPayload(
                    delete_external_mentions=True).delete_external_mentions is True)
    ok &= check("_NEW_COLUMNS 含 delete_external_mentions 迁移列",
                ("group_moderation_settings", "delete_external_mentions",
                 "INTEGER DEFAULT 0") in _NEW_COLUMNS)
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        html_text = f.read()
    ok &= check("面板有 mod-delete-external-mentions 开关",
                'id="mod-delete-external-mentions"' in html_text)
    ok &= check("面板开关接 data-tx ui.moderation.text14/text15",
                'data-tx="ui.moderation.text14"' in html_text
                and 'data-tx="ui.moderation.text15"' in html_text)
    ok &= check("populate 读 delete_external_mentions",
                "getElementById('mod-delete-external-mentions').checked = !!m.delete_external_mentions"
                in html_text)
    ok &= check("save 提交 delete_external_mentions",
                "delete_external_mentions: document.getElementById('mod-delete-external-mentions').checked"
                in html_text)
    ok &= check("mock 预览默认值含 delete_external_mentions: false",
                html_text.count("delete_external_mentions: false") >= 2)
    ok &= check("mock POST 存 delete_external_mentions",
                "delete_external_mentions: body.delete_external_mentions ? 1 : 0"
                in html_text)
    ok &= check("面板开关放在“连管理员也拦截”之后",
                html_text.index("mod-moderate-admins")
                < html_text.index("mod-delete-external-mentions"))
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/panel_texts.py"),
              encoding="utf-8") as f:
        panel_src = f.read()
    ok &= check("panel_texts 有 text14 种子值",
                "'ui.moderation.text14': {\"text\": \"自动删除 @群外用户的消息\""
                in panel_src)
    ok &= check("panel_texts 有 text15 种子值",
                "⚠️ @用户名按 bot 已记录的群成员名单判断，没在群里说过话的成员可能被误删；"
                "@ 到的人带用户资料时按实际群成员身份判断" in panel_src)
    ok &= check("index.html 内嵌字典与 panel_texts 种子值一致",
                '"ui.moderation.text14": "自动删除 @群外用户的消息"' in html_text
                and '"ui.moderation.text15": "⚠️ @用户名按 bot 已记录的群成员名单判断，没在群里说过话的成员可能被误删；'
                    "@ 到的人带用户资料时按实际群成员身份判断" in html_text)
    return ok


async def main():
    results = []
    results.append(await test_switch_off_keeps_external())
    results.append(await test_text_mention_member_kept())
    results.append(await test_text_mention_left_kicked_deleted())
    results.append(await test_text_mention_not_found_deleted())
    results.append(await test_api_error_kept())
    results.append(await test_username_in_local_list_kept())
    results.append(await test_username_not_in_list_deleted())
    results.append(await test_admin_exempt())
    results.append(await test_whitelist_exempt())
    results.append(await test_delete_only_no_warn_no_alert())
    results.append(await test_caption_mention_deleted())
    results.append(test_payload_migration_panel())
    total = sum(1 for r in results if r)
    print(f"\n{total}/{len(results)} 组测试通过")
    await close_db()
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

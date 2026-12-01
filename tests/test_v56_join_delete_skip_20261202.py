# -*- coding: utf-8 -*-
"""v5.6：进群消息删不掉——captcha 入群 handler 抢先消费事件。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v56_join_delete_skip_20261202.py

背景（2026-12-02 pao 报障）：欢迎页开了“防爆屏前置清理”，群里“XXX 已加入群组”
的系统消息还是不删。查到的两层原因：
1. 防爆屏前置清理（clean_previous）只撤回上一条欢迎卡片，TTL 也只管欢迎卡片；
   删系统进群消息的开关是另一处：其他设置 → 自动删除进群消息（auto_delete_join）。
2. 即使 auto_delete_join=1（FoxAI 库里就是 1）也删不掉：aiogram 3.31 的
   TelegramEventObserver.trigger 是“第一个匹配的 handler 处理完即停”
   （源码明文 stops propagation on first match），而 setup_bot_routers 里
   captcha_router 排在 group_features_router 之前，captcha 的
   on_new_chat_members_message 先匹配到 new_chat_members 事件并正常返回，
   group_features.on_join_service_message 永远跑不到。

修法：captcha 的入群 handler 做完验证流程后 raise SkipHandler，让事件继续往下传。

覆盖：
- captcha 入群 handler 做完事后 raise SkipHandler（且先登记了成员档案）；
- on_join_service_message：auto_delete_join=1 时删，=0 时不删；
- 路由顺序：captcha_router 在 group_features_router 之前（SkipHandler 是必需的）；
- Dispatcher 端到端：真实 Update 走真实路由链，入群后进群消息被删、成员已登记。
"""
import asyncio
import os
import sys
from types import SimpleNamespace

os.environ["DATABASE_PATH"] = "/tmp/test_v56_join_delete_skip.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from aiogram import Dispatcher
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import Chat, Message, Update, User

from app.bot.handlers import setup_bot_routers
from app.bot.handlers.captcha import on_new_chat_members_message
from app.bot.handlers.group_features import on_join_service_message
from app.database.db import close_db, get_db, init_db

GROUP = -1004496842671
GROUP_OFF = -1003110171844
USER_ID = 777001
MSG_ID = 555


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    return cond


# setup_bot_routers() 只能调一次：子 router 是模块级单例，第二次 include 会报
# "Router is already attached"。路由顺序测试建出来的 root 复用到端到端测试。
_ROOT_ROUTER = None


class FakeBot:
    """只记录调用，不发真请求。"""

    def __init__(self):
        self.id = 9257427138  # Dispatcher.feed_update 要读 bot.id
        self.deleted = []
        self.sent = []
        self.restricts = []

    async def delete_message(self, chat_id, message_id, **kwargs):
        self.deleted.append((chat_id, message_id))
        return True

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(message_id=900)

    async def restrict_chat_member(self, chat_id, user_id, permissions, **kwargs):
        self.restricts.append((chat_id, user_id))
        return True

    async def get_chat(self, chat_id, **kwargs):
        return SimpleNamespace(id=chat_id, title="测试群", type="supergroup")


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_v56_join_delete_skip.db"):
        os.remove("/tmp/test_v56_join_delete_skip.db")
    await init_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (GROUP, "拥抱A i"),
        )
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (GROUP_OFF, "FoxAI"),
        )


def join_message(group_id=GROUP, msg_id=MSG_ID):
    """一条真实的入群 service message（aiogram 对象，走 F.new_chat_members）。"""
    return Message.model_validate({
        "message_id": msg_id,
        "date": 1796141000,
        "chat": {"id": group_id, "type": "supergroup", "title": "测试群"},
        "new_chat_members": [
            {"id": USER_ID, "is_bot": False, "first_name": "阿新"},
        ],
    })


async def test_captcha_handler_skips():
    """captcha 入群 handler 做完事后放行（raise SkipHandler）。"""
    await fresh_db()
    # 验证关、欢迎未配：handle_new_member_join 只做 DB 登记就返回，不调 bot。
    bot = FakeBot()
    msg = join_message()
    raised = False
    try:
        await on_new_chat_members_message(msg, bot)
    except SkipHandler:
        raised = True
    ok = True
    ok &= check("captcha 入群 handler 末尾 raise SkipHandler", raised)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM group_members WHERE group_id = ? AND user_id = ?",
            (GROUP, USER_ID),
        )
    ok &= check("放行之前已登记成员档案（验证流程已做完）", row is not None)
    return ok


async def test_join_delete_handler():
    """删进群消息 handler 本身：开关开删、开关关不删。"""
    await fresh_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_misc_settings"
            " (group_id, auto_delete_join) VALUES (?, 1)",
            (GROUP,),
        )
        await db.execute(
            "INSERT OR REPLACE INTO group_misc_settings"
            " (group_id, auto_delete_join) VALUES (?, 0)",
            (GROUP_OFF,),
        )
    ok = True
    bot = FakeBot()
    await on_join_service_message(join_message(GROUP, 601), bot)
    ok &= check("auto_delete_join=1 时删除进群消息",
                bot.deleted == [(GROUP, 601)])
    bot2 = FakeBot()
    await on_join_service_message(join_message(GROUP_OFF, 602), bot2)
    ok &= check("auto_delete_join=0 时不删除进群消息", bot2.deleted == [])
    return ok


async def test_router_order():
    """路由顺序：captcha 在 group_features 之前，SkipHandler 是必需的。"""
    global _ROOT_ROUTER
    root = setup_bot_routers()
    _ROOT_ROUTER = root
    names = [r.name for r in root.sub_routers]
    ok = True
    ok &= check("captcha_router 在 group_features_router 之前",
                names.index("captcha_router") < names.index("group_features_router"))
    captcha_router = next(r for r in root.sub_routers if r.name == "captcha_router")
    gf_router = next(r for r in root.sub_routers if r.name == "group_features_router")
    captcha_cbs = [h.callback for h in captcha_router.message.handlers]
    gf_cbs = [h.callback for h in gf_router.message.handlers]
    ok &= check("captcha router 注册了入群 handler",
                on_new_chat_members_message in captcha_cbs)
    ok &= check("group_features router 注册了删进群消息 handler",
                on_join_service_message in gf_cbs)
    return ok


async def test_dispatcher_end_to_end():
    """真实 Update 走真实路由链：入群后进群消息被删、成员已登记。"""
    await fresh_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_misc_settings"
            " (group_id, auto_delete_join) VALUES (?, 1)",
            (GROUP,),
        )
    dp = Dispatcher()
    dp.include_router(_ROOT_ROUTER)
    bot = FakeBot()
    update = Update.model_validate(
        {"update_id": 1, "message": join_message().model_dump()}
    )
    await dp.feed_update(bot, update)
    ok = True
    ok &= check("端到端：进群消息被删除", bot.deleted == [(GROUP, MSG_ID)])
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM group_members WHERE group_id = ? AND user_id = ?",
            (GROUP, USER_ID),
        )
    ok &= check("端到端：成员档案已登记", row is not None)
    return ok


async def main():
    results = []
    try:
        results.append(await test_captcha_handler_skips())
        results.append(await test_join_delete_handler())
        results.append(await test_router_order())
        results.append(await test_dispatcher_end_to_end())
    finally:
        await close_db()
    total = len(results)
    passed = sum(1 for r in results if r)
    print(f"\n{passed}/{total} 组测试通过", flush=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

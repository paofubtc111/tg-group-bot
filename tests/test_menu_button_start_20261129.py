# -*- coding: utf-8 -*-
"""底部菜单一键启动 + 左下角菜单按钮可配（v4.7）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_menu_button_start_20261129.py

覆盖：
- 键盘按钮 action=start 点后走 /start 流程（欢迎语 + 内联按钮，再发一条带
  reply keyboard 的消息），与直接调 cmd_open_panel 发的内容一致；
- 手动输入 /start 不被菜单匹配吞掉（check_bot_menu_reply 返回 False，
  管道里也不发菜单回复），正常走 cmd_open_panel 命令流程；
- reply_text / add_to_group / open_panel 旧动作不受影响；
- 三类型写库后 set_chat_menu_button 被调成对应类型（mock bot 断言调用参数）；
  commands 类型下 MenuButtonCommands 没有 text 字段（“启动”二字不显示）；
  webapp 类型下 WEBAPP_BASE_URL 非 https 时回退 default；
- 启动时注册的命令列表里有 /start 与 /menu（只这两个）；
- 保存接口的双鉴权与旧字段不受影响（非法 type 400、其他人 403、
  不带新字段的旧 POST 仍 200 且回默认）；
- 启动迁移：按钮形状与 pao 旧菜单逐字相等时改成 启动/start，不相等时不动，
  迁移后再次运行不再重复改；lifespan 里确实调了迁移与命令注册。
"""
import asyncio
import hashlib
import hmac
import inspect
import json
import os
import sys
from urllib.parse import urlencode

os.environ["DATABASE_PATH"] = "/tmp/test_menu_button_start_20261129.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.config import settings
from app.database.db import close_db, get_db, init_db

SUPER = 8449446199
SMALL = 5853665560
OTHER = 333333
TEST_BOT_TOKEN = "123456:TESTTOKEN"


def sign_init_data(uid):
    user = json.dumps(
        {"id": uid, "first_name": "T", "username": "t"}, separators=(",", ":")
    )
    params = {"auth_date": "1700000000", "user": user}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode({**params, "hash": digest})


class _Me:
    def __init__(self, username):
        self.username = username
        self.id = 9257427138


class FakeBot:
    def __init__(self, username="Zeus_GAI"):
        self._username = username
        self.menu_calls = []
        self.commands_calls = []

    async def get_me(self):
        return _Me(self._username)

    async def set_chat_menu_button(self, menu_button=None, **kw):
        self.menu_calls.append(menu_button)

    async def set_my_commands(self, commands=None, **kw):
        self.commands_calls.append(list(commands or []))


class _Chat:
    def __init__(self, type_="private", id=12345):
        self.type = type_
        self.id = id


class _User:
    def __init__(self, id=111, username="tester", first_name="测"):
        self.id = id
        self.username = username
        self.first_name = first_name
        self.is_bot = False

    @property
    def full_name(self):
        return self.first_name


class FakeMessage:
    def __init__(self, text, chat_type="private"):
        self.text = text
        self.caption = None
        self.chat = _Chat(chat_type)
        self.from_user = _User()
        self.message_id = 1
        self.reply_to_message = None
        self.forward_origin = None
        self.sent = []
        self.bot = FakeBot()

    async def answer(self, text, reply_markup=None, parse_mode=None, **kw):
        self.sent.append({"method": "answer", "text": text,
                          "reply_markup": reply_markup, "parse_mode": parse_mode})

    async def reply(self, text, reply_markup=None, parse_mode=None, **kw):
        self.sent.append({"method": "reply", "text": text,
                          "reply_markup": reply_markup, "parse_mode": parse_mode})


LEGACY_MENU = [
    [{"text": "/start", "action": "reply_text", "payload": "祝大佬今日 吉星高照！"}],
    [{"text": "➕ Bot 进入群组", "action": "add_to_group", "payload": ""}],
]
MIGRATED_MENU = [
    [{"text": "启动", "action": "start", "payload": ""}],
    [{"text": "➕ Bot 进入群组", "action": "add_to_group", "payload": ""}],
]


async def _set_menu(buttons, enabled=1):
    async with get_db() as db:
        await db.execute(
            "UPDATE bot_menu_settings SET enabled = ?, buttons_json = ? WHERE id = ?",
            (enabled, json.dumps(buttons, ensure_ascii=False), 1),
        )


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    return cond


async def main():
    await close_db()
    if os.path.exists("/tmp/test_menu_button_start_20261129.db"):
        os.remove("/tmp/test_menu_button_start_20261129.db")
    await init_db()

    from app.main import app, lifespan
    from app.bot.handlers.llm_chat import check_bot_menu_reply, group_message_pipeline
    from app.bot.handlers.moderation import (
        LEGACY_START_BUTTON_MENU,
        build_chat_menu_button,
        cmd_open_panel,
        get_bot_menu_settings,
        migrate_legacy_start_button,
        register_bot_commands,
    )

    client = TestClient(app)
    ok = True

    def as_user(uid):
        client.headers.update(
            {"X-Telegram-Init-Data": sign_init_data(uid)})

    bot = FakeBot(username="Zeus_GAI")

    # 0. 迁移常量与任务给定的 pao 旧菜单形状逐字相等
    ok &= check("迁移常量与 pao 旧菜单形状逐字相等",
                LEGACY_START_BUTTON_MENU == LEGACY_MENU)

    # 1. 默认菜单带 menu_button_text/type 默认值
    menu = await get_bot_menu_settings()
    ok &= check("默认 menu_button_text=启动",
                menu.get("menu_button_text") == "启动")
    ok &= check("默认 menu_button_type=commands",
                menu.get("menu_button_type") == "commands")
    as_user(OTHER)
    r = client.get("/api/bot-menu")
    ok &= check("GET /api/bot-menu 200 且带新字段默认值",
                r.status_code == 200
                and r.json()["bot_menu"]["menu_button_text"] == "启动"
                and r.json()["bot_menu"]["menu_button_type"] == "commands")

    # 2. start 动作：点“启动”走 /start 全流程
    await _set_menu(MIGRATED_MENU)
    msg = FakeMessage("启动", "private")
    hit = await check_bot_menu_reply(msg, bot)
    ok &= check("start 按钮命中返回 True", hit is True)
    ok &= check("start 发欢迎语 + 菜单短消息共两条",
                len(msg.sent) == 2
                and msg.sent[1]["text"] == "👇 点下方菜单使用功能")
    ok &= check("start 的欢迎语带内联按钮",
                msg.sent[0]["reply_markup"] is not None
                and len(msg.sent[0]["reply_markup"].inline_keyboard) >= 1)
    menu_kb = msg.sent[1]["reply_markup"]
    menu_texts = [b.text for row in menu_kb.keyboard for b in row] if menu_kb else []
    ok &= check("start 流程重发的键盘里仍有“启动”与加群按钮",
                menu_texts == ["启动", "➕ Bot 进入群组"])
    # 与直接走 /start 命令发的内容一致
    msg2 = FakeMessage("/start", "private")
    await cmd_open_panel(msg2)
    ok &= check("start 流程与 /start 命令流程发的内容一致",
                len(msg2.sent) == 2
                and msg2.sent[0]["text"] == msg.sent[0]["text"]
                and msg2.sent[1]["text"] == msg.sent[1]["text"])

    # 管道里点“启动”同样走 /start 流程（不在 LLM 前被吃掉）
    msg = FakeMessage("启动", "private")
    await group_message_pipeline(msg, bot)
    ok &= check("管道里点“启动”发欢迎语 + 菜单两条",
                len(msg.sent) == 2
                and msg.sent[1]["text"] == "👇 点下方菜单使用功能")

    # 3. 手动输入 /start 不被菜单匹配吞掉
    msg = FakeMessage("/start", "private")
    hit = await check_bot_menu_reply(msg, bot)
    ok &= check("手动输入 /start 不被菜单匹配拦截",
                hit is False and len(msg.sent) == 0)
    msg = FakeMessage("/start", "private")
    await group_message_pipeline(msg, bot)
    ok &= check("管道里手动 /start 不发菜单回复",
                len(msg.sent) == 0)
    msg = FakeMessage("/start", "private")
    await cmd_open_panel(msg)
    ok &= check("手动 /start 正常走命令流程发欢迎语",
                len(msg.sent) == 2
                and msg.sent[1]["text"] == "👇 点下方菜单使用功能")
    msg = FakeMessage("/menu", "private")
    hit = await check_bot_menu_reply(msg, bot)
    ok &= check("手动输入 /menu 也不被菜单匹配拦截",
                hit is False and len(msg.sent) == 0)

    # 4. 旧动作不受影响
    await _set_menu([
        [{"text": "打开面板", "action": "open_panel", "payload": ""}],
        [{"text": "➕ Bot 加入群组", "action": "add_to_group", "payload": ""}],
        [{"text": "测试1", "action": "reply_text", "payload": "测试"}],
    ])
    msg = FakeMessage("测试1", "private")
    hit = await check_bot_menu_reply(msg, bot)
    ok &= check("reply_text 旧动作仍回 payload",
                hit is True and len(msg.sent) == 1 and msg.sent[0]["text"] == "测试")
    msg = FakeMessage("打开面板", "private")
    hit = await check_bot_menu_reply(msg, bot)
    kb = msg.sent[0]["reply_markup"] if msg.sent else None
    btn = kb.inline_keyboard[0][0] if kb else None
    ok &= check("open_panel 旧动作仍回 web_app 按钮",
                hit is True and btn is not None and btn.web_app is not None)
    msg = FakeMessage("➕ Bot 加入群组", "private")
    hit = await check_bot_menu_reply(msg, bot)
    kb = msg.sent[0]["reply_markup"] if msg.sent else None
    btn = kb.inline_keyboard[0][0] if kb else None
    ok &= check("add_to_group 旧动作仍回选群 URL",
                hit is True and btn is not None
                and btn.url == "https://t.me/Zeus_GAI?startgroup")

    # 5. 三类型构造：set_chat_menu_button 被调成对应类型
    from aiogram.types import (
        MenuButtonCommands,
        MenuButtonDefault,
        MenuButtonWebApp,
    )

    b = build_chat_menu_button("我的面板", "webapp")
    ok &= check("webapp 类型构造出 MenuButtonWebApp 且文字正确",
                isinstance(b, MenuButtonWebApp) and b.text == "我的面板"
                and b.web_app.url == settings.WEBAPP_BASE_URL)
    b = build_chat_menu_button("启动", "commands")
    ok &= check("commands 类型构造出 MenuButtonCommands",
                isinstance(b, MenuButtonCommands))
    ok &= check("commands 类型不带自定义文字（“启动”二字不显示）",
                b.text is None and b.web_app is None)
    b = build_chat_menu_button("启动", "default")
    ok &= check("default 类型构造出 MenuButtonDefault",
                isinstance(b, MenuButtonDefault))
    old_url = settings.WEBAPP_BASE_URL
    try:
        settings.WEBAPP_BASE_URL = "http://localhost:8080"
        b = build_chat_menu_button("我的面板", "webapp")
        ok &= check("webapp 下 URL 非 https 时回退 default",
                    isinstance(b, MenuButtonDefault))
    finally:
        settings.WEBAPP_BASE_URL = old_url

    # 6. 保存接口立即重调 set_chat_menu_button（mock bot 断言调用参数）
    app.state.bot = bot
    try:
        as_user(SUPER)
        bot.menu_calls.clear()
        r = client.post("/api/bot-menu", json={
            "enabled": True,
            "buttons": [[{"text": "启动", "action": "start", "payload": ""}]],
            "menu_button_text": "我的面板", "menu_button_type": "webapp",
        })
        ok &= check("POST webapp 类型 200", r.status_code == 200)
        ok &= check("POST 后立即调 set_chat_menu_button 为 webapp",
                    len(bot.menu_calls) == 1
                    and isinstance(bot.menu_calls[0], MenuButtonWebApp)
                    and bot.menu_calls[0].text == "我的面板")
        ok &= check("GET 读到保存的 webapp 配置",
                    client.get("/api/bot-menu").json()["bot_menu"]["menu_button_type"] == "webapp"
                    and client.get("/api/bot-menu").json()["bot_menu"]["menu_button_text"] == "我的面板")
        bot.menu_calls.clear()
        r = client.post("/api/bot-menu", json={
            "enabled": True,
            "buttons": [[{"text": "启动", "action": "start", "payload": ""}]],
            "menu_button_text": "启动", "menu_button_type": "commands",
        })
        ok &= check("POST commands 类型 200", r.status_code == 200)
        ok &= check("POST 后立即调 set_chat_menu_button 为 commands",
                    len(bot.menu_calls) == 1
                    and isinstance(bot.menu_calls[0], MenuButtonCommands))
        bot.menu_calls.clear()
        r = client.post("/api/bot-menu", json={
            "enabled": True,
            "buttons": [[{"text": "启动", "action": "start", "payload": ""}]],
            "menu_button_text": "启动", "menu_button_type": "default",
        })
        ok &= check("POST default 类型 200", r.status_code == 200)
        ok &= check("POST 后立即调 set_chat_menu_button 为 default",
                    len(bot.menu_calls) == 1
                    and isinstance(bot.menu_calls[0], MenuButtonDefault))
    finally:
        app.state.bot = None

    # 7. 命令列表注册：只有 /start 与 /menu
    await register_bot_commands(bot)
    ok &= check("register_bot_commands 调了一次 set_my_commands",
                len(bot.commands_calls) == 1)
    cmds = [(c.command, c.description) for c in bot.commands_calls[0]] if bot.commands_calls else []
    ok &= check("命令列表只有 /start 与 /menu",
                [c for c, _ in cmds] == ["start", "menu"])
    ok &= check("命令描述是中文",
                all(d for _, d in cmds)
                and cmds[0][1] == "打开欢迎语与面板菜单"
                and cmds[1][1] == "显示底部菜单")

    # 8. 保存接口双鉴权与旧字段不受影响
    as_user(SUPER)
    r = client.post("/api/bot-menu", json={
        "enabled": True,
        "buttons": [[{"text": "启动", "action": "start", "payload": ""}]],
        "menu_button_text": "启动", "menu_button_type": "bad_type",
    })
    ok &= check("非法 menu_button_type 返回 422", r.status_code == 422)
    r = client.post("/api/bot-menu", json={
        "enabled": True,
        "buttons": [[{"text": "坏", "action": "do_something", "payload": ""}]],
    })
    ok &= check("非法菜单 action 仍返回 422", r.status_code == 422)
    r = client.post("/api/bot-menu", json={
        "enabled": True,
        "buttons": [[{"text": "启动", "action": "start", "payload": ""}]],
    })
    ok &= check("start action 保存 200", r.status_code == 200)
    r = client.post("/api/bot-menu", json={
        "enabled": False,
        "buttons": [[{"text": "➕ Bot 加入群组", "action": "add_to_group",
                      "payload": ""}]],
    })
    ok &= check("不带新字段的旧 POST 仍 200",
                r.status_code == 200)
    got = client.get("/api/bot-menu").json()["bot_menu"]
    ok &= check("旧 POST 不带新字段时按默认值保存（启动/commands）",
                got["enabled"] == 0
                and got["menu_button_text"] == "启动"
                and got["menu_button_type"] == "commands")
    as_user(OTHER)
    r = client.post("/api/bot-menu", json={
        "enabled": True, "buttons": [],
        "menu_button_text": "x", "menu_button_type": "webapp",
    })
    ok &= check("菜单 POST 其他人 403", r.status_code == 403)
    as_user(SUPER)
    got = client.get("/api/bot-menu").json()["bot_menu"]
    ok &= check("403 后菜单内容没被改掉",
                got["menu_button_text"] == "启动"
                and got["menu_button_type"] == "commands")
    r = client.post("/api/bot-menu",
                    headers={"X-Admin-Token": "wrong-token-no-sign"},
                    json={"enabled": True, "buttons": []})
    ok &= check("错 token 但有合法签名时仍按签名放行（双鉴权任一通过即可）",
                r.status_code == 200)
    # 无签名 + 错 token + 关 DEV_MODE 回退时 401
    settings.DEV_MODE = False
    client.headers.pop("X-Telegram-Init-Data", None)
    try:
        r = client.post("/api/bot-menu",
                        headers={"X-Admin-Token": "wrong-token-no-sign"},
                        json={"enabled": True, "buttons": []})
        ok &= check("无签名错 token 且 DEV_MODE 关时 401", r.status_code == 401)
    finally:
        settings.DEV_MODE = True
        as_user(SUPER)

    # 9. 启动迁移
    await _set_menu(LEGACY_MENU)
    done = await migrate_legacy_start_button()
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT buttons_json FROM bot_menu_settings WHERE id = ?", (1,))
    ok &= check("形状相等时迁移返回 True", done is True)
    ok &= check("形状相等时第一行改成 启动/start，第二行不动",
                json.loads(row["buttons_json"]) == MIGRATED_MENU)
    done = await migrate_legacy_start_button()
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT buttons_json FROM bot_menu_settings WHERE id = ?", (1,))
    ok &= check("迁移后再次运行不再重复改",
                done is False
                and json.loads(row["buttons_json"]) == MIGRATED_MENU)
    changed = [
        [{"text": "/start", "action": "reply_text", "payload": "别的祝福语"}],
        [{"text": "➕ Bot 进入群组", "action": "add_to_group", "payload": ""}],
    ]
    await _set_menu(changed)
    done = await migrate_legacy_start_button()
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT buttons_json FROM bot_menu_settings WHERE id = ?", (1,))
    ok &= check("形状不相等时不动",
                done is False and json.loads(row["buttons_json"]) == changed)
    await _set_menu(MIGRATED_MENU)
    done = await migrate_legacy_start_button()
    ok &= check("已是 start 形状时不动", done is False)

    # 10. lifespan 接线：迁移、菜单按钮、命令注册都在 lifespan 里
    src = inspect.getsource(lifespan)
    ok &= check("lifespan 调 migrate_legacy_start_button",
                "migrate_legacy_start_button" in src)
    ok &= check("lifespan 调 apply_bot_menu_button_from_db",
                "apply_bot_menu_button_from_db" in src)
    ok &= check("lifespan 调 register_bot_commands",
                "register_bot_commands" in src)

    print("ALL PASS" if ok else "SOME FAILED")
    await close_db()
    return ok


if __name__ == "__main__":
    passed = asyncio.run(main())
    sys.exit(0 if passed else 1)

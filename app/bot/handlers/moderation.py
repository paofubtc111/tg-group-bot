import asyncio
import html
import json
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from aiogram import Bot, F, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

from app.config import settings
from app.database.db import (
    DEFAULT_BOT_MENU_BUTTONS,
    DEFAULT_BOT_WELCOME_BUTTONS,
    DEFAULT_BOT_WELCOME_TEXT,
    get_db,
    record_audit_log,
)

logger = logging.getLogger(__name__)
router = Router(name="moderation_router")

TG_LINK_REGEX = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/[a-zA-Z0-9_+@-]+", re.IGNORECASE)
GENERAL_URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# v5.0：管理员 @提及禁言 —— "@某人 禁言 N 小时"，N 为小时数
ADMIN_MENTION_MUTE_REGEX = re.compile(r"禁言\s*(\d+)")
MAX_ADMIN_MENTION_MUTE_HOURS = 8784  # Telegram 最大禁言时长

# v5.2：群里每人最新一条消息的内存记录（(group_id, user_id) -> message_id），
# 仅供 @禁言成功后删除该目标最近一条消息用。消息存档关着的群 group_messages
# 表里没数据，只能靠这个内存表；重启后没有记录是正常的。
_LAST_MESSAGE_IDS: dict[tuple[int, int], int] = {}
_LAST_MESSAGE_IDS_MAX = 20000
_LAST_MESSAGE_IDS_PRUNE = 5000


def remember_last_message(chat_id: int, user_id: int, message_id: int) -> None:
    """记下某人在某群最新一条消息（只记最新一条）。"""
    key = (chat_id, user_id)
    if key in _LAST_MESSAGE_IDS:
        del _LAST_MESSAGE_IDS[key]
    _LAST_MESSAGE_IDS[key] = message_id
    if len(_LAST_MESSAGE_IDS) > _LAST_MESSAGE_IDS_MAX:
        for old_key in list(_LAST_MESSAGE_IDS)[:_LAST_MESSAGE_IDS_PRUNE]:
            del _LAST_MESSAGE_IDS[old_key]


def pop_last_message_id(chat_id: int, user_id: int) -> Optional[int]:
    """取走并删除某人在某群最新一条消息的记录，无记录返回 None。"""
    return _LAST_MESSAGE_IDS.pop((chat_id, user_id), None)

# v4.1：机器人私聊欢迎语 / 底部菜单（库里可配，见 bot_welcome_settings / bot_menu_settings）
PANEL_OPEN_BUTTON_TEXT = "🎛️ 打开群管可视化控制面板 (Mini App)"
MENU_HINT_TEXT = "👇 点下方菜单使用功能"
_VALID_BUTTON_STYLES = ("danger", "success", "primary")


def _default_bot_welcome() -> dict:
    return {
        "id": 1,
        "text": DEFAULT_BOT_WELCOME_TEXT,
        "buttons": json.loads(json.dumps(DEFAULT_BOT_WELCOME_BUTTONS)),
    }


def _default_bot_menu() -> dict:
    return {
        "id": 1,
        "enabled": 1,
        "buttons": json.loads(json.dumps(DEFAULT_BOT_MENU_BUTTONS)),
        "menu_button_text": "启动",
        "menu_button_type": "commands",
    }


# v4.7：左下角菜单按钮类型值域（webapp=打开面板 / commands=命令列表 / default=默认）
MENU_BUTTON_TYPES = ("webapp", "commands", "default")
DEFAULT_MENU_BUTTON_TEXT = "启动"
DEFAULT_MENU_BUTTON_TYPE = "commands"

# v4.7：pao 旧菜单里「/start」回复祝福语按钮的逐字形状；启动迁移只认这个形状。
LEGACY_START_BUTTON_MENU = [
    [{"text": "/start", "action": "reply_text", "payload": "祝大佬今日 吉星高照！"}],
    [{"text": "➕ Bot 进入群组", "action": "add_to_group", "payload": ""}],
]


async def migrate_legacy_start_button() -> bool:
    """启动时一次性迁移 pao 旧菜单里的「/start」按钮（v4.7）。

    仅当库里 buttons 与 LEGACY_START_BUTTON_MENU 逐字相等时，把第一行改成
    [{text:"启动", action:"start", payload:""}]，第二行不动；不相等时什么
    都不做。幂等：迁移后形状已变，再跑也不会重复改。
    """
    try:
        async with get_db() as db:
            row = await db.fetchrow(
                "SELECT buttons_json FROM bot_menu_settings WHERE id = ?", (1,)
            )
            if not row:
                return False
            try:
                buttons = json.loads(row.get("buttons_json") or "[]")
            except Exception:
                return False
            if buttons != LEGACY_START_BUTTON_MENU:
                return False
            migrated = [
                [{"text": "启动", "action": "start", "payload": ""}],
                LEGACY_START_BUTTON_MENU[1],
            ]
            await db.execute(
                "UPDATE bot_menu_settings SET buttons_json = ? WHERE id = ?",
                (json.dumps(migrated, ensure_ascii=False), 1),
            )
    except Exception as exc:
        logger.warning("迁移旧「/start」菜单按钮失败: %s", exc)
        return False
    logger.info("旧「/start」菜单按钮已迁移为「启动」/start 动作")
    return True


def build_chat_menu_button(menu_button_text: str, menu_button_type: str):
    """按库里配置构造左下角 MenuButton（v4.7，不发请求，纯构造）。

    webapp：WEBAPP_BASE_URL 不是 https 时回退 default 并记日志；
    commands：MenuButtonCommands（客户端不显示自定义文字，点开是命令列表）；
    default：MenuButtonDefault。
    """
    from aiogram.types import (
        MenuButtonCommands,
        MenuButtonDefault,
        MenuButtonWebApp,
        WebAppInfo,
    )

    if menu_button_type == "webapp":
        if settings.WEBAPP_BASE_URL.startswith("https://"):
            return MenuButtonWebApp(
                text=menu_button_text or DEFAULT_MENU_BUTTON_TEXT,
                web_app=WebAppInfo(url=settings.WEBAPP_BASE_URL),
            )
        logger.warning(
            "WEBAPP_BASE_URL 不是 https，左下角菜单按钮回退为 default: %s",
            settings.WEBAPP_BASE_URL,
        )
        return MenuButtonDefault()
    if menu_button_type == "commands":
        return MenuButtonCommands()
    return MenuButtonDefault()


async def apply_chat_menu_button(
    bot: Bot, menu_button_text: str = DEFAULT_MENU_BUTTON_TEXT,
    menu_button_type: str = DEFAULT_MENU_BUTTON_TYPE,
) -> None:
    """按给定配置调一次 set_chat_menu_button；失败只记日志，不抛异常。"""
    try:
        await bot.set_chat_menu_button(
            menu_button=build_chat_menu_button(menu_button_text, menu_button_type)
        )
    except Exception as exc:
        logger.warning("设置左下角菜单按钮失败: %s", exc)


async def apply_bot_menu_button_from_db(bot: Bot) -> None:
    """启动时读库里配置，调一次 set_chat_menu_button（v4.7）。"""
    menu = await get_bot_menu_settings()
    await apply_chat_menu_button(
        bot,
        menu.get("menu_button_text") or DEFAULT_MENU_BUTTON_TEXT,
        menu.get("menu_button_type") or DEFAULT_MENU_BUTTON_TYPE,
    )


async def register_bot_commands(bot: Bot) -> None:
    """注册 /start 与 /menu 命令列表（v4.7）；失败只记日志，不阻断启动。"""
    from aiogram.types import BotCommand

    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="打开欢迎语与面板菜单"),
            BotCommand(command="menu", description="显示底部菜单"),
        ])
    except Exception as exc:
        logger.warning("注册 Bot 命令列表失败: %s", exc)


async def get_bot_welcome_settings() -> dict:
    """读机器人私聊欢迎语配置；无行 / 读失败 / 内容或按钮为空时回默认，保证永不发空。"""
    try:
        async with get_db() as db:
            row = await db.fetchrow(
                "SELECT * FROM bot_welcome_settings WHERE id = ?", (1,)
            )
        if row and (row.get("text") or "").strip():
            try:
                buttons = json.loads(row.get("buttons_json") or "[]")
            except Exception:
                buttons = []
            if isinstance(buttons, list) and buttons:
                return {"id": row["id"], "text": row["text"], "buttons": buttons}
    except Exception as exc:
        logger.warning("读取机器人欢迎语配置失败，用默认: %s", exc)
    return _default_bot_welcome()


async def get_bot_menu_settings() -> dict:
    """读机器人私聊底部菜单配置；无行 / 读失败时回默认（启用 + 4 个测试按钮）。"""
    try:
        async with get_db() as db:
            row = await db.fetchrow(
                "SELECT * FROM bot_menu_settings WHERE id = ?", (1,)
            )
        if row:
            try:
                buttons = json.loads(row.get("buttons_json") or "[]")
            except Exception:
                buttons = []
            return {
                "id": row["id"],
                "enabled": int(row.get("enabled") or 0),
                "buttons": buttons if isinstance(buttons, list) else [],
                "menu_button_text": row.get("menu_button_text") or "启动",
                "menu_button_type": row.get("menu_button_type") or "commands",
            }
    except Exception as exc:
        logger.warning("读取机器人底部菜单配置失败，用默认: %s", exc)
    return _default_bot_menu()


def build_bot_welcome_keyboard(buttons: list) -> Optional[InlineKeyboardMarkup]:
    """欢迎语按钮矩阵 -> InlineKeyboard：webapp 用 WEBAPP_BASE_URL，url 带 style。"""
    rows = []
    for btn_row in buttons or []:
        if not isinstance(btn_row, list):
            continue
        kb_row = []
        for b in btn_row:
            if not isinstance(b, dict):
                continue
            text = (b.get("text") or "").strip()
            if not text:
                continue
            style = b.get("style") if b.get("style") in _VALID_BUTTON_STYLES else None
            if (b.get("kind") or "webapp") == "url":
                url = (b.get("url") or "").strip()
                if not url:
                    continue
                kb_row.append(
                    InlineKeyboardButton(text=text, url=url, style=style)
                )
            else:
                kb_row.append(
                    InlineKeyboardButton(
                        text=text,
                        web_app=WebAppInfo(url=settings.WEBAPP_BASE_URL),
                        style=style,
                    )
                )
        if kb_row:
            rows.append(kb_row)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def build_bot_menu_keyboard(buttons: list) -> Optional[ReplyKeyboardMarkup]:
    """菜单按钮矩阵 -> ReplyKeyboardMarkup（空矩阵返回 None，不发键盘）。"""
    rows = []
    for btn_row in buttons or []:
        if not isinstance(btn_row, list):
            continue
        kb_row = [
            KeyboardButton(text=(b.get("text") or "").strip())
            for b in btn_row
            if isinstance(b, dict) and (b.get("text") or "").strip()
        ]
        if kb_row:
            rows.append(kb_row)
    if not rows:
        return None
    return ReplyKeyboardMarkup(
        keyboard=rows, resize_keyboard=True, one_time_keyboard=False
    )


async def _send_private_welcome(message: types.Message) -> None:
    """私聊欢迎语 + 底部菜单：两条消息（一条消息只能带一种 reply_markup）。"""
    cfg = await get_bot_welcome_settings()
    kb = build_bot_welcome_keyboard(cfg["buttons"])
    if kb is None:  # 兜底：绝不发没有按钮的欢迎语
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=PANEL_OPEN_BUTTON_TEXT,
                        web_app=WebAppInfo(url=settings.WEBAPP_BASE_URL),
                    )
                ]
            ]
        )
    await message.answer(cfg["text"], reply_markup=kb, parse_mode="HTML")
    menu = await get_bot_menu_settings()
    if menu.get("enabled"):
        menu_kb = build_bot_menu_keyboard(menu.get("buttons") or [])
        if menu_kb is not None:
            await message.answer(MENU_HINT_TEXT, reply_markup=menu_kb)


async def send_private_welcome(message: types.Message) -> None:
    """私聊 /start 流程（欢迎语 + 底部菜单）：命令 handler 与菜单 start
    动作共用，同一份逻辑，不复制。"""
    await _send_private_welcome(message)


@router.message(Command("start", "settings", "panel"))
async def cmd_open_panel(message: types.Message) -> None:
    """
    唤起 Telegram Mini App 可视化群管后台或 안내消息
    """
    if message.chat.type == "private":
        await send_private_welcome(message)
    else:
        me = await message.bot.get_me()
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⚙️ 前往私聊打开群管面板",
                        url=f"https://t.me/{me.username}?start=settings",
                    )
                ]
            ]
        )
        await message.reply(
            "🔒 为保护群组配置隐私，请点击下方按钮在私聊中打开 Mini App 管理面板：",
            reply_markup=kb,
        )


@router.message(Command("menu"))
async def cmd_show_menu(message: types.Message) -> None:
    """
    私聊 /menu：重发欢迎语消息，再发一条带底部菜单键盘的短消息。
    群聊里不响应（菜单只在私聊用）。
    """
    if message.chat.type != "private":
        return
    await _send_private_welcome(message)


@router.message(Command("admin", "report"))
async def cmd_call_admins(message: types.Message, bot: Bot) -> None:
    """
    群成员使用 /admin 或 /report 呼叫群组管理员
    """
    if message.chat.type not in ("group", "supergroup"):
        return

    async with get_db() as db:
        emg = await db.fetchrow(
            "SELECT * FROM group_emergency_settings WHERE group_id = ?", (message.chat.id,)
        )

    if emg and not emg.get("enable_admin_call", True):
        return

    try:
        admins = await bot.get_chat_administrators(message.chat.id)
        admin_mentions = [
            f'<a href="tg://user?id={adm.user.id}">@{html.escape(adm.user.username or adm.user.first_name)}</a>'
            for adm in admins
            if not adm.user.is_bot
        ]
        mention_text = " ".join(admin_mentions[:8]) if admin_mentions else "群组管理员"
        await message.reply(
            f"🚨 <b>呼叫群组管理员</b>\n{mention_text}\n"
            f"来自成员 {html.escape(message.from_user.full_name)} 的举报或求助，请及时查看。",
            parse_mode="HTML",
        )
    except Exception as exc:
        logger.warning("呼叫管理员失败: %s", exc)


async def is_user_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


def _entity_text(text: str, entity) -> str:
    """按 Telegram UTF-16 码元 offset/length 从文本里截取 entity 对应片段。"""
    try:
        raw = text.encode("utf-16-le")
        start = entity.offset * 2
        end = (entity.offset + entity.length) * 2
        return raw[start:end].decode("utf-16-le")
    except Exception:
        return text[entity.offset:entity.offset + entity.length]


# v5.0：管理员 @提及禁言 —— 管理员在群里发 "@某人 禁言 N 小时" 直接禁言目标 N 小时。
# 命中并处理返回 True（管道不再往下走），没命中返回 False。
async def check_admin_mention_mute(message: types.Message, bot: Bot) -> bool:
    if message.chat.type not in ("group", "supergroup") or not message.from_user:
        return False
    chat_id = message.chat.id

    # 开关：默认开；读法与 inspect_and_moderate_message 一致
    async with get_db() as db:
        sec = await db.fetchrow(
            "SELECT * FROM group_moderation_settings WHERE group_id = ?", (chat_id,)
        )
    if not (sec and sec.get("admin_mention_mute")):
        return False

    # 仅发送者是管理员/群主时生效
    if not await is_user_admin(bot, chat_id, message.from_user.id):
        return False

    text = message.text or message.caption or ""
    if not text:
        return False
    match = ADMIN_MENTION_MUTE_REGEX.search(text)
    if not match:
        return False
    entities = message.entities if message.text else message.caption_entities
    if not entities:
        return False

    # 解析目标：text_mention 直接取 user.id；@username 按本群 group_members 不区分大小写查
    target_user_id: Optional[int] = None
    target_label = ""
    for ent in entities:
        if ent.type == "text_mention" and ent.user is not None:
            target_user_id = ent.user.id
            target_label = ent.user.username or ent.user.full_name
            break
        if ent.type == "mention":
            username = _entity_text(text, ent).lstrip("@")
            if not username:
                continue
            async with get_db() as db:
                row = await db.fetchrow(
                    "SELECT user_id, username FROM group_members "
                    "WHERE group_id = ? AND LOWER(username) = LOWER(?)",
                    (chat_id, username),
                )
            if row is None:
                await message.reply(
                    f"找不到 @{username}，让他先在群里说句话，或用面板按 ID 禁言"
                )
                return True
            target_user_id = int(row["user_id"])
            target_label = row.get("username") or username
            break
    if target_user_id is None:
        return False

    # 目标是管理员/群主：拒绝
    if await is_user_admin(bot, chat_id, target_user_id):
        await message.reply("不能禁言管理员")
        return True

    # 小时数：>8784 钳制为 8784，<1 按 1 算
    hours = int(match.group(1))
    clamped = False
    if hours > MAX_ADMIN_MENTION_MUTE_HOURS:
        hours = MAX_ADMIN_MENTION_MUTE_HOURS
        clamped = True
    elif hours < 1:
        hours = 1

    until_ts = int(datetime.now(timezone.utc).timestamp()) + hours * 3600
    try:
        await bot.restrict_chat_member(
            chat_id,
            target_user_id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=until_ts,
        )
    except Exception as exc:
        logger.warning("管理员 @提及禁言失败 (target=%s): %s", target_user_id, exc)
        await message.reply(f"禁言失败：{exc}")
        return True

    # v5.2：禁言成功后删掉该目标最近一条消息（内存里有记录才删；
    # 已被删、太旧、没记录都静默跳过，不影响禁言结果和审计）
    deleted_last = False
    last_message_id = pop_last_message_id(chat_id, target_user_id)
    if last_message_id is not None:
        try:
            await bot.delete_message(chat_id, last_message_id)
            deleted_last = True
        except Exception:
            pass

    reply = f"已禁言 @{target_label} {hours} 小时"
    if deleted_last:
        reply += "，已删除其最近一条消息"
    if clamped:
        reply += "（已按上限 8784 小时执行）"
    await message.reply(reply)
    await record_audit_log(
        chat_id,
        message.from_user.id,
        message.from_user.full_name,
        "admin_mention_mute",
        f"管理员 {message.from_user.full_name} ({message.from_user.id}) "
        f"通过 @提及禁言 @{target_label} ({target_user_id}) {hours} 小时",
    )
    return True


# v4.6：@群外用户自动删除（内容规则，不计警告、不发告警）
async def _find_external_mentions(
    message: types.Message, bot: Bot, chat_id: int
) -> list:
    """
    扫描消息正文 + caption 里的 @ 实体，返回被 @ 的群外用户标识列表。
    空列表 = 没有 @ 群外用户。

    text_mention（自带 user 对象）：按 get_chat_member 的实际身份判定，
    member/administrator/creator/restricted 为群内；left/kicked 为群外；
    只有明确“用户不存在”（TelegramBadRequest 且含 not found）才按群外，
    其他异常（网络错误、超时等无法确认时）一律按群内保留，绝不误删。
    mention（纯 @username 文本）：Telegram 无法按用户名反查用户，只能查
    bot 本地 group_members 里该群已记录的用户名（不区分大小写）；在名单里
    为群内，不在名单里按群外。
    """
    parts = []
    if message.text:
        parts.append((message.text, message.entities or []))
    if message.caption:
        parts.append((message.caption, message.caption_entities or []))
    if not parts:
        return []

    local_usernames = None
    external: list = []
    for src_text, entities in parts:
        for ent in entities:
            if ent.type == "text_mention" and ent.user is not None:
                uid = ent.user.id
                label = f"@{ent.user.username or uid} (id {uid})"
                try:
                    member = await bot.get_chat_member(chat_id, uid)
                except TelegramBadRequest as exc:
                    if "not found" in str(exc).lower():
                        external.append(label)
                    continue
                except Exception:
                    continue
                if member.status in ("left", "kicked"):
                    external.append(label)
            elif ent.type == "mention":
                username = _entity_text(src_text, ent).lstrip("@")
                if not username:
                    continue
                if local_usernames is None:
                    async with get_db() as db:
                        rows = await db.fetch(
                            "SELECT username FROM group_members WHERE group_id = ?",
                            (chat_id,),
                        )
                    local_usernames = {
                        (r["username"] or "").lower()
                        for r in rows
                        if r.get("username")
                    }
                if username.lower() not in local_usernames:
                    external.append(f"@{username}")
    return external


async def inspect_and_moderate_message(message: types.Message, bot: Bot) -> bool:
    """
    检查群消息是否触发紧急锁群、外链/转发拦截或敏感词规则。
    若违规并已被拦截处理则返回 True，正常放行则返回 False。
    """
    chat_id = message.chat.id
    if message.chat.type not in ("group", "supergroup") or not message.from_user:
        return False

    # 0. 先读审核配置: moderate_admins=1 时管理员也照常拦截 (测试用开关, 默认关)
    async with get_db() as db:
        _sec = await db.fetchrow(
            "SELECT * FROM group_moderation_settings WHERE group_id = ?", (chat_id,)
        )
    moderate_admins = bool(_sec.get("moderate_admins")) if _sec else False

    # 1. 管理员豁免白名单 (仅 moderate_admins=0 时豁免)
    if not moderate_admins and await is_user_admin(bot, chat_id, message.from_user.id):
        return False

    # 1b. 广告白名单用户豁免 (group_whitelist)
    async with get_db() as db:
        whitelisted = await db.fetchrow(
            "SELECT user_id FROM group_whitelist WHERE group_id = ? AND user_id = ?",
            (chat_id, message.from_user.id),
        )
    if whitelisted:
        return False

    content_text = (message.text or message.caption or "").strip()

    async with get_db() as db:
        emg = await db.fetchrow(
            "SELECT * FROM group_emergency_settings WHERE group_id = ?", (chat_id,)
        )
        sec = _sec
        rules = await db.fetch(
            "SELECT * FROM group_sensitive_rules WHERE group_id = ?", (chat_id,)
        )

    # 2. 紧急锁群模式拦截
    if emg and emg.get("lockdown_mode"):
        try:
            await bot.delete_message(chat_id, message.message_id)
        except Exception:
            pass
        return True

    # 2b. @群外用户自动删除（v4.6；内容规则，只删消息，不计警告、不发告警）
    if _sec and _sec.get("delete_external_mentions"):
        external_mentions = await _find_external_mentions(message, bot, chat_id)
        if external_mentions:
            try:
                await bot.delete_message(chat_id, message.message_id)
            except Exception as exc:
                logger.warning("删除 @群外用户消息失败: %s", exc)
            await record_audit_log(
                chat_id,
                0,
                "AutoModerator",
                "external_mention_deleted",
                f"自动删除 @群外用户消息（用户 {message.from_user.full_name} "
                f"({message.from_user.id}) @了 {', '.join(external_mentions)}）",
            )
            return True

    has_violation = False
    violation_reason = "违规内容"
    target_rule: Optional[dict] = None

    # 3. 转发与外链检测
    if sec:
        if sec.get("block_forwards") and (
            getattr(message, "forward_origin", None) is not None
            or getattr(message, "forward_from", None) is not None
            or getattr(message, "forward_from_chat", None) is not None
        ):
            has_violation = True
            violation_reason = "禁止转发外部频道或他人消息"

        if not has_violation and sec.get("block_tg_links") and content_text:
            if TG_LINK_REGEX.search(content_text):
                has_violation = True
                violation_reason = "禁止发送 Telegram 群组/频道链接"

        if not has_violation and sec.get("block_all_urls"):
            entities = (message.entities or []) + (message.caption_entities or [])
            for ent in entities:
                if ent.type in ("url", "text_link"):
                    has_violation = True
                    violation_reason = "禁止发送外部网页链接"
                    break
            if not has_violation and content_text and GENERAL_URL_REGEX.search(content_text):
                has_violation = True
                violation_reason = "禁止发送外部网页链接"

    # 4. 敏感词规则扫描
    if not has_violation and rules and content_text:
        for r in rules:
            pattern = r.get("pattern") or ""
            if not pattern:
                continue
            match_type = (r.get("match_type") or "contains").lower()
            if match_type == "contains" and pattern.lower() in content_text.lower():
                has_violation = True
                target_rule = r
                violation_reason = f"命中敏感词规则"
                break
            elif match_type == "exact" and content_text.lower() == pattern.lower():
                has_violation = True
                target_rule = r
                violation_reason = f"命中精确敏感词"
                break
            elif match_type == "regex":
                try:
                    if re.search(pattern, content_text, re.IGNORECASE):
                        has_violation = True
                        target_rule = r
                        violation_reason = f"命中正则拦截规则"
                        break
                except re.error:
                    continue

    if not has_violation:
        return False

    # 5. 秒删违规原消息
    try:
        await bot.delete_message(chat_id, message.message_id)
    except Exception as exc:
        logger.warning("删除违规消息失败: %s", exc)
        try:
            await record_audit_log(
                chat_id,
                0,
                "AutoModerator",
                "delete_failed",
                f"删除违规消息失败 (msg={message.message_id}, user={message.from_user.id}): {exc}，"
                "请检查 Bot 是否为管理员且有“删除消息”权限",
            )
        except Exception:
            pass

    # 6. 累计用户违规次数并判定阶梯处罚
    user_id = message.from_user.id
    max_warn = int(sec.get("max_warn_count") or 3) if sec else 3
    warn_action = (sec.get("warn_action") or "kick") if sec else "kick"

    async with get_db() as db:
        warn_row = await db.fetchrow(
            "SELECT warn_count FROM user_warn_records WHERE group_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        current_warns = (int(warn_row["warn_count"]) + 1) if warn_row else 1
        await db.execute(
            """
            INSERT INTO user_warn_records (group_id, user_id, warn_count, last_violation_time)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                warn_count = excluded.warn_count,
                last_violation_time = CURRENT_TIMESTAMP
            """,
            (chat_id, user_id, current_warns),
        )

    # 优先判定是否达到累计警告上限，否则执行单条规则设定的处罚动作
    action = target_rule["punish_action"] if target_rule else "delete_only"
    mute_duration = int(target_rule.get("mute_duration") or 3600) if target_rule else 3600

    if current_warns >= max_warn:
        action = warn_action
        async with get_db() as db:
            await db.execute(
                "DELETE FROM user_warn_records WHERE group_id = ? AND user_id = ?",
                (chat_id, user_id),
            )

    action_desc = "已撤回消息"
    try:
        if action == "mute":
            until_ts = int(message.date.timestamp() + mute_duration)
            await bot.restrict_chat_member(
                chat_id,
                user_id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until_ts,
            )
            action_desc = f"已禁言 {mute_duration // 60} 分钟"
        elif action == "mute_permanent":
            # 永久禁言: 不传 until_date, Telegram 视为永久限制
            await bot.restrict_chat_member(
                chat_id,
                user_id,
                permissions=ChatPermissions(can_send_messages=False),
            )
            action_desc = "已永久禁言"
        elif action == "kick":
            await bot.ban_chat_member(chat_id, user_id)
            await bot.unban_chat_member(chat_id, user_id)
            action_desc = "已移出群聊"
        elif action == "ban":
            await bot.ban_chat_member(chat_id, user_id)
            action_desc = "已永久封禁"
    except Exception as exc:
        logger.warning("执行违规处罚失败 (action=%s): %s", action, exc)

    # 7. 发送临时告警消息并注册 TTL 自动销毁
    if not sec or sec.get("send_warning_msg", True):
        ttl = int(sec.get("warning_ttl") or 5) if sec else 5
        display_user = (
            f"@{message.from_user.username}"
            if message.from_user.username
            else html.escape(message.from_user.first_name or "群成员")
        )
        try:
            warn_msg = await message.answer(
                f"⚠️ {display_user} 您的发言因【{violation_reason}】已被系统拦截（警告 {current_warns}/{max_warn}，{action_desc}）。",
                parse_mode="HTML",
            )
            if ttl > 0:
                asyncio.create_task(auto_delete_warning(bot, chat_id, warn_msg.message_id, ttl))
        except Exception:
            pass

    await record_audit_log(
        chat_id,
        0,
        "AutoModerator",
        f"violation_{action}",
        f"拦截用户 {message.from_user.full_name} ({user_id}): {violation_reason} -> {action_desc}",
    )
    return True


async def auto_delete_warning(bot: Bot, chat_id: int, message_id: int, ttl: int) -> None:
    await asyncio.sleep(ttl)
    try:
        await bot.delete_message(chat_id, message_id)
    except Exception:
        pass

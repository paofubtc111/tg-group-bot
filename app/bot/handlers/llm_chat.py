import asyncio
import logging
import re
from typing import List, Optional, Tuple

import httpx
from aiogram import Bot, F, Router, types
from aiogram.enums import ChatAction
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

from app.bot.handlers.fortune import check_daily_fortune
from app.bot.handlers.games import handle_dice_command, handle_lottery_commands
from app.bot.handlers.group_features import (
    check_bottom_buttons,
    check_calculator,
    check_keyword_reply,
    check_lockdown_keyword,
    check_trc20_balance,
    enforce_force_subscribe,
    log_group_message,
    track_member_message,
)
from app.bot.handlers.moderation import (
    PANEL_OPEN_BUTTON_TEXT,
    check_admin_mention_mute,
    get_bot_menu_settings,
    inspect_and_moderate_message,
    remember_last_message,
    send_private_welcome,
)
from app.bot.handlers.points import award_message_points, handle_points_commands
from app.config import settings
from app.database.db import get_db, get_group_llm, is_group_llm_allowed
from app.bot.handlers.fortune import check_daily_fortune

logger = logging.getLogger(__name__)
router = Router(name="llm_chat_router")

# 全局防并发爆显存信号量 (PRD 3.5 & 7.4: 最大并发 2)
OLLAMA_SEMAPHORE = asyncio.Semaphore(settings.OLLAMA_MAX_CONCURRENCY)


def _check_llm_trigger(
    message: types.Message,
    bot_user: types.User,
    llm_cfg: dict,
) -> Tuple[bool, str]:
    """
    判定当前消息是否满足本地 Ollama 唤醒条件，并返回清洗后的用户提问文本
    """
    raw_text = (message.text or "").strip()
    if not raw_text or raw_text.startswith("/"):
        return False, ""

    # 私聊直接触发
    if message.chat.type == "private":
        return True, raw_text

    if not llm_cfg or not llm_cfg.get("enabled"):
        return False, ""

    bot_username = (bot_user.username or "").lower()

    # 1. 显式 @BotUsername 触发
    if llm_cfg.get("trigger_on_mention", True) and bot_username:
        mention_tag = f"@{bot_username}"
        if mention_tag in raw_text.lower():
            cleaned = raw_text
            for token in (f"@{bot_user.username}", mention_tag):
                cleaned = cleaned.replace(token, "").strip()
            return True, cleaned or "你好"

    # 2. 引用 (Reply) Bot 消息触发
    if (
        llm_cfg.get("trigger_on_reply", True)
        and message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == bot_user.id
    ):
        return True, raw_text

    # 3. 关键词触发 (逗号分隔，如 "ai ,小助手 ")：句中包含即触发
    keywords_raw = llm_cfg.get("trigger_keywords") or ""
    if keywords_raw:
        keywords = [kw.strip() for kw in keywords_raw.split(",") if kw.strip()]
        lower_text = raw_text.lower()
        for keyword in keywords:
            if keyword.lower() in lower_text:
                # 把关键词从句中去掉 (不只去前缀); 去完只剩空白就用全文
                cleaned = re.sub(re.escape(keyword), "", raw_text, flags=re.IGNORECASE)
                cleaned = re.sub(r"\s+", " ", cleaned).strip()
                return True, cleaned or raw_text

    return False, ""


async def _load_chat_context(
    group_id: int, user_id: int, context_mode: str, context_limit: int
) -> List[dict]:
    """
    从 SQLite 加载最近 N 轮历史对话上下文
    """
    limit_rows = max(2, int(context_limit or 6) * 2)
    async with get_db() as db:
        if context_mode == "shared":
            rows = await db.fetch(
                """
                SELECT role, content FROM llm_chat_history
                WHERE group_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (group_id, limit_rows),
            )
        else:
            rows = await db.fetch(
                """
                SELECT role, content FROM llm_chat_history
                WHERE group_id = ? AND user_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (group_id, user_id, limit_rows),
            )
    rows.reverse()
    return [{"role": r["role"], "content": r["content"]} for r in rows]


async def _save_chat_turn(
    group_id: int, user_id: int, user_prompt: str, assistant_reply: str
) -> None:
    async with get_db() as db:
        await db.executemany(
            """
            INSERT INTO llm_chat_history (group_id, user_id, role, content)
            VALUES (?, ?, ?, ?)
            """,
            [
                (group_id, user_id, "user", user_prompt),
                (group_id, user_id, "assistant", assistant_reply),
            ],
        )


async def check_bot_menu_reply(message: types.Message, bot: Bot) -> bool:
    """私聊底部菜单匹配：仅私聊、仅纯文字、精确相等匹配按钮文字。

    命中 reply_text -> 回 payload 并结束；命中 open_panel -> 回一条带
    web_app 内联按钮的消息并结束；命中 add_to_group -> 回一条带内联 URL
    按钮的消息（https://t.me/{bot用户名}?startgroup，点开 Telegram 选群器
    把 bot 拉进群；reply keyboard 本身打不开选群器，所以要这两步）。
    命中 start -> 与收到 /start 命令完全相同的流程（欢迎语 + 内联按钮，
    再发一条带 reply keyboard 的消息），复用 send_private_welcome。
    未命中 / 菜单停用 / 命令文本 -> False，
    不拦截后续流程（运势、关键词等在前步骤不受影响）。
    命令文本（以 / 开头）永远绕开菜单匹配，正常走命令处理。
    """
    if message.chat.type != "private" or not message.text:
        return False
    text = message.text.strip()
    if not text or text.startswith("/"):
        return False
    menu = await get_bot_menu_settings()
    if not menu.get("enabled"):
        return False
    for btn_row in menu.get("buttons") or []:
        if not isinstance(btn_row, list):
            continue
        for b in btn_row:
            if not isinstance(b, dict):
                continue
            if (b.get("text") or "") != text:
                continue
            action = b.get("action") or "reply_text"
            if action == "start":
                await send_private_welcome(message)
            elif action == "open_panel":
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
                await message.answer(
                    "点击下方按钮打开群管可视化控制面板：", reply_markup=kb
                )
            elif action == "add_to_group":
                me = await bot.get_me()
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="选择群组，把 Bot 拉进去",
                                url=f"https://t.me/{me.username}?startgroup",
                            )
                        ]
                    ]
                )
                await message.answer(
                    "点下方按钮选择群组，把 Bot 拉进去：", reply_markup=kb
                )
            else:
                await message.answer(b.get("payload") or "")
            return True
    return False


async def query_ollama_chat(
    base_url: str,
    model_name: str,
    system_prompt: str,
    history: List[dict],
    user_prompt: str,
) -> Optional[str]:
    """
    在全局 asyncio.Semaphore(2) 保护下请求本地 Ollama /api/chat 接口
    """
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.extend(history)
    messages.append({"role": "user", "content": user_prompt})

    endpoint = f"{base_url.rstrip('/')}/api/chat"
    payload = {
        "model": model_name,
        "messages": messages,
        "stream": False,
    }

    async with OLLAMA_SEMAPHORE:
        try:
            async with httpx.AsyncClient(timeout=settings.OLLAMA_TIMEOUT_SECONDS) as client:
                resp = await client.post(endpoint, json=payload)
                resp.raise_for_status()
                data = resp.json()
                content = (data.get("message") or {}).get("content", "").strip()
                return content or None
        except Exception as exc:
            logger.warning("请求本地 Ollama 失败 (%s): %s", endpoint, exc)
            return None


async def _is_llm_chat_allowed(chat_id: int, llm_cfg: dict | None, is_group: bool) -> bool:
    """聊天 LLM 白名单门（v4.8）：只管群聊。群聊须同时满足 enabled=1 且
    在本地模型白名单里才回；不在白名单的群即使 enabled=1 也不回；
    私聊不受白名单限制。"""
    if not is_group:
        return True
    if not llm_cfg or not llm_cfg.get("enabled"):
        return False
    return await is_group_llm_allowed(chat_id)


@router.message(F.text | F.caption | F.forward_origin)
async def group_message_pipeline(message: types.Message, bot: Bot) -> None:
    """
    群组与私聊消息统一管道：
    0. 成员活跃登记与消息归档 (群聊)
    1. 话术关群关键词 (命中则锁群) —— 须在内容拦截之前：拦截对管理员豁免，
       若关键词同时命中敏感词/紧急模式，普通群员的消息会被拦截先删掉，
       管道直接返回，关群关键词永远走不到；管理员因豁免反而能锁群。
    1.5 管理员 @提及禁言 (v5.0) —— 管理员发 "@某人 禁言 N 小时" 直接禁言，
       命中则处理并结束，须在内容拦截之前（拦截对管理员豁免，管理员的消息
       不会被拦截先删掉；且禁言指令本身不应触发敏感词/外链拦截）。
    2. 内容安全拦截与阶梯处罚 (moderation)
    3. 强制订阅检查 (未订阅频道者禁言并提示)
    3.5 群底部按钮 (广告) —— 须在关键词自动回复之前, 否则“广告”会被关键词回复吃掉
    3.6 发言积分发放 (首条/每条/随机, 受每日上限控制)
    3.7 今日运势 (消息带“运势”则抽签并结束；群聊与私聊都可用)
    4. 关键词自动回复 (命中则回复并结束, 不调用 Ollama)
    5. 积分指令 (签到/积分/排行/流水/兑换)
    6. 抽奖与骰子指令 (抽奖/开奖/骰子)
    7. 计算器 / 自动查U
    7.5 私聊底部菜单 (精确匹配按钮文字，命中则回复并结束)
    8. 若未违规且满足唤醒条件，则路由至本地 Ollama 大模型对话

    改名监控不在这里做：它在 GroupTrackerMiddleware 里、补记成员档案之前
    检查 (中间件先跑，若先更新档案再对比，旧名新名永远相等，监控不到)。
    """
    is_group = message.chat.type in ("group", "supergroup")

    # 第零步：群聊成员活跃登记与消息归档 (含被拦截的消息也归档, 便于统计)
    if is_group and message.from_user and (message.text or message.caption):
        # v5.2：记下最新一条消息，供 @禁言成功后删除目标最近一条消息用
        remember_last_message(
            message.chat.id, message.from_user.id, message.message_id
        )
        await track_member_message(message.chat.id, message.from_user)
        await log_group_message(
            message.chat.id,
            message.message_id,
            message.from_user,
            message.text or message.caption or "",
        )

    # 第一步：话术关群关键词 (命中则锁群并结束；须在内容拦截之前)
    if is_group and await check_lockdown_keyword(message, bot):
        return

    # 第 1.5 步：管理员 @提及禁言 (v5.0；命中则处理并结束；须在内容拦截之前)
    if is_group and await check_admin_mention_mute(message, bot):
        return

    # 第二步：群聊安全审计拦截
    if is_group:
        violated = await inspect_and_moderate_message(message, bot)
        if violated:
            return

    if not (message.text or message.caption) or not message.from_user:
        return

    # 第三步：强制订阅检查
    if is_group and await enforce_force_subscribe(
        bot, message.chat.id, message.from_user, source_message=message
    ):
        return

    # 第 3.5 步：群底部按钮 (命中则弹出按钮并结束；须在关键词自动回复之前)
    if is_group and await check_bottom_buttons(message, bot):
        return

    # 第 3.6 步：发言积分发放
    if is_group:
        await award_message_points(message.chat.id, message.from_user)

    # 第 3.7 步：今日运势 (命中则抽签回复并结束；群聊与私聊都可用)
    if await check_daily_fortune(message, bot):
        return

    # 第四步：关键词自动回复 (命中则直接回复, 不再调用 Ollama)
    if is_group and await check_keyword_reply(message, bot):
        return

    # 第五步：积分指令 (签到 / 积分 / 积分排行 / 流水 / 兑换关键词)
    if is_group and await handle_points_commands(message, bot):
        return

    # 第六步：抽奖与骰子指令
    if is_group and await handle_lottery_commands(message, bot):
        return
    if is_group and await handle_dice_command(message, bot):
        return

    # 第七步：计算器 / 自动查U
    if is_group and await check_calculator(message, bot):
        return
    if is_group and await check_trc20_balance(message, bot):
        return

    # 第 7.5 步：私聊底部菜单（精确匹配按钮文字；须在 LLM 步骤之前，
    # 运势 step 3.7 在前、关键词等在前流程不受影响；未命中不拦截）
    if await check_bot_menu_reply(message, bot):
        return

    chat_id = message.chat.id
    user_id = message.from_user.id

    async with get_db() as db:
        llm_cfg = await db.fetchrow(
            "SELECT * FROM group_llm_settings WHERE group_id = ?", (chat_id,)
        )

    # 私聊使用默认 Ollama 配置
    if message.chat.type == "private" and not llm_cfg:
        llm_cfg = {
            "enabled": True,
            "base_url": settings.OLLAMA_BASE_URL,
            "model_name": "qwen2.5:7b",
            "system_prompt": "你是一个群组智能管家，性格幽默、有问必答、语气简短有力。",
            "trigger_on_mention": True,
            "trigger_on_reply": True,
            "trigger_keywords": "",
            "context_enabled": True,
            "context_mode": "user_isolated",
            "context_limit": 6,
        }

    # v4.8 白名单门：不在白名单的群即使 enabled=1 也不回（不调模型，静默无回复）。
    if not await _is_llm_chat_allowed(chat_id, llm_cfg, is_group):
        return

    bot_user = await bot.get_me()
    triggered, prompt_text = _check_llm_trigger(message, bot_user, llm_cfg or {})
    if not triggered or not prompt_text:
        return

    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    except Exception:
        pass

    # 地址走回退链（本群单独地址 → 白名单群走全局隧道地址 → 默认值，v4.8）；
    # 模型仍取本群自己的配置。
    base_url, _ = await get_group_llm(chat_id)
    model_name = (llm_cfg.get("model_name") if llm_cfg else None) or "qwen2.5:7b"
    system_prompt = (
        llm_cfg.get("system_prompt")
        if llm_cfg
        else "你是一个群组智能管家，性格幽默、有问必答、语气简短有力。"
    )
    context_enabled = bool(llm_cfg.get("context_enabled", True)) if llm_cfg else True
    context_mode = (llm_cfg.get("context_mode") if llm_cfg else "user_isolated") or "user_isolated"
    context_limit = int(llm_cfg.get("context_limit") or 6) if llm_cfg else 6

    history: List[dict] = []
    if context_enabled:
        history = await _load_chat_context(chat_id, user_id, context_mode, context_limit)

    reply_text = await query_ollama_chat(
        base_url=base_url,
        model_name=model_name,
        system_prompt=system_prompt,
        history=history,
        user_prompt=prompt_text,
    )

    if not reply_text:
        await message.reply(
            "🤖 本地 AI 引擎当前繁忙或暂未就绪（请确认 Ollama 服务与模型已启动），请稍后再试。"
        )
        return

    if context_enabled:
        await _save_chat_turn(chat_id, user_id, prompt_text, reply_text)

    await message.reply(reply_text)

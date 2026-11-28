# -*- coding: utf-8 -*-
"""
群邀请链接自动拉取（v4.8）。

Telegram 规则（已核实）：
- 每个管理员的链接各生成各的，bot 只能拿到自己生成的；
- exportChatInviteLink 每调一次就作废上一个主链接，所以每个群终身只调
  一次：已有存值时永不重调；
- getChat 只读不作废，有 bot 自己生成的链接时返回它。

流程：已有存值 → 直接返回；否则先确认 bot 是该群管理员，再调 getChat，
有链接就存，没有才调一次 exportChatInviteLink 并存入。
任何 Telegram 异常只记日志、返回 None，绝不抛错；bot 不是管理员时
直接返回 None。FoxAI 备用群 bot 只是普通成员，留空等手动贴，是预期的。
"""

import logging
from typing import Optional

from app.database.db import get_db

logger = logging.getLogger("tg-group-bot.invite_link")


async def _get_stored_invite_link(group_id: int) -> str:
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT invite_link FROM group_settings WHERE group_id = ?",
            (group_id,),
        )
    return (row.get("invite_link") or "").strip() if row else ""


async def _save_invite_link(group_id: int, link: str) -> None:
    async with get_db() as db:
        await db.execute(
            "UPDATE group_settings SET invite_link = ?, "
            "updated_at = CURRENT_TIMESTAMP WHERE group_id = ?",
            (link, group_id),
        )


async def refresh_group_invite_link(bot, group_id: int) -> Optional[str]:
    """拉取并存入某群的邀请链接，返回链接或 None（绝不抛错）。

    已有存值 → 直接返回，零 Telegram 调用；bot 非管理员 → None；
    getChat 有链接 → 存入并返回（不调 export）；getChat 没有 →
    调一次 exportChatInviteLink → 存入并返回。
    """
    stored = await _get_stored_invite_link(group_id)
    if stored:
        return stored

    try:
        bot_id = bot.id
    except Exception:
        try:
            me = await bot.get_me()
            bot_id = me.id
        except Exception as exc:
            logger.warning(
                "邀请链接拉取失败 (group=%s)：取 bot 身份失败: %s", group_id, exc
            )
            return None
    try:
        member = await bot.get_chat_member(chat_id=group_id, user_id=bot_id)
        status = getattr(member, "status", None)
    except Exception as exc:
        logger.warning(
            "邀请链接拉取失败 (group=%s)：查 bot 身份失败，按非管理员处理: %s",
            group_id,
            exc,
        )
        return None
    if status not in ("administrator", "creator"):
        logger.info(
            "邀请链接拉取跳过 (group=%s)：bot 不是管理员 (status=%s)",
            group_id,
            status,
        )
        return None

    try:
        chat = await bot.get_chat(group_id)
        link = (getattr(chat, "invite_link", None) or "").strip()
    except Exception as exc:
        logger.warning("邀请链接拉取失败 (group=%s)：getChat 失败: %s", group_id, exc)
        return None
    if link:
        await _save_invite_link(group_id, link)
        return link

    try:
        link = await bot.export_chat_invite_link(group_id)
    except Exception as exc:
        logger.warning(
            "邀请链接拉取失败 (group=%s)：exportChatInviteLink 失败: %s",
            group_id,
            exc,
        )
        return None
    link = (link or "").strip()
    if link:
        await _save_invite_link(group_id, link)
        return link
    return None


async def backfill_missing_invite_links(bot) -> dict:
    """启动回填：对所有 invite_link 为空的群各跑一次 refresh。
    best-effort，单个群失败不影响其他群。"""
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT group_id FROM group_settings "
            "WHERE invite_link IS NULL OR invite_link = ''"
        )
    filled = 0
    skipped = 0
    for row in rows:
        try:
            link = await refresh_group_invite_link(bot, int(row["group_id"]))
        except Exception as exc:
            logger.warning(
                "邀请链接回填异常 (group=%s): %s", row["group_id"], exc
            )
            link = None
        if link:
            filled += 1
        else:
            skipped += 1
    logger.info(
        "邀请链接启动回填完成：%s 个群拿到链接，%s 个群仍为空",
        filled,
        skipped,
    )
    return {"filled": filled, "skipped": skipped, "total": len(rows)}

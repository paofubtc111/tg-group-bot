import asyncio
import hashlib
import io
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from aiogram.types import ChatPermissions
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse
import httpx
from pydantic import BaseModel, Field

from app.api.auth import (
    check_user_is_group_admin,
    get_current_user,
    require_group_admin,
    verify_init_data,
)
from app.bot.handlers.captcha import UNRESTRICTED_PERMISSIONS
from app.config import settings
from app.group_photos import get_group_photo_url, refresh_all_group_photos
from app.database.db import (
    DEFAULT_BOT_MENU_BUTTONS,
    DEFAULT_BOT_WELCOME_BUTTONS,
    DEFAULT_BOT_WELCOME_TEXT,
    DEAD_DEFAULT_OLLAMA_URL,
    ensure_default_panel_texts,
    ensure_group_initialized,
    get_db,
    get_global_ollama_base_url,
    get_global_setting,
    get_group_llm,
    get_llm_allowlist,
    is_group_llm_allowed,
    record_audit_log,
    set_global_setting,
    set_llm_allowlist,
)
from app.panel_texts import DEFAULT_PANEL_TEXTS, panel_text_placeholders

logger = logging.getLogger(__name__)
api_router = APIRouter()


# 超级管理员白名单：只有这些 Telegram user_id 能编辑系统全局模板
# (message_templates 里 group_id 为 NULL 的那一行)。pao 在此添加更多 ID。
SUPER_ADMIN_IDS = {8449446199}


# ==================== Pydantic 请求模型定义 ====================


class CaptchaConfigPayload(BaseModel):
    enabled: bool = True
    captcha_type: str = Field(default="math", pattern="^(click|math|choice)$")
    timeout: int = Field(default=60, ge=15, le=600)
    action_on_fail: str = Field(default="kick", pattern="^(kick|ban|mute_permanent)$")
    auto_delete_prompt: bool = True


class ButtonItem(BaseModel):
    text: str
    url: str
    style: Optional[str] = Field(default=None, pattern="^(danger|success|primary)$")
    # danger=红 success=绿 primary=蓝；不填=默认色。非法值保存时直接 422，
    # 这样面板里写错颜色能立刻发现，不会静默丢掉。


class BotWelcomeButtonItem(BaseModel):
    text: str
    kind: str = Field(default="webapp", pattern="^(webapp|url)$")
    url: Optional[str] = ""
    style: Optional[str] = Field(default=None, pattern="^(danger|success|primary)$")
    # webapp=打开 Mini App（用 WEBAPP_BASE_URL），url=外链；style 同模板按钮。


class BotWelcomePayload(BaseModel):
    text: str
    buttons: List[List[BotWelcomeButtonItem]] = Field(default_factory=list)


class BotMenuButtonItem(BaseModel):
    text: str
    action: str = Field(
        default="reply_text", pattern="^(open_panel|reply_text|add_to_group|start)$"
    )
    payload: str = ""


class BotMenuPayload(BaseModel):
    enabled: bool = True
    buttons: List[List[BotMenuButtonItem]] = Field(default_factory=list)
    # v4.7：左下角菜单按钮可配（text 仅 webapp/default 类型下显示；
    # commands 类型下客户端显示命令列表，不显示自定义文字）
    menu_button_text: str = "启动"
    menu_button_type: str = Field(default="commands", pattern="^(webapp|commands|default)$")


class TemplatePayload(BaseModel):
    template_id: Optional[int] = None
    template_name: str
    media_type: str = Field(default="none", pattern="^(none|photo|animation)$")
    media_source: Optional[str] = ""
    content: str
    buttons: List[List[ButtonItem]] = Field(default_factory=list)


class WelcomeConfigPayload(BaseModel):
    enabled: bool = True
    active_template_id: Optional[int] = None
    delete_ttl: int = Field(default=120, ge=0, le=86400)
    clean_previous: bool = True


class SensitiveRuleItem(BaseModel):
    rule_id: Optional[int] = None
    pattern: str
    match_type: str = Field(default="contains", pattern="^(contains|exact|regex)$")
    punish_action: str = Field(
        default="delete_only", pattern="^(delete_only|mute|mute_permanent|kick|ban)$"
    )
    mute_duration: int = Field(default=3600, ge=60, le=31622400)


class ModerationConfigPayload(BaseModel):
    block_tg_links: bool = True
    block_all_urls: bool = False
    block_forwards: bool = False
    send_warning_msg: bool = True
    warning_ttl: int = Field(default=5, ge=0, le=300)
    max_warn_count: int = Field(default=3, ge=1, le=20)
    warn_action: str = Field(default="kick", pattern="^(kick|ban|mute|mute_permanent)$")
    moderate_admins: bool = False
    # v4.6: 自动删除 @群外用户的消息（默认关；只删消息，不计警告）
    delete_external_mentions: bool = False
    # v5.0: 管理员在群里 @某人 + "禁言 N 小时" 直接禁言（默认开）
    admin_mention_mute: bool = True
    rules: Optional[List[SensitiveRuleItem]] = None
    batch_keywords: Optional[List[str]] = None


class LLMConfigPayload(BaseModel):
    enabled: bool = False
    base_url: str = "http://host.docker.internal:11434"
    model_name: str = "qwen2.5:7b"
    system_prompt: str = "你是一个群组智能管家，性格幽默、有问必答、语气简短有力。"
    trigger_on_mention: bool = True
    trigger_on_reply: bool = True
    trigger_keywords: str = ""
    context_enabled: bool = True
    context_mode: str = Field(
        default="user_isolated", pattern="^(shared|user_isolated)$"
    )
    context_limit: int = Field(default=6, ge=1, le=30)


class FeedImportPayload(BaseModel):
    """Muse 动态导入：一批单元，每条 {title, body_md, source, published_at, unit_id}。"""
    units: List[Dict[str, Any]] = Field(default_factory=list)


class AINewsConfigPayload(BaseModel):
    daily_enabled: bool = False
    daily_time: str = Field(default="09:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    breaking_enabled: bool = False
    # 突发关键词三档（逗号分隔；空串 = 用默认词）
    breaking_high_signal: str = ""
    breaking_models: str = ""
    breaking_events: str = ""
    # 每日突发上限（1-10，默认 3）
    max_breaking_per_day: int = Field(default=50, ge=1, le=50)


class FortuneTierItem(BaseModel):
    name: str = Field(min_length=1, max_length=20)
    weight: float = Field(default=25, gt=0, le=1000)
    lines: List[str] = Field(min_length=1, max_length=20)


class FortuneConfigPayload(BaseModel):
    enabled: bool = True
    tiers: List[FortuneTierItem] = Field(min_length=1, max_length=10)


class EmergencyConfigPayload(BaseModel):
    lockdown_mode: bool = False
    raid_protection: bool = False
    enable_admin_call: bool = True
    notify_admins_dm: bool = False


class WhitelistPayload(BaseModel):
    user_id: int
    username: str = ""
    note: str = ""


class MemberActionPayload(BaseModel):
    action: str = Field(pattern="^(mute|unmute|kick|ban|unban)$")
    duration: int = Field(default=3600, ge=60, le=31622400)  # 秒，Telegram 上限 31622400 秒（8784 小时）


class BackfillMemberPayload(BaseModel):
    user_id: int


class KeywordReplyPayload(BaseModel):
    reply_id: Optional[int] = None
    keyword: str
    match_type: str = Field(default="contains", pattern="^(contains|exact)$")
    reply_text: str
    enabled: bool = True


class ScheduledPayload(BaseModel):
    id: Optional[int] = None
    content: str
    send_time: str = Field(pattern=r"^\d{2}:\d{2}$")
    enabled: bool = True


class ForceSubscribePayload(BaseModel):
    enabled: bool = False
    channel: str = ""
    prompt_text: str = "请先加入指定频道后再发言。"


# ---- Batch 2: 积分系统 ----
class PointRulePayload(BaseModel):
    rule_id: Optional[int] = None
    trigger_action: str = Field(pattern="^(first_message|every_message|random_message)$")
    points: int = Field(default=1, ge=1, le=10000)
    chance: int = Field(default=100, ge=1, le=100)
    enabled: bool = True


class PointSettingsPayload(BaseModel):
    alias: str = "积分"
    daily_max: int = Field(default=0, ge=0, le=100000)
    decimals: bool = False
    auto_clear_inactive: bool = False
    signin_points: int = Field(default=10, ge=0, le=10000)
    streak_bonus_points: int = Field(default=5, ge=0, le=10000)
    enabled: bool = True


class PointRedemptionPayload(BaseModel):
    id: Optional[int] = None
    keyword: str
    cost: int = Field(default=0, ge=0, le=10000000)
    description: str = ""
    enabled: bool = True


# ---- Batch 2: 抽奖与游戏 ----
class LotteryPrizeItem(BaseModel):
    prize_name: str
    total: int = Field(default=1, ge=1, le=10000)


class LotteryPayload(BaseModel):
    id: Optional[int] = None
    lottery_type: str = Field(
        pattern="^(msg_count|msg_rank|signin_count|invite_count|points_scratch|points_timed)$"
    )
    title: str
    keyword: str = "抽奖"
    draw_keyword: str = "开奖"
    start_at: Optional[str] = ""
    end_at: Optional[str] = ""
    threshold: int = Field(default=0, ge=0, le=1000000)
    draw_mode: str = Field(default="full", pattern="^(full|timed)$")
    cost_per_draw: int = Field(default=0, ge=0, le=10000000)
    max_draws_per_user: int = Field(default=1, ge=1, le=1000)
    status: str = Field(default="active", pattern="^(active|ended)$")
    prizes: Optional[List[LotteryPrizeItem]] = None


class GuessOptionItem(BaseModel):
    option_text: str
    odds: float = Field(default=2.0, ge=1.0, le=100.0)


class GuessPayload(BaseModel):
    id: Optional[int] = None
    title: str
    question: str
    cost_per_bet: int = Field(default=10, ge=0, le=10000000)
    odds_mode: str = Field(default="prize", pattern="^(prize|odds)$")
    prize_pool: int = Field(default=0, ge=0, le=100000000)
    prize_amount: int = Field(default=0, ge=0, le=100000000)
    options: Optional[List[GuessOptionItem]] = None


class GuessClosePayload(BaseModel):
    winning_option_id: int


class DiceSettingsPayload(BaseModel):
    enabled: bool = False
    cost_per_round: int = Field(default=10, ge=0, le=10000000)
    payout_multiplier: float = Field(default=2.0, ge=1.0, le=100.0)
    house_cut_percent: int = Field(default=0, ge=0, le=100)


# ---- Batch 2: 其余模块 ----
class RotatingAdPayload(BaseModel):
    id: Optional[int] = None
    image_url: str = ""
    link_url: str = ""
    text: str = ""
    enabled: bool = True


class RotatingAdsSettingsPayload(BaseModel):
    enabled: bool = False
    interval_minutes: int = Field(default=60, ge=1, le=10080)
    display_seconds: int = Field(default=0, ge=0, le=86400)


class ScheduledLockdownPayload(BaseModel):
    id: Optional[int] = None
    start_time: str = Field(pattern=r"^\d{2}:\d{2}$")
    end_time: str = Field(pattern=r"^\d{2}:\d{2}$")
    enabled: bool = True


class LockdownKeywordPayload(BaseModel):
    id: Optional[int] = None
    keyword: str
    lock_minutes: int = Field(default=30, ge=1, le=43200)
    enabled: bool = True
    allow_admin_trigger: bool = False


class TogglePayload(BaseModel):
    enabled: bool = False


class BottomButtonPayload(BaseModel):
    id: Optional[int] = None
    button_text: str
    reply_text: str
    enabled: bool = True


class MiscSettingsPayload(BaseModel):
    auto_delete_join: bool = True
    auto_delete_leave: bool = True
    auto_delete_pinned_notice: bool = True
    auto_delete_promotion: bool = False
    cancel_channel_pin: bool = False
    calculator: bool = False
    auto_check_u: bool = False


class GroupImportPayload(BaseModel):
    captcha: Optional[CaptchaConfigPayload] = None
    welcome: Optional[WelcomeConfigPayload] = None
    moderation: Optional[ModerationConfigPayload] = None
    llm: Optional[LLMConfigPayload] = None
    emergency: Optional[EmergencyConfigPayload] = None
    # 欢迎模板内容 (导出时带上; 导入时以副本形式新建并重映射 active_template_id)。
    # 只导设置不导模板内容的话, 导入到新库/新群后 active_template_id 会指向不存在的模板行。
    templates: Optional[List[TemplatePayload]] = None
    # v5.5：导出/导入扩展到全部可搬分类（pao 2026-12-01 定 2.c）。
    fortune: Optional[FortuneConfigPayload] = None
    ai_news: Optional[AINewsConfigPayload] = None
    force_subscribe: Optional[ForceSubscribePayload] = None
    point_settings: Optional[PointSettingsPayload] = None
    point_rules: Optional[List[PointRulePayload]] = None
    dice: Optional[DiceSettingsPayload] = None
    rotating_ads_settings: Optional[RotatingAdsSettingsPayload] = None
    rotating_ads: Optional[List[RotatingAdPayload]] = None
    bottom_buttons: Optional[List[BottomButtonPayload]] = None
    misc: Optional[MiscSettingsPayload] = None
    keyword_replies: Optional[List[KeywordReplyPayload]] = None


# ==================== WebApp 首页与基础鉴权路由 ====================


@api_router.get("/", response_class=HTMLResponse)
async def serve_webapp_index() -> HTMLResponse:
    index_file = Path(settings.TEMPLATES_DIR) / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="WebApp 模板文件 index.html 不存在")
    return HTMLResponse(content=index_file.read_text(encoding="utf-8"))


@api_router.get("/api/health")
async def health_check() -> dict:
    return {"status": "ok", "service": "tg-group-bot"}


@api_router.post("/api/auth/verify")
async def api_verify_auth(user: dict = Depends(get_current_user)) -> dict:
    """
    校验 Telegram 签名，返回当前用户 ID 与姓名
    """
    return {
        "authenticated": True,
        "user": {
            "id": user.get("id"),
            "first_name": user.get("first_name", ""),
            "last_name": user.get("last_name", ""),
            "username": user.get("username", ""),
        },
    }


@api_router.get("/api/groups")
async def api_list_admin_groups(
    request: Request, user: dict = Depends(get_current_user)
) -> dict:
    """
    返回当前用户担任管理员的所有群组列表
    """
    user_id = int(user["id"])
    async with get_db() as db:
        all_groups = await db.fetch(
            "SELECT * FROM group_settings WHERE is_active = 1 ORDER BY updated_at DESC"
        )

    managed_groups = []
    for grp in all_groups:
        if await check_user_is_group_admin(request, grp["group_id"], user_id):
            # v5.11：面板群列表带上头像（有头像是公网 URL，没有是 None）。
            grp["photo_url"] = get_group_photo_url(grp["group_id"])
            managed_groups.append(grp)

    return {"groups": managed_groups}


# ==================== 1. 群组配置总览 ====================


@api_router.get("/api/group/{group_id}/overview")
async def api_group_overview(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        grp = await db.fetchrow(
            "SELECT * FROM group_settings WHERE group_id = ?", (group_id,)
        )
        captcha = await db.fetchrow(
            "SELECT * FROM group_captcha_settings WHERE group_id = ?", (group_id,)
        )
        welcome = await db.fetchrow(
            "SELECT * FROM group_welcome_settings WHERE group_id = ?", (group_id,)
        )
        moderation = await db.fetchrow(
            "SELECT * FROM group_moderation_settings WHERE group_id = ?", (group_id,)
        )
        llm = await db.fetchrow(
            "SELECT * FROM group_llm_settings WHERE group_id = ?", (group_id,)
        )
        emergency = await db.fetchrow(
            "SELECT * FROM group_emergency_settings WHERE group_id = ?", (group_id,)
        )
        rule_cnt = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM group_sensitive_rules WHERE group_id = ?",
            (group_id,),
        )
        tpl_cnt = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM message_templates WHERE group_id = ? OR group_id IS NULL",
            (group_id,),
        )
        warn_cnt = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM user_warn_records WHERE group_id = ?",
            (group_id,),
        )

    return {
        "group": grp,
        "modules": {
            "captcha_enabled": bool(captcha["enabled"]) if captcha else True,
            "captcha_type": captcha["captcha_type"] if captcha else "math",
            "welcome_enabled": bool(welcome["enabled"]) if welcome else True,
            "welcome_ttl": welcome["delete_ttl"] if welcome else 120,
            "block_tg_links": bool(moderation["block_tg_links"]) if moderation else True,
            "block_all_urls": bool(moderation["block_all_urls"]) if moderation else False,
            "sensitive_rules_count": rule_cnt["cnt"] if rule_cnt else 0,
            "templates_count": tpl_cnt["cnt"] if tpl_cnt else 0,
            "warned_users_count": warn_cnt["cnt"] if warn_cnt else 0,
            "llm_enabled": bool(llm["enabled"]) if llm else False,
            "llm_model": llm["model_name"] if llm else "qwen2.5:7b",
            "lockdown_mode": bool(emergency["lockdown_mode"]) if emergency else False,
            "raid_protection": bool(emergency["raid_protection"]) if emergency else False,
        },
    }


# ==================== 2. 入群人机验证 (CAPTCHA) ====================


@api_router.get("/api/group/{group_id}/captcha")
async def api_get_captcha(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        cfg = await db.fetchrow(
            "SELECT * FROM group_captcha_settings WHERE group_id = ?", (group_id,)
        )
    return {"captcha": cfg}


@api_router.post("/api/group/{group_id}/captcha")
async def api_save_captcha(
    group_id: int,
    payload: CaptchaConfigPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        await db.execute(
            """
            UPDATE group_captcha_settings
            SET enabled = ?, captcha_type = ?, timeout = ?, action_on_fail = ?, auto_delete_prompt = ?
            WHERE group_id = ?
            """,
            (
                int(payload.enabled),
                payload.captcha_type,
                payload.timeout,
                payload.action_on_fail,
                int(payload.auto_delete_prompt),
                group_id,
            ),
        )
        updated = await db.fetchrow(
            "SELECT * FROM group_captcha_settings WHERE group_id = ?", (group_id,)
        )

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or user.get("username") or "Admin",
        "update_captcha",
        f"更新入群验证: 开启={payload.enabled}, 模式={payload.captcha_type}, 超时={payload.timeout}s, 失败动作={payload.action_on_fail}",
    )
    return {"status": "ok", "captcha": updated}


# ==================== 2b. 验证黑名单 ====================
# 只记验证超时被永久禁言的人（reason='captcha_timeout'）；成员管理的手动禁言不进这个表。


@api_router.get("/api/group/{group_id}/blacklist")
async def api_get_blacklist(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM group_blacklist WHERE group_id = ?"
            " ORDER BY created_at DESC, user_id ASC",
            (group_id,),
        )
    return {"blacklist": rows, "total": len(rows)}


@api_router.post("/api/group/{group_id}/blacklist/{user_id}/unmute")
async def api_blacklist_unmute(
    group_id: int,
    user_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)

    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM group_blacklist WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
    if row is None:
        raise HTTPException(status_code=404, detail="该用户不在验证黑名单中")

    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot 未在线，无法执行解除禁言")

    try:
        await bot.restrict_chat_member(
            group_id, user_id, permissions=UNRESTRICTED_PERMISSIONS
        )
    except Exception as exc:
        logger.warning("解除验证黑名单禁言失败 (user=%s): %s", user_id, exc)
        raise HTTPException(status_code=500, detail=f"Telegram 执行失败: {exc}")

    async with get_db() as db:
        await db.execute(
            "DELETE FROM group_blacklist WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or user.get("username") or "Admin",
        "blacklist_unmute",
        f"管理员解除验证黑名单用户 {user_id} 的禁言",
    )
    return {"status": "ok", "user_id": user_id}


# ==================== 3. 独立消息模板库 ====================
# 模板归属模型（2026-11-27 中档隔离：按管理员 user_id 隔离，仅模板表）：
# - 全局模板 (group_id 为 NULL, owner 为 NULL)：所有人可见，只有超级管理员能改。
# - 群专属模板 (group_id 有值)：owner_user_id = U 时只对 U 可见可改；
#   owner 为 NULL 的旧模板（隔离上线前建的）保持老行为：本群任何管理员可见可改。


def _template_visible_to(row: dict, group_id: int, user_id: int) -> bool:
    """当前用户能不能在列表里看到这行模板。"""
    if row.get("group_id") is None:
        return True
    if row.get("group_id") != group_id:
        return False
    owner = row.get("owner_user_id")
    return owner is None or owner == user_id


def _template_editable_by(row: dict, group_id: int, user_id: int) -> bool:
    """当前用户能不能改这行模板。"""
    if row.get("group_id") is None:
        return user_id in SUPER_ADMIN_IDS
    if row.get("group_id") != group_id:
        return False
    owner = row.get("owner_user_id")
    return owner is None or owner == user_id


@api_router.get("/api/group/{group_id}/templates")
async def api_get_templates(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    uid = int(user["id"])

    async with get_db() as db:
        rows = await db.fetch(
            """
            SELECT * FROM message_templates
            WHERE group_id = ? OR group_id IS NULL
            ORDER BY group_id DESC, template_id DESC
            """,
            (group_id,),
        )
    templates = []
    for r in rows:
        if not _template_visible_to(r, group_id, uid):
            continue
        r["editable"] = _template_editable_by(r, group_id, uid)
        try:
            r["buttons"] = json.loads(r.get("buttons_json") or "[]")
        except Exception:
            r["buttons"] = []
        templates.append(r)
    return {"templates": templates}


@api_router.post("/api/group/{group_id}/templates")
async def api_save_template(
    group_id: int,
    payload: TemplatePayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    uid = int(user["id"])

    buttons_json = json.dumps(
        [[b.model_dump() for b in row] for row in payload.buttons],
        ensure_ascii=False,
    )

    async with get_db() as db:
        if payload.template_id:
            row = await db.fetchrow(
                "SELECT template_id, group_id, owner_user_id FROM message_templates WHERE template_id = ?",
                (payload.template_id,),
            )
            if not row or not _template_editable_by(row, group_id, uid):
                raise HTTPException(
                    status_code=403,
                    detail="无权修改此模板：全局模板只有超级管理员能改，他人的模板只有本人能改",
                )
            affected = await db.execute(
                """
                UPDATE message_templates
                SET template_name = ?, media_type = ?, media_source = ?, content = ?, buttons_json = ?
                WHERE template_id = ? AND (group_id = ? OR group_id IS NULL)
                """,
                (
                    payload.template_name,
                    payload.media_type,
                    payload.media_source or "",
                    payload.content,
                    buttons_json,
                    payload.template_id,
                    group_id,
                ),
            )
            if not affected:
                raise HTTPException(
                    status_code=403,
                    detail="无权修改此模板",
                )
            tid = payload.template_id
            action_label = "更新消息模板"
        else:
            tid = await db.execute(
                """
                INSERT INTO message_templates (group_id, owner_user_id, template_name, media_type, media_source, content, buttons_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    uid,
                    payload.template_name,
                    payload.media_type,
                    payload.media_source or "",
                    payload.content,
                    buttons_json,
                ),
            )
            action_label = "新建消息模板"

        tpl = await db.fetchrow(
            "SELECT * FROM message_templates WHERE template_id = ?", (tid,)
        )

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_template",
        f"{action_label}: {payload.template_name} (ID={tid})",
    )
    return {"status": "ok", "template": tpl}


@api_router.delete("/api/group/{group_id}/templates/{tid}")
async def api_delete_template(
    group_id: int,
    tid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    uid = int(user["id"])
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT template_id, group_id, owner_user_id FROM message_templates WHERE template_id = ?",
            (tid,),
        )
        if not row or row.get("group_id") is None or row.get("group_id") != group_id:
            raise HTTPException(
                status_code=403,
                detail="无权删除此模板：全局模板不可删除，他人的模板只有本人能删",
            )
        owner = row.get("owner_user_id")
        if owner is not None and owner != uid:
            raise HTTPException(
                status_code=403,
                detail="无权删除此模板：他人的模板只有本人能删",
            )
        affected = await db.execute(
            "DELETE FROM message_templates WHERE template_id = ? AND group_id = ?",
            (tid, group_id),
        )
        if not affected:
            raise HTTPException(
                status_code=403,
                detail="无权删除此模板",
            )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_template",
        f"删除消息模板 ID={tid}",
    )
    return {"status": "ok", "deleted_id": tid}


# ==================== 4. 入群欢迎配置 ====================


@api_router.get("/api/group/{group_id}/welcome")
async def api_get_welcome(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        welcome = await db.fetchrow(
            "SELECT * FROM group_welcome_settings WHERE group_id = ?", (group_id,)
        )
    return {"welcome": welcome}


@api_router.post("/api/group/{group_id}/welcome")
async def api_save_welcome(
    group_id: int,
    payload: WelcomeConfigPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    uid = int(user["id"])

    async with get_db() as db:
        # 激活的模板必须是设置者可见的：全局 / 自己的 / 本群旧模板；
        # 看不见别人的模板，就不能把它设为本群欢迎语。
        if payload.active_template_id is not None:
            row = await db.fetchrow(
                "SELECT template_id, group_id, owner_user_id FROM message_templates WHERE template_id = ?",
                (payload.active_template_id,),
            )
            if not row or not _template_visible_to(row, group_id, uid):
                raise HTTPException(
                    status_code=403,
                    detail="无权使用此模板：它属于其他管理员",
                )
        await db.execute(
            """
            UPDATE group_welcome_settings
            SET enabled = ?, active_template_id = ?, delete_ttl = ?, clean_previous = ?
            WHERE group_id = ?
            """,
            (
                int(payload.enabled),
                payload.active_template_id,
                payload.delete_ttl,
                int(payload.clean_previous),
                group_id,
            ),
        )
        welcome = await db.fetchrow(
            "SELECT * FROM group_welcome_settings WHERE group_id = ?", (group_id,)
        )

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_welcome",
        f"更新入群欢迎: 开启={payload.enabled}, 模板ID={payload.active_template_id}, TTL={payload.delete_ttl}s",
    )
    return {"status": "ok", "welcome": welcome}


# ==================== 4.5 机器人私聊欢迎语与底部菜单 ====================
# v4.1：私聊 /start 欢迎语与 reply keyboard 菜单改为库里可配（单行 id=1）。
# 写操作只放行 pao 的两个号；GET 任何面板用户可读。
# v4.5：四个接口改成与 panel-texts 相同的双鉴权（X-Admin-Token 或 initData），
# 供总控后台 Space 服务端调用；写权限不变，仍只限白名单两个号。
# 审计：record_audit_log 要求 group_id 外键关联 group_settings，
# 这里没有归属群组、group_id=0 在库里不存在会触发外键失败，所以不写
# admin_audit_logs，改用 logger 记一条（见各 POST 末尾）。

BOT_WELCOME_MENU_EDITORS = {8449446199, 5853665560}

# 与面板 checkTplTagsBalanced（index.html）同一套标签集、同一套栈式配对逻辑
_BOT_WELCOME_BALANCE_TAGS = {
    "b", "i", "u", "s", "code", "pre", "a", "blockquote", "tg-spoiler",
}
_TAG_RE = re.compile(r"</?([A-Za-z][A-Za-z0-9-]*)(\s[^>]*)?/?>")


def _tags_balanced(content: str) -> tuple:
    """栈式标签配对检查，返回 (ok, tag, reason)，reason 为 'open'/'close'。

    与前端 checkTplTagsBalanced 一致：只看标签集里的标签，自闭合（/>）跳过，
    闭合标签必须与栈顶配对，否则失败；结束时栈非空即有未闭合标签。
    """
    stack: list = []
    for m in _TAG_RE.finditer(content or ""):
        name = m.group(1).lower()
        if name not in _BOT_WELCOME_BALANCE_TAGS:
            continue
        raw = m.group(0)
        if raw.endswith("/>"):
            continue
        if raw.startswith("</"):
            if stack and stack[-1] == name:
                stack.pop()
            else:
                return False, name, "close"
        else:
            stack.append(name)
    if stack:
        return False, stack[-1], "open"
    return True, "", ""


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


def _row_to_bot_welcome(row: dict) -> dict:
    try:
        buttons = json.loads(row.get("buttons_json") or "[]")
    except Exception:
        buttons = json.loads(json.dumps(DEFAULT_BOT_WELCOME_BUTTONS))
    if not isinstance(buttons, list):
        buttons = json.loads(json.dumps(DEFAULT_BOT_WELCOME_BUTTONS))
    return {"id": row["id"], "text": row["text"], "buttons": buttons}


def _row_to_bot_menu(row: dict) -> dict:
    try:
        buttons = json.loads(row.get("buttons_json") or "[]")
    except Exception:
        buttons = json.loads(json.dumps(DEFAULT_BOT_MENU_BUTTONS))
    if not isinstance(buttons, list):
        buttons = json.loads(json.dumps(DEFAULT_BOT_MENU_BUTTONS))
    return {
        "id": row["id"],
        "enabled": int(row.get("enabled") or 0),
        "buttons": buttons,
        "menu_button_text": row.get("menu_button_text") or "启动",
        "menu_button_type": row.get("menu_button_type") or "commands",
    }


async def _dual_auth(request: Request) -> dict:
    """双鉴权（与 _panel_texts_auth 同一套语义，供 bot-welcome/bot-menu
    与 panel-texts 共用）：X-Admin-Token（ADMIN_SYNC_TOKEN）或 Telegram
    WebApp 签名，任一通过即可读；写权限由调用方再按 operator 校验。
    未通过时 401；语义与 get_current_user 一致（含 DEV_MODE 回退）。
    ADMIN_SYNC_TOKEN 未配置时 admin 路径不通过。"""
    token = settings.ADMIN_SYNC_TOKEN
    if token:
        got = request.headers.get("X-Admin-Token", "")
        if got and got == token:
            return {"user": None, "via_admin_token": True}
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    if init_data:
        user = verify_init_data(init_data, settings.BOT_TOKEN)
        if user and "id" in user:
            return {"user": user, "via_admin_token": False}
    if settings.DEV_MODE:
        return {
            "user": {
                "id": settings.DEV_ADMIN_ID,
                "first_name": "DevAdmin",
                "username": "dev_admin",
            },
            "via_admin_token": False,
        }
    raise HTTPException(
        status_code=401,
        detail="Telegram WebApp 签名校验失败或缺少 X-Telegram-Init-Data 请求头",
    )


def _require_bot_settings_editor(auth: dict) -> str:
    """bot-welcome/bot-menu 写权限：X-Admin-Token 通过直接放行，
    operator 记 "admin_token"；否则按 initData 用户 id 查白名单，
    非白名单 403。返回记日志用的 operator（admin_token 或用户 id）。"""
    if auth["via_admin_token"]:
        return "admin_token"
    uid = int(auth["user"]["id"])
    if uid not in BOT_WELCOME_MENU_EDITORS:
        raise HTTPException(
            status_code=403,
            detail="无权修改机器人欢迎语/菜单：仅限指定管理员",
        )
    return str(uid)


# ==================== v4.8 全局 Ollama 隧道地址 + 本地模型白名单 ====================


class OllamaTunnelPayload(BaseModel):
    base_url: str


def _valid_ollama_base_url(raw: str) -> str:
    """校验 Ollama 地址是合法 http(s) URL，返回去掉尾部斜杠的地址；非法返回 ''。"""
    url = (raw or "").strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url)
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return url.rstrip("/")


@api_router.get("/api/ollama-tunnel")
async def api_get_ollama_tunnel(auth: dict = Depends(_dual_auth)) -> dict:
    """返回当前全局 Ollama 隧道地址（v4.8；未设置返回空字符串）。
    v5.12：读也只限白名单两号或 X-Admin-Token（隧道地址不再对任意
    Telegram 用户可见）。"""
    _require_bot_settings_editor(auth)
    value = await get_global_setting("ollama_base_url")
    return {"status": "ok", "base_url": (value or "").strip()}


@api_router.post("/api/ollama-tunnel")
async def api_set_ollama_tunnel(
    payload: OllamaTunnelPayload, auth: dict = Depends(_dual_auth)
) -> dict:
    """设置全局 Ollama 隧道地址（v4.8；看门狗写这里，各群没配单独地址时
    且在白名单里才走它）。非法地址 400。
    v5.12：补写权限校验（此前漏了，任意 Telegram 用户可改全局地址）。"""
    operator = _require_bot_settings_editor(auth)
    base_url = _valid_ollama_base_url(payload.base_url)
    if not base_url:
        raise HTTPException(status_code=400, detail="base_url 必须是合法的 http(s) 地址")
    await set_global_setting("ollama_base_url", base_url)
    logger.info("全局 Ollama 隧道地址已更新: operator=%s base_url=%s", operator, base_url)
    return {"status": "ok", "base_url": base_url}


# ==================== v4.9 Ollama 隧道状态（只读探测） ====================

OLLAMA_STATUS_TIMEOUT_SECONDS = 10.0


async def _probe_ollama_tags(base_url: str) -> Optional[int]:
    """探测 {base_url}/api/tags，返回 HTTP 状态码；任何异常/超时返回 None。
    抽成独立函数只为让测试能 mock 探测层，端点本身不感知网络细节。"""
    try:
        async with httpx.AsyncClient(timeout=OLLAMA_STATUS_TIMEOUT_SECONDS) as client:
            resp = await client.get(f"{base_url.rstrip('/')}/api/tags")
            return resp.status_code
    except Exception as exc:
        logger.warning("探测 Ollama 状态失败 (%s): %s", base_url, exc)
        return None


@api_router.get("/api/ollama-status")
async def api_get_ollama_status(auth: dict = Depends(_dual_auth)) -> dict:
    """只读（v4.9）：机器人自己在 Render 网络里探测全局 Ollama 隧道地址
    是否可达。全局地址未设置时 url/ok/status 均为 null，不做探测；不写库。
    ok 只在探测到 HTTP 200 时为 true；探测异常/超时时 status 为 null 且
    ok 为 false。checked_at 为 UTC ISO 时间。
    v5.12：读也只限白名单两号或 X-Admin-Token。"""
    _require_bot_settings_editor(auth)
    checked_at = datetime.now(timezone.utc).isoformat()
    base_url = (await get_global_setting("ollama_base_url") or "").strip()
    if not base_url:
        return {"url": None, "ok": None, "status": None, "checked_at": checked_at}
    status = await _probe_ollama_tags(base_url)
    return {
        "url": base_url,
        "ok": status == 200,
        "status": status,
        "checked_at": checked_at,
    }


class LlmAllowlistPayload(BaseModel):
    group_id: int
    allowed: bool


@api_router.get("/api/llm-allowlist")
async def api_get_llm_allowlist(auth: dict = Depends(_dual_auth)) -> dict:
    """本地模型白名单（v4.8）：返回可用本地聊天模型的群 id 列表（带群名）。
    v5.12：读也只限白名单两号或 X-Admin-Token。"""
    _require_bot_settings_editor(auth)
    ids = await get_llm_allowlist()
    async with get_db() as db:
        rows = await db.fetch("SELECT group_id, group_title FROM group_settings")
    titles = {int(r["group_id"]): r.get("group_title") for r in rows}
    return {
        "status": "ok",
        "allowed_groups": [
            {"group_id": gid, "group_title": titles.get(gid)} for gid in ids
        ],
    }


@api_router.post("/api/llm-allowlist")
async def api_set_llm_allowlist(
    payload: LlmAllowlistPayload, auth: dict = Depends(_dual_auth)
) -> dict:
    """增删本地模型白名单（v4.8）：写权限与 bot-welcome/bot-menu 一致，
    仅 8449446199 / 5853665560（或 X-Admin-Token）；group_id 不在
    group_settings 里 → 404。"""
    operator = _require_bot_settings_editor(auth)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT group_id FROM group_settings WHERE group_id = ?",
            (payload.group_id,),
        )
    if row is None:
        raise HTTPException(status_code=404, detail="群不存在")
    await set_llm_allowlist(payload.group_id, bool(payload.allowed))
    logger.info(
        "本地模型白名单更新 (group=%s, allowed=%s, by=%s)",
        payload.group_id,
        payload.allowed,
        operator,
    )
    return {
        "status": "ok",
        "group_id": payload.group_id,
        "allowed": bool(payload.allowed),
    }


@api_router.get("/api/bot-welcome")
async def api_get_bot_welcome(auth: dict = Depends(_dual_auth)) -> dict:
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM bot_welcome_settings WHERE id = ?", (1,)
        )
    if not row:
        return {"bot_welcome": _default_bot_welcome()}
    return {"bot_welcome": _row_to_bot_welcome(row)}


@api_router.post("/api/bot-welcome")
async def api_save_bot_welcome(
    payload: BotWelcomePayload, auth: dict = Depends(_dual_auth)
) -> dict:
    operator = _require_bot_settings_editor(auth)
    ok, tag, reason = _tags_balanced(payload.text)
    if not ok:
        if reason == "open":
            detail = f"标签 <{tag}> 未闭合，请补上 </{tag}> 再保存"
        else:
            detail = f"多余的闭合标签 </{tag}>，请检查后再保存"
        raise HTTPException(status_code=400, detail=detail)
    for btn_row in payload.buttons:
        for b in btn_row:
            if b.kind == "url" and not (b.url or "").strip():
                raise HTTPException(
                    status_code=400,
                    detail="url 类型按钮必须填写链接",
                )
    buttons_json = json.dumps(
        [[b.model_dump() for b in row] for row in payload.buttons],
        ensure_ascii=False,
    )
    async with get_db() as db:
        existing = await db.fetchrow(
            "SELECT id FROM bot_welcome_settings WHERE id = ?", (1,)
        )
        if existing:
            await db.execute(
                "UPDATE bot_welcome_settings SET text = ?, buttons_json = ? WHERE id = ?",
                (payload.text, buttons_json, 1),
            )
        else:
            await db.execute(
                "INSERT INTO bot_welcome_settings (id, text, buttons_json) VALUES (?, ?, ?)",
                (1, payload.text, buttons_json),
            )
        row = await db.fetchrow(
            "SELECT * FROM bot_welcome_settings WHERE id = ?", (1,)
        )
    logger.info("机器人欢迎语已更新: operator_id=%s", operator)
    return {"bot_welcome": _row_to_bot_welcome(row)}


@api_router.get("/api/bot-menu")
async def api_get_bot_menu(auth: dict = Depends(_dual_auth)) -> dict:
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM bot_menu_settings WHERE id = ?", (1,)
        )
    if not row:
        return {"bot_menu": _default_bot_menu()}
    return {"bot_menu": _row_to_bot_menu(row)}


@api_router.post("/api/bot-menu")
async def api_save_bot_menu(
    payload: BotMenuPayload, request: Request, auth: dict = Depends(_dual_auth)
) -> dict:
    operator = _require_bot_settings_editor(auth)
    buttons_json = json.dumps(
        [[b.model_dump() for b in row] for row in payload.buttons],
        ensure_ascii=False,
    )
    menu_button_text = (payload.menu_button_text or "").strip() or "启动"
    async with get_db() as db:
        existing = await db.fetchrow(
            "SELECT id FROM bot_menu_settings WHERE id = ?", (1,)
        )
        if existing:
            await db.execute(
                "UPDATE bot_menu_settings SET enabled = ?, buttons_json = ?, "
                "menu_button_text = ?, menu_button_type = ? WHERE id = ?",
                (int(payload.enabled), buttons_json, menu_button_text,
                 payload.menu_button_type, 1),
            )
        else:
            await db.execute(
                "INSERT INTO bot_menu_settings (id, enabled, buttons_json, "
                "menu_button_text, menu_button_type) VALUES (?, ?, ?, ?, ?)",
                (1, int(payload.enabled), buttons_json, menu_button_text,
                 payload.menu_button_type),
            )
        row = await db.fetchrow(
            "SELECT * FROM bot_menu_settings WHERE id = ?", (1,)
        )
    logger.info(
        "机器人底部菜单已更新: operator_id=%s enabled=%s menu_button_type=%s",
        operator,
        payload.enabled,
        payload.menu_button_type,
    )
    # v4.7：保存后立即按新配置重调一次 set_chat_menu_button，不等重启；
    # bot 未在线（预览模式）时记日志跳过，绝不 500。
    bot = getattr(request.app.state, "bot", None)
    if bot is not None:
        try:
            from app.bot.handlers.moderation import apply_chat_menu_button

            await apply_chat_menu_button(
                bot, menu_button_text, payload.menu_button_type
            )
        except Exception as exc:
            logger.warning("保存后重调左下角菜单按钮失败: %s", exc)
    return {"bot_menu": _row_to_bot_menu(row)}


# ==================== 4b. 面板全局文字目录（v4.4） ====================


class PanelTextItem(BaseModel):
    key: str
    text: str


class PanelTextsPayload(BaseModel):
    items: List[PanelTextItem]


async def _panel_texts_auth(request: Request) -> dict:
    """面板文字目录鉴权：X-Admin-Token（ADMIN_SYNC_TOKEN）或 Telegram WebApp 签名，
    任一通过即可读；写权限由调用方再按 operator 校验。
    未通过时 401；语义与 get_current_user 一致（含 DEV_MODE 回退）。
    实现与 bot-welcome/bot-menu 共用 _dual_auth。"""
    return await _dual_auth(request)


@api_router.get("/api/panel-texts")
async def api_get_panel_texts(
    request: Request, auth: dict = Depends(_panel_texts_auth)
) -> dict:
    """返回面板全局文字目录全量条目（key、text、group_label）。
    表空时先用 DEFAULT_PANEL_TEXTS 播种再返回。"""
    async with get_db() as db:
        count_row = await db.fetchrow("SELECT COUNT(*) AS cnt FROM panel_texts")
    if not count_row or int(count_row["cnt"]) == 0:
        await ensure_default_panel_texts()
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT key, text, group_label FROM panel_texts "
            "ORDER BY group_label, key"
        )
    return {
        "items": [
            {
                "key": row["key"],
                "text": row["text"],
                "group_label": row.get("group_label") or "",
            }
            for row in rows
        ]
    }


@api_router.post("/api/panel-texts")
async def api_save_panel_texts(
    payload: PanelTextsPayload,
    request: Request,
    auth: dict = Depends(_panel_texts_auth),
) -> dict:
    """逐条 upsert 面板文字。写权限：X-Admin-Token 通过，或面板用户是
    8449446199 / 5853665560；其他人 403。逐条校验：key 必须在
    DEFAULT_PANEL_TEXTS 里、text 非空、种子里的 {xxx} 占位符必须齐全。
    没有 owning group，不记 admin_audit_logs，只记一条 logger。"""
    if auth["via_admin_token"]:
        operator = "admin_token"
    else:
        uid = int(auth["user"]["id"])
        if uid not in BOT_WELCOME_MENU_EDITORS:
            raise HTTPException(
                status_code=403,
                detail="无权修改面板文字：仅限指定管理员",
            )
        operator = str(uid)
    # 先全量校验，再写库：任一条不合法都不落库
    for item in payload.items:
        default = DEFAULT_PANEL_TEXTS.get(item.key)
        if default is None:
            raise HTTPException(
                status_code=400, detail=f"未知文字 key：{item.key}"
            )
        if not isinstance(item.text, str) or not item.text.strip():
            raise HTTPException(
                status_code=400, detail=f"文字不能为空：{item.key}"
            )
        missing = panel_text_placeholders(
            default["text"]
        ) - panel_text_placeholders(item.text)
        if missing:
            raise HTTPException(
                status_code=400,
                detail=f"文字缺少占位符 {sorted(missing)}：{item.key}",
            )
    updated = 0
    async with get_db() as db:
        for item in payload.items:
            default = DEFAULT_PANEL_TEXTS[item.key]
            await db.execute(
                "INSERT INTO panel_texts (key, text, group_label) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET text = excluded.text, "
                "group_label = excluded.group_label, "
                "updated_at = CURRENT_TIMESTAMP",
                (item.key, item.text, default["group_label"]),
            )
            updated += 1
    logger.info("面板文字已更新: operator=%s updated=%d", operator, updated)
    return {"status": "ok", "updated": updated}


# ==================== v5.9 面板图标图片上传（供 Space 存功能卡片图标） ====================

ICON_UPLOAD_MAX_BYTES = 2 * 1024 * 1024  # 2MB


def _detect_icon_type(content: bytes) -> str:
    """按文件头魔数识别图片类型（不信扩展名和 Content-Type）。
    返回 png / jpg / gif / webp，识别不出返回 ''。"""
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if content.startswith(b"GIF8"):
        return "gif"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    return ""


def _compress_icon(content: bytes, ext: str) -> tuple[bytes, bool]:
    """v5.14：上传时自动压图。最长边 >128px 的 PNG/JPEG/WebP 缩到 128px
    （LANCZOS，只缩小不放大；PNG 保留透明通道并 optimize，JPEG/WebP
    质量 85），返回 (压后字节, True)。以下情况原样返回 (content, False)：
    GIF（怕动图）、最长边已 ≤128px、Pillow 不可用或解码失败（比如只有
    魔数的最小文件）。压缩失败绝不拖垮上传，只记一条 warning。"""
    if ext == "gif":
        return content, False
    try:
        from PIL import Image
        import io as _io
        with Image.open(_io.BytesIO(content)) as im:
            if max(im.size) <= 128:
                return content, False
            fmt = (im.format or "").upper()
            if fmt in ("PNG", "WEBP"):
                has_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
                im2 = im.convert("RGBA" if has_alpha else "RGB")
            else:
                im2 = im.convert("RGB")
                fmt = "JPEG"
            im2.thumbnail((128, 128), Image.LANCZOS)
            buf = _io.BytesIO()
            if fmt == "PNG":
                im2.save(buf, format="PNG", optimize=True)
            elif fmt == "WEBP":
                im2.save(buf, format="WEBP", quality=85)
            else:
                im2.save(buf, format="JPEG", quality=85, optimize=True)
            return buf.getvalue(), True
    except Exception:
        logger.warning("图标压缩失败，原样保存: ext=%s", ext, exc_info=True)
        return content, False


@api_router.post("/api/panel-icon-upload")
async def api_upload_panel_icon(
    file: UploadFile = File(...),
    auth: dict = Depends(_panel_texts_auth),
) -> dict:
    """上传首页功能卡片图标图片（v5.9；只供 Space 调用）。
    鉴权与 POST /api/panel-texts 写接口完全相同：X-Admin-Token
    （ADMIN_SYNC_TOKEN）或白名单面板用户（8449446199 / 5853665560）
    的 Telegram initData；其他人 403。
    只接受 PNG/JPEG/WebP/GIF、≤2MB；按文件头魔数校验类型；
    文件名用内容 SHA-256 + 类型扩展名，绝不用用户传的文件名；
    文件存在 ICONS_DIR（容器里 /app/data/icons，随 data 卷持久化），
    由 /static/icons 对外提供访问。
    v5.14：上传时自动压图——最长边 >128px 的 PNG/JPEG/WebP 缩到 128px
    再存（GIF 原样；已 ≤128px 的原样；压失败也原样保存不报错）。
    返回 {"status": "ok", "url": "https://<WEBAPP_BASE_URL>/static/icons/<hash>.<ext>",
    "compressed": 是否压过, "bytes": 存盘字节数}，
    Space 把这个 url 写进 mod.<id>.icon 即可。"""
    if auth["via_admin_token"]:
        operator = "admin_token"
    else:
        uid = int(auth["user"]["id"])
        if uid not in BOT_WELCOME_MENU_EDITORS:
            raise HTTPException(
                status_code=403,
                detail="无权上传图标：仅限指定管理员",
            )
        operator = str(uid)
    content = await file.read(ICON_UPLOAD_MAX_BYTES + 1)
    if len(content) > ICON_UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="图片超过 2MB 上限")
    if not content:
        raise HTTPException(status_code=400, detail="上传的文件为空")
    ext = _detect_icon_type(content)
    if not ext:
        raise HTTPException(status_code=400, detail="只支持 PNG/JPEG/WebP/GIF 图片")
    # v5.14：上传时自动压到最长边 128px（GIF/小图/压失败都原样保存）
    content, compressed = _compress_icon(content, ext)
    filename = hashlib.sha256(content).hexdigest() + "." + ext
    icons_dir = Path(settings.ICONS_DIR)
    icons_dir.mkdir(parents=True, exist_ok=True)
    (icons_dir / filename).write_bytes(content)
    url = f"{settings.WEBAPP_BASE_URL}/static/icons/{filename}"
    logger.info("面板图标已上传: operator=%s file=%s size=%d compressed=%s",
                operator, filename, len(content), compressed)
    return {"status": "ok", "url": url,
            "compressed": compressed, "bytes": len(content)}


# ==================== v5.15 我的收藏（按 Telegram 账号存） ====================
# 面板首页功能卡片的星星收藏：GET 读自己的收藏列表，POST 开/关某一功能的收藏。
# 只认 Telegram initData 的用户本人（get_current_user）；X-Admin-Token 没有
# 对应的用户身份，收藏必须按账号存，所以不走 _dual_auth。
# module_id 只接受 HUB_MODULES 的 30 个 id，其他值 400，防垃圾行进库。

_FAVORITE_MODULE_IDS = frozenset({
    "moderation", "captcha", "blacklist", "welcome", "whitelist",
    "forcesub", "keywords", "scheduled", "messages", "members",
    "stats", "llm", "ai-news", "bot-welcome", "fortune",
    "templates", "emergency", "logs", "portability", "points",
    "redemptions", "lotteries", "guesses", "dice", "rotating-ads",
    "invites", "lockdowns", "misc", "bottom-buttons", "bot-menu",
})


class FavoritePayload(BaseModel):
    module_id: str
    favorite: bool


async def _list_user_favorites(db, uid: int) -> list[str]:
    rows = await db.fetch(
        "SELECT module_id FROM user_favorites WHERE user_id = ?"
        " ORDER BY created_at ASC, module_id ASC",
        (uid,),
    )
    return [r["module_id"] for r in rows]


@api_router.get("/api/user/favorites")
async def api_get_user_favorites(user: dict = Depends(get_current_user)) -> dict:
    """读当前 Telegram 用户收藏的功能模块 id 列表（按收藏时间排序）。"""
    uid = int(user["id"])
    async with get_db() as db:
        favorites = await _list_user_favorites(db, uid)
    return {"status": "ok", "favorites": favorites}


@api_router.post("/api/user/favorites")
async def api_set_user_favorite(
    payload: FavoritePayload, user: dict = Depends(get_current_user)
) -> dict:
    """开/关一个功能模块的收藏；返回更新后的完整收藏列表。"""
    uid = int(user["id"])
    module_id = (payload.module_id or "").strip()
    if module_id not in _FAVORITE_MODULE_IDS:
        raise HTTPException(status_code=400, detail="未知的功能模块")
    async with get_db() as db:
        if payload.favorite:
            await db.execute(
                "INSERT OR IGNORE INTO user_favorites (user_id, module_id)"
                " VALUES (?, ?)",
                (uid, module_id),
            )
        else:
            await db.execute(
                "DELETE FROM user_favorites WHERE user_id = ? AND module_id = ?",
                (uid, module_id),
            )
        favorites = await _list_user_favorites(db, uid)
    return {"status": "ok", "favorites": favorites}


# ==================== 5. 内容安全审计与敏感词 ====================


@api_router.get("/api/group/{group_id}/moderation")
async def api_get_moderation(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        settings_row = await db.fetchrow(
            "SELECT * FROM group_moderation_settings WHERE group_id = ?", (group_id,)
        )
        rules = await db.fetch(
            "SELECT * FROM group_sensitive_rules WHERE group_id = ? ORDER BY rule_id DESC",
            (group_id,),
        )
        warns = await db.fetch(
            "SELECT * FROM user_warn_records WHERE group_id = ? ORDER BY last_violation_time DESC LIMIT 50",
            (group_id,),
        )
    return {"moderation": settings_row, "rules": rules, "warn_records": warns}


@api_router.post("/api/group/{group_id}/moderation")
async def api_save_moderation(
    group_id: int,
    payload: ModerationConfigPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        await db.execute(
            """
            UPDATE group_moderation_settings
            SET block_tg_links = ?, block_all_urls = ?, block_forwards = ?,
                send_warning_msg = ?, warning_ttl = ?, max_warn_count = ?, warn_action = ?,
                moderate_admins = ?, delete_external_mentions = ?, admin_mention_mute = ?
            WHERE group_id = ?
            """,
            (
                int(payload.block_tg_links),
                int(payload.block_all_urls),
                int(payload.block_forwards),
                int(payload.send_warning_msg),
                payload.warning_ttl,
                payload.max_warn_count,
                payload.warn_action,
                int(payload.moderate_admins),
                int(payload.delete_external_mentions),
                int(payload.admin_mention_mute),
                group_id,
            ),
        )

        # 若传入了非空规则列表, 则全量同步更新。
        # 空列表视为“未改动规则” (保留现有规则), 避免面板保存一次空列表就清空全部规则;
        # 单条规则删除仍走单删接口。
        if payload.rules:
            await db.execute(
                "DELETE FROM group_sensitive_rules WHERE group_id = ?", (group_id,)
            )
            for item in payload.rules:
                if item.pattern.strip():
                    await db.execute(
                        """
                        INSERT INTO group_sensitive_rules (group_id, pattern, match_type, punish_action, mute_duration)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            group_id,
                            item.pattern.strip(),
                            item.match_type,
                            item.punish_action,
                            item.mute_duration,
                        ),
                    )

        # 若传入了批量导入关键词数组，则追加插入
        if payload.batch_keywords:
            for kw in payload.batch_keywords:
                cleaned = kw.strip()
                if cleaned:
                    await db.execute(
                        """
                        INSERT INTO group_sensitive_rules (group_id, pattern, match_type, punish_action, mute_duration)
                        VALUES (?, ?, 'contains', 'delete_only', 3600)
                        """,
                        (group_id, cleaned),
                    )

        settings_row = await db.fetchrow(
            "SELECT * FROM group_moderation_settings WHERE group_id = ?", (group_id,)
        )
        rules = await db.fetch(
            "SELECT * FROM group_sensitive_rules WHERE group_id = ? ORDER BY rule_id DESC",
            (group_id,),
        )

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_moderation",
        f"更新内容审计策略 (当前敏感词数: {len(rules)})",
    )
    return {"status": "ok", "moderation": settings_row, "rules": rules}


# ==================== 6. 本地 Ollama AI 配置 ====================


@api_router.get("/api/group/{group_id}/llm")
async def api_get_llm(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        llm = await db.fetchrow(
            "SELECT * FROM group_llm_settings WHERE group_id = ?", (group_id,)
        )
        history_cnt = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM llm_chat_history WHERE group_id = ?",
            (group_id,),
        )
    # v4.8 只读提示：该群实际用的地址来源（本群单独地址 / 全局隧道地址 /
    # 默认值）与是否在本地模型白名单里。
    effective_base_url, _model = await get_group_llm(group_id)
    own = ((llm or {}).get("base_url") or "").strip()
    if own and own.rstrip("/") != DEAD_DEFAULT_OLLAMA_URL.rstrip("/"):
        base_url_source = "group"
    elif (await get_global_ollama_base_url()) and await is_group_llm_allowed(group_id):
        base_url_source = "global"
    else:
        base_url_source = "default"
    return {
        "llm": llm,
        "history_count": history_cnt["cnt"] if history_cnt else 0,
        "effective_base_url": effective_base_url,
        "base_url_source": base_url_source,
        "llm_allowed": await is_group_llm_allowed(group_id),
    }


@api_router.post("/api/group/{group_id}/llm")
async def api_save_llm(
    group_id: int,
    payload: LLMConfigPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        await db.execute(
            """
            UPDATE group_llm_settings
            SET enabled = ?, base_url = ?, model_name = ?, system_prompt = ?,
                trigger_on_mention = ?, trigger_on_reply = ?, trigger_keywords = ?,
                context_enabled = ?, context_mode = ?, context_limit = ?
            WHERE group_id = ?
            """,
            (
                int(payload.enabled),
                payload.base_url.strip(),
                payload.model_name.strip(),
                payload.system_prompt.strip(),
                int(payload.trigger_on_mention),
                int(payload.trigger_on_reply),
                payload.trigger_keywords.strip(),
                int(payload.context_enabled),
                payload.context_mode,
                payload.context_limit,
                group_id,
            ),
        )
        llm = await db.fetchrow(
            "SELECT * FROM group_llm_settings WHERE group_id = ?", (group_id,)
        )

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_llm",
        f"更新 Ollama AI 配置: 开启={payload.enabled}, 模型={payload.model_name}, 记忆模式={payload.context_mode}",
    )
    return {"status": "ok", "llm": llm}


@api_router.delete("/api/group/{group_id}/llm/history")
async def api_clear_llm_history(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM llm_chat_history WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "clear_llm_history",
        "清空本群 AI 历史对话上下文记忆",
    )
    return {"status": "ok"}


@api_router.get("/api/group/{group_id}/ai-news")
async def api_get_ai_news(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM ai_news_settings WHERE group_id = ?", (group_id,)
        )
        count = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM ai_news_items"
        )
    settings = dict(row) if row else {
        "group_id": group_id,
        "daily_enabled": 0,
        "daily_time": "09:00",
        "breaking_enabled": 0,
        "last_digest_date": "",
    }
    return {"ai_news": settings, "news_items_count": count["cnt"] if count else 0}


@api_router.post("/api/group/{group_id}/ai-news")
async def api_save_ai_news(
    group_id: int,
    payload: AINewsConfigPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO ai_news_settings "
            "(group_id, daily_enabled, daily_time, breaking_enabled, "
            "breaking_high_signal, breaking_models, breaking_events, "
            "max_breaking_per_day) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (group_id, int(payload.daily_enabled), payload.daily_time.strip(),
             int(payload.breaking_enabled),
             payload.breaking_high_signal.strip(),
             payload.breaking_models.strip(),
             payload.breaking_events.strip(),
             payload.max_breaking_per_day),
        )
        await db.execute(
            "UPDATE ai_news_settings SET daily_enabled = ?, daily_time = ?, "
            "breaking_enabled = ?, breaking_high_signal = ?, "
            "breaking_models = ?, breaking_events = ?, "
            "max_breaking_per_day = ? WHERE group_id = ?",
            (int(payload.daily_enabled), payload.daily_time.strip(),
             int(payload.breaking_enabled),
             payload.breaking_high_signal.strip(),
             payload.breaking_models.strip(),
             payload.breaking_events.strip(),
             payload.max_breaking_per_day, group_id),
        )
        row = await db.fetchrow(
            "SELECT * FROM ai_news_settings WHERE group_id = ?", (group_id,)
        )

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_ai_news",
        f"更新 AI 新闻配置: 早报={payload.daily_enabled} {payload.daily_time}, 突发={payload.breaking_enabled}",
    )
    return {"status": "ok", "ai_news": row}


@api_router.post("/api/group/{group_id}/ai-news/test-digest")
async def api_test_digest(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="机器人未启动，稍后再试")
    from app.bot.handlers.ai_news import send_test_digest

    result = await send_test_digest(bot, group_id)
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "test_ai_news_digest",
        f"手动发送测试早报: {result.get('status')}, {result.get('items', 0)} 条新闻",
    )
    return result


@api_router.get("/api/group/{group_id}/fortune")
async def api_get_fortune(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    from app.bot.handlers.fortune import get_fortune_config

    enabled, tiers = await get_fortune_config(group_id)
    return {"fortune": {"group_id": group_id, "enabled": enabled, "tiers": tiers}}


@api_router.post("/api/group/{group_id}/fortune")
async def api_save_fortune(
    group_id: int,
    payload: FortuneConfigPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    from app.bot.handlers.fortune import _clean_tiers

    tiers = _clean_tiers([t.model_dump() for t in payload.tiers])
    if not tiers:
        raise HTTPException(status_code=422, detail="至少保留一档运势，每档至少一句有效话术")
    tiers_json = json.dumps(tiers, ensure_ascii=False)
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_fortune_settings "
            "(group_id, enabled, tiers_json) VALUES (?, ?, ?)",
            (group_id, int(payload.enabled), tiers_json),
        )
        await db.execute(
            "UPDATE group_fortune_settings SET enabled = ?, tiers_json = ? "
            "WHERE group_id = ?",
            (int(payload.enabled), tiers_json, group_id),
        )

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_fortune",
        f"更新今日运势配置: 开关={payload.enabled}, {len(tiers)} 档",
    )
    return {
        "status": "ok",
        "fortune": {"group_id": group_id, "enabled": payload.enabled, "tiers": tiers},
    }


@api_router.post("/api/ai-news/feed-import")
async def api_feed_import(payload: FeedImportPayload, request: Request) -> dict:
    """Muse 动态 → AI 新闻入库（供定时同步任务调用）。
    鉴权：请求头 X-Feed-Import-Token 须等于环境变量 FEED_IMPORT_TOKEN。
    不走 Telegram 签名，也不走群管理员校验；入库后走现有的突发/早报逻辑。"""
    token = settings.FEED_IMPORT_TOKEN
    if not token:
        raise HTTPException(status_code=503, detail="未配置 FEED_IMPORT_TOKEN")
    got = request.headers.get("X-Feed-Import-Token", "")
    if not got or got != token:
        raise HTTPException(status_code=401, detail="token 不正确")
    from app.bot.handlers.ai_news import import_feed_units

    result = await import_feed_units(payload.units)
    return {"status": "ok", **result}


@api_router.get("/api/admin/groups")
async def api_admin_groups(request: Request) -> dict:
    """小花群管后台群组同步专用接口（供后台定时/手动同步调用）。
    鉴权：请求头 X-Admin-Token 须等于环境变量 ADMIN_SYNC_TOKEN。
    不走 Telegram WebApp 签名；只读 group_settings 全表，不写库。
    Token 不正确或未配置时分别返回 401 / 503，token 本身不记日志。
    v5.11：每个群对象新增 photo_url（有头像是公网 https URL，没有是
    null）；返回前顺带刷新一次群头像（best-effort：Bot 未在线跳过，
    单个群失败只记日志，绝不拖垮群列表返回）。
    """
    token = settings.ADMIN_SYNC_TOKEN
    if not token:
        raise HTTPException(status_code=503, detail="未配置 ADMIN_SYNC_TOKEN")
    got = request.headers.get("X-Admin-Token", "")
    if not got or got != token:
        raise HTTPException(status_code=401, detail="token 不正确")
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT group_id, group_title, is_active, added_by_user_id, "
            "added_by_username, store_chat_data, invite_link, created_at, updated_at "
            "FROM group_settings ORDER BY group_id"
        )
    # v5.11：同步时顺带刷新群头像（只刷新磁盘文件与 state，不写库）。
    bot = getattr(request.app.state, "bot", None)
    if bot is not None:
        try:
            await refresh_all_group_photos(bot, [row["group_id"] for row in rows])
        except Exception as exc:
            logger.warning("同步群头像刷新异常: %s", exc)
    groups = []
    for row in rows:
        created_at = row.get("created_at")
        updated_at = row.get("updated_at")
        groups.append(
            {
                "group_id": row["group_id"],
                "group_title": row["group_title"],
                "is_active": bool(row["is_active"]),
                "added_by_user_id": row.get("added_by_user_id"),
                "added_by_username": row.get("added_by_username"),
                "store_chat_data": bool(row.get("store_chat_data")),
                "invite_link": row.get("invite_link") or "",
                "photo_url": get_group_photo_url(row["group_id"]),
                "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
                "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
            }
        )
    return {"status": "ok", "groups": groups}


def _require_admin_token(request: Request) -> None:
    """后台管理接口共用鉴权: X-Admin-Token 对 ADMIN_SYNC_TOKEN。
    未配置 503、无/错 token 401, 与 GET /api/admin/groups 语义一致。"""
    token = settings.ADMIN_SYNC_TOKEN
    if not token:
        raise HTTPException(status_code=503, detail="未配置 ADMIN_SYNC_TOKEN")
    got = request.headers.get("X-Admin-Token", "")
    if not got or got != token:
        raise HTTPException(status_code=401, detail="token 不正确")


@api_router.post("/api/admin/groups/refresh-photos")
async def api_admin_refresh_group_photos(request: Request) -> dict:
    """手动刷新全部已登记群的头像（v5.11；供后台手动触发）。
    鉴权与 GET /api/admin/groups 同一套 X-Admin-Token。
    Bot 未在线时 503；单个群失败只记在 results 里，不影响其他群。
    返回 {"status": "ok", "results": {group_id: {...}},
          "photos": {group_id: 公网 URL 或 null}}。
    """
    _require_admin_token(request)
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot 未在线，无法刷新群头像")
    async with get_db() as db:
        rows = await db.fetch("SELECT group_id FROM group_settings ORDER BY group_id")
    group_ids = [row["group_id"] for row in rows]
    results = await refresh_all_group_photos(bot, group_ids)
    photos = {str(gid): get_group_photo_url(gid) for gid in group_ids}
    return {"status": "ok", "results": results, "photos": photos}


class StoreChatDataPayload(BaseModel):
    enabled: bool


@api_router.post("/api/admin/groups/{group_id}/store-chat-data")
async def api_admin_set_store_chat_data(
    group_id: int, payload: StoreChatDataPayload, request: Request
) -> dict:
    """设置某群的"储存群数据"开关 (v2.2 起开关做真, 控制消息归档)。
    关闭时同时清空该群已存档的 group_messages, 并返回删除条数。
    群不存在返回 404。"""
    _require_admin_token(request)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT group_id FROM group_settings WHERE group_id = ?",
            (group_id,),
        )
    if row is None:
        raise HTTPException(status_code=404, detail="群不存在")

    deleted_messages = 0
    async with get_db() as db:
        await db.execute(
            "UPDATE group_settings SET store_chat_data = ?, "
            "updated_at = CURRENT_TIMESTAMP WHERE group_id = ?",
            (1 if payload.enabled else 0, group_id),
        )
        if not payload.enabled:
            cnt_row = await db.fetchrow(
                "SELECT COUNT(*) AS cnt FROM group_messages WHERE group_id = ?",
                (group_id,),
            )
            deleted_messages = int(cnt_row["cnt"]) if cnt_row else 0
            if deleted_messages:
                await db.execute(
                    "DELETE FROM group_messages WHERE group_id = ?",
                    (group_id,),
                )
    return {
        "status": "ok",
        "group_id": group_id,
        "store_chat_data": bool(payload.enabled),
        "deleted_messages": deleted_messages,
    }


@api_router.get("/api/admin/groups/{group_id}/messages")
async def api_admin_group_messages(
    group_id: int, request: Request, limit: int = 50, offset: int = 0
) -> dict:
    """查看某群已存档的消息 (后台信息页用), 按 id 倒序 (最新在前)。
    limit 夹在 1..200, offset 不小于 0。群不存在返回 404。"""
    _require_admin_token(request)
    limit = max(1, min(200, limit))
    offset = max(0, offset)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT group_id FROM group_settings WHERE group_id = ?",
            (group_id,),
        )
        if row is None:
            raise HTTPException(status_code=404, detail="群不存在")
        total_row = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM group_messages WHERE group_id = ?",
            (group_id,),
        )
        rows = await db.fetch(
            "SELECT id, message_id, user_id, username, text, created_at "
            "FROM group_messages WHERE group_id = ? "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            (group_id, limit, offset),
        )
    messages = []
    for r in rows:
        created_at = r.get("created_at")
        messages.append(
            {
                "id": r["id"],
                "message_id": r["message_id"],
                "user_id": r["user_id"],
                "username": r.get("username") or "",
                "text": r.get("text") or "",
                "created_at": created_at.isoformat()
                if hasattr(created_at, "isoformat")
                else created_at,
            }
        )
    return {
        "status": "ok",
        "group_id": group_id,
        "total": int(total_row["cnt"]) if total_row else 0,
        "messages": messages,
    }


# ==================== 7. 紧急模式与权限 / 操作日志 / 导入导出 ====================


@api_router.get("/api/group/{group_id}/emergency")
async def api_get_emergency(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        emg = await db.fetchrow(
            "SELECT * FROM group_emergency_settings WHERE group_id = ?", (group_id,)
        )
    return {"emergency": emg}


@api_router.post("/api/group/{group_id}/emergency")
async def api_save_emergency(
    group_id: int,
    payload: EmergencyConfigPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)

    async with get_db() as db:
        await db.execute(
            """
            UPDATE group_emergency_settings
            SET lockdown_mode = ?, raid_protection = ?, enable_admin_call = ?, notify_admins_dm = ?
            WHERE group_id = ?
            """,
            (
                int(payload.lockdown_mode),
                int(payload.raid_protection),
                int(payload.enable_admin_call),
                int(payload.notify_admins_dm),
                group_id,
            ),
        )
        emg = await db.fetchrow(
            "SELECT * FROM group_emergency_settings WHERE group_id = ?", (group_id,)
        )

    # 若 Bot 实例在线，同步尝试调用 Telegram set_chat_permissions 控制全员禁言
    bot = getattr(request.app.state, "bot", None)
    if bot:
        try:
            perms = ChatPermissions(can_send_messages=not payload.lockdown_mode)
            await bot.set_chat_permissions(chat_id=group_id, permissions=perms)
        except Exception as exc:
            logger.warning("同步设置群组全员权限失败: %s", exc)

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_emergency",
        f"更新紧急模式: 全员锁群={payload.lockdown_mode}, 防爆群={payload.raid_protection}",
    )
    return {"status": "ok", "emergency": emg}


@api_router.get("/api/group/{group_id}/logs")
async def api_get_audit_logs(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        logs = await db.fetch(
            "SELECT * FROM admin_audit_logs WHERE group_id = ? ORDER BY log_id DESC LIMIT 100",
            (group_id,),
        )
    return {"logs": logs}


# ==================== 7b. 全局配置档案 (v5.5) ====================
# 14 类可搬配置（pao 2026-12-01 定 2.c：全部能搬的都算上）：
# captcha 入群验证、welcome 入群欢迎（含模板）、moderation 内容审核+敏感词、
# llm 本地模型、emergency 应急设置、fortune 今日运势、ai_news AI 新闻、
# force_subscribe 强制订阅、points 积分设置+规则、dice 骰子游戏、
# rotating_ads 轮播广告（含条目）、bottom_buttons 底部按钮、misc 其他设置、
# keyword_replies 关键词回复。
# 不搬的：定时消息/抽奖/竞猜/兑换（活动内容不是配置）、白名单/黑名单/成员/
# 积分余额（用户数据）、存档开关 store_chat_data（防误开别群存档）、邀请数据。
GLOBAL_CONFIG_CATEGORIES: list[tuple[str, str]] = [
    ("captcha", "入群验证"),
    ("welcome", "入群欢迎（含模板）"),
    ("moderation", "内容审核+敏感词"),
    ("llm", "本地模型"),
    ("emergency", "应急设置"),
    ("fortune", "今日运势"),
    ("ai_news", "AI 新闻"),
    ("force_subscribe", "强制订阅"),
    ("points", "积分设置+规则"),
    ("dice", "骰子游戏"),
    ("rotating_ads", "轮播广告"),
    ("bottom_buttons", "底部按钮"),
    ("misc", "其他设置"),
    ("keyword_replies", "关键词回复"),
]
GLOBAL_CONFIG_CATEGORY_KEYS = {k for k, _ in GLOBAL_CONFIG_CATEGORIES}
# 分类 -> 导出/导入 payload 里的键（welcome 连模板一起走）
_GLOBAL_CONFIG_PAYLOAD_KEYS: dict[str, list[str]] = {
    "captcha": ["captcha"],
    "welcome": ["welcome", "templates"],
    "moderation": ["moderation"],
    "llm": ["llm"],
    "emergency": ["emergency"],
    "fortune": ["fortune"],
    "ai_news": ["ai_news"],
    "force_subscribe": ["force_subscribe"],
    "points": ["point_settings", "point_rules"],
    "dice": ["dice"],
    "rotating_ads": ["rotating_ads_settings", "rotating_ads"],
    "bottom_buttons": ["bottom_buttons"],
    "misc": ["misc"],
    "keyword_replies": ["keyword_replies"],
}


class GlobalConfigSavePayload(BaseModel):
    group_id: int
    profile_name: str = Field(min_length=1, max_length=30)


class GlobalConfigApplyPayload(BaseModel):
    profile_id: str = Field(min_length=1, max_length=64)
    categories: Optional[List[str]] = None  # None 或 ["all"] = 全部；否则只应用所列分类


class TemplateCopyPayload(BaseModel):
    source_template_id: int


async def _export_group_config_data(group_id: int, user_id: int) -> dict:
    """导出某群全量可搬配置（v1.2：14 类）。导出与保存全局配置共用。"""
    async with get_db() as db:
        captcha = await db.fetchrow(
            "SELECT enabled, captcha_type, timeout, action_on_fail, auto_delete_prompt FROM group_captcha_settings WHERE group_id = ?",
            (group_id,),
        )
        welcome = await db.fetchrow(
            "SELECT enabled, active_template_id, delete_ttl, clean_previous FROM group_welcome_settings WHERE group_id = ?",
            (group_id,),
        )
        moderation = await db.fetchrow(
            "SELECT block_tg_links, block_all_urls, block_forwards, send_warning_msg, warning_ttl, max_warn_count, warn_action, moderate_admins, delete_external_mentions, admin_mention_mute FROM group_moderation_settings WHERE group_id = ?",
            (group_id,),
        )
        rules = await db.fetch(
            "SELECT pattern, match_type, punish_action, mute_duration FROM group_sensitive_rules WHERE group_id = ?",
            (group_id,),
        )
        # v5.5 新增分类：单行设置取一行，多行列表取全表（导出时只取 payload 字段）。
        fortune_row = await db.fetchrow(
            "SELECT enabled, tiers_json FROM group_fortune_settings WHERE group_id = ?",
            (group_id,),
        )
        fortune = None
        if fortune_row:
            try:
                tiers = json.loads(fortune_row["tiers_json"] or "[]")
            except (ValueError, TypeError):
                tiers = []
            fortune = {"enabled": bool(fortune_row["enabled"]), "tiers": tiers}
        ai_news = await db.fetchrow(
            "SELECT daily_enabled, daily_time, breaking_enabled, breaking_high_signal, breaking_models, breaking_events, max_breaking_per_day FROM ai_news_settings WHERE group_id = ?",
            (group_id,),
        )
        force_subscribe = await db.fetchrow(
            "SELECT enabled, channel, prompt_text FROM group_force_subscribe WHERE group_id = ?",
            (group_id,),
        )
        point_settings = await db.fetchrow(
            "SELECT alias, daily_max, decimals, auto_clear_inactive, signin_points, streak_bonus_points, enabled FROM point_settings WHERE group_id = ?",
            (group_id,),
        )
        point_rules = await db.fetch(
            "SELECT trigger_action, points, chance, enabled FROM point_rules WHERE group_id = ? ORDER BY rule_id",
            (group_id,),
        )
        dice = await db.fetchrow(
            "SELECT enabled, cost_per_round, payout_multiplier, house_cut_percent FROM dice_settings WHERE group_id = ?",
            (group_id,),
        )
        rotating_ads_settings = await db.fetchrow(
            "SELECT enabled, interval_minutes, display_seconds FROM rotating_ads_settings WHERE group_id = ?",
            (group_id,),
        )
        rotating_ads = await db.fetch(
            "SELECT image_url, link_url, text, enabled FROM rotating_ads WHERE group_id = ? ORDER BY id",
            (group_id,),
        )
        bottom_buttons = await db.fetch(
            "SELECT button_text, reply_text, enabled FROM bottom_buttons WHERE group_id = ? ORDER BY id",
            (group_id,),
        )
        misc = await db.fetchrow(
            "SELECT auto_delete_join, auto_delete_leave, auto_delete_pinned_notice, auto_delete_promotion, cancel_channel_pin, calculator, auto_check_u FROM group_misc_settings WHERE group_id = ?",
            (group_id,),
        )
        keyword_replies = await db.fetch(
            "SELECT keyword, match_type, reply_text, enabled FROM keyword_replies WHERE group_id = ? ORDER BY reply_id",
            (group_id,),
        )
        # 欢迎模板内容也要导出 (只导 active_template_id 的话, 导入到新库/新群后
        # 该 ID 指向不存在的模板行, 欢迎语就丢了)。导本群模板 + 当前激活模板
        # (激活的可能是系统全局模板), 导入时以副本形式新建并重映射 ID。
        active_tpl_id = welcome["active_template_id"] if welcome else None
        tpl_rows = await db.fetch(
            """
            SELECT template_id, group_id, owner_user_id, template_name, media_type, media_source, content, buttons_json
            FROM message_templates WHERE group_id = ? OR template_id = ?
            """,
            (group_id, active_tpl_id),
        )
        templates = []
        seen_tpl_ids = set()
        for t in tpl_rows:
            if t["template_id"] in seen_tpl_ids:
                continue
            seen_tpl_ids.add(t["template_id"])
            # 只导出设置者可见的模板：别人的模板不进导出文件，否则导入后
            # 会以副本形式落到别人手里，绕过隔离。
            if not _template_visible_to(t, group_id, user_id):
                continue
            try:
                buttons = json.loads(t.get("buttons_json") or "[]")
            except (ValueError, TypeError):
                buttons = []
            templates.append(
                {
                    "template_id": t["template_id"],
                    "template_name": t["template_name"],
                    "media_type": t["media_type"],
                    "media_source": t["media_source"] or "",
                    "content": t["content"],
                    "buttons": buttons,
                }
            )
        llm = await db.fetchrow(
            "SELECT enabled, base_url, model_name, system_prompt, trigger_on_mention, trigger_on_reply, trigger_keywords, context_enabled, context_mode, context_limit FROM group_llm_settings WHERE group_id = ?",
            (group_id,),
        )
        emergency = await db.fetchrow(
            "SELECT lockdown_mode, raid_protection, enable_admin_call, notify_admins_dm FROM group_emergency_settings WHERE group_id = ?",
            (group_id,),
        )

    if moderation is not None:
        moderation["rules"] = rules

    return {
        "version": "1.2",
        "source_group_id": group_id,
        "captcha": captcha,
        "welcome": welcome,
        "moderation": moderation,
        "llm": llm,
        "emergency": emergency,
        "templates": templates,
        "fortune": fortune,
        "ai_news": ai_news,
        "force_subscribe": force_subscribe,
        "point_settings": point_settings,
        "point_rules": point_rules,
        "dice": dice,
        "rotating_ads_settings": rotating_ads_settings,
        "rotating_ads": rotating_ads,
        "bottom_buttons": bottom_buttons,
        "misc": misc,
        "keyword_replies": keyword_replies,
    }


@api_router.get("/api/group/{group_id}/export")
async def api_export_group_config(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    return await _export_group_config_data(group_id, int(user["id"]))


async def _apply_group_config_payload(
    group_id: int,
    payload: GroupImportPayload,
    request: Request,
    user: dict,
) -> None:
    """把一份导入 payload 应用到目标群。JSON 导入与应用全局配置共用。
    列表类（积分规则/轮播广告/底部按钮/关键词回复）是全量覆盖：先清空目标群
    再写入源群的条目；单行设置走各模块保存接口。"""
    # 欢迎模板先导入 (以副本形式新建, 不覆盖原模板行), 再把 welcome 的
    # active_template_id 重映射到新副本 ID, 否则欢迎设置会指向不存在的模板。
    if payload.templates:
        id_map: dict[int, int] = {}
        for tpl in payload.templates:
            copied = TemplatePayload(
                template_id=None,
                template_name=tpl.template_name,
                media_type=tpl.media_type,
                media_source=tpl.media_source or "",
                content=tpl.content,
                buttons=tpl.buttons or [],
            )
            saved = await api_save_template(group_id, copied, request, user)
            new_id = (saved.get("template") or {}).get("template_id")
            if tpl.template_id and new_id:
                id_map[tpl.template_id] = new_id
        if payload.welcome and payload.welcome.active_template_id in id_map:
            payload.welcome.active_template_id = id_map[
                payload.welcome.active_template_id
            ]

    if payload.captcha:
        await api_save_captcha(group_id, payload.captcha, request, user)
    if payload.welcome:
        await api_save_welcome(group_id, payload.welcome, request, user)
    if payload.moderation:
        # 导入是全量覆盖语义: 导出文件里 rules=[] 表示源群没有规则,
        # 必须清空目标群规则。面板保存路径把 [] 当“未改动” (Bug 5),
        # 所以这里先显式清空, 再走保存接口。
        if payload.moderation.rules is not None and len(payload.moderation.rules) == 0:
            async with get_db() as db:
                await db.execute(
                    "DELETE FROM group_sensitive_rules WHERE group_id = ?",
                    (group_id,),
                )
        await api_save_moderation(group_id, payload.moderation, request, user)
    if payload.llm:
        await api_save_llm(group_id, payload.llm, request, user)
    if payload.emergency:
        await api_save_emergency(group_id, payload.emergency, request, user)
    # v5.5 新增分类
    if payload.fortune is not None:
        await api_save_fortune(group_id, payload.fortune, request, user)
    if payload.ai_news is not None:
        await api_save_ai_news(group_id, payload.ai_news, request, user)
    if payload.force_subscribe is not None:
        await api_save_force_subscribe(group_id, payload.force_subscribe, request, user)
    if payload.point_settings is not None:
        await api_save_point_settings(group_id, payload.point_settings, request, user)
    if payload.point_rules is not None:
        async with get_db() as db:
            await db.execute("DELETE FROM point_rules WHERE group_id = ?", (group_id,))
            for r in payload.point_rules:
                await db.execute(
                    "INSERT INTO point_rules (group_id, trigger_action, points, chance, enabled) VALUES (?, ?, ?, ?, ?)",
                    (group_id, r.trigger_action, r.points, r.chance, int(r.enabled)),
                )
    if payload.dice is not None:
        await api_save_dice_settings(group_id, payload.dice, request, user)
    if payload.rotating_ads_settings is not None:
        await api_save_rotating_ads_settings(
            group_id, payload.rotating_ads_settings, request, user
        )
    if payload.rotating_ads is not None:
        async with get_db() as db:
            await db.execute("DELETE FROM rotating_ads WHERE group_id = ?", (group_id,))
            for a in payload.rotating_ads:
                await db.execute(
                    "INSERT INTO rotating_ads (group_id, image_url, link_url, text, enabled) VALUES (?, ?, ?, ?, ?)",
                    (group_id, a.image_url or "", a.link_url or "", a.text or "", int(a.enabled)),
                )
    if payload.bottom_buttons is not None:
        async with get_db() as db:
            await db.execute("DELETE FROM bottom_buttons WHERE group_id = ?", (group_id,))
            for b in payload.bottom_buttons:
                await db.execute(
                    "INSERT INTO bottom_buttons (group_id, button_text, reply_text, enabled) VALUES (?, ?, ?, ?)",
                    (group_id, b.button_text, b.reply_text, int(b.enabled)),
                )
    if payload.misc is not None:
        await api_save_misc_settings(group_id, payload.misc, request, user)
    if payload.keyword_replies is not None:
        async with get_db() as db:
            await db.execute("DELETE FROM keyword_replies WHERE group_id = ?", (group_id,))
            for k in payload.keyword_replies:
                await db.execute(
                    "INSERT INTO keyword_replies (group_id, keyword, match_type, reply_text, enabled) VALUES (?, ?, ?, ?, ?)",
                    (group_id, k.keyword, k.match_type, k.reply_text, int(k.enabled)),
                )


@api_router.post("/api/group/{group_id}/import")
async def api_import_group_config(
    group_id: int,
    payload: GroupImportPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    await _apply_group_config_payload(group_id, payload, request, user)

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "import_config",
        "通过 JSON 导入并覆盖群组全量配置",
    )
    return {"status": "ok"}


# ==================== 7c. 全局配置档案接口 (v5.5) ====================
# 档案只归保存者本人（owner_user_id）；别人看不到、用不了、删不掉。
# 新群从不自动套用（pao 2026-12-01 定 4.a）；从来没用过宙斯的人没有档案，
# 列表就是空的，不会干扰。主号/小号在系统里是两个 id，档案各归各。


@api_router.get("/api/global-configs")
async def api_list_global_configs(
    user: dict = Depends(get_current_user),
) -> dict:
    uid = int(user["id"])
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT profile_id, profile_name, config_json, created_at, updated_at"
            " FROM global_config_profiles WHERE owner_user_id = ?"
            " ORDER BY updated_at DESC",
            (uid,),
        )
    profiles = []
    for r in rows:
        try:
            cfg = json.loads(r.get("config_json") or "{}")
        except (ValueError, TypeError):
            cfg = {}
        cats = sorted(
            {c for c, keys in _GLOBAL_CONFIG_PAYLOAD_KEYS.items()
             if any(k in cfg and cfg[k] is not None for k in keys)}
        )
        profiles.append(
            {
                "profile_id": r["profile_id"],
                "profile_name": r["profile_name"],
                "categories": cats,
                "created_at": r.get("created_at"),
                "updated_at": r.get("updated_at"),
            }
        )
    return {"profiles": profiles}


@api_router.post("/api/global-configs")
async def api_save_global_config(
    payload: GlobalConfigSavePayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, payload.group_id, user)
    await ensure_group_initialized(payload.group_id)
    uid = int(user["id"])
    name = payload.profile_name.strip()
    data = await _export_group_config_data(payload.group_id, uid)
    config_json = json.dumps(data, ensure_ascii=False)
    async with get_db() as db:
        existing = await db.fetchrow(
            "SELECT profile_id FROM global_config_profiles"
            " WHERE owner_user_id = ? AND profile_name = ?",
            (uid, name),
        )
        if existing:
            await db.execute(
                "UPDATE global_config_profiles SET config_json = ?,"
                " updated_at = CURRENT_TIMESTAMP WHERE profile_id = ?",
                (config_json, existing["profile_id"]),
            )
            pid = existing["profile_id"]
        else:
            pid = uuid.uuid4().hex[:16]
            await db.execute(
                "INSERT INTO global_config_profiles"
                " (profile_id, owner_user_id, profile_name, config_json)"
                " VALUES (?, ?, ?, ?)",
                (pid, uid, name, config_json),
            )
    await record_audit_log(
        payload.group_id,
        uid,
        user.get("first_name") or "Admin",
        "save_global_config",
        f"保存全局配置: {name} (ID={pid})",
    )
    return {"status": "ok", "profile_id": pid, "profile_name": name}


@api_router.delete("/api/global-configs/{profile_id}")
async def api_delete_global_config(
    profile_id: str, user: dict = Depends(get_current_user)
) -> dict:
    uid = int(user["id"])
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT profile_id, profile_name FROM global_config_profiles"
            " WHERE profile_id = ? AND owner_user_id = ?",
            (profile_id, uid),
        )
        if not row:
            raise HTTPException(status_code=404, detail="全局配置不存在")
        await db.execute(
            "DELETE FROM global_config_profiles WHERE profile_id = ?",
            (profile_id,),
        )
    return {"status": "ok", "profile_name": row["profile_name"]}


@api_router.post("/api/group/{group_id}/apply-global-config")
async def api_apply_global_config(
    group_id: int,
    payload: GlobalConfigApplyPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    uid = int(user["id"])
    cats = payload.categories
    if cats is None or cats == ["all"]:
        selected = set(GLOBAL_CONFIG_CATEGORY_KEYS)
    else:
        selected = {c for c in cats if c in GLOBAL_CONFIG_CATEGORY_KEYS}
    if not selected:
        raise HTTPException(status_code=400, detail="请至少勾选一个分类")
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT profile_id, profile_name, config_json FROM global_config_profiles"
            " WHERE profile_id = ? AND owner_user_id = ?",
            (payload.profile_id, uid),
        )
    if not row:
        raise HTTPException(status_code=404, detail="全局配置不存在")
    try:
        stored = json.loads(row["config_json"] or "{}")
    except (ValueError, TypeError):
        stored = {}
    keep_keys: set[str] = set()
    for c in selected:
        keep_keys.update(_GLOBAL_CONFIG_PAYLOAD_KEYS[c])
    filtered = {k: v for k, v in stored.items() if k in keep_keys}
    import_payload = GroupImportPayload(**filtered)
    await _apply_group_config_payload(group_id, import_payload, request, user)
    await record_audit_log(
        group_id,
        uid,
        user.get("first_name") or "Admin",
        "apply_global_config",
        f"应用全局配置: {row['profile_name']}（{len(selected)} 类）",
    )
    return {"status": "ok", "profile_name": row["profile_name"],
            "applied_categories": sorted(selected)}


@api_router.get("/api/my-templates")
async def api_list_my_templates(
    user: dict = Depends(get_current_user),
) -> dict:
    """我（owner_user_id = 我）在所有群的模板，带群名；供“从其他群复制”用。
    全局模板（group_id 为 NULL）本来全群可见，不用复制，不列在这里。"""
    uid = int(user["id"])
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT t.template_id, t.group_id, g.group_title, t.template_name,"
            " t.media_type, t.media_source, t.content, t.buttons_json, t.created_at"
            " FROM message_templates t"
            " LEFT JOIN group_settings g ON g.group_id = t.group_id"
            " WHERE t.owner_user_id = ? AND t.group_id IS NOT NULL"
            " ORDER BY t.created_at DESC",
            (uid,),
        )
    templates = []
    for r in rows:
        try:
            buttons = json.loads(r.get("buttons_json") or "[]")
        except (ValueError, TypeError):
            buttons = []
        templates.append(
            {
                "template_id": r["template_id"],
                "group_id": r["group_id"],
                "group_title": r.get("group_title") or str(r["group_id"]),
                "template_name": r["template_name"],
                "media_type": r.get("media_type") or "none",
                "content": r["content"],
                "buttons": buttons,
            }
        )
    return {"templates": templates}


@api_router.post("/api/group/{group_id}/templates/copy")
async def api_copy_template(
    group_id: int,
    payload: TemplateCopyPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    """把我的一份模板复制到当前群：新行、独立改，不动原件（pao 2026-12-01 定 1.b）。"""
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    uid = int(user["id"])
    async with get_db() as db:
        src = await db.fetchrow(
            "SELECT template_id, group_id, owner_user_id, template_name, media_type,"
            " media_source, content, buttons_json FROM message_templates"
            " WHERE template_id = ?",
            (payload.source_template_id,),
        )
    if not src:
        raise HTTPException(status_code=404, detail="模板不存在")
    if src["owner_user_id"] != uid and src["group_id"] is not None:
        raise HTTPException(status_code=403, detail="只能复制自己的模板")
    try:
        buttons = json.loads(src.get("buttons_json") or "[]")
    except (ValueError, TypeError):
        buttons = []
    copied = TemplatePayload(
        template_id=None,
        template_name=src["template_name"],
        media_type=src["media_type"] or "none",
        media_source=src["media_source"] or "",
        content=src["content"],
        buttons=buttons,
    )
    saved = await api_save_template(group_id, copied, request, user)
    return {"status": "ok", "template": saved.get("template")}


# ==================== 8. 广告白名单用户 ====================


@api_router.get("/api/group/{group_id}/whitelist")
async def api_get_whitelist(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM group_whitelist WHERE group_id = ? ORDER BY created_at DESC",
            (group_id,),
        )
    return {"whitelist": rows}


@api_router.post("/api/group/{group_id}/whitelist")
async def api_add_whitelist(
    group_id: int,
    payload: WhitelistPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO group_whitelist (group_id, user_id, username, note)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                username = excluded.username, note = excluded.note
            """,
            (
                group_id,
                payload.user_id,
                (payload.username or "").strip().lstrip("@"),
                payload.note.strip(),
            ),
        )
        rows = await db.fetch(
            "SELECT * FROM group_whitelist WHERE group_id = ? ORDER BY created_at DESC",
            (group_id,),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "whitelist_add",
        f"添加广告白名单用户 {payload.user_id} (@{payload.username or ''})",
    )
    return {"status": "ok", "whitelist": rows}


@api_router.delete("/api/group/{group_id}/whitelist/{user_id}")
async def api_delete_whitelist(
    group_id: int,
    user_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM group_whitelist WHERE group_id = ? AND user_id = ?",
            (group_id, user_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "whitelist_remove",
        f"移除广告白名单用户 {user_id}",
    )
    return {"status": "ok", "deleted_id": user_id}


# ==================== 9. 群成员管理 ====================


@api_router.get("/api/group/{group_id}/members")
async def api_get_members(
    group_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    q: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    page = max(1, page)
    page_size = min(100, max(1, page_size))

    # 通过 Telegram 实时拉取管理员列表, 同步 is_admin 标记;
    # 管理员 upsert 进 group_members (补 username/first_name), 至少保证全部管理员必在表里
    bot = getattr(request.app.state, "bot", None)
    admin_ids: set = set()
    if bot is not None:
        try:
            admins = await bot.get_chat_administrators(group_id)
            admin_ids = {adm.user.id for adm in admins}
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            async with get_db() as db:
                await db.execute(
                    "UPDATE group_members SET is_admin = 0 WHERE group_id = ?",
                    (group_id,),
                )
                for adm in admins:
                    u = adm.user
                    await db.execute(
                        """
                        INSERT INTO group_members (group_id, user_id, username, first_name, is_admin, message_count, last_seen, joined_at)
                        VALUES (?, ?, ?, ?, 1, 0, ?, ?)
                        ON CONFLICT(group_id, user_id) DO UPDATE SET
                            username = excluded.username,
                            first_name = excluded.first_name,
                            is_admin = 1,
                            last_seen = excluded.last_seen
                        """,
                        (group_id, u.id, u.username or "", u.first_name or "", now, now),
                    )
        except Exception as exc:
            logger.warning("拉取群管理员列表失败: %s", exc)

    where = "group_id = ?"
    params: list = [group_id]
    query = (q or "").strip()
    if query:
        where += " AND (username LIKE ? OR first_name LIKE ? OR CAST(user_id AS TEXT) LIKE ?)"
        params += [f"%{query}%", f"%{query}%", f"%{query}%"]

    async with get_db() as db:
        total_row = await db.fetchrow(
            f"SELECT COUNT(*) AS cnt FROM group_members WHERE {where}", params
        )
        rows = await db.fetch(
            f"""
            SELECT * FROM group_members WHERE {where}
            ORDER BY is_admin DESC, message_count DESC, last_seen DESC
            LIMIT ? OFFSET ?
            """,
            params + [page_size, (page - 1) * page_size],
        )
    return {
        "members": rows,
        "total": total_row["cnt"] if total_row else 0,
        "page": page,
        "page_size": page_size,
        "admin_ids": sorted(admin_ids),
    }


@api_router.post("/api/group/{group_id}/members/backfill")
async def api_backfill_member(
    group_id: int,
    payload: BackfillMemberPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    """按 ID 手动补录成员 (唯一能补录沉默老成员的合法途径)。

    后端调 bot.get_chat_member 拿到人后写入 group_members; 不存在则 INSERT,
    存在则更新档案。不是“自动同步全部成员” (Bot API 没有拉取全部成员的接口)。
    """
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot 未在线，无法补录成员")
    try:
        member = await bot.get_chat_member(group_id, payload.user_id)
    except Exception as exc:
        raise HTTPException(
            status_code=404, detail=f"在群内找不到该用户: {exc}"
        )
    if member.status in ("left", "kicked"):
        raise HTTPException(
            status_code=400, detail="该用户不在群内（已退群或被移出）"
        )
    u = member.user
    if u.is_bot:
        raise HTTPException(status_code=400, detail="不能补录机器人账号")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    is_admin = 1 if member.status in ("administrator", "creator") else 0
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO group_members (group_id, user_id, username, first_name, is_admin, message_count, last_seen, joined_at)
            VALUES (?, ?, ?, ?, ?, 0, ?, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                username = excluded.username,
                first_name = excluded.first_name,
                is_admin = excluded.is_admin,
                last_seen = excluded.last_seen
            """,
            (group_id, u.id, u.username or "", u.first_name or "", is_admin, now, now),
        )
        row = await db.fetchrow(
            "SELECT * FROM group_members WHERE group_id = ? AND user_id = ?",
            (group_id, payload.user_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "backfill_member",
        f"手动补录成员: {u.full_name} ({u.id})",
    )
    return {"status": "ok", "member": row}


@api_router.post("/api/group/{group_id}/members/{user_id}/action")
async def api_member_action(
    group_id: int,
    user_id: int,
    payload: MemberActionPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot 未在线，无法执行群成员操作")

    action = payload.action
    try:
        if action == "mute":
            # v5.0：超上限钳制为 Telegram 最大禁言时长 31622400 秒（8784 小时），不是永久禁言
            duration = min(payload.duration, 31622400)
            until_ts = int(datetime.now(timezone.utc).timestamp()) + duration
            await bot.restrict_chat_member(
                group_id,
                user_id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until_ts,
            )
            if duration >= 3600:
                label = f"禁言 {duration // 3600} 小时"
            else:
                label = f"禁言 {duration // 60} 分钟"
        elif action == "unmute":
            await bot.restrict_chat_member(
                group_id, user_id, permissions=UNRESTRICTED_PERMISSIONS
            )
            label = "解除禁言"
        elif action == "kick":
            await bot.ban_chat_member(group_id, user_id)
            await bot.unban_chat_member(group_id, user_id)
            label = "移出群聊"
        elif action == "ban":
            await bot.ban_chat_member(group_id, user_id)
            label = "永久封禁"
        else:  # unban
            await bot.unban_chat_member(group_id, user_id)
            label = "解除封禁"
    except Exception as exc:
        logger.warning("执行群成员操作失败 (action=%s, user=%s): %s", action, user_id, exc)
        raise HTTPException(status_code=502, detail=f"Telegram 执行失败: {exc}")

    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        f"member_{action}",
        f"管理员对用户 {user_id} 执行{label}",
    )
    return {"status": "ok", "action": action, "user_id": user_id}


# v5.0：禁言 / 封禁名单（按 Telegram 实时状态判定）
# v5.2：禁言名单只列本机器人禁言的人（以机器人自己的记录为准）：
#   黑名单 group_blacklist + 审计 admin_audit_logs 里最近一条禁言/解禁记录。
#   强制订阅禁言无审计、入群验证进行中无审计，均无法识别，不列入。
_MUTE_AUDIT_ACTIONS = {
    "member_mute",
    "admin_mention_mute",
    "violation_mute",
    "violation_mute_permanent",
    "captcha_timeout_mute_permanent",
}
_UNMUTE_AUDIT_ACTIONS = {
    "member_unmute",
    "blacklist_unmute",
    "captcha_passed",
    "captcha_admin_approved",
}
# 禁言来源映射（行内 source 字段）：仅黑名单无审计记录时也按 timeout
_MUTE_SOURCE = {
    "captcha_timeout_mute_permanent": "timeout",
    "member_mute": "admin",
    "admin_mention_mute": "admin",
    "violation_mute": "keyword",
    "violation_mute_permanent": "keyword",
}


def _audit_target_user_id(action_type: str, detail: str) -> Optional[int]:
    """从审计 detail 文本里解析被操作的目标用户 ID。

    admin_audit_logs 没有目标用户列，各写入点的 detail 格式（已核实）：
    - captcha_timeout_*/captcha_passed/member_*/blacklist_unmute：
      "用户 {user_id} ..." / "对用户 {user_id} ..." / "黑名单用户 {user_id}"；
      captcha_admin_approved 是 "管理员 {admin_id} 代为通过用户 {user_id} ..."，
      其中 "用户 {user_id}" 只出现一次，就是目标。
    - admin_mention_mute："... 通过 @提及禁言 @{label} ({user_id}) {hours} 小时"。
      label 可能是无 username 用户的 full_name（含空格），解析锚定结尾
      "({user_id}) {hours} 小时"，不用 @后非空格 的写法（空格处会断掉）。
    - violation_*："拦截用户 {name} ({user_id}): ..."。
    解析不到返回 None（该条忽略）。
    """
    detail = detail or ""
    if action_type == "admin_mention_mute":
        # detail 形如 "管理员 {admin名} ({admin_id}) 通过 @提及禁言 @{label} ({target}) {hours} 小时"；
        # label 可能是无 username 用户的 full_name（含空格），@\S+ 会在空格处断掉解析不到，
        # 故锚定结尾 "({target}) {hours} 小时" 取目标。
        m = re.search(r"\((\d+)\) \d+ 小时\s*$", detail)
        return int(m.group(1)) if m else None
    if action_type.startswith("violation_"):
        # detail 形如 "拦截用户 {name} ({user_id}): {原因} -> ..."；
        # 只取冒号前的 "(id):"，避免名字里自带 "(数字)" 时错解析。
        m = re.search(r"\((\d+)\):", detail)
        return int(m.group(1)) if m else None
    m = re.search(r"用户 (\d+)", detail)
    return int(m.group(1)) if m else None


def _restricted_until(until_date) -> tuple:
    """until_date 转 (iso 字符串或 None, 是否永久)。

    until_date 为 None 本来就是永久；epoch 0（1970-01-01，时间戳 <= 0）
    是 Telegram 永久限制的另一种写法，也按永久处理。
    """
    if until_date is None:
        return None, True
    ts = None
    if isinstance(until_date, datetime):
        try:
            ts = until_date.timestamp()
        except Exception:
            ts = None
    elif isinstance(until_date, (int, float)):
        ts = until_date
    if ts is not None and ts <= 0:
        return None, True
    if hasattr(until_date, "isoformat"):
        return until_date.isoformat(), False
    return None, True


@api_router.get("/api/group/{group_id}/restricted")
async def api_get_restricted(
    group_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot 未在线")

    async with get_db() as db:
        rows = await db.fetch(
            "SELECT user_id, username, first_name FROM group_members WHERE group_id = ?",
            (group_id,),
        )
        blacklist_rows = await db.fetch(
            "SELECT user_id FROM group_blacklist WHERE group_id = ?",
            (group_id,),
        )
        audit_actions = sorted(_MUTE_AUDIT_ACTIONS | _UNMUTE_AUDIT_ACTIONS)
        audit_rows = await db.fetch(
            "SELECT log_id, action_type, detail FROM admin_audit_logs "
            "WHERE group_id = ? AND action_type IN ("
            + ", ".join("?" for _ in audit_actions)
            + ") ORDER BY log_id DESC",
            (group_id, *audit_actions),
        )

    # 每个用户最近一条禁言/解禁记录（log_id 最大的一条；audit 按 log_id 倒序取首条）
    latest_audit: dict = {}
    for r in audit_rows:
        target = _audit_target_user_id(r["action_type"], r.get("detail") or "")
        if target is None or target in latest_audit:
            continue
        latest_audit[target] = r["action_type"]

    # 候选禁言用户：黑名单 ∪ 最近一条是禁言类的人；最近一条是解禁类则排除
    muted_source: dict = {}
    for r in blacklist_rows:
        uid = int(r["user_id"])
        latest = latest_audit.get(uid)
        if latest in _UNMUTE_AUDIT_ACTIONS:
            continue
        if latest in _MUTE_AUDIT_ACTIONS:
            muted_source[uid] = _MUTE_SOURCE[latest]
        else:
            muted_source[uid] = "timeout"
    for uid, latest in latest_audit.items():
        if latest in _MUTE_AUDIT_ACTIONS and uid not in muted_source:
            muted_source[uid] = _MUTE_SOURCE[latest]

    members_by_id = {int(r["user_id"]): r for r in rows}
    fetch_ids = sorted(set(members_by_id) | set(muted_source))

    async def _fetch_member(user_id):
        try:
            member = await bot.get_chat_member(group_id, user_id)
        except Exception as exc:
            logger.warning("查询成员状态失败 (user=%s): %s", user_id, exc)
            return None
        return user_id, member

    sem = asyncio.Semaphore(10)

    async def _fetch_guarded(user_id):
        async with sem:
            return await _fetch_member(user_id)

    results = await asyncio.gather(*(_fetch_guarded(uid) for uid in fetch_ids))

    muted: list = []
    banned: list = []
    for item in results:
        if item is None:
            continue
        user_id, member = item
        if member.status == "restricted" and user_id in muted_source:
            until_iso, is_permanent = _restricted_until(
                getattr(member, "until_date", None)
            )
            row = members_by_id.get(user_id) or {}
            tg_user = getattr(member, "user", None)
            muted.append(
                {
                    "user_id": user_id,
                    "username": row.get("username")
                    or (getattr(tg_user, "username", None) or ""),
                    "first_name": row.get("first_name")
                    or (getattr(tg_user, "first_name", None) or ""),
                    "until_date": until_iso,
                    "is_permanent": is_permanent,
                    "source": muted_source[user_id],
                }
            )
        elif member.status == "kicked" and user_id in members_by_id:
            row = members_by_id[user_id]
            banned.append(
                {
                    "user_id": row["user_id"],
                    "username": row.get("username") or "",
                    "first_name": row.get("first_name") or "",
                }
            )
        # status == "left"（ban 后 unban 移出的人）两边都不进
    return {"muted": muted, "banned": banned}


# ==================== 10. 群消息管理 ====================


@api_router.get("/api/group/{group_id}/messages")
async def api_get_group_messages(
    group_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    q: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    await require_group_admin(request, group_id, user)
    page = max(1, page)
    page_size = min(100, max(1, page_size))

    where = "group_id = ?"
    params: list = [group_id]
    query = (q or "").strip()
    if query:
        where += " AND (text LIKE ? OR username LIKE ? OR CAST(user_id AS TEXT) LIKE ?)"
        params += [f"%{query}%", f"%{query}%", f"%{query}%"]

    async with get_db() as db:
        total_row = await db.fetchrow(
            f"SELECT COUNT(*) AS cnt FROM group_messages WHERE {where}", params
        )
        rows = await db.fetch(
            f"""
            SELECT * FROM group_messages WHERE {where}
            ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            params + [page_size, (page - 1) * page_size],
        )
    return {
        "messages": rows,
        "total": total_row["cnt"] if total_row else 0,
        "page": page,
        "page_size": page_size,
    }


# 导出群消息为 Excel：最多 20000 条（存档本身每群最多 1 万条，存满清空重存，正常到不了上限）。
# 时间按北京时间写进 Excel 日期列；支持 ?q= 搜索过滤，导出的是当前筛出来的那些。
MESSAGES_EXPORT_LIMIT = 20000


@api_router.get("/api/group/{group_id}/messages/export")
async def api_export_group_messages(
    group_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    q: str = "",
) -> StreamingResponse:
    await require_group_admin(request, group_id, user)

    where = "group_id = ?"
    params: list = [group_id]
    query = (q or "").strip()
    if query:
        where += " AND (text LIKE ? OR username LIKE ? OR CAST(user_id AS TEXT) LIKE ?)"
        params += [f"%{query}%", f"%{query}%", f"%{query}%"]

    async with get_db() as db:
        rows = await db.fetch(
            f"""
            SELECT message_id, user_id, username, text, created_at
            FROM group_messages WHERE {where}
            ORDER BY id ASC LIMIT ?
            """,
            params + [MESSAGES_EXPORT_LIMIT],
        )

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="Excel 导出组件未安装（openpyxl），请联系管理员",
        )

    shanghai = timezone(timedelta(hours=8))
    wb = Workbook()
    ws = wb.active
    ws.title = "群消息"
    ws.append(["时间（北京时间）", "消息 ID", "用户 ID", "用户名", "消息内容"])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        created = row.get("created_at")
        dt = None
        if isinstance(created, datetime):
            dt = created
        elif isinstance(created, str):
            try:
                dt = datetime.strptime(created, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                try:
                    dt = datetime.fromisoformat(created)
                except ValueError:
                    dt = None
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt = dt.astimezone(shanghai).replace(tzinfo=None)
        ws.append([
            dt,
            row.get("message_id"),
            row.get("user_id"),
            row.get("username") or "",
            (row.get("text") or "")[:32000],
        ])
    ws.column_dimensions["A"].width = 20
    ws.column_dimensions["B"].width = 14
    ws.column_dimensions["C"].width = 16
    ws.column_dimensions["D"].width = 20
    ws.column_dimensions["E"].width = 120
    ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = (
        f"group-messages-{group_id}-"
        f"{datetime.now(shanghai).strftime('%Y%m%d')}.xlsx"
    )
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@api_router.delete("/api/group/{group_id}/messages/{message_id}")
async def api_delete_group_message(
    group_id: int,
    message_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    bot = getattr(request.app.state, "bot", None)
    if bot is not None:
        try:
            await bot.delete_message(group_id, message_id)
        except Exception as exc:
            logger.warning("Telegram 撤回群消息失败 (msg=%s): %s", message_id, exc)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM group_messages WHERE group_id = ? AND message_id = ?",
            (group_id, message_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_group_message",
        f"管理员在面板撤回群消息 ID={message_id}",
    )
    return {"status": "ok", "deleted_id": message_id}


# ==================== 11. 关键词自动回复 ====================


@api_router.get("/api/group/{group_id}/keyword-replies")
async def api_get_keyword_replies(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM keyword_replies WHERE group_id = ? ORDER BY reply_id DESC",
            (group_id,),
        )
    return {"replies": rows}


@api_router.post("/api/group/{group_id}/keyword-replies")
async def api_save_keyword_reply(
    group_id: int,
    payload: KeywordReplyPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    keyword = payload.keyword.strip()
    reply_text = payload.reply_text.strip()
    if not keyword or not reply_text:
        raise HTTPException(status_code=400, detail="关键词与回复内容均不能为空")
    async with get_db() as db:
        if payload.reply_id:
            await db.execute(
                """
                UPDATE keyword_replies
                SET keyword = ?, match_type = ?, reply_text = ?, enabled = ?
                WHERE reply_id = ? AND group_id = ?
                """,
                (
                    keyword,
                    payload.match_type,
                    reply_text,
                    int(payload.enabled),
                    payload.reply_id,
                    group_id,
                ),
            )
            rid = payload.reply_id
        else:
            rid = await db.execute(
                """
                INSERT INTO keyword_replies (group_id, keyword, match_type, reply_text, enabled)
                VALUES (?, ?, ?, ?, ?)
                """,
                (group_id, keyword, payload.match_type, reply_text, int(payload.enabled)),
            )
        row = await db.fetchrow(
            "SELECT * FROM keyword_replies WHERE reply_id = ?", (rid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_keyword_reply",
        f"{'更新' if payload.reply_id else '新增'}关键词自动回复: {keyword} ({payload.match_type})",
    )
    return {"status": "ok", "reply": row}


@api_router.delete("/api/group/{group_id}/keyword-replies/{reply_id}")
async def api_delete_keyword_reply(
    group_id: int,
    reply_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM keyword_replies WHERE reply_id = ? AND group_id = ?",
            (reply_id, group_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_keyword_reply",
        f"删除关键词自动回复 ID={reply_id}",
    )
    return {"status": "ok", "deleted_id": reply_id}


# ==================== 12. 定时发送 ====================


@api_router.get("/api/group/{group_id}/scheduled")
async def api_get_scheduled(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM scheduled_messages WHERE group_id = ? ORDER BY send_time",
            (group_id,),
        )
    return {"scheduled": rows}


@api_router.post("/api/group/{group_id}/scheduled")
async def api_save_scheduled(
    group_id: int,
    payload: ScheduledPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="定时消息内容不能为空")
    hh, mm = payload.send_time.split(":")
    if int(hh) > 23 or int(mm) > 59:
        raise HTTPException(status_code=400, detail="发送时间格式无效 (应为 HH:MM)")
    async with get_db() as db:
        if payload.id:
            await db.execute(
                """
                UPDATE scheduled_messages
                SET content = ?, send_time = ?, enabled = ?, last_sent_date = NULL
                WHERE id = ? AND group_id = ?
                """,
                (content, payload.send_time, int(payload.enabled), payload.id, group_id),
            )
            sid = payload.id
        else:
            sid = await db.execute(
                """
                INSERT INTO scheduled_messages (group_id, content, send_time, enabled)
                VALUES (?, ?, ?, ?)
                """,
                (group_id, content, payload.send_time, int(payload.enabled)),
            )
        row = await db.fetchrow(
            "SELECT * FROM scheduled_messages WHERE id = ?", (sid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_scheduled",
        f"{'更新' if payload.id else '新增'}定时发送任务: 每天 {payload.send_time} (ID={sid})",
    )
    return {"status": "ok", "scheduled": row}


@api_router.delete("/api/group/{group_id}/scheduled/{sid}")
async def api_delete_scheduled(
    group_id: int,
    sid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM scheduled_messages WHERE id = ? AND group_id = ?",
            (sid, group_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_scheduled",
        f"删除定时发送任务 ID={sid}",
    )
    return {"status": "ok", "deleted_id": sid}


# ==================== 13. 强制订阅 ====================


@api_router.get("/api/group/{group_id}/force-subscribe")
async def api_get_force_subscribe(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM group_force_subscribe WHERE group_id = ?", (group_id,)
        )
    if not row:
        row = {
            "group_id": group_id,
            "enabled": 0,
            "channel": "",
            "prompt_text": "请先加入指定频道后再发言。",
        }
    return {"force_subscribe": row}


@api_router.post("/api/group/{group_id}/force-subscribe")
async def api_save_force_subscribe(
    group_id: int,
    payload: ForceSubscribePayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    channel = (payload.channel or "").strip()
    if payload.enabled and not channel:
        raise HTTPException(status_code=400, detail="开启强制订阅前请先填写频道用户名或 ID")
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO group_force_subscribe (group_id, enabled, channel, prompt_text)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                enabled = excluded.enabled,
                channel = excluded.channel,
                prompt_text = excluded.prompt_text
            """,
            (
                group_id,
                int(payload.enabled),
                channel,
                (payload.prompt_text or "").strip() or "请先加入指定频道后再发言。",
            ),
        )
        row = await db.fetchrow(
            "SELECT * FROM group_force_subscribe WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_force_subscribe",
        f"更新强制订阅: 开启={payload.enabled}, 频道={channel or '未设置'}",
    )
    return {"status": "ok", "force_subscribe": row}


# ==================== 14. 消息统计 ====================


@api_router.get("/api/group/{group_id}/stats")
async def api_get_group_stats(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    today_cst = datetime.now(timezone(timedelta(hours=8))).date()
    days = [today_cst - timedelta(days=i) for i in range(6, -1, -1)]

    async with get_db() as db:
        # v5.3：每日统计改读 group_daily_message_counts（归档清空重存不影响它）。
        daily_rows = await db.fetch(
            """
            SELECT day, message_count AS cnt
            FROM group_daily_message_counts
            WHERE group_id = ?
              AND day >= ?
            ORDER BY day
            """,
            (group_id, (today_cst - timedelta(days=6)).isoformat()),
        )
        top_rows = await db.fetch(
            """
            SELECT user_id, username, COUNT(*) AS cnt FROM group_messages
            WHERE group_id = ? GROUP BY user_id, username ORDER BY cnt DESC LIMIT 5
            """,
            (group_id,),
        )
        members_total = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM group_members WHERE group_id = ?", (group_id,)
        )
        total_msgs = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM group_messages WHERE group_id = ?", (group_id,)
        )
        deletions = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM admin_audit_logs WHERE group_id = ? "
            "AND (action_type LIKE 'violation%' "
            "OR action_type IN ('external_mention_deleted', 'delete_group_message'))",
            (group_id,),
        )
        settings_row = await db.fetchrow(
            "SELECT store_chat_data FROM group_settings WHERE group_id = ?",
            (group_id,),
        )
        verifications = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM admin_audit_logs WHERE group_id = ? AND action_type LIKE 'captcha%'",
            (group_id,),
        )

    # v5.1：成员总数改取 Telegram 实时人数；bot 不在线或调用失败时回落本地花名册
    total_members = members_total["cnt"] if members_total else 0
    bot = getattr(request.app.state, "bot", None)
    if bot is not None:
        try:
            total_members = await bot.get_chat_member_count(group_id)
        except Exception as exc:
            logger.warning(
                "获取群实时人数失败 (group=%s)，回落本地花名册: %s", group_id, exc
            )

    # PG 里 date(...) 返回 date 对象, SQLite 返回字符串; 统一成 'YYYY-MM-DD'
    # 字符串再当字典键, 否则 d.isoformat() 查不到, 每天计数全是 0。
    day_counts = {}
    for r in daily_rows:
        day_key = r["day"]
        if hasattr(day_key, "isoformat"):
            day_key = day_key.isoformat()
        day_counts[str(day_key)] = r["cnt"]
    daily = [
        {"day": d.isoformat(), "count": day_counts.get(d.isoformat(), 0)} for d in days
    ]
    return {
        "daily": daily,
        "top_senders": top_rows,
        "total_members": total_members,
        "total_messages": total_msgs["cnt"] if total_msgs else 0,
        "deletions": deletions["cnt"] if deletions else 0,
        "verifications": verifications["cnt"] if verifications else 0,
        "store_chat_data": bool(settings_row["store_chat_data"])
        if settings_row
        else False,
    }


# ==================== Batch 2: 15. 积分系统 ====================


def _default_point_settings(group_id: int) -> dict:
    return {
        "group_id": group_id,
        "alias": "积分",
        "daily_max": 0,
        "decimals": 0,
        "auto_clear_inactive": 0,
        "signin_points": 10,
        "streak_bonus_points": 5,
        "enabled": 1,
    }


@api_router.get("/api/group/{group_id}/points")
async def api_get_points(
    group_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    q: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    # 注意: user_points 与 group_members 都有 group_id, WHERE 必须加 up. 前缀
    where = "up.group_id = ?"
    params: list = [group_id]
    query = (q or "").strip()
    if query:
        where += " AND CAST(up.user_id AS TEXT) LIKE ?"
        params += [f"%{query}%"]
    async with get_db() as db:
        total_row = await db.fetchrow(
            f"SELECT COUNT(*) AS cnt FROM user_points up WHERE {where}", params
        )
        rows = await db.fetch(
            f"""
            SELECT up.*, COALESCE(gm.username, '') AS username,
                   COALESCE(gm.first_name, '') AS first_name
            FROM user_points up
            LEFT JOIN group_members gm
              ON gm.group_id = up.group_id AND gm.user_id = up.user_id
            WHERE {where}
            ORDER BY up.balance DESC, up.total_earned DESC
            LIMIT ? OFFSET ?
            """,
            params + [page_size, (page - 1) * page_size],
        )
    return {
        "points": rows,
        "total": total_row["cnt"] if total_row else 0,
        "page": page,
        "page_size": page_size,
    }


@api_router.get("/api/group/{group_id}/point-logs")
async def api_get_point_logs(
    group_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    q: str = "",
    page: int = 1,
    page_size: int = 20,
) -> dict:
    await require_group_admin(request, group_id, user)
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    where = "group_id = ?"
    params: list = [group_id]
    query = (q or "").strip()
    if query:
        where += " AND (CAST(user_id AS TEXT) LIKE ? OR reason LIKE ?)"
        params += [f"%{query}%", f"%{query}%"]
    async with get_db() as db:
        total_row = await db.fetchrow(
            f"SELECT COUNT(*) AS cnt FROM point_logs WHERE {where}", params
        )
        rows = await db.fetch(
            f"""
            SELECT * FROM point_logs WHERE {where}
            ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            params + [page_size, (page - 1) * page_size],
        )
    return {
        "logs": rows,
        "total": total_row["cnt"] if total_row else 0,
        "page": page,
        "page_size": page_size,
    }


@api_router.get("/api/group/{group_id}/point-rules")
async def api_get_point_rules(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM point_rules WHERE group_id = ? ORDER BY rule_id",
            (group_id,),
        )
    return {"rules": rows}


@api_router.post("/api/group/{group_id}/point-rules")
async def api_save_point_rule(
    group_id: int,
    payload: PointRulePayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        if payload.rule_id:
            await db.execute(
                """
                UPDATE point_rules
                SET trigger_action = ?, points = ?, chance = ?, enabled = ?
                WHERE rule_id = ? AND group_id = ?
                """,
                (
                    payload.trigger_action,
                    payload.points,
                    payload.chance,
                    int(payload.enabled),
                    payload.rule_id,
                    group_id,
                ),
            )
            rid = payload.rule_id
        else:
            rid = await db.execute(
                """
                INSERT INTO point_rules (group_id, trigger_action, points, chance, enabled)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    payload.trigger_action,
                    payload.points,
                    payload.chance,
                    int(payload.enabled),
                ),
            )
        row = await db.fetchrow(
            "SELECT * FROM point_rules WHERE rule_id = ?", (rid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_point_rule",
        f"{'更新' if payload.rule_id else '新增'}积分规则: {payload.trigger_action} +{payload.points}",
    )
    return {"status": "ok", "rule": row}


@api_router.delete("/api/group/{group_id}/point-rules/{rule_id}")
async def api_delete_point_rule(
    group_id: int,
    rule_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM point_rules WHERE rule_id = ? AND group_id = ?",
            (rule_id, group_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_point_rule",
        f"删除积分规则 ID={rule_id}",
    )
    return {"status": "ok", "deleted_id": rule_id}


@api_router.get("/api/group/{group_id}/point-settings")
async def api_get_point_settings(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM point_settings WHERE group_id = ?", (group_id,)
        )
    return {"point_settings": row or _default_point_settings(group_id)}


@api_router.post("/api/group/{group_id}/point-settings")
async def api_save_point_settings(
    group_id: int,
    payload: PointSettingsPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    alias = (payload.alias or "积分").strip() or "积分"
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO point_settings
                (group_id, alias, daily_max, decimals, auto_clear_inactive,
                 signin_points, streak_bonus_points, enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                alias = excluded.alias,
                daily_max = excluded.daily_max,
                decimals = excluded.decimals,
                auto_clear_inactive = excluded.auto_clear_inactive,
                signin_points = excluded.signin_points,
                streak_bonus_points = excluded.streak_bonus_points,
                enabled = excluded.enabled
            """,
            (
                group_id,
                alias,
                payload.daily_max,
                int(payload.decimals),
                int(payload.auto_clear_inactive),
                payload.signin_points,
                payload.streak_bonus_points,
                int(payload.enabled),
            ),
        )
        row = await db.fetchrow(
            "SELECT * FROM point_settings WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_point_settings",
        f"更新积分设置: 别名={alias}, 每日上限={payload.daily_max}, 签到奖励={payload.signin_points}",
    )
    return {"status": "ok", "point_settings": row}


@api_router.get("/api/group/{group_id}/point-redemptions")
async def api_get_point_redemptions(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM point_redemptions WHERE group_id = ? ORDER BY id DESC",
            (group_id,),
        )
    return {"redemptions": rows}


@api_router.post("/api/group/{group_id}/point-redemptions")
async def api_save_point_redemption(
    group_id: int,
    payload: PointRedemptionPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    keyword = payload.keyword.strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="兑换关键词不能为空")
    async with get_db() as db:
        if payload.id:
            await db.execute(
                """
                UPDATE point_redemptions
                SET keyword = ?, cost = ?, description = ?, enabled = ?
                WHERE id = ? AND group_id = ?
                """,
                (
                    keyword,
                    payload.cost,
                    payload.description.strip(),
                    int(payload.enabled),
                    payload.id,
                    group_id,
                ),
            )
            rid = payload.id
        else:
            rid = await db.execute(
                """
                INSERT INTO point_redemptions (group_id, keyword, cost, description, enabled)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    keyword,
                    payload.cost,
                    payload.description.strip(),
                    int(payload.enabled),
                ),
            )
        row = await db.fetchrow(
            "SELECT * FROM point_redemptions WHERE id = ?", (rid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_point_redemption",
        f"{'更新' if payload.id else '新增'}积分兑换: {keyword} (消耗 {payload.cost})",
    )
    return {"status": "ok", "redemption": row}


@api_router.delete("/api/group/{group_id}/point-redemptions/{rid}")
async def api_delete_point_redemption(
    group_id: int,
    rid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM point_redemptions WHERE id = ? AND group_id = ?",
            (rid, group_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_point_redemption",
        f"删除积分兑换 ID={rid}",
    )
    return {"status": "ok", "deleted_id": rid}


# ==================== Batch 2: 16. 抽奖与游戏 ====================


def _lottery_with_prizes(row: dict, prizes: list) -> dict:
    out = dict(row)
    out["prizes"] = prizes
    return out


@api_router.get("/api/group/{group_id}/lotteries")
async def api_get_lotteries(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM lotteries WHERE group_id = ? ORDER BY id DESC",
            (group_id,),
        )
        result = []
        for row in rows:
            prizes = await db.fetch(
                "SELECT * FROM lottery_prizes WHERE lottery_id = ? ORDER BY id",
                (row["id"],),
            )
            result.append(_lottery_with_prizes(row, prizes))
    return {"lotteries": result}


@api_router.post("/api/group/{group_id}/lotteries")
async def api_save_lottery(
    group_id: int,
    payload: LotteryPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="抽奖标题不能为空")
    keyword = (payload.keyword or "抽奖").strip() or "抽奖"
    draw_keyword = (payload.draw_keyword or "开奖").strip() or "开奖"
    async with get_db() as db:
        if payload.id:
            await db.execute(
                """
                UPDATE lotteries
                SET lottery_type = ?, title = ?, keyword = ?, draw_keyword = ?,
                    start_at = ?, end_at = ?, threshold = ?, draw_mode = ?,
                    cost_per_draw = ?, max_draws_per_user = ?, status = ?
                WHERE id = ? AND group_id = ?
                """,
                (
                    payload.lottery_type,
                    title,
                    keyword,
                    draw_keyword,
                    payload.start_at or "",
                    payload.end_at or "",
                    payload.threshold,
                    payload.draw_mode,
                    payload.cost_per_draw,
                    payload.max_draws_per_user,
                    payload.status,
                    payload.id,
                    group_id,
                ),
            )
            lid = payload.id
        else:
            lid = await db.execute(
                """
                INSERT INTO lotteries
                    (group_id, lottery_type, title, keyword, draw_keyword,
                     start_at, end_at, threshold, draw_mode,
                     cost_per_draw, max_draws_per_user, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    payload.lottery_type,
                    title,
                    keyword,
                    draw_keyword,
                    payload.start_at or "",
                    payload.end_at or "",
                    payload.threshold,
                    payload.draw_mode,
                    payload.cost_per_draw,
                    payload.max_draws_per_user,
                    payload.status,
                ),
            )
        if payload.prizes is not None:
            await db.execute(
                "DELETE FROM lottery_prizes WHERE lottery_id = ?", (lid,)
            )
            for prize in payload.prizes:
                name = prize.prize_name.strip()
                if name:
                    await db.execute(
                        """
                        INSERT INTO lottery_prizes (lottery_id, prize_name, total)
                        VALUES (?, ?, ?)
                        """,
                        (lid, name, max(1, prize.total)),
                    )
        row = await db.fetchrow("SELECT * FROM lotteries WHERE id = ?", (lid,))
        prizes = await db.fetch(
            "SELECT * FROM lottery_prizes WHERE lottery_id = ? ORDER BY id", (lid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_lottery",
        f"{'更新' if payload.id else '新增'}抽奖活动: {title} ({payload.lottery_type})",
    )
    return {"status": "ok", "lottery": _lottery_with_prizes(row, prizes)}


@api_router.delete("/api/group/{group_id}/lotteries/{lid}")
async def api_delete_lottery(
    group_id: int,
    lid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM lotteries WHERE id = ? AND group_id = ?", (lid, group_id)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_lottery",
        f"删除抽奖活动 ID={lid}",
    )
    return {"status": "ok", "deleted_id": lid}


@api_router.post("/api/group/{group_id}/lotteries/{lid}/prizes")
async def api_add_lottery_prize(
    group_id: int,
    lid: int,
    payload: LotteryPrizeItem,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    name = payload.prize_name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="奖品名称不能为空")
    async with get_db() as db:
        lottery = await db.fetchrow(
            "SELECT id FROM lotteries WHERE id = ? AND group_id = ?", (lid, group_id)
        )
        if not lottery:
            raise HTTPException(status_code=404, detail="抽奖活动不存在")
        pid = await db.execute(
            "INSERT INTO lottery_prizes (lottery_id, prize_name, total) VALUES (?, ?, ?)",
            (lid, name, max(1, payload.total)),
        )
        row = await db.fetchrow(
            "SELECT * FROM lottery_prizes WHERE id = ?", (pid,)
        )
    return {"status": "ok", "prize": row}


@api_router.delete("/api/group/{group_id}/lotteries/{lid}/prizes/{pid}")
async def api_delete_lottery_prize(
    group_id: int,
    lid: int,
    pid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM lottery_prizes WHERE id = ? AND lottery_id = ?",
            (pid, lid),
        )
    return {"status": "ok", "deleted_id": pid}


@api_router.post("/api/group/{group_id}/lotteries/{lid}/draw")
async def api_draw_lottery(
    group_id: int,
    lid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot 未在线，无法执行开奖")
    async with get_db() as db:
        lottery = await db.fetchrow(
            "SELECT * FROM lotteries WHERE id = ? AND group_id = ?", (lid, group_id)
        )
    if not lottery:
        raise HTTPException(status_code=404, detail="抽奖活动不存在")
    if lottery.get("status") == "ended":
        raise HTTPException(status_code=400, detail="该抽奖已结束")
    from app.bot.handlers.games import _draw_lottery

    notice = await _draw_lottery(bot, lottery)
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "draw_lottery",
        f"手动开奖: {lottery.get('title') or lid}",
    )
    return {"status": "ok", "notice": notice}


@api_router.get("/api/group/{group_id}/lotteries/{lid}/entries")
async def api_get_lottery_entries(
    group_id: int,
    lid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        entries = await db.fetch(
            "SELECT * FROM lottery_entries WHERE lottery_id = ? ORDER BY id DESC LIMIT 100",
            (lid,),
        )
        draws = await db.fetch(
            "SELECT * FROM lottery_draws WHERE lottery_id = ? ORDER BY id DESC LIMIT 100",
            (lid,),
        )
    return {"entries": entries, "draws": draws}


@api_router.get("/api/group/{group_id}/guesses")
async def api_get_guesses(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM guesses WHERE group_id = ? ORDER BY id DESC", (group_id,)
        )
        result = []
        for row in rows:
            options = await db.fetch(
                "SELECT * FROM guess_options WHERE guess_id = ? ORDER BY id",
                (row["id"],),
            )
            bet_count = await db.fetchrow(
                "SELECT COUNT(*) AS cnt FROM guess_bets WHERE guess_id = ?",
                (row["id"],),
            )
            out = dict(row)
            out["options"] = options
            out["bet_count"] = bet_count["cnt"] if bet_count else 0
            result.append(out)
    return {"guesses": result}


@api_router.post("/api/group/{group_id}/guesses")
async def api_save_guess(
    group_id: int,
    payload: GuessPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    title = payload.title.strip()
    question = payload.question.strip()
    if not title or not question:
        raise HTTPException(status_code=400, detail="竞猜标题与问题均不能为空")
    if payload.id is None and not payload.options:
        raise HTTPException(status_code=400, detail="新建竞猜至少需要一个选项")
    async with get_db() as db:
        if payload.id:
            await db.execute(
                """
                UPDATE guesses
                SET title = ?, question = ?, cost_per_bet = ?, odds_mode = ?,
                    prize_pool = ?, prize_amount = ?
                WHERE id = ? AND group_id = ?
                """,
                (
                    title,
                    question,
                    payload.cost_per_bet,
                    payload.odds_mode,
                    payload.prize_pool,
                    payload.prize_amount,
                    payload.id,
                    group_id,
                ),
            )
            gid = payload.id
        else:
            gid = await db.execute(
                """
                INSERT INTO guesses
                    (group_id, title, question, cost_per_bet, odds_mode, prize_pool, prize_amount)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    title,
                    question,
                    payload.cost_per_bet,
                    payload.odds_mode,
                    payload.prize_pool,
                    payload.prize_amount,
                ),
            )
        if payload.options is not None:
            await db.execute(
                "DELETE FROM guess_options WHERE guess_id = ?", (gid,)
            )
            for opt in payload.options:
                text = opt.option_text.strip()
                if text:
                    await db.execute(
                        "INSERT INTO guess_options (guess_id, option_text, odds) VALUES (?, ?, ?)",
                        (gid, text, opt.odds),
                    )
        row = await db.fetchrow("SELECT * FROM guesses WHERE id = ?", (gid,))
        options = await db.fetch(
            "SELECT * FROM guess_options WHERE guess_id = ? ORDER BY id", (gid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_guess",
        f"{'更新' if payload.id else '新增'}积分竞猜: {title}",
    )
    out = dict(row)
    out["options"] = options
    return {"status": "ok", "guess": out}


@api_router.post("/api/group/{group_id}/guesses/{gid}/post")
async def api_post_guess(
    group_id: int,
    gid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot 未在线，无法发布竞猜")
    async with get_db() as db:
        guess = await db.fetchrow(
            "SELECT * FROM guesses WHERE id = ? AND group_id = ?", (gid, group_id)
        )
    if not guess:
        raise HTTPException(status_code=404, detail="竞猜不存在")
    if guess.get("status") != "active":
        raise HTTPException(status_code=400, detail="该竞猜已结束，无法发布")
    from app.bot.handlers.games import post_guess_message

    message_id = await post_guess_message(bot, group_id, guess)
    if message_id is None:
        raise HTTPException(status_code=502, detail="发布竞猜失败（请先添加选项）")
    return {"status": "ok", "posted_message_id": message_id}


@api_router.post("/api/group/{group_id}/guesses/{gid}/close")
async def api_close_guess(
    group_id: int,
    gid: int,
    payload: GuessClosePayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    bot = getattr(request.app.state, "bot", None)
    if bot is None:
        raise HTTPException(status_code=503, detail="Bot 未在线，无法结算竞猜")
    async with get_db() as db:
        guess = await db.fetchrow(
            "SELECT * FROM guesses WHERE id = ? AND group_id = ?", (gid, group_id)
        )
    if not guess:
        raise HTTPException(status_code=404, detail="竞猜不存在")
    from app.bot.handlers.games import close_guess_and_payout

    notice = await close_guess_and_payout(bot, gid, payload.winning_option_id)
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "close_guess",
        f"结算竞猜 ID={gid}，中奖选项 ID={payload.winning_option_id}",
    )
    return {"status": "ok", "notice": notice}


@api_router.delete("/api/group/{group_id}/guesses/{gid}")
async def api_delete_guess(
    group_id: int,
    gid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM guesses WHERE id = ? AND group_id = ?", (gid, group_id)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_guess",
        f"删除积分竞猜 ID={gid}",
    )
    return {"status": "ok", "deleted_id": gid}


@api_router.get("/api/group/{group_id}/guesses/{gid}/bets")
async def api_get_guess_bets(
    group_id: int,
    gid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM guess_bets WHERE guess_id = ? ORDER BY id DESC LIMIT 100",
            (gid,),
        )
    return {"bets": rows}


@api_router.get("/api/group/{group_id}/dice-settings")
async def api_get_dice_settings(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM dice_settings WHERE group_id = ?", (group_id,)
        )
    if not row:
        row = {
            "group_id": group_id,
            "enabled": 0,
            "cost_per_round": 10,
            "payout_multiplier": 2.0,
            "house_cut_percent": 0,
        }
    return {"dice_settings": row}


@api_router.post("/api/group/{group_id}/dice-settings")
async def api_save_dice_settings(
    group_id: int,
    payload: DiceSettingsPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO dice_settings
                (group_id, enabled, cost_per_round, payout_multiplier, house_cut_percent)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                enabled = excluded.enabled,
                cost_per_round = excluded.cost_per_round,
                payout_multiplier = excluded.payout_multiplier,
                house_cut_percent = excluded.house_cut_percent
            """,
            (
                group_id,
                int(payload.enabled),
                payload.cost_per_round,
                payload.payout_multiplier,
                payload.house_cut_percent,
            ),
        )
        row = await db.fetchrow(
            "SELECT * FROM dice_settings WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_dice_settings",
        f"更新骰子游戏: 开启={payload.enabled}, 每局消耗={payload.cost_per_round}, 赔付倍数={payload.payout_multiplier}",
    )
    return {"status": "ok", "dice_settings": row}


@api_router.get("/api/group/{group_id}/dice-records")
async def api_get_dice_records(
    group_id: int,
    request: Request,
    user: dict = Depends(get_current_user),
    page: int = 1,
    page_size: int = 20,
) -> dict:
    await require_group_admin(request, group_id, user)
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    async with get_db() as db:
        total_row = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM dice_records WHERE group_id = ?", (group_id,)
        )
        rows = await db.fetch(
            """
            SELECT * FROM dice_records WHERE group_id = ?
            ORDER BY id DESC LIMIT ? OFFSET ?
            """,
            (group_id, page_size, (page - 1) * page_size),
        )
    return {
        "records": rows,
        "total": total_row["cnt"] if total_row else 0,
        "page": page,
        "page_size": page_size,
    }


# ==================== Batch 2: 17. 轮播广告 ====================


@api_router.get("/api/group/{group_id}/rotating-ads")
async def api_get_rotating_ads(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        ads = await db.fetch(
            "SELECT * FROM rotating_ads WHERE group_id = ? ORDER BY id",
            (group_id,),
        )
        cfg = await db.fetchrow(
            "SELECT * FROM rotating_ads_settings WHERE group_id = ?", (group_id,)
        )
    if not cfg:
        cfg = {
            "group_id": group_id,
            "enabled": 0,
            "interval_minutes": 60,
            "display_seconds": 0,
        }
    return {"ads": ads, "settings": cfg}


@api_router.post("/api/group/{group_id}/rotating-ads")
async def api_save_rotating_ad(
    group_id: int,
    payload: RotatingAdPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    if not (payload.image_url or "").strip() and not (payload.text or "").strip():
        raise HTTPException(status_code=400, detail="广告至少需要图片或文案")
    async with get_db() as db:
        if payload.id:
            await db.execute(
                """
                UPDATE rotating_ads
                SET image_url = ?, link_url = ?, text = ?, enabled = ?
                WHERE id = ? AND group_id = ?
                """,
                (
                    payload.image_url.strip(),
                    payload.link_url.strip(),
                    payload.text.strip(),
                    int(payload.enabled),
                    payload.id,
                    group_id,
                ),
            )
            aid = payload.id
        else:
            aid = await db.execute(
                """
                INSERT INTO rotating_ads (group_id, image_url, link_url, text, enabled)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    group_id,
                    payload.image_url.strip(),
                    payload.link_url.strip(),
                    payload.text.strip(),
                    int(payload.enabled),
                ),
            )
        row = await db.fetchrow(
            "SELECT * FROM rotating_ads WHERE id = ?", (aid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_rotating_ad",
        f"{'更新' if payload.id else '新增'}轮播广告 ID={aid}",
    )
    return {"status": "ok", "ad": row}


@api_router.delete("/api/group/{group_id}/rotating-ads/{aid}")
async def api_delete_rotating_ad(
    group_id: int,
    aid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM rotating_ads WHERE id = ? AND group_id = ?", (aid, group_id)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_rotating_ad",
        f"删除轮播广告 ID={aid}",
    )
    return {"status": "ok", "deleted_id": aid}


@api_router.post("/api/group/{group_id}/rotating-ads-settings")
async def api_save_rotating_ads_settings(
    group_id: int,
    payload: RotatingAdsSettingsPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO rotating_ads_settings (group_id, enabled, interval_minutes, display_seconds)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                enabled = excluded.enabled,
                interval_minutes = excluded.interval_minutes,
                display_seconds = excluded.display_seconds
            """,
            (
                group_id,
                int(payload.enabled),
                payload.interval_minutes,
                payload.display_seconds,
            ),
        )
        row = await db.fetchrow(
            "SELECT * FROM rotating_ads_settings WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_rotating_ads_settings",
        f"更新轮播广告设置: 开启={payload.enabled}, 间隔={payload.interval_minutes}分钟",
    )
    return {"status": "ok", "settings": row}


# ==================== Batch 2: 18. 邀请活动 ====================


@api_router.get("/api/group/{group_id}/invites")
async def api_get_invites(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        leaderboard = await db.fetch(
            """
            SELECT inviter_id, COUNT(*) AS cnt FROM invites
            WHERE group_id = ? AND inviter_id IS NOT NULL
            GROUP BY inviter_id ORDER BY cnt DESC LIMIT 50
            """,
            (group_id,),
        )
        total = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM invites WHERE group_id = ?", (group_id,)
        )
        recent = await db.fetch(
            """
            SELECT * FROM invites WHERE group_id = ?
            ORDER BY id DESC LIMIT 50
            """,
            (group_id,),
        )
    return {
        "leaderboard": leaderboard,
        "total": total["cnt"] if total else 0,
        "recent": recent,
    }


@api_router.post("/api/group/{group_id}/invites/clear")
async def api_clear_invites(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM invites WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "clear_invites",
        "清空邀请活动数据",
    )
    return {"status": "ok", "cleared": True}


# ==================== Batch 2: 19. 定时关群 / 话术关群 ====================


@api_router.get("/api/group/{group_id}/scheduled-lockdowns")
async def api_get_scheduled_lockdowns(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM scheduled_lockdowns WHERE group_id = ? ORDER BY start_time",
            (group_id,),
        )
    return {"lockdowns": rows}


@api_router.post("/api/group/{group_id}/scheduled-lockdowns")
async def api_save_scheduled_lockdown(
    group_id: int,
    payload: ScheduledLockdownPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    for t in (payload.start_time, payload.end_time):
        hh, mm = t.split(":")
        if int(hh) > 23 or int(mm) > 59:
            raise HTTPException(status_code=400, detail="时间格式无效 (应为 HH:MM)")
    if payload.start_time == payload.end_time:
        raise HTTPException(
            status_code=400, detail="开始时间不能等于结束时间 (否则该规则永远不触发)"
        )
    async with get_db() as db:
        if payload.id:
            await db.execute(
                """
                UPDATE scheduled_lockdowns
                SET start_time = ?, end_time = ?, enabled = ?
                WHERE id = ? AND group_id = ?
                """,
                (
                    payload.start_time,
                    payload.end_time,
                    int(payload.enabled),
                    payload.id,
                    group_id,
                ),
            )
            lid = payload.id
        else:
            lid = await db.execute(
                """
                INSERT INTO scheduled_lockdowns (group_id, start_time, end_time, enabled)
                VALUES (?, ?, ?, ?)
                """,
                (group_id, payload.start_time, payload.end_time, int(payload.enabled)),
            )
        row = await db.fetchrow(
            "SELECT * FROM scheduled_lockdowns WHERE id = ?", (lid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_scheduled_lockdown",
        f"{'更新' if payload.id else '新增'}定时关群: {payload.start_time}-{payload.end_time}",
    )
    return {"status": "ok", "lockdown": row}


@api_router.delete("/api/group/{group_id}/scheduled-lockdowns/{lid}")
async def api_delete_scheduled_lockdown(
    group_id: int,
    lid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM scheduled_lockdowns WHERE id = ? AND group_id = ?",
            (lid, group_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_scheduled_lockdown",
        f"删除定时关群 ID={lid}",
    )
    return {"status": "ok", "deleted_id": lid}


@api_router.get("/api/group/{group_id}/lockdown-keywords")
async def api_get_lockdown_keywords(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM lockdown_keywords WHERE group_id = ? ORDER BY id DESC",
            (group_id,),
        )
    return {"keywords": rows}


@api_router.post("/api/group/{group_id}/lockdown-keywords")
async def api_save_lockdown_keyword(
    group_id: int,
    payload: LockdownKeywordPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    keyword = payload.keyword.strip()
    if not keyword:
        raise HTTPException(status_code=400, detail="关群关键词不能为空")
    async with get_db() as db:
        if payload.id:
            await db.execute(
                """
                UPDATE lockdown_keywords
                SET keyword = ?, lock_minutes = ?, enabled = ?, allow_admin_trigger = ?
                WHERE id = ? AND group_id = ?
                """,
                (
                    keyword,
                    payload.lock_minutes,
                    int(payload.enabled),
                    int(payload.allow_admin_trigger),
                    payload.id,
                    group_id,
                ),
            )
            kid = payload.id
        else:
            kid = await db.execute(
                """
                INSERT INTO lockdown_keywords (group_id, keyword, lock_minutes, enabled, allow_admin_trigger)
                VALUES (?, ?, ?, ?, ?)
                """,
                (group_id, keyword, payload.lock_minutes, int(payload.enabled), int(payload.allow_admin_trigger)),
            )
        row = await db.fetchrow(
            "SELECT * FROM lockdown_keywords WHERE id = ?", (kid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_lockdown_keyword",
        f"{'更新' if payload.id else '新增'}话术关群关键词: {keyword} (锁 {payload.lock_minutes} 分钟)",
    )
    return {"status": "ok", "keyword": row}


@api_router.delete("/api/group/{group_id}/lockdown-keywords/{kid}")
async def api_delete_lockdown_keyword(
    group_id: int,
    kid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM lockdown_keywords WHERE id = ? AND group_id = ?",
            (kid, group_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_lockdown_keyword",
        f"删除话术关群关键词 ID={kid}",
    )
    return {"status": "ok", "deleted_id": kid}


# ==================== Batch 2: 20. 退群拉黑 / 改名监控 / 底部按钮 / 其他设置 ====================


def _default_toggle_row(group_id: int) -> dict:
    return {"group_id": group_id, "enabled": 0}


@api_router.get("/api/group/{group_id}/leave-ban")
async def api_get_leave_ban(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM group_leave_ban WHERE group_id = ?", (group_id,)
        )
    return {"leave_ban": row or _default_toggle_row(group_id)}


@api_router.post("/api/group/{group_id}/leave-ban")
async def api_save_leave_ban(
    group_id: int,
    payload: TogglePayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO group_leave_ban (group_id, enabled) VALUES (?, ?)
            ON CONFLICT(group_id) DO UPDATE SET enabled = excluded.enabled
            """,
            (group_id, int(payload.enabled)),
        )
        row = await db.fetchrow(
            "SELECT * FROM group_leave_ban WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_leave_ban",
        f"更新退群拉黑: 开启={payload.enabled}",
    )
    return {"status": "ok", "leave_ban": row}


@api_router.get("/api/group/{group_id}/rename-watch")
async def api_get_rename_watch(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM group_rename_watch WHERE group_id = ?", (group_id,)
        )
    return {"rename_watch": row or _default_toggle_row(group_id)}


@api_router.post("/api/group/{group_id}/rename-watch")
async def api_save_rename_watch(
    group_id: int,
    payload: TogglePayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO group_rename_watch (group_id, enabled) VALUES (?, ?)
            ON CONFLICT(group_id) DO UPDATE SET enabled = excluded.enabled
            """,
            (group_id, int(payload.enabled)),
        )
        row = await db.fetchrow(
            "SELECT * FROM group_rename_watch WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_rename_watch",
        f"更新改名监控: 开启={payload.enabled}",
    )
    return {"status": "ok", "rename_watch": row}


@api_router.get("/api/group/{group_id}/bottom-buttons")
async def api_get_bottom_buttons(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT * FROM bottom_buttons WHERE group_id = ? ORDER BY id",
            (group_id,),
        )
    return {"buttons": rows}


@api_router.post("/api/group/{group_id}/bottom-buttons")
async def api_save_bottom_button(
    group_id: int,
    payload: BottomButtonPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    text = payload.button_text.strip()
    reply = payload.reply_text.strip()
    if not text or not reply:
        raise HTTPException(status_code=400, detail="按钮文字与回复内容均不能为空")
    async with get_db() as db:
        if payload.id:
            await db.execute(
                """
                UPDATE bottom_buttons
                SET button_text = ?, reply_text = ?, enabled = ?
                WHERE id = ? AND group_id = ?
                """,
                (text, reply, int(payload.enabled), payload.id, group_id),
            )
            bid = payload.id
        else:
            bid = await db.execute(
                """
                INSERT INTO bottom_buttons (group_id, button_text, reply_text, enabled)
                VALUES (?, ?, ?, ?)
                """,
                (group_id, text, reply, int(payload.enabled)),
            )
        row = await db.fetchrow(
            "SELECT * FROM bottom_buttons WHERE id = ?", (bid,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "save_bottom_button",
        f"{'更新' if payload.id else '新增'}底部按钮: {text}",
    )
    return {"status": "ok", "button": row}


@api_router.delete("/api/group/{group_id}/bottom-buttons/{bid}")
async def api_delete_bottom_button(
    group_id: int,
    bid: int,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        await db.execute(
            "DELETE FROM bottom_buttons WHERE id = ? AND group_id = ?",
            (bid, group_id),
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "delete_bottom_button",
        f"删除底部按钮 ID={bid}",
    )
    return {"status": "ok", "deleted_id": bid}


@api_router.get("/api/group/{group_id}/misc-settings")
async def api_get_misc_settings(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT * FROM group_misc_settings WHERE group_id = ?", (group_id,)
        )
    if not row:
        row = {
            "group_id": group_id,
            "auto_delete_join": 1,
            "auto_delete_leave": 1,
            "auto_delete_pinned_notice": 1,
            "auto_delete_promotion": 0,
            "cancel_channel_pin": 0,
            "calculator": 0,
            "auto_check_u": 0,
        }
    return {"misc_settings": row}


@api_router.post("/api/group/{group_id}/misc-settings")
async def api_save_misc_settings(
    group_id: int,
    payload: MiscSettingsPayload,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    await require_group_admin(request, group_id, user)
    await ensure_group_initialized(group_id)
    async with get_db() as db:
        await db.execute(
            """
            INSERT INTO group_misc_settings
                (group_id, auto_delete_join, auto_delete_leave, auto_delete_pinned_notice,
                 auto_delete_promotion, cancel_channel_pin, calculator, auto_check_u)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                auto_delete_join = excluded.auto_delete_join,
                auto_delete_leave = excluded.auto_delete_leave,
                auto_delete_pinned_notice = excluded.auto_delete_pinned_notice,
                auto_delete_promotion = excluded.auto_delete_promotion,
                cancel_channel_pin = excluded.cancel_channel_pin,
                calculator = excluded.calculator,
                auto_check_u = excluded.auto_check_u
            """,
            (
                group_id,
                int(payload.auto_delete_join),
                int(payload.auto_delete_leave),
                int(payload.auto_delete_pinned_notice),
                int(payload.auto_delete_promotion),
                int(payload.cancel_channel_pin),
                int(payload.calculator),
                int(payload.auto_check_u),
            ),
        )
        row = await db.fetchrow(
            "SELECT * FROM group_misc_settings WHERE group_id = ?", (group_id,)
        )
    await record_audit_log(
        group_id,
        int(user["id"]),
        user.get("first_name") or "Admin",
        "update_misc_settings",
        "更新其他设置 (自动删除服务消息 / 计算器 / 自动查U)",
    )
    return {"status": "ok", "misc_settings": row}


# ==================== Batch 2: 21. 数据看板 (今日计数) ====================


@api_router.get("/api/group/{group_id}/dashboard")
async def api_get_dashboard(
    group_id: int, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await require_group_admin(request, group_id, user)
    async with get_db() as db:
        today = await db.fetchrow(
            """
            SELECT COUNT(*) AS cnt FROM group_messages
            WHERE group_id = ? AND date(created_at, '+8 hours') = date('now', '+8 hours')
            """,
            (group_id,),
        )
        joins = await db.fetchrow(
            """
            SELECT COUNT(*) AS cnt FROM group_members
            WHERE group_id = ? AND date(joined_at, '+8 hours') = date('now', '+8 hours')
            """,
            (group_id,),
        )
        # v5.7：昨日进群（昨天 CST 那一天）与 7 天进群（今天起往前 7 天，含今天）；
        # 与 joins_today 同源（group_members.joined_at 的 CST 日期），SQLite 方言
        # 写法，PG 翻译层已支持 date('now', '+8 hours', '-N days') 形状。
        joins_yesterday = await db.fetchrow(
            """
            SELECT COUNT(*) AS cnt FROM group_members
            WHERE group_id = ? AND date(joined_at, '+8 hours') = date('now', '+8 hours', '-1 day')
            """,
            (group_id,),
        )
        joins_7d = await db.fetchrow(
            """
            SELECT COUNT(*) AS cnt FROM group_members
            WHERE group_id = ? AND date(joined_at, '+8 hours') >= date('now', '+8 hours', '-6 days')
            """,
            (group_id,),
        )
        leaves = await db.fetchrow(
            """
            SELECT COUNT(*) AS cnt FROM admin_audit_logs
            WHERE group_id = ? AND action_type = 'member_leave'
              AND date(created_at, '+8 hours') = date('now', '+8 hours')
            """,
            (group_id,),
        )
        kicks = await db.fetchrow(
            """
            SELECT COUNT(*) AS cnt FROM admin_audit_logs
            WHERE group_id = ? AND action_type IN ('member_kick', 'member_ban',
              'captcha_timeout_kick', 'captcha_timeout_ban', 'raid_kick',
              'violation_kick', 'violation_ban')
              AND date(created_at, '+8 hours') = date('now', '+8 hours')
            """,
            (group_id,),
        )
        signins = await db.fetchrow(
            """
            SELECT COUNT(*) AS cnt FROM point_logs
            WHERE group_id = ? AND reason LIKE '签到%'
              AND date(created_at, '+8 hours') = date('now', '+8 hours')
            """,
            (group_id,),
        )
        verifications = await db.fetchrow(
            """
            SELECT COUNT(*) AS cnt FROM admin_audit_logs
            WHERE group_id = ? AND action_type LIKE 'captcha%'
              AND date(created_at, '+8 hours') = date('now', '+8 hours')
            """,
            (group_id,),
        )
    return {
        "messages_today": today["cnt"] if today else 0,
        "joins_today": joins["cnt"] if joins else 0,
        "joins_yesterday": joins_yesterday["cnt"] if joins_yesterday else 0,
        "joins_7d": joins_7d["cnt"] if joins_7d else 0,
        "leaves_today": leaves["cnt"] if leaves else 0,
        "kicks_today": kicks["cnt"] if kicks else 0,
        "signins_today": signins["cnt"] if signins else 0,
        "verifications_today": verifications["cnt"] if verifications else 0,
    }

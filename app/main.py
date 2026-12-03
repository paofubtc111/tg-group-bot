import asyncio
import contextlib
import logging
import os
from typing import Optional

import uvicorn
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from app.api.routes import api_router
from app.bot.handlers import setup_bot_routers
from app.bot.handlers.captcha import recover_pending_verifications
from app.bot.handlers.moderation import (
    apply_bot_menu_button_from_db,
    migrate_legacy_start_button,
    register_bot_commands,
)
from app.bot.handlers.ai_news import ai_news_loop, ensure_global_ollama_seed
from app.bot.handlers.invite_link import backfill_missing_invite_links
from app.bot.handlers.group_features import scheduled_sender_loop
from app.bot.middlewares.group_tracker import GroupTrackerMiddleware
from app.config import settings
from app.database.db import close_db, init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("tg-group-bot")


def create_bot_and_dispatcher() -> tuple[Optional[Bot], Dispatcher]:
    dp = Dispatcher()
    dp.update.outer_middleware(GroupTrackerMiddleware())
    dp.include_router(setup_bot_routers())

    if not settings.BOT_TOKEN or ":" not in settings.BOT_TOKEN:
        logger.warning(
            "未检测到合法的 BOT_TOKEN，将以仅 WebApp 面板预览模式启动（不连接 Telegram Polling）。"
        )
        return None, dp

    bot = Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    return bot, dp


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    # v4.8：全局隧道地址为空时，从默认群（拥抱A i）那行一次性播种。
    await ensure_global_ollama_seed()
    # v4.7：启动时一次性迁移 pao 旧菜单里的「/start」按钮（形状不符则不动）
    await migrate_legacy_start_button()
    bot, dp = create_bot_and_dispatcher()
    app.state.bot = bot
    app.state.dp = dp

    polling_task: Optional[asyncio.Task] = None
    scheduler_task: Optional[asyncio.Task] = None
    ai_news_task: Optional[asyncio.Task] = None
    invite_backfill_task: Optional[asyncio.Task] = None
    if bot is not None:
        try:
            await recover_pending_verifications(bot)
            # v4.7：左下角菜单按钮按库里配置设置 + 注册 /start 与 /menu 命令列表
            await apply_bot_menu_button_from_db(bot)
            await register_bot_commands(bot)
        except Exception as exc:
            logger.warning("初始化 Bot 菜单或恢复待验证任务异常: %s", exc)

        polling_task = asyncio.create_task(
            dp.start_polling(
                bot,
                allowed_updates=dp.resolve_used_update_types(),
                handle_signals=False,
            )
        )
        logger.info("aiogram v3 Bot Polling 协程已启动")

        # 定时发送后台任务 (仅 Bot 在线时启动, 预览模式跳过)
        scheduler_task = asyncio.create_task(scheduled_sender_loop(bot))

        # 改名监控只保留发言即时检查（GroupTrackerMiddleware 里在更新档案前
        # 调 check_rename_watch_with_bot）；定时巡查已按 pao 2026-11-16 要求
        # 关闭，不再启动 rename_watch_loop（函数保留在 group_features.py，
        # 想恢复时在这里重新 create_task 即可）。

        # AI 新闻后台任务：RSS 拉取 + 突发快讯 + 每日早报 (仅 Bot 在线时启动)
        ai_news_task = asyncio.create_task(ai_news_loop(bot))

        # v4.8：启动时后台回填各群邀请链接（不阻塞启动；已有链接/非管理员的群跳过）
        invite_backfill_task = asyncio.create_task(backfill_missing_invite_links(bot))

    try:
        yield
    finally:
        if invite_backfill_task and not invite_backfill_task.done():
            invite_backfill_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await invite_backfill_task
        if ai_news_task and not ai_news_task.done():
            ai_news_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ai_news_task
        if scheduler_task and not scheduler_task.done():
            scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scheduler_task
        if polling_task and not polling_task.done():
            polling_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await polling_task
        if bot is not None:
            await bot.session.close()
        await close_db()
        logger.info("系统资源已安全释放")


def create_app() -> FastAPI:
    app = FastAPI(
        title="Telegram 群管与本地大模型交互 Bot 控制面板 API",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # v5.9：面板图标图片静态目录。ICONS_DIR 容器里是 /app/data/icons，
    # 随 ./data:/app/data 挂载卷持久化；目录不存在时先建出来再挂
    # （StaticFiles 要求目录已存在）。
    os.makedirs(settings.ICONS_DIR, exist_ok=True)
    app.mount("/static/icons",
              StaticFiles(directory=settings.ICONS_DIR, html=False),
              name="panel-icons")
    # v5.11：群头像静态目录。GROUP_PHOTOS_DIR 容器里是 /app/data/group-photos，
    # 随 ./data:/app/data 挂载卷持久化；目录不存在时先建出来再挂。
    os.makedirs(settings.GROUP_PHOTOS_DIR, exist_ok=True)
    app.mount("/static/group-photos",
              StaticFiles(directory=settings.GROUP_PHOTOS_DIR, html=False),
              name="group-photos")
    app.include_router(api_router)
    return app


app = create_app()


if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=settings.WEBAPP_PORT,
        reload=False,
    )

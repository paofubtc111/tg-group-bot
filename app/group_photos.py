# -*- coding: utf-8 -*-
"""群头像抓取与托管（v5.11）。

bot 用 Telegram getChat 拿每个已登记群的 chat.photo（取 big），再用
getFile + download_file 把图片下载下来，存在挂载卷里的持久目录
（GROUP_PHOTOS_DIR，容器里 /app/data/group-photos，随 data 卷持久化），
由 /static/group-photos 对外提供访问，群列表接口里以 photo_url 返回。

token 只在服务端用（aiogram Bot 的会话里），绝不出现在返回给
浏览器的 URL 里；URL 里只有群 id 和扩展名。

缓存：state 文件 group_photos.json 记 {group_id: {file_id, filename}}，
file_id 没变就跳过下载；群撤掉头像时删文件、清记录；单个群失败
（没头像、接口报错、超时）只记日志，不阻塞其他群。
"""
import asyncio
import json
import logging
import os
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from app.config import settings

logger = logging.getLogger(__name__)

# 单个群一次抓取的上限（get_chat / get_file / 下载各一次）。
_PHOTO_TIMEOUT_SECONDS = 10.0
# Telegram 群头像是 JPEG；只认这几种扩展名，其余一律按 .jpg 存。
_PHOTO_EXTS = ("jpg", "jpeg", "png")

# 刷新只做状态文件的读-改-写互斥；网络 I/O 不持锁，可并发抓多个群。
_refresh_lock = asyncio.Lock()


def _photos_dir() -> Path:
    d = Path(settings.GROUP_PHOTOS_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path() -> Path:
    return _photos_dir() / "group_photos.json"


def _load_state() -> Dict[str, dict]:
    try:
        with open(_state_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError, OSError):
        return {}


def _save_state(state: Dict[str, dict]) -> None:
    path = _state_path()
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, path)


def _remove_file(filename: str) -> None:
    if not filename:
        return
    try:
        (_photos_dir() / filename).unlink(missing_ok=True)
    except OSError:
        pass


def _photo_filename(group_id: int, file_path: str) -> str:
    """文件名只用群 id + 扩展名，不用 Telegram 返回的任何用户内容。"""
    ext = ""
    if file_path:
        _, dot, suffix = file_path.rpartition(".")
        if dot and suffix.lower() in _PHOTO_EXTS:
            ext = "." + suffix.lower()
    return f"{group_id}{ext or '.jpg'}"


def get_group_photo_url(group_id: int) -> Optional[str]:
    """返回某群头像的公网 URL；没头像或文件不在就返回 None。"""
    entry = _load_state().get(str(group_id))
    if not entry:
        return None
    filename = entry.get("filename", "")
    if not filename or not (_photos_dir() / filename).is_file():
        return None
    return f"{settings.WEBAPP_BASE_URL}/static/group-photos/{filename}"


async def refresh_group_photo(bot, group_id: int) -> dict:
    """刷新单个群的头像。

    返回 {"status": ...}，status 取值：
    downloaded（新下载）、cached（file_id 没变，跳过下载）、
    no_photo（群没设头像，旧文件与记录已清）、error（接口报错/超时）。
    """
    try:
        chat = await asyncio.wait_for(
            bot.get_chat(group_id), timeout=_PHOTO_TIMEOUT_SECONDS
        )
    except Exception as exc:
        logger.warning("群 %s 拉取头像失败（get_chat）: %s", group_id, exc)
        return {"status": "error", "error": str(exc)}
    photo = getattr(chat, "photo", None)
    if photo is None:
        async with _refresh_lock:
            state = _load_state()
            entry = state.pop(str(group_id), None)
            if entry:
                _save_state(state)
                _remove_file(entry.get("filename", ""))
        return {"status": "no_photo"}
    file_id = getattr(photo, "big_file_id", None) or getattr(
        photo, "small_file_id", None
    )
    if not file_id:
        return {"status": "no_photo"}

    entry = _load_state().get(str(group_id)) or {}
    if entry.get("file_id") == file_id:
        filename = entry.get("filename", "")
        if filename and (_photos_dir() / filename).is_file():
            return {"status": "cached", "url": get_group_photo_url(group_id)}

    try:
        tg_file = await asyncio.wait_for(
            bot.get_file(file_id), timeout=_PHOTO_TIMEOUT_SECONDS
        )
        filename = _photo_filename(group_id, getattr(tg_file, "file_path", "") or "")
        tmp_path = _photos_dir() / f".{group_id}.{uuid.uuid4().hex}.tmp"
        await asyncio.wait_for(
            bot.download_file(getattr(tg_file, "file_path", ""), tmp_path),
            timeout=_PHOTO_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning("群 %s 下载头像失败: %s", group_id, exc)
        try:
            tmp_path.unlink(missing_ok=True)
        except (NameError, OSError):
            pass
        return {"status": "error", "error": str(exc)}

    async with _refresh_lock:
        state = _load_state()
        cur = state.get(str(group_id)) or {}
        if cur.get("file_id") == file_id:
            # 并发刷新里另一路已更新过：这份下载作废，沿用已有的。
            filename_cur = cur.get("filename", "")
            if filename_cur and (_photos_dir() / filename_cur).is_file():
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return {"status": "cached", "url": get_group_photo_url(group_id)}
        final_path = _photos_dir() / filename
        os.replace(tmp_path, final_path)
        old_filename = cur.get("filename", "")
        if old_filename and old_filename != filename:
            _remove_file(old_filename)
        state[str(group_id)] = {"file_id": file_id, "filename": filename}
        _save_state(state)
    return {"status": "downloaded", "url": get_group_photo_url(group_id)}


async def refresh_all_group_photos(bot, group_ids: List[int]) -> Dict[str, dict]:
    """并发刷新多个群的头像；单个群失败不影响其他群。"""
    results: Dict[str, dict] = {}

    async def _one(gid: int) -> None:
        try:
            results[str(gid)] = await refresh_group_photo(bot, int(gid))
        except Exception as exc:  # 兜底：绝不让一个群拖垮整批
            logger.warning("群 %s 刷新头像异常: %s", gid, exc)
            results[str(gid)] = {"status": "error", "error": str(exc)}

    await asyncio.gather(*[_one(gid) for gid in group_ids])
    return results

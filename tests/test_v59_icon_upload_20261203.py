# -*- coding: utf-8 -*-
"""面板图标图片上传接口（v5.9）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v59_icon_upload_20261203.py

覆盖：
1. 合法小 PNG 上传成功 200，返回的 url 以
   https://zeustg.xyz/static/icons/ 开头、以 .png 结尾；随后 GET 该 url
   拿到同一份图片字节（Content-Type image/png）。
2. 同一文件再传一次得到同一 URL（文件名 = 内容 SHA-256，去重）；
   用户传的恶意文件名（../../etc/passwd）不会出现在 URL 里。
3. JPEG/GIF/WebP 按魔数识别通过，各返回对应扩展名。
4. 超大文件（2MB+1 字节）413；.txt 文本 400；扩展名是 .png 但内容
   是文本的假图 400；空文件 400。
5. 鉴权与 POST /api/panel-texts 写接口同一套：无凭证 401、错 token 401、
   ADMIN_SYNC_TOKEN 未配置时带 token 也 401；非白名单 initData 用户 403，
   白名单两号 200。
6. /static/icons 挂载存在：GET 不存在的文件名返回 404。
"""
import asyncio
import hashlib
import hmac
import json
import os
import shutil
import sys
from urllib.parse import urlencode, urlparse

os.environ["DATABASE_PATH"] = "/tmp/test_v59_icon_upload_20261203.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token"
os.environ["WEBAPP_BASE_URL"] = "https://zeustg.xyz"
os.environ["ICONS_DIR"] = "/tmp/test_v59_icons"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.config import settings
from app.database.db import close_db, init_db

SUPER = 8449446199
SMALL = 5853665560
OTHER = 333333
ADMIN_TOKEN = "test-admin-token"
TEST_BOT_TOKEN = "123456:TESTTOKEN"
MAX_BYTES = 2 * 1024 * 1024

# 1x1 透明 PNG（67 字节）
PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6360000000020001e221bc330000000049454e44ae426082"
)
# 最小 JPEG（仅魔数 + JFIF 头，接口只按魔数校验）
JPEG_MIN = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
# 最小 GIF89a（1x1）
GIF_MIN = bytes.fromhex(
    "47494638396101000100800000000000ffffff21f90401000000002c00000000"
    "010001000002024401003b"
)
# 最小 WebP（RIFF + WEBP 头 + VP8 数据块）
WEBP_MIN = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x9d\x01\x2a\x01\x00\x01\x00"

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    if not cond:
        failures.append(name)
    return cond


def sign_init_data(uid):
    """按 Telegram WebApp 规则给 uid 签一份 X-Telegram-Init-Data。"""
    user = json.dumps(
        {"id": uid, "first_name": "T", "username": "t"}, separators=(",", ":")
    )
    params = {"auth_date": "1700000000", "user": user}
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode({**params, "hash": digest})


def auth_headers(uid):
    return {"X-Telegram-Init-Data": sign_init_data(uid)}


ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}


async def main():
    await close_db()
    if os.path.exists("/tmp/test_v59_icon_upload_20261203.db"):
        os.remove("/tmp/test_v59_icon_upload_20261203.db")
    if os.path.isdir("/tmp/test_v59_icons"):
        shutil.rmtree("/tmp/test_v59_icons")
    await init_db()

    from app.main import app

    client = TestClient(app)
    results = []

    # ---------- 1. 合法小 PNG 上传成功，GET 回同一份字节 ----------
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("icon.png", PNG_1X1, "image/png")})
    results.append(check("PNG 上传 200", r.status_code == 200))
    body = r.json()
    url = body.get("url", "")
    want_prefix = "https://zeustg.xyz/static/icons/"
    results.append(check("返回 url 以 https://zeustg.xyz/static/icons/ 开头",
                         url.startswith(want_prefix)))
    results.append(check("返回 url 以 .png 结尾", url.endswith(".png")))
    want_name = hashlib.sha256(PNG_1X1).hexdigest() + ".png"
    results.append(check("文件名 = 内容 SHA-256 + .png",
                         url == want_prefix + want_name))
    path = urlparse(url).path
    g = client.get(path)
    results.append(check("GET 返回的 url 拿到图片 200", g.status_code == 200))
    results.append(check("GET 到的字节与上传一致", g.content == PNG_1X1))
    results.append(check("GET 的 Content-Type 是 image/png",
                         g.headers.get("content-type", "").startswith("image/png")))

    # ---------- 2. 幂等去重 + 恶意文件名不进 URL ----------
    r2 = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                     files={"file": ("../../etc/passwd", PNG_1X1, "image/png")})
    results.append(check("同一文件再传一次 200", r2.status_code == 200))
    results.append(check("同一文件再传得到同一 URL", r2.json().get("url") == url))
    results.append(check("恶意文件名没进 URL",
                         ".." not in r2.json().get("url", "")
                         and "passwd" not in r2.json().get("url", "")))

    # ---------- 3. JPEG/GIF/WebP 按魔数识别 ----------
    for label, data, ext in (("JPEG", JPEG_MIN, "jpg"),
                             ("GIF", GIF_MIN, "gif"),
                             ("WebP", WEBP_MIN, "webp")):
        r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                        files={"file": ("x.bin", data, "application/octet-stream")})
        results.append(check(f"{label} 魔数识别上传 200", r.status_code == 200))
        u = r.json().get("url", "")
        results.append(check(f"{label} 返回 .{ext} 扩展名", u.endswith("." + ext)))
        g = client.get(urlparse(u).path)
        results.append(check(f"{label} GET 回同一份字节", g.content == data))

    # ---------- 4. 超大 / 错误类型 / 空文件被拒绝 ----------
    big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_BYTES + 1 - 8)
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("big.png", big, "image/png")})
    results.append(check("2MB+1 字节文件 413", r.status_code == 413))
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("note.txt", b"hello world", "text/plain")})
    results.append(check(".txt 文本 400", r.status_code == 400))
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("fake.png", b"this is not an image",
                                    "image/png")})
    results.append(check("扩展名 .png 但内容是文本的假图 400",
                         r.status_code == 400))
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("empty.png", b"", "image/png")})
    results.append(check("空文件 400", r.status_code == 400))

    # ---------- 5. 鉴权：与 panel-texts 写接口同一套 ----------
    settings.DEV_MODE = False
    try:
        r = client.post("/api/panel-icon-upload",
                        files={"file": ("icon.png", PNG_1X1, "image/png")})
        results.append(check("无凭证时 401", r.status_code == 401))
        r = client.post("/api/panel-icon-upload",
                        headers={"X-Admin-Token": "wrong-token"},
                        files={"file": ("icon.png", PNG_1X1, "image/png")})
        results.append(check("错 token 时 401", r.status_code == 401))
        saved_token = settings.ADMIN_SYNC_TOKEN
        settings.ADMIN_SYNC_TOKEN = ""
        try:
            r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                            files={"file": ("icon.png", PNG_1X1, "image/png")})
            results.append(check("ADMIN_SYNC_TOKEN 未配置时带 token 也 401",
                                 r.status_code == 401))
        finally:
            settings.ADMIN_SYNC_TOKEN = saved_token
    finally:
        settings.DEV_MODE = True
    r = client.post("/api/panel-icon-upload", headers=auth_headers(OTHER),
                    files={"file": ("icon.png", PNG_1X1, "image/png")})
    results.append(check("非白名单 initData 用户 403", r.status_code == 403))
    for uid in (SUPER, SMALL):
        r = client.post("/api/panel-icon-upload", headers=auth_headers(uid),
                        files={"file": ("icon.png", PNG_1X1, "image/png")})
        results.append(check(f"白名单用户 {uid} 上传 200",
                             r.status_code == 200))

    # ---------- 6. 静态挂载：不存在的文件 404 ----------
    g = client.get("/static/icons/does-not-exist.png")
    results.append(check("GET 不存在的图标 404", g.status_code == 404))

    try:
        pass
    finally:
        await close_db()
    total = len(results)
    passed = sum(1 for r in results if r)
    print(f"\n{passed}/{total} 项检查通过", flush=True)
    if failures:
        print(f"FAILED: {failures}", flush=True)
        return 1
    print("ALL PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

# -*- coding: utf-8 -*-
"""上传时自动压图（v5.14）测试。

背景：pao 2026-12-04 点了“上传时自动压成128px”——以后从 Space 上传
功能卡片图标时，服务端直接把图压到最长边 128px 再存，面板和新人
首次打开都不用再下载大图。

规则（app/api/routes.py 的 _compress_icon）：
- 最长边 >128px 的 PNG/JPEG/WebP 缩到 128px（LANCZOS，只缩小不放大；
  PNG 保留透明通道并 optimize，JPEG/WebP 质量 85），文件名仍是压后
  内容的 SHA-256 + 扩展名。
- GIF 原样（怕动图）；最长边已 ≤128px 原样；Pillow 不可用或解码失败
  （比如只有魔数的最小文件）原样保存，绝不拖垮上传。
- 2MB 上限仍在压缩之前判定；鉴权与 v5.9 相同。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v514_icon_upload_compress_20261204.py

覆盖：
1. 800×600 PNG 上传 → 200、compressed=true、GET 到 128×96、文件名是
   存盘字节的 SHA-256、存盘字节 ≠ 上传字节。
2. 64×64 PNG 上传 → 200、compressed=false、GET 回同一份字节。
3. 100×400 PNG 上传 → 200、compressed=true、GET 到 32×128。
4. 200×100 GIF 上传 → 200、compressed=false、GET 回同一份字节。
5. 只有魔数的最小 JPEG 上传 → 200、compressed=false、GET 回同一份字节
   （Pillow 解不开 → 回退原样）。
6. 同一张大 PNG 再传一次 → 同一 URL（压缩确定性）。
"""
import hashlib
import io
import os
import shutil
import sys
from urllib.parse import urlparse

os.environ["DATABASE_PATH"] = "/tmp/test_v514_icon_upload_compress_20261204.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token"
os.environ["WEBAPP_BASE_URL"] = "https://zeustg.xyz"
os.environ["ICONS_DIR"] = "/tmp/test_v514_icons"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient
from PIL import Image

from app.database.db import close_db, init_db

ADMIN_TOKEN = "test-admin-token"
ADMIN_HEADERS = {"X-Admin-Token": ADMIN_TOKEN}
# 最小 JPEG（仅魔数 + JFIF 头，Pillow 解不开，走回退原样）
JPEG_MIN = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    if not cond:
        failures.append(name)
    return cond


def make_png(w, h, color=(200, 30, 90)):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def make_gif(w, h):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (10, 200, 60)).save(buf, format="GIF")
    return buf.getvalue()


def png_size(data):
    with Image.open(io.BytesIO(data)) as im:
        return im.size


def run_checks():
    from app.main import app

    client = TestClient(app, raise_server_exceptions=False)
    ok = True

    # 1. 大 PNG 800x600 -> 128x96
    big = make_png(800, 600)
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("big.png", big, "image/png")})
    ok &= check("大 PNG 上传 200", r.status_code == 200)
    body = r.json()
    ok &= check("大 PNG compressed=true", body.get("compressed") is True)
    url = body.get("url", "")
    ok &= check("大 PNG 返回 .png 链接", url.endswith(".png"))
    g = client.get(urlparse(url).path)
    ok &= check("大 PNG GET 200", g.status_code == 200)
    ok &= check("大 PNG 压到 128x96", png_size(g.content) == (128, 96))
    ok &= check("大 PNG 存盘字节 ≠ 上传字节", g.content != big)
    ok &= check("大 PNG 文件名是存盘字节的 SHA-256",
                url.rsplit("/", 1)[-1] == hashlib.sha256(g.content).hexdigest() + ".png")
    ok &= check("大 PNG bytes 字段等于存盘字节数",
                body.get("bytes") == len(g.content))

    # 2. 小 PNG 64x64 -> 原样
    small = make_png(64, 64)
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("small.png", small, "image/png")})
    ok &= check("小 PNG 上传 200", r.status_code == 200)
    ok &= check("小 PNG compressed=false", r.json().get("compressed") is False)
    g = client.get(urlparse(r.json()["url"]).path)
    ok &= check("小 PNG GET 回同一份字节", g.content == small)

    # 3. 高图 100x400 -> 32x128
    tall = make_png(100, 400, color=(30, 90, 200))
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("tall.png", tall, "image/png")})
    ok &= check("高图上传 200 且 compressed=true",
                r.status_code == 200 and r.json().get("compressed") is True)
    g = client.get(urlparse(r.json()["url"]).path)
    ok &= check("高图压到 32x128", png_size(g.content) == (32, 128))

    # 4. 大 GIF 200x100 -> 原样
    gif = make_gif(200, 100)
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("anim.gif", gif, "image/gif")})
    ok &= check("大 GIF 上传 200 且 compressed=false",
                r.status_code == 200 and r.json().get("compressed") is False)
    g = client.get(urlparse(r.json()["url"]).path)
    ok &= check("大 GIF GET 回同一份字节", g.content == gif)

    # 5. 最小 JPEG（解不开）-> 原样
    r = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                    files={"file": ("min.jpg", JPEG_MIN, "image/jpeg")})
    ok &= check("最小 JPEG 上传 200 且 compressed=false",
                r.status_code == 200 and r.json().get("compressed") is False)
    g = client.get(urlparse(r.json()["url"]).path)
    ok &= check("最小 JPEG GET 回同一份字节", g.content == JPEG_MIN)

    # 6. 同一张大 PNG 再传一次 -> 同一 URL
    r2 = client.post("/api/panel-icon-upload", headers=ADMIN_HEADERS,
                     files={"file": ("big2.png", big, "image/png")})
    ok &= check("同一大 PNG 再传得到同一 URL",
                r2.status_code == 200 and r2.json().get("url") == url)
    return ok


async def main():
    if os.path.exists("/tmp/test_v514_icons"):
        shutil.rmtree("/tmp/test_v514_icons")
    if os.path.exists("/tmp/test_v514_icon_upload_compress_20261204.db"):
        os.remove("/tmp/test_v514_icon_upload_compress_20261204.db")
    await init_db()
    try:
        ok = run_checks()
    finally:
        await close_db()
    print(f"\n{'ALL PASS' if ok and not failures else 'FAILURES: ' + str(failures)}",
          flush=True)
    sys.exit(0 if ok and not failures else 1)


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())

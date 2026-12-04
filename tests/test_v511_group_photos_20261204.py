# -*- coding: utf-8 -*-
"""群头像——Space 群组登记卡片与控制面板显示群的真实 Telegram 头像（v5.11）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v511_group_photos_20261204.py

覆盖：
1. 刷新前 photo_url 全是 None；POST /api/admin/groups/refresh-photos
   后有头像的群下载成功（文件落盘，URL 是
   https://zeustg.xyz/static/group-photos/<group_id>.jpg，GET 回同一份
   字节），没头像的群 no_photo、接口报错的群 error 且不影响其他群。
2. GET /api/admin/groups 与 GET /api/groups 都带 photo_url（有头像是
   公网 URL，没有是 null）；同步路径（GET /api/admin/groups）顺带刷新，
   file_id 没变时不重复下载。
3. file_id 变了重新下载；群撤掉头像后刷新，photo_url 变回 null、文件删除。
4. 刷新端点鉴权：无凭证/错 token 401；Bot 未在线时 503；
   GET /api/admin/groups 在 Bot 未在线时仍 200（只读缓存）。
5. 前端：三处头像（顶部 overview-group-badge、底部 bottom-group-avatar、
   切换群组列表）都走 groupAvatarHtml；node 实跑真实函数：有 photo_url
   渲染 <img>、没有回退字母、URL 里的 & 被转义；主 <script> 块
   node --check 通过。
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode, urlparse

os.environ["DATABASE_PATH"] = "/tmp/test_v511_group_photos_20261204.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token"
os.environ["WEBAPP_BASE_URL"] = "https://zeustg.xyz"
os.environ["GROUP_PHOTOS_DIR"] = "/tmp/test_v511_group_photos"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.config import settings
from app.database.db import close_db, get_db, init_db
from app.group_photos import get_group_photo_url

SUPER = 8449446199
SMALL = 5853665560
ADMIN_TOKEN = "test-admin-token"
TEST_BOT_TOKEN = "123456:TESTTOKEN"

G1 = -1001111111111  # 有头像
G2 = -1002222222222  # 没头像
G3 = -1003333333333  # get_chat 报错

# 1x1 透明 PNG（67 字节），假头像内容
PNG_1X1 = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6360000000020001e221bc330000000049454e44ae426082"
)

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


class FakeChatPhoto:
    def __init__(self, big_file_id):
        self.big_file_id = big_file_id
        self.small_file_id = big_file_id + "-small"
        self.big_file_unique_id = "uniq-" + big_file_id
        self.small_file_unique_id = "uniq-small-" + big_file_id


class FakeChat:
    def __init__(self, photo):
        self.photo = photo


class FakeFile:
    def __init__(self, file_path):
        self.file_path = file_path
        self.file_id = "fid"
        self.file_unique_id = "uniq"
        self.file_size = 67


class FakeBot:
    """假 Telegram Bot：photos {group_id: file_id 或 None}，fail_ids 抛错。"""

    def __init__(self):
        self.photos = {G1: "fid-1", G2: None}
        self.fail_ids = {G3}
        self.download_calls = []

    async def get_chat(self, chat_id):
        if chat_id in self.fail_ids:
            raise RuntimeError("Telegram 挂了")
        fid = self.photos.get(chat_id)
        return FakeChat(FakeChatPhoto(fid) if fid else None)

    async def get_file(self, file_id):
        return FakeFile("photos/file_x.jpg")

    async def download_file(self, file_path, destination):
        self.download_calls.append((file_path, str(destination)))
        Path(destination).write_bytes(PNG_1X1)


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_v511_group_photos_20261204.db"):
        os.remove("/tmp/test_v511_group_photos_20261204.db")
    if os.path.isdir("/tmp/test_v511_group_photos"):
        shutil.rmtree("/tmp/test_v511_group_photos")
    await init_db()
    async with get_db() as db:
        for gid, title in ((G1, "拥抱A i"), (G2, "FoxAI"), (G3, "Ant.AI")):
            await db.execute(
                "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
                " VALUES (?, ?, 1)",
                (gid, title),
            )


def _test_client():
    from app.main import app

    return app, TestClient(app)


def _photo_of(groups, gid):
    for g in groups:
        if g["group_id"] == gid:
            return g.get("photo_url")
    return "MISSING"


def _read_html():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        return f.read()


def test_frontend():
    html = _read_html()
    lines = html.splitlines()
    ok = True
    ok &= check("groupAvatarHtml 存在：有 photo_url 渲染 <img>，否则回退字母",
                "function groupAvatarHtml(grp, roundedClass)" in html
                and "grp.photo_url" in html
                and "w-full h-full object-cover ${roundedClass}" in html
                and "title.slice(0, 2).toUpperCase()" in html)
    ok &= check("顶部 overview-group-badge 用 groupAvatarHtml 渲染",
                "getElementById('overview-group-badge').innerHTML = groupAvatarHtml(grp, 'rounded-2xl')" in html)
    ok &= check("底部 bottom-group-avatar 用 groupAvatarHtml 渲染",
                "getElementById('bottom-group-avatar').innerHTML = groupAvatarHtml(grp, 'rounded-xl')" in html)
    ok &= check("切换群组列表用 groupAvatarHtml 渲染",
                "${groupAvatarHtml(g, 'rounded-xl')}" in html)
    ok &= check("三处头像容器都有 overflow-hidden（图片不超圆角）",
                html.count("overflow-hidden\" id=\"overview-group-badge\"") == 1
                and html.count("shrink-0 overflow-hidden\"") >= 1)
    ok &= check("populateOverviewAndBottomBar 不再直接写字母 textContent",
                "overview-group-badge').textContent" not in html
                and "bottom-group-avatar').textContent" not in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1667 行",
                script_opens and script_opens[-1] + 1 == 1667)
    ok &= check("主 </script> 在 6337 行",
                script_closes and script_closes[-1] + 1 == 6337)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v511_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v511_main_script.js"],
                          capture_output=True, text=True, timeout=60)
    ok &= check("node --check 主 <script> 块通过", proc.returncode == 0)
    return ok


def _extract_fn(lines, name):
    """按行抽一个 4 空格缩进的 function 定义（含注释外的完整体）。"""
    start = next(i for i, ln in enumerate(lines)
                 if f"function {name}(" in ln)
    depth = 0
    out = []
    for ln in lines[start:]:
        out.append(ln)
        depth += ln.count("{") - ln.count("}")
        if out and depth == 0 and ln.strip() == "}":
            break
    return "\n".join(out)


def test_avatar_logic_node():
    """node 实跑真实的 escapeHtml / groupAvatarHtml。"""
    html = _read_html()
    lines = html.splitlines()
    ok = True
    esc_src = _extract_fn(lines, "escapeHtml")
    av_src = _extract_fn(lines, "groupAvatarHtml")
    harness = """
%s
%s
const cases = [
  ['有 photo_url 渲染 <img>',
   groupAvatarHtml({group_title: '拥抱A i', photo_url: 'https://zeustg.xyz/static/group-photos/-1001111111111.jpg'}, 'rounded-2xl'),
   '<img src="https://zeustg.xyz/static/group-photos/-1001111111111.jpg" alt="" class="w-full h-full object-cover rounded-2xl" data-fallback="拥抱" />'],
  ['没 photo_url 回退字母（标题前两字大写）',
   groupAvatarHtml({group_title: '拥抱A i', photo_url: null}, 'rounded-2xl'), '拥抱'],
  ['photo_url 为空串也回退字母',
   groupAvatarHtml({group_title: 'FoxAI', photo_url: ''}, 'rounded-xl'), 'FO'],
  ['URL 里的 & 被转义',
   groupAvatarHtml({group_title: 'X', photo_url: 'https://x.example.com/a.jpg?u=1&v=2'}, 'rounded-xl'),
   '<img src="https://x.example.com/a.jpg?u=1&amp;v=2" alt="" class="w-full h-full object-cover rounded-xl" data-fallback="X" />'],
  ['群对象为空回退空串',
   groupAvatarHtml(null, 'rounded-xl'), ''],
];
let failed = 0;
for (const [name, got, want] of cases) {
  if (got === want) { console.log('PASS ' + name); }
  else { console.log('FAIL ' + name + ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)); failed++; }
}
process.exit(failed ? 1 : 0);
""" % (esc_src, av_src)
    with open("/tmp/test_v511_avatar_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v511_avatar_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑 groupAvatarHtml：<img>/字母/转义 5 例全过",
                proc.returncode == 0)
    return ok


async def main():
    results = []
    try:
        await fresh_db()
        app, client = _test_client()
        fake = FakeBot()
        app.state.bot = fake

        # ---------- 1. 刷新前 photo_url 全是 None ----------
        results.append(check("刷新前 get_group_photo_url(G1) 是 None",
                             get_group_photo_url(G1) is None))
        results.append(check("刷新前 get_group_photo_url(G2) 是 None",
                             get_group_photo_url(G2) is None))

        # ---------- 2. 刷新端点：下载成功 / 无头像 / 失败隔离 ----------
        r = client.post("/api/admin/groups/refresh-photos", headers=ADMIN_HEADERS)
        results.append(check("POST refresh-photos 200", r.status_code == 200))
        body = r.json()
        res = body.get("results", {})
        results.append(check("有头像的群 downloaded",
                             res.get(str(G1), {}).get("status") == "downloaded"))
        results.append(check("没头像的群 no_photo",
                             res.get(str(G2), {}).get("status") == "no_photo"))
        results.append(check("报错的群 error",
                             res.get(str(G3), {}).get("status") == "error"))
        url1 = body.get("photos", {}).get(str(G1))
        results.append(check("G1 photo_url 是公网 https URL",
                             url1 == "https://zeustg.xyz/static/group-photos/-1001111111111.jpg"))
        results.append(check("G2/G3 photo_url 是 null",
                             body.get("photos", {}).get(str(G2)) is None
                             and body.get("photos", {}).get(str(G3)) is None))
        results.append(check("头像文件落到 GROUP_PHOTOS_DIR",
                             os.path.isfile("/tmp/test_v511_group_photos/-1001111111111.jpg")))
        results.append(check("只下载了一次（G1 一次，G2/G3 不下载）",
                             len(fake.download_calls) == 1))
        g = client.get(urlparse(url1).path)
        results.append(check("GET 头像 URL 200", g.status_code == 200))
        results.append(check("GET 到的字节与下载一致", g.content == PNG_1X1))
        results.append(check("GET 的 Content-Type 是 image/jpeg",
                             g.headers.get("content-type", "").startswith("image/jpeg")))

        # ---------- 3. 两个群列表接口都带 photo_url ----------
        r = client.get("/api/admin/groups", headers=ADMIN_HEADERS)
        results.append(check("GET /api/admin/groups 200", r.status_code == 200))
        groups = r.json().get("groups", [])
        results.append(check("admin 接口 G1 有 photo_url",
                             _photo_of(groups, G1) == url1))
        results.append(check("admin 接口 G2/G3 photo_url 是 null",
                             _photo_of(groups, G2) is None
                             and _photo_of(groups, G3) is None))
        results.append(check("同步路径顺带刷新：file_id 没变不重复下载",
                             len(fake.download_calls) == 1))
        r = client.get("/api/groups", headers=auth_headers(SUPER))
        results.append(check("GET /api/groups 200", r.status_code == 200))
        groups = r.json().get("groups", [])
        results.append(check("面板接口 G1 有 photo_url",
                             _photo_of(groups, G1) == url1))
        results.append(check("面板接口 G2/G3 photo_url 是 null",
                             _photo_of(groups, G2) is None
                             and _photo_of(groups, G3) is None))

        # ---------- 4. file_id 没变跳过下载，变了重新下载 ----------
        r = client.post("/api/admin/groups/refresh-photos", headers=ADMIN_HEADERS)
        results.append(check("第二次刷新仍 200", r.status_code == 200))
        results.append(check("第二次刷新 G1 是 cached",
                             r.json().get("results", {}).get(str(G1), {}).get("status") == "cached"))
        results.append(check("第二次刷新没产生新下载",
                             len(fake.download_calls) == 1))
        fake.photos[G1] = "fid-2"
        r = client.post("/api/admin/groups/refresh-photos", headers=ADMIN_HEADERS)
        results.append(check("file_id 变了重新下载",
                             r.json().get("results", {}).get(str(G1), {}).get("status") == "downloaded"))
        results.append(check("file_id 变后多一次下载",
                             len(fake.download_calls) == 2))
        results.append(check("file_id 变后 URL 不变（同名文件覆盖）",
                             r.json().get("photos", {}).get(str(G1)) == url1))

        # ---------- 5. 群撤掉头像：photo_url 变回 null，文件删除 ----------
        fake.photos[G1] = None
        r = client.post("/api/admin/groups/refresh-photos", headers=ADMIN_HEADERS)
        results.append(check("撤头像后刷新 G1 是 no_photo",
                             r.json().get("results", {}).get(str(G1), {}).get("status") == "no_photo"))
        results.append(check("撤头像后 photo_url 是 null",
                             r.json().get("photos", {}).get(str(G1)) is None))
        results.append(check("撤头像后文件已删除",
                             not os.path.exists("/tmp/test_v511_group_photos/-1001111111111.jpg")))

        # ---------- 6. 刷新端点鉴权 ----------
        r = client.post("/api/admin/groups/refresh-photos")
        results.append(check("刷新无凭证 401", r.status_code == 401))
        r = client.post("/api/admin/groups/refresh-photos",
                        headers={"X-Admin-Token": "wrong-token"})
        results.append(check("刷新错 token 401", r.status_code == 401))
        g = client.get("/static/group-photos/does-not-exist.jpg")
        results.append(check("GET 不存在的头像 404", g.status_code == 404))

        # ---------- 7. Bot 未在线：刷新 503，列表接口仍 200 且不崩 ----------
        app.state.bot = None
        r = client.post("/api/admin/groups/refresh-photos", headers=ADMIN_HEADERS)
        results.append(check("Bot 未在线时刷新 503", r.status_code == 503))
        r = client.get("/api/admin/groups", headers=ADMIN_HEADERS)
        results.append(check("Bot 未在线时 admin 列表仍 200", r.status_code == 200))
        results.append(check("Bot 未在线时 photo_url 全是 null",
                             all(_photo_of(r.json().get("groups", []), gid) is None
                                 for gid in (G1, G2, G3))))

        # ---------- 8. 前端 ----------
        results.append(test_frontend())
        results.append(test_avatar_logic_node())
    finally:
        await close_db()
    total = len(results)
    passed = sum(1 for r in results if r)
    print(f"\n{passed}/{total} 组检查通过", flush=True)
    if failures:
        print(f"FAILED: {failures}", flush=True)
        return 1
    print("ALL PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

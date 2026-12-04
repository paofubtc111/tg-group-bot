# -*- coding: utf-8 -*-
"""我的收藏 + 泛匹配库 + 分类栏滑动修复（v5.15）回归测试。

pao 2026-12-04 四点要求（1b/2a/3b/4b）一次发版：
1. 收藏：全部 30 个功能卡片右上角点星星收藏。
2. 分类栏加一枚“⭐️我的收藏”筛选，点它只看收藏的。
3. 收藏按 Telegram 账号存后端（user_favorites 表），换设备还在。
4. 泛匹配库：fuzzy.<id> 同义词进面板文字库（Space 按“泛匹配库”分组改），
   搜索按标题/描述/原关键词/泛匹配库四处子串匹配，查询词按空格拆、任一词命中即算。
另：搜索框占位符换成“搜索功能模块（可以泛匹配关键词，如验证进群、娱乐功能等）...”
（种子默认值改 + PANEL_TEXT_SAFE_UPDATES，库里旧默认值自动改写，pao 改过的绝不动）；
分类栏横向滑动修复（芯片不收缩 + iOS 惯性滚动 + touch-action: pan-x，
滑动时不显示滚动条，跟 TG 文件夹那排标签一样）。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \
    ~/workspace/.venv-bot-test/bin/python -u tests/test_v515_favorites_fuzzy_20261204.py

覆盖：
1. 收藏接口：无凭证 401；X-Admin-Token 401（收藏必须按账号，无用户身份不认）；
   主号收藏/取消/重复收藏去重；小号隔离（各看各的）；非法 module_id 400 且不进库。
2. 面板文字：种子共 718 个 key；fuzzy.* 30 个；hub.chip_favorites / hub.favorites_empty /
   toast.fav_failed 值正确；占位符新值；SAFE_UPDATES 有占位符条目；
   DB 播种后 fuzzy.captcha 含“验证进群”；旧默认值被安全改写、pao 改过的值不动。
3. 前端静态：分类栏容器有 pan-x/惯性滚动；.chip 不收缩；“⭐️我的收藏”芯片在；
   卡片有星星按钮（v5.16 改成卡片外的独立按钮）；toggleFavorite 与
   moduleMatchesSearch 已定义；占位符属性已换；主 <script> 块行号 1673–6383，
   node --check 通过。
4. node 实跑真实的 moduleMatchesSearch + HUB_MODULES + 内嵌字典：
   “验证进群”→captcha；“娱乐功能”→运势/抽奖/竞猜/骰子；“敏感词”→moderation；
   “定时关群”→lockdowns；“签到”→积分管理+定时发送；无意义词→无匹配；
   “验证进群 锁群”多词任一命中。
"""
import asyncio
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlencode

os.environ["DATABASE_PATH"] = "/tmp/test_v515_favorites_fuzzy_20261204.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["ADMIN_SYNC_TOKEN"] = "test-admin-token"
os.environ["WEBAPP_BASE_URL"] = "https://zeustg.xyz"
os.environ["DEV_MODE"] = "false"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.database.db import close_db, ensure_default_panel_texts, get_db, init_db
from app.panel_texts import DEFAULT_PANEL_TEXTS, PANEL_TEXT_SAFE_UPDATES

SUPER = 8449446199
SMALL = 5853665560
ADMIN_TOKEN = "test-admin-token"
TEST_BOT_TOKEN = "123456:TESTTOKEN"

OLD_PLACEHOLDER = "搜索功能模块（如：敏感词、算术验证、欢迎模板、Ollama、锁群、导出）..."
NEW_PLACEHOLDER = "搜索功能模块（可以泛匹配关键词，如验证进群、娱乐功能等）..."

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


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_v515_favorites_fuzzy_20261204.db"):
        os.remove("/tmp/test_v515_favorites_fuzzy_20261204.db")
    await init_db()


def test_favorites_api():
    from app.main import app

    client = TestClient(app, raise_server_exceptions=False)
    ok = True

    # 1. 无凭证 401；admin token 也 401（收藏按账号，没有用户身份）
    ok &= check("无凭证 GET /api/user/favorites 401",
                client.get("/api/user/favorites").status_code == 401)
    ok &= check("无凭证 POST /api/user/favorites 401",
                client.post("/api/user/favorites",
                            json={"module_id": "captcha", "favorite": True}).status_code == 401)
    ok &= check("admin token GET /api/user/favorites 401（无用户身份）",
                client.get("/api/user/favorites", headers=ADMIN_HEADERS).status_code == 401)

    # 2. 主号：初始空；收藏 captcha；再收藏 fortune；取消 captcha；重复收藏去重
    h = auth_headers(SUPER)
    r = client.get("/api/user/favorites", headers=h)
    ok &= check("主号初始收藏为空",
                r.status_code == 200 and r.json().get("favorites") == [])
    r = client.post("/api/user/favorites", headers=h,
                    json={"module_id": "captcha", "favorite": True})
    ok &= check("主号收藏 captcha 200 且列表含 captcha",
                r.status_code == 200 and r.json().get("favorites") == ["captcha"])
    r = client.post("/api/user/favorites", headers=h,
                    json={"module_id": "fortune", "favorite": True})
    ok &= check("主号再收藏 fortune，列表按收藏顺序",
                r.status_code == 200
                and r.json().get("favorites") == ["captcha", "fortune"])
    r = client.post("/api/user/favorites", headers=h,
                    json={"module_id": "captcha", "favorite": True})
    ok &= check("重复收藏同一功能不重复进库",
                r.status_code == 200
                and r.json().get("favorites") == ["captcha", "fortune"])
    r = client.post("/api/user/favorites", headers=h,
                    json={"module_id": "captcha", "favorite": False})
    ok &= check("取消收藏 captcha，列表只剩 fortune",
                r.status_code == 200 and r.json().get("favorites") == ["fortune"])
    r = client.post("/api/user/favorites", headers=h,
                    json={"module_id": "captcha", "favorite": False})
    ok &= check("重复取消收藏不报错，列表不变",
                r.status_code == 200 and r.json().get("favorites") == ["fortune"])

    # 3. 小号隔离：小号初始空，收藏 dice 后主号列表不受影响
    hs = auth_headers(SMALL)
    r = client.get("/api/user/favorites", headers=hs)
    ok &= check("小号初始收藏为空（与主号隔离）",
                r.status_code == 200 and r.json().get("favorites") == [])
    r = client.post("/api/user/favorites", headers=hs,
                    json={"module_id": "dice", "favorite": True})
    ok &= check("小号收藏 dice 成功",
                r.status_code == 200 and r.json().get("favorites") == ["dice"])
    r = client.get("/api/user/favorites", headers=h)
    ok &= check("小号收藏后主号列表仍是 fortune",
                r.status_code == 200 and r.json().get("favorites") == ["fortune"])

    # 4. 非法 module_id 400，且不进库
    r = client.post("/api/user/favorites", headers=h,
                    json={"module_id": "not-a-module", "favorite": True})
    ok &= check("非法 module_id 400", r.status_code == 400)
    r = client.get("/api/user/favorites", headers=h)
    ok &= check("非法收藏未进库",
                r.status_code == 200 and r.json().get("favorites") == ["fortune"])
    return ok


async def test_panel_texts_seed():
    ok = True
    ok &= check("DEFAULT_PANEL_TEXTS 共 718 个 key",
                len(DEFAULT_PANEL_TEXTS) == 718)
    fuzzy = {k: v for k, v in DEFAULT_PANEL_TEXTS.items() if k.startswith("fuzzy.")}
    ok &= check("泛匹配库 fuzzy.* 共 30 个 key", len(fuzzy) == 30)
    ok &= check("fuzzy.captcha 含“验证进群”",
                "验证进群" in fuzzy.get("fuzzy.captcha", {}).get("text", ""))
    ok &= check("fuzzy.fortune/fuzzy.lotteries/fuzzy.guesses/fuzzy.dice 都含“娱乐功能”",
                all("娱乐功能" in fuzzy.get(f"fuzzy.{m}", {}).get("text", "")
                    for m in ("fortune", "lotteries", "guesses", "dice")))
    ok &= check("fuzzy.* 全是“泛匹配库”分组",
                all(v.get("group_label") == "泛匹配库" for v in fuzzy.values()))
    ok &= check("hub.chip_favorites = ⭐️我的收藏",
                DEFAULT_PANEL_TEXTS.get("hub.chip_favorites", {}).get("text") == "⭐️我的收藏")
    ok &= check("hub.favorites_empty 有值",
                "星星" in DEFAULT_PANEL_TEXTS.get("hub.favorites_empty", {}).get("text", ""))
    ok &= check("toast.fav_failed = 收藏失败，请稍后再试",
                DEFAULT_PANEL_TEXTS.get("toast.fav_failed", {}).get("text") == "收藏失败，请稍后再试")
    ok &= check("hub.search_placeholder 已是新值",
                DEFAULT_PANEL_TEXTS.get("hub.search_placeholder", {}).get("text") == NEW_PLACEHOLDER)
    ok &= check("SAFE_UPDATES 有占位符条目（旧值→新值）",
                PANEL_TEXT_SAFE_UPDATES.get("hub.search_placeholder")
                == (OLD_PLACEHOLDER, NEW_PLACEHOLDER))

    # DB 播种：fuzzy.captcha 已入库；占位符旧值被安全改写、自定义值不动
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT text FROM panel_texts WHERE key = ?", ("fuzzy.captcha",))
        ok &= check("DB 播种后 fuzzy.captcha 已入库且含“验证进群”",
                    row is not None and "验证进群" in (row.get("text") or ""))
        row = await db.fetchrow(
            "SELECT text FROM panel_texts WHERE key = ?", ("hub.search_placeholder",))
        ok &= check("DB 播种后占位符已是新值",
                    row is not None and (row.get("text") or "") == NEW_PLACEHOLDER)
        await db.execute(
            "UPDATE panel_texts SET text = ? WHERE key = ?",
            (OLD_PLACEHOLDER, "hub.search_placeholder"))
        await db.execute(
            "UPDATE panel_texts SET text = ? WHERE key = ?",
            ("我自己改的占位符", "hub.chip_all"))
    await ensure_default_panel_texts()
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT text FROM panel_texts WHERE key = ?", ("hub.search_placeholder",))
        ok &= check("安全改写：库里旧默认值被改成新值",
                    row is not None and (row.get("text") or "") == NEW_PLACEHOLDER)
        row = await db.fetchrow(
            "SELECT text FROM panel_texts WHERE key = ?", ("hub.chip_all",))
        ok &= check("安全改写：pao 改过的值绝不动",
                    row is not None and (row.get("text") or "") == "我自己改的占位符")
    return ok


def _read_html():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        return f.read()


def test_frontend_strings():
    html = _read_html()
    lines = html.splitlines()
    ok = True
    ok &= check("分类栏容器 touch-action: pan-x",
                "touch-action: pan-x" in html)
    ok &= check("分类栏容器 -webkit-overflow-scrolling: touch",
                "-webkit-overflow-scrolling: touch" in html)
    ok &= check("分类栏容器 overscroll-behavior: none（v5.16 行滑到头不传给整页）",
                "overscroll-behavior: none" in html)
    ok &= check("分类栏滑动不显示滚动条（TG 文件夹式）",
                "#category-tabs-container::-webkit-scrollbar" in html
                and "width: 0; height: 0" in html)
    ok &= check(".chip 不收缩（flex: 0 0 auto）",
                "flex: 0 0 auto" in html)
    ok &= check("“⭐️我的收藏”芯片在分类栏（data-cat=favorites）",
                'data-cat="favorites"' in html
                and 'data-tx="hub.chip_favorites"' in html)
    ok &= check("卡片星星是卡片外的独立按钮（v5.16，不嵌在卡片 button 里）",
                '<button type="button" class="fav-star' in html
                and "onclick=\"toggleFavorite(" in html
                and "event.stopPropagation();toggleFavorite(" not in html)
    ok &= check("toggleFavorite 已定义", "async function toggleFavorite(" in html)
    ok &= check("moduleMatchesSearch 已定义",
                "function moduleMatchesSearch(" in html)
    ok &= check("搜索框 placeholder 属性已换成泛匹配说明",
                NEW_PLACEHOLDER in html and OLD_PLACEHOLDER not in html)
    ok &= check("appState 有 favorites 初始空列表",
                "favorites: []," in html)
    ok &= check("initApp 读收藏（GET /api/user/favorites）",
                "apiRequest('GET', '/api/user/favorites')" in html)
    ok &= check("fuzzy 搜索读 fuzzy.<id> 面板文字",
                "tx('fuzzy.' + item.id)" in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1673 行",
                script_opens and script_opens[-1] + 1 == 1673)
    ok &= check("主 </script> 在 6383 行",
                script_closes and script_closes[-1] + 1 == 6383)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v515_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v515_main_script.js"],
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


def test_fuzzy_search_node():
    """node 实跑真实的 moduleMatchesSearch + HUB_MODULES + 内嵌字典。"""
    html = _read_html()
    lines = html.splitlines()
    ok = True
    tx_src = _extract_fn(lines, "tx")
    match_src = _extract_fn(lines, "moduleMatchesSearch")
    m = re.search(r"const HUB_MODULES = (\[.*?\n    \]);", html, re.S)
    assert m, "HUB_MODULES not found"
    modules_src = m.group(1)
    m2 = re.search(r"const DEFAULT_PANEL_TEXTS = (\{.*?\});", html)
    assert m2, "embedded DEFAULT_PANEL_TEXTS not found"
    harness = """
let panelTexts = {};
const DEFAULT_PANEL_TEXTS = %s;
const HUB_MODULES = %s;
%s
%s
const matched = (q) => HUB_MODULES.filter(it => moduleMatchesSearch(it, q.toLowerCase())).map(it => it.id);
const cases = [
  ['验证进群 → 入群人机验证', matched('验证进群'), ['captcha']],
  ['娱乐功能 → 运势/抽奖/竞猜/骰子', matched('娱乐功能'), ['fortune', 'lotteries', 'guesses', 'dice']],
  ['敏感词 → 消息拦截与审计+操作日志（日志描述里也有敏感词）', matched('敏感词'), ['moderation', 'logs']],
  ['定时关群 → 定时关群与话术关群', matched('定时关群'), ['lockdowns']],
  ['签到 → 积分管理+定时发送+群抽奖（抽奖描述里有签到）', matched('签到'), ['scheduled', 'points', 'lotteries']],
  ['ollama → 智能助手+关键词自动回复（关键词描述里有 Ollama）', matched('ollama'), ['llm', 'keywords']],
  ['无意义词 → 无匹配', matched('不存在的词xyz'), []],
  ['验证进群 锁群 → 多词任一命中', matched('验证进群 锁群'), ['captcha', 'emergency', 'lockdowns']],
];
let failed = 0;
for (const [name, got, want] of cases) {
  const g = [...got].sort(), w = [...want].sort();
  if (JSON.stringify(g) === JSON.stringify(w)) { console.log('PASS ' + name); }
  else { console.log('FAIL ' + name + ' got=' + JSON.stringify(g) + ' want=' + JSON.stringify(w)); failed++; }
}
process.exit(failed ? 1 : 0);
""" % (m2.group(1), modules_src, tx_src, match_src)
    with open("/tmp/test_v515_fuzzy_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v515_fuzzy_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑泛匹配 8 例全过", proc.returncode == 0)
    return ok


async def main():
    await fresh_db()
    results = []
    try:
        results.append(test_favorites_api())
        results.append(await test_panel_texts_seed())
        results.append(test_frontend_strings())
        results.append(test_fuzzy_search_node())
    finally:
        await close_db()
    ok = all(results)
    print(f"\n{'ALL PASS' if ok and not failures else 'FAILURES: ' + str(failures)}",
          flush=True)
    sys.exit(0 if ok and not failures else 1)


if __name__ == "__main__":
    asyncio.run(main())

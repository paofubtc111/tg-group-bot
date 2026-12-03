# -*- coding: utf-8 -*-
"""统计页最后两卡改成昨日进群 / 7天进群（v5.7）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v57_stats_joins_20261202.py

覆盖：
1. GET /dashboard 新增 joins_yesterday（昨日 CST 那一天进群）与 joins_7d
   （今天起往前 7 天，含今天）：边界用 CST 中午 12 点播种，避开时区边界——
   今天/昨天/6 天前计入 7 天，7 天前/8 天前不计入，别群不计入；
   joins_today 口径不动；signins_today / verifications_today 字段仍在
   （只是看板卡片不再展示）。
2. 面板文字：新增 ui.stats.text11（昨日进群）、ui.stats.text12（7天进群），
   种子与内嵌字典一致，两边各 684 个 key。
3. 前端：统计页最后两卡的 data-tx 与 id 换成新键/新 id；renderDashboard
   从 d.joins_yesterday / d.joins_7d 填值，不再碰 dash-signins-today /
   dash-verifications-today；主 <script> 块行号未动（v5.7 时 1729–6803，本次改动
   全部是原地替换，零净增行；v5.8 新增图标 CSS 与 moduleIconHtml 后移至 1736–6823），node --check 通过。
"""
import asyncio
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ["DATABASE_PATH"] = "/tmp/test_v57_stats_joins_20261202.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.database.db import close_db, get_db, init_db
from app.panel_texts import DEFAULT_PANEL_TEXTS

GROUP = -1004496842671
OTHER_GROUP = -1003110171844
CST = timezone(timedelta(hours=8))


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    return cond


class FakeBot:
    async def get_chat_member_count(self, chat_id, **kwargs):
        return 243


def _test_client():
    from app.main import app
    from fastapi.testclient import TestClient
    return app, TestClient(app)


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_v57_stats_joins_20261202.db"):
        os.remove("/tmp/test_v57_stats_joins_20261202.db")
    await init_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (GROUP, "拥抱A i"),
        )
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (OTHER_GROUP, "FoxAI"),
        )


def _cst_noon_utc(days_ago):
    """几天前 CST 中午 12 点，转成 UTC ISO 字符串入库（避开时区边界）。"""
    d = (datetime.now(CST) - timedelta(days=days_ago)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


async def seed_member(user_id, joined_at, group_id=GROUP):
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO group_members"
            " (group_id, user_id, username, first_name, joined_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (group_id, user_id, f"u{user_id}", f"用户{user_id}", joined_at),
        )


async def test_dashboard_joins():
    await fresh_db()
    app, client = _test_client()
    app.state.bot = FakeBot()
    ok = True
    await seed_member(100000001, _cst_noon_utc(0))   # 今天
    await seed_member(100000002, _cst_noon_utc(1))   # 昨天
    await seed_member(100000003, _cst_noon_utc(6))   # 6 天前（7 天窗口内）
    await seed_member(100000004, _cst_noon_utc(7))   # 7 天前（窗口外）
    await seed_member(100000005, _cst_noon_utc(8))   # 8 天前（窗口外）
    await seed_member(100000006, _cst_noon_utc(0), group_id=OTHER_GROUP)  # 别群
    r = client.get(f"/api/group/{GROUP}/dashboard")
    ok &= check("GET /dashboard → 200", r.status_code == 200)
    data = r.json()
    ok &= check("joins_today = 1（只算今天）", data.get("joins_today") == 1)
    ok &= check("joins_yesterday = 1（只算昨天）", data.get("joins_yesterday") == 1)
    ok &= check("joins_7d = 3（今天+昨天+6 天前；7/8 天前不计）",
                data.get("joins_7d") == 3)
    ok &= check("signins_today / verifications_today 字段仍在",
                "signins_today" in data and "verifications_today" in data)
    app.state.bot = None
    return ok


def _read_html():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        return f.read()


async def test_panel_texts():
    html = _read_html()
    ok = True
    new_keys = {"ui.stats.text11": "昨日进群", "ui.stats.text12": "7天进群"}
    ok &= check("2 个新 panel text 键种子值正确",
                all(DEFAULT_PANEL_TEXTS.get(k, {}).get("text") == v
                    for k, v in new_keys.items()))
    ok &= check("2 个新键在 index.html 内嵌字典里与种子一致",
                all(f'"{k}": "{v}"' in html for k, v in new_keys.items()))
    ok &= check("DEFAULT_PANEL_TEXTS 共 684 个 key",
                len(DEFAULT_PANEL_TEXTS) == 684)
    inline_keys = re.findall(r'"([A-Za-z0-9_.\-]+)": "',
                             html[html.index("const DEFAULT_PANEL_TEXTS = {"):
                                  html.index("};", html.index(
                                      "const DEFAULT_PANEL_TEXTS = {"))])
    ok &= check("index.html 内嵌字典共 684 个 key 且与种子集合一致",
                len(inline_keys) == 684
                and set(inline_keys) == set(DEFAULT_PANEL_TEXTS))
    return ok


async def test_frontend_cards():
    html = _read_html()
    lines = html.splitlines()
    ok = True
    ok &= check("昨日进群卡：data-tx=ui.stats.text11，id=dash-joins-yesterday",
                'data-tx="ui.stats.text11">昨日进群</div>' in html
                and 'id="dash-joins-yesterday"' in html)
    ok &= check("7天进群卡：data-tx=ui.stats.text12，id=dash-joins-7d",
                'data-tx="ui.stats.text12">7天进群</div>' in html
                and 'id="dash-joins-7d"' in html)
    ok &= check("renderDashboard 从 joins_yesterday / joins_7d 填值",
                "set('dash-joins-yesterday', d.joins_yesterday);" in html
                and "set('dash-joins-7d', d.joins_7d);" in html)
    ok &= check("renderDashboard 不再碰旧的签到/验证卡",
                "dash-signins-today" not in html
                and "dash-verifications-today" not in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1736 行（v5.8 后移位）",
                script_opens and script_opens[-1] + 1 == 1736)
    ok &= check("主 </script> 在 6823 行",
                script_closes and script_closes[-1] + 1 == 6823)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v57_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v57_main_script.js"],
                          capture_output=True, text=True, timeout=60)
    ok &= check("node --check 主 <script> 块通过", proc.returncode == 0)
    return ok


async def main():
    results = []
    try:
        results.append(await test_dashboard_joins())
        results.append(await test_panel_texts())
        results.append(await test_frontend_cards())
    finally:
        await close_db()
    total = len(results)
    passed = sum(1 for r in results if r)
    print(f"\n{passed}/{total} 组测试通过", flush=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

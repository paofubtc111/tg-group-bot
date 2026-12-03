# -*- coding: utf-8 -*-
"""存档上限 1 万条 + 存满清空重存 + 每日统计独立计数（v5.3）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v53_archive_10000_daily_stats_20261201.py

覆盖：
1. log_group_message 门控：存档关 → 不写归档、不计日统计；
   存档开 → 每归档一条，日计数表当天 +1（与归档同门）；
2. 上限边界：9999 条时再存 1 条 → 10000 条不清空；再存 1 条 →
   整群清空、只剩新存的 1 条；日计数不受清空影响（继续累加）；
3. 回填：v5.3 之前已归档的消息（无计数行），init_db 时按天汇总进
   计数表；已有计数行的天不覆盖（幂等，跑两次结果不变）；
4. GET /stats：近 7 日改读计数表——归档清空后 daily 不变，
   total_messages 只数归档现存条数；TOP 5 仍从归档数（清空后重置，
   与 pao 定的一致：只有每日统计不受清理影响）；
5. 面板文字：view.messages.subtitle 新文案种子与内嵌字典一致，
   key 总数 685（v5.5 新增 18 个全局配置/复制模板 key，v5.7 新增 2 个统计 key，v5.8 新增 30 个模块图标 key）；旧 "LIMIT 500" 剪枝代码已删；
6. 面板主 <script> 块行号（1744/6853，v5.10 新增 hub.icon CSS 与 hubIconHtml 后移位），node --check 通过。
"""
import asyncio
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_PATH"] = "/tmp/test_v53_archive_10000_daily_stats_20261201.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from aiogram.types import User

from app.bot.handlers.group_features import ARCHIVE_MAX_PER_GROUP, log_group_message
from app.database.db import close_db, get_db, init_db
from app.panel_texts import DEFAULT_PANEL_TEXTS

GROUP = -1004496842671
OTHER_GROUP = -1003110171844
ADMIN = 111222333
BOB = 444555666

CST = timezone(timedelta(hours=8))
TODAY = datetime.now(CST).date()
TODAY_S = TODAY.isoformat()
YESTERDAY_S = (TODAY - timedelta(days=1)).isoformat()

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)
    return cond


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_v53_archive_10000_daily_stats_20261201.db"):
        os.remove("/tmp/test_v53_archive_10000_daily_stats_20261201.db")
    await init_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active,"
            " store_chat_data) VALUES (?, ?, 1, 0)",
            (GROUP, "拥抱A i"),
        )
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active,"
            " store_chat_data) VALUES (?, ?, 1, 1)",
            (OTHER_GROUP, "FoxAI"),
        )


def _user(uid, name):
    return User(id=uid, is_bot=False, first_name=name, username=name)


async def _archive_count(group_id):
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT COUNT(*) AS cnt FROM group_messages WHERE group_id = ?",
            (group_id,),
        )
        return row["cnt"]


async def _counter(group_id, day):
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT message_count FROM group_daily_message_counts"
            " WHERE group_id = ? AND day = ?",
            (group_id, day),
        )
        return row["message_count"] if row else 0


async def _seed_archive(group_id, n, created_at=None, user_id=BOB):
    """直接写归档表（绕开 log_group_message，不触发计数/清空）。"""
    rows = [
        (group_id, 900000 + i, user_id, "bob", f"旧消息{i}")
        for i in range(n)
    ]
    async with get_db() as db:
        if created_at is None:
            await db.executemany(
                "INSERT INTO group_messages"
                " (group_id, message_id, user_id, username, text)"
                " VALUES (?, ?, ?, ?, ?)",
                rows,
            )
        else:
            await db.executemany(
                "INSERT INTO group_messages"
                " (group_id, message_id, user_id, username, text, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                [(g, m, u, n_, t, created_at) for (g, m, u, n_, t) in rows],
            )


async def test_archive_gate_and_counter():
    await fresh_db()
    ok = True
    # 存档关：不写归档、不计日统计
    await log_group_message(GROUP, 1, _user(BOB, "bob"), "hello")
    ok &= check("存档关 → 归档 0 条", await _archive_count(GROUP) == 0)
    ok &= check("存档关 → 日计数 0", await _counter(GROUP, TODAY_S) == 0)
    # 存档开：3 条 → 归档 3 条，当天计数 3
    for i in range(3):
        await log_group_message(OTHER_GROUP, 10 + i, _user(BOB, "bob"),
                                f"消息{i + 1}")
    ok &= check("存档开 → 归档 3 条", await _archive_count(OTHER_GROUP) == 3)
    ok &= check("存档开 → 当天日计数 3", await _counter(OTHER_GROUP, TODAY_S) == 3)
    ok &= check("上限常量是 10000", ARCHIVE_MAX_PER_GROUP == 10000)
    return ok


async def test_wipe_at_10000():
    await fresh_db()
    ok = True
    # 先给当天计数表垫 5（模拟今天已有的统计），再验清空不影响它
    async with get_db() as db:
        await db.execute(
            "INSERT INTO group_daily_message_counts (group_id, day, message_count)"
            " VALUES (?, ?, ?)",
            (OTHER_GROUP, TODAY_S, 5),
        )
    await _seed_archive(OTHER_GROUP, 9999)
    ok &= check("预置 9999 条归档", await _archive_count(OTHER_GROUP) == 9999)
    await log_group_message(OTHER_GROUP, 10001, _user(BOB, "bob"), "第10000条")
    ok &= check("9999+1=10000 条 → 不清空", await _archive_count(OTHER_GROUP) == 10000)
    ok &= check("到 10000 条时当天计数 5+1=6（只计新归档的 1 条）",
                await _counter(OTHER_GROUP, TODAY_S) == 6)
    await log_group_message(OTHER_GROUP, 10002, _user(ADMIN, "admin"), "第10001条")
    ok &= check("再存 1 条 → 整群清空、只剩新存的 1 条",
                await _archive_count(OTHER_GROUP) == 1)
    ok &= check("清空后当天计数继续累加 6+1=7（不受清理影响）",
                await _counter(OTHER_GROUP, TODAY_S) == 7)
    async with get_db() as db:
        row = await db.fetchrow(
            "SELECT message_id, user_id FROM group_messages WHERE group_id = ?",
            (OTHER_GROUP,),
        )
    ok &= check("清空后剩下的 1 条就是新存的那条",
                row is not None and row["message_id"] == 10002
                and row["user_id"] == ADMIN)
    return ok


async def test_backfill():
    await fresh_db()
    ok = True
    # v5.3 之前归档的行：昨天 2 条、今天 3 条（created_at 用 UTC 写，
    # 12:00 CST = 04:00 UTC，date(..., '+8 hours') 正好落到当天）
    await _seed_archive(OTHER_GROUP, 2, created_at=f"{YESTERDAY_S} 04:00:00")
    await _seed_archive(OTHER_GROUP, 3, created_at=f"{TODAY_S} 04:00:00",
                        user_id=ADMIN)
    ok &= check("回填前计数表是空的",
                await _counter(OTHER_GROUP, TODAY_S) == 0
                and await _counter(OTHER_GROUP, YESTERDAY_S) == 0)
    await close_db()
    await init_db()  # 第二次 init_db 跑迁移回填
    ok &= check("回填后昨天计数 2", await _counter(OTHER_GROUP, YESTERDAY_S) == 2)
    ok &= check("回填后今天计数 3", await _counter(OTHER_GROUP, TODAY_S) == 3)
    await close_db()
    await init_db()  # 再跑一次：已有计数行的天不覆盖
    ok &= check("回填幂等：再跑一次计数不变",
                await _counter(OTHER_GROUP, YESTERDAY_S) == 2
                and await _counter(OTHER_GROUP, TODAY_S) == 3)
    return ok


async def test_stats_reads_counter():
    await fresh_db()
    from app.main import app
    from fastapi.testclient import TestClient
    app.state.bot = None  # 成员总数回落本地花名册
    client = TestClient(app)
    ok = True
    # 计数表里写 7 天（今天-6 … 今天），归档表只留今天 1 条
    async with get_db() as db:
        for i in range(7):
            day = (TODAY - timedelta(days=6 - i)).isoformat()
            await db.execute(
                "INSERT INTO group_daily_message_counts"
                " (group_id, day, message_count) VALUES (?, ?, ?)",
                (OTHER_GROUP, day, (i + 1) * 10),
            )
        await db.execute(
            "INSERT INTO group_messages (group_id, message_id, user_id, username,"
            " text) VALUES (?, ?, ?, ?, ?)",
            (OTHER_GROUP, 7001, BOB, "bob", "今天唯一一条"),
        )
    r = client.get(f"/api/group/{OTHER_GROUP}/stats")
    ok &= check("GET /stats → 200", r.status_code == 200)
    data = r.json()
    daily = {d["day"]: d["count"] for d in data.get("daily", [])}
    ok &= check("daily 共 7 天", len(data.get("daily", [])) == 7)
    ok &= check("daily 读计数表：每天 10/20/…/70",
                all(daily.get((TODAY - timedelta(days=6 - i)).isoformat(), -1)
                    == (i + 1) * 10 for i in range(7)))
    ok &= check("total_messages 只数归档现存 = 1",
                data.get("total_messages") == 1)
    # 归档清空后 daily 不变
    async with get_db() as db:
        await db.execute("DELETE FROM group_messages WHERE group_id = ?",
                         (OTHER_GROUP,))
    r = client.get(f"/api/group/{OTHER_GROUP}/stats")
    data = r.json()
    daily = {d["day"]: d["count"] for d in data.get("daily", [])}
    ok &= check("归档清空后 daily 仍是 10/20/…/70",
                all(daily.get((TODAY - timedelta(days=6 - i)).isoformat(), -1)
                    == (i + 1) * 10 for i in range(7)))
    ok &= check("归档清空后 total_messages = 0",
                data.get("total_messages") == 0)
    ok &= check("归档清空后 TOP 5 为空（只有每日统计不受清理影响）",
                data.get("top_senders") == [])
    app.state.bot = None
    return ok


async def test_counter_failure_does_not_block_archive():
    """v5.4 回归：计数 upsert 失败（表缺失/列歧义）绝不能拖垮归档。

    线上事故：v5.3 的 DO UPDATE 写 `SET message_count = message_count + 1`，
    PG 报 column reference "message_count" is ambiguous，SQLite 不报错，
    本地测试没抓住；又因计数在归档前面同一个 try 里，部署后 21:30 起的
    消息既没存档也没计数。修法：列名带表名前缀 + 计数单独 try。
    """
    await fresh_db()
    ok = True
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/bot/handlers/group_features.py"),
              encoding="utf-8") as f:
        gf_src = f.read()
    ok &= check("计数 upsert 列名带表名前缀（PG 不歧义）",
                "group_daily_message_counts.message_count + 1" in gf_src)
    ok &= check("计数有单独 try，失败只记 warning 不抛",
                "日统计计数失败" in gf_src)
    # 计数表整个缺失 → 模拟计数失败，归档必须照常写
    async with get_db() as db:
        await db.execute("DROP TABLE group_daily_message_counts")
    await log_group_message(OTHER_GROUP, 20001, _user(BOB, "bob"), "计数坏了也要存")
    ok &= check("计数表缺失时归档照常写 1 条",
                await _archive_count(OTHER_GROUP) == 1)
    return ok


def test_panel_text_and_source():
    html_path = os.path.join(os.path.dirname(__file__), "..",
                             "app/web/templates/index.html")
    with open(html_path, encoding="utf-8") as f:
        html = f.read()
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/bot/handlers/group_features.py"),
              encoding="utf-8") as f:
        gf_src = f.read()
    new_sub = "最近群消息归档（每群最多 1 万条，存满自动清空重存），可搜索、一键撤回、导出 Excel"
    ok = True
    ok &= check("subtitle 种子值是新文案",
                DEFAULT_PANEL_TEXTS.get("view.messages.subtitle", {}).get("text")
                == new_sub)
    ok &= check("subtitle 内嵌字典值与种子一致",
                f'"view.messages.subtitle": "{new_sub}"' in html)
    ok &= check("key 总数 685（v5.5 新增 18 个全局配置/复制模板 key，v5.7 新增 2 个统计 key，v5.8 新增 30 个模块图标 key）", len(DEFAULT_PANEL_TEXTS) == 685)
    ok &= check("旧 LIMIT 500 剪枝代码已删", "LIMIT 500" not in gf_src)
    ok &= check("group_features 用 ARCHIVE_MAX_PER_GROUP = 10000",
                "ARCHIVE_MAX_PER_GROUP = 10000" in gf_src)
    ok &= check("group_features 写日计数表",
                "group_daily_message_counts" in gf_src)
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/api/routes.py"),
              encoding="utf-8") as f:
        routes_src = f.read()
    ok &= check("/stats 每日查询改读计数表",
                "FROM group_daily_message_counts" in routes_src)
    return ok


def test_main_script_node_check():
    """主 <script> 块行号（1744/6853，v5.10 新增 hub.icon CSS 与 hubIconHtml 后移位），node --check 通过。"""
    html_path = os.path.join(os.path.dirname(__file__), "..",
                             "app/web/templates/index.html")
    with open(html_path, encoding="utf-8") as f:
        lines = f.readlines()
    script_opens = [i for i, ln in enumerate(lines)
                    if ln.strip() == "<script>"]
    script_closes = [i for i, ln in enumerate(lines)
                     if ln.strip() == "</script>"]
    ok = True
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1744 行",
                script_opens and script_opens[-1] + 1 == 1744)
    ok &= check("主 </script> 在 6853 行",
                script_closes and script_closes[-1] + 1 == 6853)
    if not ok:
        return False
    js_path = "/tmp/test_v53_main_script.js"
    with open(js_path, "w", encoding="utf-8") as f:
        f.writelines(lines[script_opens[-1] + 1:script_closes[-1]])
    proc = subprocess.run(["node", "--check", js_path],
                          capture_output=True, text=True, timeout=60)
    ok &= check("主 <script> 块 node --check 通过",
                proc.returncode == 0)
    if proc.returncode != 0:
        print(proc.stdout)
        print(proc.stderr)
    return ok


async def main():
    results = []
    results.append(await test_archive_gate_and_counter())
    results.append(await test_wipe_at_10000())
    results.append(await test_backfill())
    results.append(await test_stats_reads_counter())
    results.append(await test_counter_failure_does_not_block_archive())
    results.append(test_panel_text_and_source())
    results.append(test_main_script_node_check())
    total = sum(1 for r in results if r)
    print(f"\n{total}/{len(results)} 组测试通过")
    await close_db()
    if failures:
        print(f"FAILED: {len(failures)} 项: {failures}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

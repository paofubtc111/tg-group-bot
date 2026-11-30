# -*- coding: utf-8 -*-
"""验证超时禁言抽屉 + 统计成员总数实时拉取（v5.1）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v51_timeout_drawer_live_count_20261130.py

覆盖：
1. GET /blacklist 返回形状：FoxAI 式 10 条（user_id、user_name、reason、
   created_at 齐全，reason 全是 captcha_timeout，按 created_at 倒序）；
   空群 total=0；解禁后重拉少一条（抽屉刷新靠重拉）；
2. GET /stats 成员总数：
   - bot 在线且 get_chat_member_count 返回 243 → total_members=243
     （本地花名册只有 5 行）；
   - bot 调 get_chat_member_count 抛错 → 回落本地 COUNT（5）；
   - bot 为 None → 回落本地 COUNT（5）；
   - 其余字段不动：total_messages / deletions / verifications 仍取本地表；
3. 2 个新 panel text 键：种子值正确、内嵌字典一致、
   已有 restricted_* 键默认值未动；
4. 面板接线：view-members 有第三个抽屉（toggle/body/search/list）、
   首次展开才请求 /blacklist（loaded 标志）、解禁调
   POST .../blacklist/{id}/unmute 成功后重拉、搜索按名字/ID、
   mock 已有黑名单数据与 GET/unmute 处理、切群时 resetTimeoutDrawer、
   主 <script> node --check 通过。
"""
import asyncio
import os
import subprocess
import sys
from types import SimpleNamespace

os.environ["DATABASE_PATH"] = "/tmp/test_v51_timeout_drawer_live_count.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.database.db import close_db, get_db, init_db
from app.panel_texts import DEFAULT_PANEL_TEXTS

GROUP = -1003110171844  # FoxAI：本地花名册 206 行，TG 实际 243 人
OTHER_GROUP = -1004496842671

# FoxAI 验证超时黑名单的 10 个真实 user_id（2026-11-30 线上库查到的行）
FOXAI_BLACKLIST_IDS = [
    5524389642, 8811012360, 8037706409, 8862950117, 7779366784,
    5703210683, 8354897200, 8759145993, 5751034559, 7744372571,
]

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)
    return cond


class FakeBot:
    """只记录调用，不发真请求。"""

    def __init__(self, member_count=243, fail_count=False):
        self.member_count = member_count
        self.fail_count = fail_count
        self.restricts = []

    async def get_chat_member_count(self, chat_id, **kwargs):
        if self.fail_count:
            raise RuntimeError("network down")
        return self.member_count

    async def restrict_chat_member(self, chat_id, user_id, permissions=None,
                                   until_date=None, **kwargs):
        self.restricts.append(
            {"chat_id": chat_id, "user_id": user_id, "permissions": permissions}
        )
        return True


def _test_client():
    from app.main import app
    from fastapi.testclient import TestClient
    return app, TestClient(app)


async def fresh_db():
    await close_db()
    if os.path.exists("/tmp/test_v51_timeout_drawer_live_count.db"):
        os.remove("/tmp/test_v51_timeout_drawer_live_count.db")
    await init_db()
    async with get_db() as db:
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (GROUP, "FoxAI"),
        )
        await db.execute(
            "INSERT OR IGNORE INTO group_settings (group_id, group_title, is_active)"
            " VALUES (?, ?, 1)",
            (OTHER_GROUP, "拥抱A i"),
        )


async def seed_blacklist_10():
    async with get_db() as db:
        for i, uid in enumerate(FOXAI_BLACKLIST_IDS):
            await db.execute(
                "INSERT INTO group_blacklist"
                " (group_id, user_id, user_name, reason, created_at)"
                " VALUES (?, ?, ?, 'captcha_timeout', ?)",
                (GROUP, uid, f"超时用户{i + 1}",
                 f"2026-11-2{9 - i % 2} 0{i % 9 + 1}:00:00"),
            )


async def seed_members(n=5):
    async with get_db() as db:
        for i in range(n):
            await db.execute(
                "INSERT OR REPLACE INTO group_members"
                " (group_id, user_id, username, first_name) VALUES (?, ?, ?, ?)",
                (GROUP, 100000001 + i, f"user{i + 1}", f"成员{i + 1}"),
            )


async def seed_stats_tables():
    async with get_db() as db:
        for i in range(3):
            await db.execute(
                "INSERT INTO group_messages"
                " (group_id, message_id, user_id, username, text)"
                " VALUES (?, ?, ?, ?, ?)",
                (GROUP, 500 + i, 100000001, "user1", f"消息{i + 1}"),
            )
        for i in range(2):
            await db.execute(
                "INSERT INTO admin_audit_logs"
                " (group_id, operator_id, operator_name, action_type, detail)"
                " VALUES (?, ?, ?, 'violation_deleted', ?)",
                (GROUP, 111222333, "管理员", f"违规删除{i + 1}"),
            )
        for i in range(3):
            await db.execute(
                "INSERT INTO admin_audit_logs"
                " (group_id, operator_id, operator_name, action_type, detail)"
                " VALUES (?, ?, ?, 'captcha_passed', ?)",
                (GROUP, 111222333, "管理员", f"验证通过{i + 1}"),
            )


async def test_blacklist_shape():
    app, client = _test_client()
    app.state.bot = FakeBot()
    ok = True
    await fresh_db()
    await seed_blacklist_10()
    r = client.get(f"/api/group/{GROUP}/blacklist")
    ok &= check("GET /blacklist → 200", r.status_code == 200)
    data = r.json()
    rows = data.get("blacklist", [])
    ok &= check("GET /blacklist 返回 total=10",
                data.get("total") == 10 and len(rows) == 10)
    ok &= check("10 条 user_id 与 FoxAI 线上黑名单一致",
                sorted(b["user_id"] for b in rows)
                == sorted(FOXAI_BLACKLIST_IDS))
    ok &= check("每条含 user_id、user_name、reason、created_at",
                all(set(b) >= {"user_id", "user_name", "reason", "created_at"}
                    for b in rows))
    ok &= check("10 条 reason 全是 captcha_timeout",
                all(b["reason"] == "captcha_timeout" for b in rows))
    created = [b["created_at"] for b in rows]
    ok &= check("列表按 created_at 倒序",
                created == sorted(created, reverse=True))

    # 空群 total=0
    r = client.get(f"/api/group/{OTHER_GROUP}/blacklist")
    ok &= check("空群 GET /blacklist total=0",
                r.status_code == 200 and r.json().get("total") == 0)

    # 解禁一条后重拉少一条（抽屉刷新靠重拉）
    target = FOXAI_BLACKLIST_IDS[0]
    r = client.post(f"/api/group/{GROUP}/blacklist/{target}/unmute")
    ok &= check("POST 解禁一条 → 200", r.status_code == 200)
    r = client.get(f"/api/group/{GROUP}/blacklist")
    rows = r.json().get("blacklist", [])
    ok &= check("解禁后重拉 total=9 且该行消失",
                r.json().get("total") == 9
                and target not in [b["user_id"] for b in rows])
    app.state.bot = None
    return ok


async def test_stats_live_count():
    app, client = _test_client()
    ok = True
    await fresh_db()
    await seed_members(5)
    await seed_stats_tables()

    # bot 在线：实时人数 243，本地花名册只有 5 行
    app.state.bot = FakeBot(member_count=243)
    r = client.get(f"/api/group/{GROUP}/stats")
    ok &= check("GET /stats → 200", r.status_code == 200)
    data = r.json()
    ok &= check("bot 在线时 total_members 取实时人数 243",
                data.get("total_members") == 243)
    ok &= check("其余字段仍取本地表",
                data.get("total_messages") == 3
                and data.get("deletions") == 2
                and data.get("verifications") == 3)

    # bot 调人数抛错 → 回落本地 COUNT
    app.state.bot = FakeBot(fail_count=True)
    r = client.get(f"/api/group/{GROUP}/stats")
    ok &= check("get_chat_member_count 抛错时回落本地花名册 5",
                r.status_code == 200 and r.json().get("total_members") == 5)

    # bot 为 None → 回落本地 COUNT
    app.state.bot = None
    r = client.get(f"/api/group/{GROUP}/stats")
    ok &= check("bot 为 None 时回落本地花名册 5",
                r.status_code == 200 and r.json().get("total_members") == 5)
    return ok


def _read_html():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        return f.read()


def test_panel_text_keys():
    ok = True
    new_keys = {
        "ui.members.restricted_timeout_title": "⏰ 验证超时禁言（{count} 人）",
        "ui.members.restricted_empty_timeout": "暂无验证超时被禁言的成员",
    }
    ok &= check("2 个新 panel text 键种子值正确",
                all(DEFAULT_PANEL_TEXTS.get(k, {}).get("text") == v
                    for k, v in new_keys.items()))
    html = _read_html()
    ok &= check("2 个新键在 index.html 内嵌字典里与种子一致",
                all(f'"{k}": "{v}"' in html for k, v in new_keys.items()))
    ok &= check("已有 restricted_* 键默认值未动",
                DEFAULT_PANEL_TEXTS["ui.members.restricted_muted_title"]["text"]
                == "🔇 禁言名单（{count} 人）"
                and DEFAULT_PANEL_TEXTS["ui.members.restricted_banned_title"]["text"]
                == "🚫 封禁名单（{count} 人）"
                and DEFAULT_PANEL_TEXTS["ui.members.restricted_empty_muted"]["text"]
                == "暂无被禁言的成员"
                and DEFAULT_PANEL_TEXTS["ui.members.restricted_empty_banned"]["text"]
                == "暂无被封禁的成员")
    return ok


def test_panel_wiring():
    html = _read_html()
    ok = True
    ok &= check("view-members 有验证超时禁言抽屉（toggle/body/search/list）",
                'id="restricted-timeout-toggle"' in html
                and 'id="restricted-timeout-body"' in html
                and 'id="restricted-timeout-search"' in html
                and 'id="restricted-timeout-list"' in html)
    ok &= check("抽屉默认收起（body 带 hidden，caret 是 ▸）",
                'id="restricted-timeout-body" class="hidden space-y-2 pt-1"' in html
                and 'id="restricted-timeout-caret">▸</span>' in html)
    ok &= check("抽屉首次展开才请求 /blacklist（loaded 标志）",
                "if (!timeoutDrawer.loaded) await loadTimeoutBlacklist();" in html
                and "timeoutDrawer.loaded = true;" in html
                and "`/api/group/${appState.activeGroupId}/blacklist`" in html)
    ok &= check("抽屉标题/空态/永久/解禁走 text 键",
                "tx('ui.members.restricted_timeout_title', { count: list.length })"
                in html
                and "tx('ui.members.restricted_empty_timeout')" in html
                and "tx('ui.members.restricted_permanent')" in html
                and "${tx('common.unmute')}" in html)
    ok &= check("抽屉搜索框复用 restricted_search_ph，按名字/ID 过滤",
                'id="restricted-timeout-search"' in html
                and 'data-tx-ph="ui.members.restricted_search_ph"' in html
                and "oninput=\"renderTimeoutBlacklist()\"" in html
                and "all.filter(b => `${b.user_name || ''} ${b.user_id}`"
                in html)
    ok &= check("解禁调 POST .../blacklist/{id}/unmute，成功后重拉刷新",
                "apiRequest('POST', `/api/group/${appState.activeGroupId}/blacklist/${userId}/unmute`)"
                in html
                and "await loadTimeoutBlacklist();" in html)
    ok &= check("切群时 resetTimeoutDrawer 收起并清数据",
                "resetTimeoutDrawer();" in html
                and "function resetTimeoutDrawer()" in html)
    ok &= check("appState 有 timeoutBlacklist 初始状态",
                "timeoutBlacklist: []," in html)
    ok &= check("mock 已有黑名单数据与 GET/unmute 处理（v4.3 已接，无需新增）",
                "mockStore.blacklist" in html
                and "sub === 'blacklist'" in html
                and "sub.startsWith('blacklist/') && sub.endsWith('/unmute')"
                in html)
    ok &= check("成员页顶部“共 N 位成员”分页文案未动（仍是本地花名册）",
                'id="members-total-label"' in html
                and "共 0 位成员" in html)
    return ok


def test_main_script_node_check():
    """按行号抽取主 <script> 块跑 node --check；行号动态定位，不硬编码。"""
    html_path = os.path.join(os.path.dirname(__file__), "..",
                             "app/web/templates/index.html")
    with open(html_path, encoding="utf-8") as f:
        lines = f.readlines()
    script_opens = [i for i, ln in enumerate(lines)
                    if ln.strip() == "<script>"]
    script_closes = [i for i, ln in enumerate(lines)
                     if ln.strip() == "</script>"]
    ok = True
    ok &= check("主 <script> 块行号能定位",
                bool(script_opens) and bool(script_closes)
                and script_opens[-1] < script_closes[-1])
    js_path = "/tmp/test_v51_main_script.js"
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
    results.append(await test_blacklist_shape())
    results.append(await test_stats_live_count())
    results.append(test_panel_text_keys())
    results.append(test_panel_wiring())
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

# -*- coding: utf-8 -*-
"""全局配置档案 + 跨群复制模板 + 导出/导入扩展到 14 类（v5.5）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v55_global_config_20261201.py

覆盖（pao 2026-12-01 定）：
1. 导出 v1.2：14 类全在（验证/欢迎+模板/审核+规则/模型/应急/运势/
   AI 新闻/强制订阅/积分设置+规则/骰子/轮播广告+条目/底部按钮/其他/关键词）；
2. 导入到新群：14 类全量覆盖落库，欢迎模板以副本形式新建并重映射
   active_template_id（复制语义 1.b，原文不动）；
3. 全局配置档案：只归保存者本人——他人列表为空、应用 404、删除 404；
   同名再保存是覆盖（同一 profile_id，列表仍 1 条）；
4. 应用时勾选分类：只勾欢迎 → 验证不动、欢迎变；再勾验证 → 验证变；
5. 跨群复制模板：复制到新群是新行（group_id=新群、owner=本人、内容相同），
   原件不动；别人复制我的模板 403；
6. /api/my-templates：只列我自己的模板，带来源群名；别人列表为空；
7. 面板文字：key 总数 654，种子与内嵌字典一致，新 key 都在；
8. 面板主 <script> 块 node --check 通过（行号动态定位）。
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile

os.environ["DATABASE_PATH"] = "/tmp/test_v55_global_config_20261201.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient

from app.api.auth import get_current_user
from app.database.db import close_db, ensure_group_initialized, get_db, init_db
from app.panel_texts import DEFAULT_PANEL_TEXTS

GROUP_A = -1004496842671  # 拥抱A i（源群）
GROUP_B = -1003110171844  # FoxAI（目标群）
USER_A = 111111
USER_B = 222222

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)
    return cond


async def seed_group_a():
    # 注意：ensure_group_initialized 已给单行配置表插了默认行，下面用 UPDATE
    # 改值；多行表（规则/广告/按钮/关键词）和未种子化的表才用 INSERT。
    async with get_db() as db:
        await db.execute(
            "UPDATE group_captcha_settings SET enabled = 1, captcha_type = 'math',"
            " timeout = 90, action_on_fail = 'mute_permanent', auto_delete_prompt = 1"
            " WHERE group_id = ?",
            (GROUP_A,),
        )
        await db.execute(
            "UPDATE group_moderation_settings SET block_tg_links = 1,"
            " block_all_urls = 1, block_forwards = 0, send_warning_msg = 1,"
            " warning_ttl = 10, max_warn_count = 5, warn_action = 'mute',"
            " moderate_admins = 0, delete_external_mentions = 0, admin_mention_mute = 1"
            " WHERE group_id = ?",
            (GROUP_A,),
        )
        await db.execute(
            "INSERT INTO group_sensitive_rules (group_id, pattern, match_type,"
            " punish_action, mute_duration) VALUES (?, '垃圾广告', 'contains',"
            " 'delete_only', 3600)",
            (GROUP_A,),
        )
        await db.execute(
            "INSERT INTO group_sensitive_rules (group_id, pattern, match_type,"
            " punish_action, mute_duration) VALUES (?, '加微.*[0-9]{5,}', 'regex',"
            " 'mute', 3600)",
            (GROUP_A,),
        )
        await db.execute(
            "UPDATE group_llm_settings SET enabled = 1, base_url ="
            " 'http://127.0.0.1:11434', model_name = 'qwen2.5:7b',"
            " system_prompt = '测试人设', trigger_on_mention = 1, trigger_on_reply = 0,"
            " trigger_keywords = 'ai,助手', context_enabled = 1,"
            " context_mode = 'shared', context_limit = 10 WHERE group_id = ?",
            (GROUP_A,),
        )
        await db.execute(
            "UPDATE group_emergency_settings SET lockdown_mode = 0, raid_protection = 1,"
            " enable_admin_call = 1, notify_admins_dm = 0 WHERE group_id = ?",
            (GROUP_A,),
        )
        await db.execute(
            "INSERT INTO group_fortune_settings (group_id, enabled, tiers_json)"
            " VALUES (?, 1, ?)",
            (GROUP_A, json.dumps([{"name": "大吉", "weight": 50, "lines": ["好运"]}], ensure_ascii=False)),
        )
        await db.execute(
            "INSERT INTO ai_news_settings (group_id, daily_enabled, daily_time,"
            " breaking_enabled, breaking_high_signal, breaking_models, breaking_events,"
            " max_breaking_per_day) VALUES (?, 1, '08:30', 1, '', '', '', 10)",
            (GROUP_A,),
        )
        await db.execute(
            "INSERT INTO group_force_subscribe (group_id, enabled, channel, prompt_text)"
            " VALUES (?, 1, '@testchannel', '请订阅')",
            (GROUP_A,),
        )
        await db.execute(
            "UPDATE point_settings SET alias = '金币', daily_max = 100, decimals = 0,"
            " auto_clear_inactive = 0, signin_points = 20, streak_bonus_points = 5,"
            " enabled = 1 WHERE group_id = ?",
            (GROUP_A,),
        )
        for trigger, points in (("first_message", 5), ("every_message", 1)):
            await db.execute(
                "INSERT INTO point_rules (group_id, trigger_action, points, chance,"
                " enabled) VALUES (?, ?, ?, 100, 1)",
                (GROUP_A, trigger, points),
            )
        await db.execute(
            "UPDATE dice_settings SET enabled = 1, cost_per_round = 50,"
            " payout_multiplier = 2.0, house_cut_percent = 0 WHERE group_id = ?",
            (GROUP_A,),
        )
        await db.execute(
            "UPDATE rotating_ads_settings SET enabled = 1, interval_minutes = 30,"
            " display_seconds = 0, last_ad_index = -1, last_post_at = ''"
            " WHERE group_id = ?",
            (GROUP_A,),
        )
        for img, link, text in (
            ("", "https://example.com", "广告一"),
            ("https://example.com/a.png", "", "广告二"),
        ):
            await db.execute(
                "INSERT INTO rotating_ads (group_id, image_url, link_url, text, enabled)"
                " VALUES (?, ?, ?, ?, 1)",
                (GROUP_A, img, link, text),
            )
        for btext, rtext in (("官网", "欢迎访问官网"), ("规则", "群规如下")):
            await db.execute(
                "INSERT INTO bottom_buttons (group_id, button_text, reply_text, enabled)"
                " VALUES (?, ?, ?, 1)",
                (GROUP_A, btext, rtext),
            )
        await db.execute(
            "UPDATE group_misc_settings SET auto_delete_join = 1, auto_delete_leave = 1,"
            " auto_delete_pinned_notice = 1, auto_delete_promotion = 0,"
            " cancel_channel_pin = 0, calculator = 1, auto_check_u = 0"
            " WHERE group_id = ?",
            (GROUP_A,),
        )
        for kw, mt, rep in (
            ("群规", "exact", "群规：文明发言"),
            ("价格", "contains", "价格见官网"),
        ):
            await db.execute(
                "INSERT INTO keyword_replies (group_id, keyword, match_type, reply_text,"
                " enabled) VALUES (?, ?, ?, ?, 1)",
                (GROUP_A, kw, mt, rep),
            )


async def row(sql, args=()):
    async with get_db() as db:
        return await db.fetchrow(sql, args)


async def rows(sql, args=()):
    async with get_db() as db:
        return await db.fetch(sql, args)


async def main():
    await close_db()
    if os.path.exists("/tmp/test_v55_global_config_20261201.db"):
        os.remove("/tmp/test_v55_global_config_20261201.db")
    await init_db()
    await ensure_group_initialized(GROUP_A, "拥抱A i")
    await ensure_group_initialized(GROUP_B, "FoxAI")
    await seed_group_a()

    from app.main import app
    client = TestClient(app)
    ok = True

    def as_user(uid):
        app.dependency_overrides[get_current_user] = lambda: {
            "id": uid, "first_name": "T", "username": "t"}

    # 0. A 建模板并设为欢迎生效模板
    as_user(USER_A)
    r = client.post(f"/api/group/{GROUP_A}/templates", json={
        "template_name": "A 的欢迎模板", "media_type": "none", "media_source": "",
        "content": "欢迎 {mention} 加入",
        "buttons": [[{"text": "官网", "url": "https://example.com", "style": "primary"}]],
    })
    assert r.status_code == 200, r.text
    tpl_a = r.json()["template"]["template_id"]
    ok &= check("A 新建模板 200", True)
    r = client.post(f"/api/group/{GROUP_A}/welcome", json={
        "enabled": True, "active_template_id": tpl_a,
        "delete_ttl": 60, "clean_previous": False})
    ok &= check("A 绑定欢迎模板 200", r.status_code == 200)

    # 1. 导出 v1.2：14 类全在
    r = client.get(f"/api/group/{GROUP_A}/export")
    assert r.status_code == 200, r.text
    exp = r.json()
    ok &= check("导出 version=1.2", exp.get("version") == "1.2")
    ok &= check("导出 captcha timeout=90",
                exp.get("captcha") and exp["captcha"]["timeout"] == 90)
    ok &= check("导出 welcome 指向 A 模板",
                exp.get("welcome") and exp["welcome"]["active_template_id"] == tpl_a)
    ok &= check("导出 moderation 规则 2 条",
                exp.get("moderation") and len(exp["moderation"].get("rules") or []) == 2)
    ok &= check("导出 llm context_mode=shared",
                exp.get("llm") and exp["llm"]["context_mode"] == "shared")
    ok &= check("导出 fortune 1 档",
                exp.get("fortune") and len(exp["fortune"]["tiers"]) == 1)
    ok &= check("导出 ai_news daily_time=08:30",
                exp.get("ai_news") and exp["ai_news"]["daily_time"] == "08:30")
    ok &= check("导出 force_subscribe 频道",
                exp.get("force_subscribe") and exp["force_subscribe"]["channel"] == "@testchannel")
    ok &= check("导出 point_settings 别名金币",
                exp.get("point_settings") and exp["point_settings"]["alias"] == "金币")
    ok &= check("导出 point_rules 2 条",
                isinstance(exp.get("point_rules"), list) and len(exp["point_rules"]) == 2)
    ok &= check("导出 dice cost=50",
                exp.get("dice") and exp["dice"]["cost_per_round"] == 50)
    ok &= check("导出 rotating_ads 2 条",
                isinstance(exp.get("rotating_ads"), list) and len(exp["rotating_ads"]) == 2)
    ok &= check("导出 bottom_buttons 2 条",
                isinstance(exp.get("bottom_buttons"), list) and len(exp["bottom_buttons"]) == 2)
    ok &= check("导出 misc calculator 开",
                exp.get("misc") and bool(exp["misc"]["calculator"]))
    ok &= check("导出 keyword_replies 2 条",
                isinstance(exp.get("keyword_replies"), list) and len(exp["keyword_replies"]) == 2)

    # 2. 导入到 B：14 类全量覆盖落库
    r = client.post(f"/api/group/{GROUP_B}/import", json=exp)
    ok &= check("导入到 B 200", r.status_code == 200)
    if r.status_code != 200:
        print("IMPORT FAIL:", r.text[:500])
    cap_b = await row(
        "SELECT timeout, action_on_fail FROM group_captcha_settings WHERE group_id = ?",
        (GROUP_B,))
    ok &= check("B captcha timeout=90",
                cap_b and cap_b["timeout"] == 90 and cap_b["action_on_fail"] == "mute_permanent")
    wel_b = await row(
        "SELECT active_template_id, delete_ttl FROM group_welcome_settings WHERE group_id = ?",
        (GROUP_B,))
    ok &= check("B welcome delete_ttl=60", wel_b and wel_b["delete_ttl"] == 60)
    tpl_b1 = wel_b["active_template_id"] if wel_b else None
    ok &= check("B 欢迎模板是新副本（不是 A 的 id）",
                tpl_b1 is not None and tpl_b1 != tpl_a)
    copy_row = await row(
        "SELECT group_id, owner_user_id, content FROM message_templates WHERE template_id = ?",
        (tpl_b1,))
    ok &= check("B 副本行 group_id=B、owner=A、内容相同",
                copy_row and copy_row["group_id"] == GROUP_B
                and copy_row["owner_user_id"] == USER_A
                and copy_row["content"] == "欢迎 {mention} 加入")
    ok &= check("B fortune 1 档",
                (await row("SELECT tiers_json FROM group_fortune_settings WHERE group_id = ?",
                           (GROUP_B,))) is not None)
    ok &= check("B ai_news daily_time=08:30",
                (await row("SELECT daily_time FROM ai_news_settings WHERE group_id = ?",
                           (GROUP_B,)))["daily_time"] == "08:30")
    ok &= check("B point_rules 2 条",
                len(await rows("SELECT 1 FROM point_rules WHERE group_id = ?", (GROUP_B,))) == 2)
    ok &= check("B rotating_ads 2 条",
                len(await rows("SELECT 1 FROM rotating_ads WHERE group_id = ?", (GROUP_B,))) == 2)
    ok &= check("B bottom_buttons 2 条",
                len(await rows("SELECT 1 FROM bottom_buttons WHERE group_id = ?", (GROUP_B,))) == 2)
    ok &= check("B keyword_replies 2 条",
                len(await rows("SELECT 1 FROM keyword_replies WHERE group_id = ?", (GROUP_B,))) == 2)
    ok &= check("B misc calculator 开",
                bool((await row("SELECT calculator FROM group_misc_settings WHERE group_id = ?",
                                (GROUP_B,)))["calculator"]))
    ok &= check("B force_subscribe 频道",
                (await row("SELECT channel FROM group_force_subscribe WHERE group_id = ?",
                           (GROUP_B,)))["channel"] == "@testchannel")

    # 3. 全局配置档案：保存 / 列表隔离 / 他人应用 404 / 他人删除 404
    r = client.post("/api/global-configs",
                    json={"group_id": GROUP_A, "profile_name": "我的默认配置"})
    ok &= check("保存全局配置 200", r.status_code == 200)
    pid = r.json().get("profile_id") if r.status_code == 200 else None
    ok &= check("profile_id 是 hex 文本", bool(pid) and isinstance(pid, str))
    r = client.get("/api/global-configs")
    profiles = r.json().get("profiles") if r.status_code == 200 else []
    ok &= check("A 列表 1 条、14 类",
                len(profiles) == 1 and len(profiles[0].get("categories") or []) == 14)
    as_user(USER_B)
    r = client.get("/api/global-configs")
    ok &= check("B 列表为空（只归保存者本人）", r.json().get("profiles") == [])
    r = client.post(f"/api/group/{GROUP_B}/apply-global-config",
                    json={"profile_id": pid, "categories": ["all"]})
    ok &= check("B 应用他人档案 404", r.status_code == 404)
    r = client.delete(f"/api/global-configs/{pid}")
    ok &= check("B 删除他人档案 404", r.status_code == 404)
    as_user(USER_A)

    # 4. 勾选分类应用：先把 B 验证改成 timeout=999，再只应用欢迎
    r = client.post(f"/api/group/{GROUP_B}/captcha", json={
        "enabled": True, "captcha_type": "math", "timeout": 300,
        "action_on_fail": "kick", "auto_delete_prompt": True})
    ok &= check("B 验证先改成 300", r.status_code == 200)
    r = client.post(f"/api/group/{GROUP_B}/apply-global-config",
                    json={"profile_id": pid, "categories": ["welcome"]})
    ok &= check("只应用欢迎 200", r.status_code == 200)
    cap_b2 = await row(
        "SELECT timeout FROM group_captcha_settings WHERE group_id = ?", (GROUP_B,))
    ok &= check("只应用欢迎后验证仍是 300（没动）",
                cap_b2 and cap_b2["timeout"] == 300)
    wel_b2 = await row(
        "SELECT active_template_id FROM group_welcome_settings WHERE group_id = ?",
        (GROUP_B,))
    ok &= check("只应用欢迎后欢迎模板换成新副本",
                wel_b2 and wel_b2["active_template_id"] not in (None, tpl_b1))
    r = client.post(f"/api/group/{GROUP_B}/apply-global-config",
                    json={"profile_id": pid, "categories": ["captcha"]})
    ok &= check("再应用验证 200", r.status_code == 200)
    cap_b3 = await row(
        "SELECT timeout FROM group_captcha_settings WHERE group_id = ?", (GROUP_B,))
    ok &= check("应用验证后 timeout 回到 90", cap_b3 and cap_b3["timeout"] == 90)

    # 3b. 同名再保存是覆盖
    r = client.post("/api/global-configs",
                    json={"group_id": GROUP_A, "profile_name": "我的默认配置"})
    ok &= check("同名再保存 200", r.status_code == 200)
    ok &= check("同名再保存是同一 profile_id",
                r.json().get("profile_id") == pid)
    r = client.get("/api/global-configs")
    ok &= check("同名再保存后列表仍 1 条", len(r.json().get("profiles") or []) == 1)

    # 5. 跨群复制模板
    r = client.post(f"/api/group/{GROUP_B}/templates/copy",
                    json={"source_template_id": tpl_a})
    ok &= check("复制模板到 B 200", r.status_code == 200)
    tpl_copy = r.json().get("template") or {}
    ok &= check("复制出新 id", tpl_copy.get("template_id") not in (None, tpl_a))
    crow = await row(
        "SELECT group_id, owner_user_id, content, buttons_json FROM message_templates"
        " WHERE template_id = ?",
        (tpl_copy.get("template_id"),))
    ok &= check("复制行 group_id=B、owner=A、内容与按钮相同",
                crow and crow["group_id"] == GROUP_B and crow["owner_user_id"] == USER_A
                and crow["content"] == "欢迎 {mention} 加入"
                and json.loads(crow["buttons_json"] or "[]")
                == [[{"text": "官网", "url": "https://example.com", "style": "primary"}]])
    orig = await row(
        "SELECT group_id, content FROM message_templates WHERE template_id = ?",
        (tpl_a,))
    ok &= check("原件不动（仍在 A 群）",
                orig and orig["group_id"] == GROUP_A)
    as_user(USER_B)
    r = client.post(f"/api/group/{GROUP_B}/templates/copy",
                    json={"source_template_id": tpl_a})
    ok &= check("别人复制我的模板 403", r.status_code == 403)
    as_user(USER_A)

    # 6. /api/my-templates
    r = client.get("/api/my-templates")
    mine = r.json().get("templates") if r.status_code == 200 else []
    mine_a = [t for t in mine if t["template_id"] == tpl_a]
    ok &= check("我的模板列表里有 A 模板且带群名",
                len(mine_a) == 1 and mine_a[0].get("group_title") == "拥抱A i")
    as_user(USER_B)
    r = client.get("/api/my-templates")
    ok &= check("B 的模板列表为空", r.json().get("templates") == [])
    as_user(USER_A)

    # 7. 面板文字：654 key，种子与内嵌字典一致，新 key 都在
    ok &= check("面板文字 key 总数 654", len(DEFAULT_PANEL_TEXTS) == 654)
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"), encoding="utf-8") as f:
        html = f.read()
    import re as _re
    m = _re.search(r"const DEFAULT_PANEL_TEXTS = (\{.*?\});\n", html, _re.S)
    embedded = json.loads(m.group(1)) if m else {}
    seed = {k: v["text"] for k, v in DEFAULT_PANEL_TEXTS.items()}
    ok &= check("种子与内嵌字典一致", seed == embedded)
    for k in ("view.portability.global_title", "ui.portability.global_save_btn",
              "ui.templates.copy_btn", "ui.templates.copy_to_group_btn",
              "empty.global_configs", "toast.t91", "toast.t96"):
        ok &= check(f"新 key 在种子与内嵌字典里：{k}",
                    k in seed and k in embedded)

    # 8. 主 <script> 块 node --check（行号动态定位）
    lines = html.split("\n")
    starts = [i for i, line in enumerate(lines)
              if "<script>" in line and "src=" not in line]
    ends = [i for i, line in enumerate(lines) if "</script>" in line]
    start, end = starts[-1], ends[-1]
    ok &= check("主 <script> 块是最后一个 script 块", start > 0 and end > start)
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as tf:
        tf.write("\n".join(lines[start + 1:end]))
        tmp = tf.name
    proc = subprocess.run(["node", "--check", tmp], capture_output=True, text=True)
    os.unlink(tmp)
    ok &= check("主 <script> 块 node --check 通过", proc.returncode == 0)
    if proc.returncode != 0:
        print(proc.stderr[:500])

    await close_db()
    print(f"\n{len(failures)} 个失败" if failures else "\n全部通过")
    return not failures


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)

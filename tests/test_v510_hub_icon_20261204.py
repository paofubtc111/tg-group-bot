# -*- coding: utf-8 -*-
"""中枢主标题区盾牌图标可配置（v5.10）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v510_hub_icon_20261204.py

覆盖：
1. 面板文字：新增 hub.icon，默认值 🛡️，group_label 与 hub.title 一致
   （中枢）；种子与内嵌字典一致，两边各 718 个 key（684 + 1）。
2. DB 播种：init_db 后 panel_texts 里 hub.icon 值为 🛡️，全表共 718 行。
3. 前端：头部盾牌 div 带 id="hub-header-icon"；applyPanelTexts 里用
   hubIconHtml() 渲染中枢图标；#hub-header-icon img 有样式（图片铺满
   36px 圆角方块）；主 <script> 块行号 1762–6971，node --check 通过。
4. 渲染逻辑（node 实跑从 index.html 抽出的真实 tx / escapeHtml /
   hubIconHtml）：emoji 值原样出；http/https 值渲染成 <img>；库里没
   key 回退 🛡️；值为空串也回退 🛡️；URL 里的 & 被转义。
"""
import asyncio
import os
import re
import subprocess
import sys

os.environ["DATABASE_PATH"] = "/tmp/test_v510_hub_icon_20261204.db"
os.environ["BOT_TOKEN"] = "123456:TESTTOKEN"
os.environ["DEV_MODE"] = "true"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.database.db import close_db, get_db, init_db
from app.panel_texts import DEFAULT_PANEL_TEXTS


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    return cond


def _read_html():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        return f.read()


def test_panel_texts_hub_icon():
    html = _read_html()
    ok = True
    ok &= check("hub.icon 在种子里，默认值是 🛡️",
                DEFAULT_PANEL_TEXTS.get("hub.icon", {}).get("text") == "🛡️")
    ok &= check("hub.icon 的 group_label 与 hub.title 一致（中枢）",
                DEFAULT_PANEL_TEXTS["hub.icon"]["group_label"] == "中枢"
                == DEFAULT_PANEL_TEXTS["hub.title"]["group_label"])
    ok &= check("hub.icon 在 index.html 内嵌字典里且值一致",
                '"hub.icon": "🛡️"' in html)
    ok &= check("DEFAULT_PANEL_TEXTS 共 718 个 key",
                len(DEFAULT_PANEL_TEXTS) == 718)
    inline_keys = re.findall(r'"([A-Za-z0-9_.\-]+)": "',
                             html[html.index("const DEFAULT_PANEL_TEXTS = {"):
                                  html.index("};", html.index(
                                      "const DEFAULT_PANEL_TEXTS = {"))])
    ok &= check("index.html 内嵌字典共 718 个 key 且与种子集合一致",
                len(inline_keys) == 718
                and set(inline_keys) == set(DEFAULT_PANEL_TEXTS))
    ok &= check("30 个 mod.*.icon 不变（仍是 30 个）",
                len([k for k in DEFAULT_PANEL_TEXTS
                     if k.startswith("mod.") and k.endswith(".icon")]) == 30)
    ok &= check("hub.title / hub.subtitle 的值没动",
                DEFAULT_PANEL_TEXTS["hub.title"]["text"] == "群管与 AI 控制中枢"
                and DEFAULT_PANEL_TEXTS["hub.subtitle"]["text"]
                == "验证 · 欢迎 · 拦截 · 自动回复 · 定时 · 订阅 · 统计 · Ollama")
    return ok


async def test_db_seeding():
    await close_db()
    if os.path.exists("/tmp/test_v510_hub_icon_20261204.db"):
        os.remove("/tmp/test_v510_hub_icon_20261204.db")
    await init_db()
    ok = True
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT key, text FROM panel_texts WHERE key = 'hub.icon'"
        )
        total = await db.fetch("SELECT COUNT(*) AS n FROM panel_texts")
    ok &= check("init_db 播种后库里 hub.icon 值为 🛡️",
                len(rows) == 1 and rows[0]["text"] == "🛡️")
    ok &= check("init_db 播种后 panel_texts 全表共 718 行",
                total[0]["n"] == 718)
    return ok


def test_frontend_render():
    html = _read_html()
    lines = html.splitlines()
    ok = True
    ok &= check("hubIconHtml 已定义",
                "function hubIconHtml()" in html)
    ok &= check("头部盾牌 div 带 id=\"hub-header-icon\" 且静态内容仍是 🛡️",
                'id="hub-header-icon"' in html
                and re.search(r'id="hub-header-icon"[^>]*>\s*🛡️', html)
                is not None)
    ok &= check("applyPanelTexts 用 hubIconHtml() 渲染中枢头部图标",
                "hubIconEl.innerHTML = hubIconHtml()" in html)
    ok &= check("hubIconHtml：URL 分支渲染 <img>，否则回退 🛡️",
                "indexOf('http://') === 0" in html
                and "indexOf('https://') === 0" in html
                and "'<img src=\"' + escapeHtml(v) + '\" alt=\"\" loading=\"lazy\" data-fallback=\"🛡️\" />'" in html
                and "if (v === 'hub.icon' || !v) v = '🛡️';" in html)
    ok &= check("#hub-header-icon img 有样式（图片铺满 36px 圆角方块）",
                "#hub-header-icon img {" in html
                and "object-fit: cover;" in html)
    ok &= check("30 个功能卡仍走 moduleIconHtml（没被 hubIconHtml 替换）",
                "${moduleIconHtml(item)}" in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1762 行",
                script_opens and script_opens[-1] + 1 == 1762)
    ok &= check("主 </script> 在 6971 行",
                script_closes and script_closes[-1] + 1 == 6971)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v510_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v510_main_script.js"],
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


def test_render_logic_node():
    """node 实跑真实的 tx / escapeHtml / hubIconHtml。"""
    html = _read_html()
    lines = html.splitlines()
    ok = True
    tx_src = _extract_fn(lines, "tx")
    esc_src = _extract_fn(lines, "escapeHtml")
    icon_src = _extract_fn(lines, "hubIconHtml")
    harness = """
const DEFAULT_PANEL_TEXTS = {};
let panelTexts = {
  'hub.icon': '🛡️'
};
%s
%s
%s
const cases = [
  ['emoji 值原样出', hubIconHtml(), '🛡️'],
];
panelTexts = { 'hub.icon': 'https://cdn.example.com/x.png?u=1&v=2' };
cases.push(['https 值渲染成 <img>', hubIconHtml(),
   '<img src="https://cdn.example.com/x.png?u=1&amp;v=2" alt="" loading="lazy" data-fallback="🛡️" />']);
panelTexts = { 'hub.icon': 'http://img.example.com/a.png' };
cases.push(['http 值渲染成 <img>', hubIconHtml(),
   '<img src="http://img.example.com/a.png" alt="" loading="lazy" data-fallback="🛡️" />']);
panelTexts = {};
cases.push(['库里没 key 回退 🛡️', hubIconHtml(), '🛡️']);
panelTexts = { 'hub.icon': '' };
cases.push(['值为空串回退 🛡️', hubIconHtml(), '🛡️']);
let failed = 0;
for (const [name, got, want] of cases) {
  if (got === want) { console.log('PASS ' + name); }
  else { console.log('FAIL ' + name + ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)); failed++; }
}
process.exit(failed ? 1 : 0);
""" % (tx_src, esc_src, icon_src)
    with open("/tmp/test_v510_icon_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v510_icon_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑 hubIconHtml：emoji/URL/回退/转义 5 例全过",
                proc.returncode == 0)
    return ok


async def main():
    results = []
    try:
        results.append(test_panel_texts_hub_icon())
        results.append(await test_db_seeding())
        results.append(test_frontend_render())
        results.append(test_render_logic_node())
    finally:
        await close_db()
    total = len(results)
    passed = sum(1 for r in results if r)
    print(f"\n{passed}/{total} 组测试通过", flush=True)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

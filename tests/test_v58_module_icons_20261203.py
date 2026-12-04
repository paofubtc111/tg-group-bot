# -*- coding: utf-8 -*-
"""首页功能卡片图标可配置（v5.8）测试。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v58_module_icons_20261203.py

覆盖：
1. 面板文字：HUB_MODULES 全部 30 个模块新增 mod.<id>.icon，默认值就是
   各模块原来写死的 emoji；种子与内嵌字典一致，两边各 718 个 key
   （654 + 30）；icon key 的 group_label 与该模块 title/desc 一致。
2. DB 播种：init_db 后 panel_texts 里 mod.*.icon 共 30 行，值是默认 emoji。
3. 前端：renderHubCards 用 moduleIconHtml(item) 渲染图标，不再直接插
   ${item.icon}；.icon-tile img 有样式；主 <script> 块行号 1673–6379，
   node --check 通过。
4. 渲染逻辑（node 实跑从 index.html 抽出的真实 tx / escapeHtml /
   moduleIconHtml）：emoji 值原样出；http/https 值渲染成 <img>；
   库里没 key 回退写死 emoji；值为空串也回退；URL 里的 & 被转义。
"""
import asyncio
import os
import re
import subprocess
import sys

os.environ["DATABASE_PATH"] = "/tmp/test_v58_module_icons_20261203.db"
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


def _hub_modules(html):
    """从 index.html 解析 HUB_MODULES：[(id, icon, titleKey, descKey)]。"""
    m = re.search(r"const HUB_MODULES = \[(.*?)\n    \];", html, re.S)
    assert m, "index.html 里找不到 HUB_MODULES"
    entries = re.findall(
        r"id: '([^']+)',\s*\n\s*icon: '([^']+)',\s*\n\s*titleKey: '([^']+)',"
        r"\s*\n\s*descKey: '([^']+)'",
        m.group(1),
    )
    return entries


def test_panel_texts_icons():
    html = _read_html()
    mods = _hub_modules(html)
    ok = True
    ok &= check("HUB_MODULES 共 28 个模块（v5.19 起面板去掉机器人欢迎语）", len(mods) == 28)
    icon_keys = {f"mod.{mid}.icon": icon for mid, icon, _, _ in mods}
    ok &= check("30 个 mod.*.icon 都在种子里",
                all(k in DEFAULT_PANEL_TEXTS for k in icon_keys))
    ok &= check("种子里 icon 默认值 = 各模块原来的 emoji",
                all(DEFAULT_PANEL_TEXTS[k]["text"] == v
                    for k, v in icon_keys.items()))
    ok &= check("icon key 的 group_label 与该模块 title/desc 一致",
                all(DEFAULT_PANEL_TEXTS[f"mod.{mid}.icon"]["group_label"]
                    == DEFAULT_PANEL_TEXTS[tk]["group_label"]
                    == DEFAULT_PANEL_TEXTS[dk]["group_label"]
                    for mid, _, tk, dk in mods))
    ok &= check("30 个 icon key 都在 index.html 内嵌字典里且值一致",
                all(f'"{k}": "{v}"' in html for k, v in icon_keys.items()))
    ok &= check("DEFAULT_PANEL_TEXTS 共 718 个 key",
                len(DEFAULT_PANEL_TEXTS) == 718)
    inline_keys = re.findall(r'"([A-Za-z0-9_.\-]+)": "',
                             html[html.index("const DEFAULT_PANEL_TEXTS = {"):
                                  html.index("};", html.index(
                                      "const DEFAULT_PANEL_TEXTS = {"))])
    ok &= check("index.html 内嵌字典共 718 个 key 且与种子集合一致",
                len(inline_keys) == 718
                and set(inline_keys) == set(DEFAULT_PANEL_TEXTS))
    return ok


async def test_db_seeding():
    await close_db()
    if os.path.exists("/tmp/test_v58_module_icons_20261203.db"):
        os.remove("/tmp/test_v58_module_icons_20261203.db")
    await init_db()
    ok = True
    async with get_db() as db:
        rows = await db.fetch(
            "SELECT key, text FROM panel_texts WHERE key LIKE 'mod.%.icon'"
        )
    by_key = {r["key"]: r["text"] for r in rows}
    ok &= check("init_db 播种后库里 mod.*.icon 共 30 行", len(by_key) == 30)
    ok &= check("库里 icon 默认值抽查：🛡️/📊/🤖",
                by_key.get("mod.moderation.icon") == "🛡️"
                and by_key.get("mod.stats.icon") == "📊"
                and by_key.get("mod.llm.icon") == "🤖")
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


def test_frontend_render():
    html = _read_html()
    lines = html.splitlines()
    ok = True
    ok &= check("moduleIconHtml 已定义",
                "function moduleIconHtml(item)" in html)
    ok &= check("renderHubCards 用 moduleIconHtml(item) 渲染图标",
                "${moduleIconHtml(item)}" in html)
    ok &= check("卡片里不再直接插 ${item.icon}",
                "${item.icon}" not in html)
    ok &= check("moduleIconHtml：URL 分支渲染 <img>，否则回退 emoji",
                "indexOf('http://') === 0" in html
                and "indexOf('https://') === 0" in html
                and "'<img src=\"' + escapeHtml(v) + '\" alt=\"\" loading=\"lazy\" data-fallback=\"' + escapeHtml(item.icon) + '\" />'" in html
                and "if (v === iconKey || !v) v = item.icon;" in html)
    ok &= check(".icon-tile img 有样式（图片铺满圆角方块）",
                ".icon-tile img {" in html
                and "object-fit: cover;" in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1673 行",
                script_opens and script_opens[-1] + 1 == 1673)
    ok &= check("主 </script> 在 6379 行",
                script_closes and script_closes[-1] + 1 == 6379)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v58_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v58_main_script.js"],
                          capture_output=True, text=True, timeout=60)
    ok &= check("node --check 主 <script> 块通过", proc.returncode == 0)
    return ok


def test_render_logic_node():
    """node 实跑真实的 tx / escapeHtml / moduleIconHtml。"""
    html = _read_html()
    lines = html.splitlines()
    ok = True
    tx_src = _extract_fn(lines, "tx")
    esc_src = _extract_fn(lines, "escapeHtml")
    icon_src = _extract_fn(lines, "moduleIconHtml")
    harness = """
const DEFAULT_PANEL_TEXTS = {};
let panelTexts = {
  'mod.moderation.icon': '🛡️',
  'mod.stats.icon': 'https://cdn.example.com/x.png?u=1&v=2',
  'mod.llm.icon': 'http://img.example.com/a.png',
  'mod.members.icon': ''
};
%s
%s
%s
const item = (id, icon) => ({ id, icon });
const cases = [
  ['emoji 值原样出', moduleIconHtml(item('moderation', '🛡️')), '🛡️'],
  ['https 值渲染成 <img>', moduleIconHtml(item('stats', '📊')),
   '<img src="https://cdn.example.com/x.png?u=1&amp;v=2" alt="" loading="lazy" data-fallback="📊" />'],
  ['http 值渲染成 <img>', moduleIconHtml(item('llm', '🤖')),
   '<img src="http://img.example.com/a.png" alt="" loading="lazy" data-fallback="🤖" />'],
  ['库里没 key 回退写死 emoji', moduleIconHtml(item('fortune', '🎋')), '🎋'],
  ['值为空串回退写死 emoji', moduleIconHtml(item('members', '👥')), '👥'],
];
let failed = 0;
for (const [name, got, want] of cases) {
  if (got === want) { console.log('PASS ' + name); }
  else { console.log('FAIL ' + name + ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)); failed++; }
}
process.exit(failed ? 1 : 0);
""" % (tx_src, esc_src, icon_src)
    with open("/tmp/test_v58_icon_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v58_icon_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑 moduleIconHtml：emoji/URL/回退/转义 5 例全过",
                proc.returncode == 0)
    return ok


async def main():
    results = []
    try:
        results.append(test_panel_texts_icons())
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

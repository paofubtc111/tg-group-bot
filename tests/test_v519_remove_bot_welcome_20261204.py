# -*- coding: utf-8 -*-
"""v5.19 回归测试：面板删掉“机器人欢迎语”。

pao 2026-12-04 23:59 定：机器人欢迎语也从面板里删掉，只能在 Space 里配。
删法与 v5.17/v5.18 同款（只删面板 UI，不动功能）：
- HUB_MODULES 里删掉 bot-welcome 条目（29→28 个卡片，智能 AI 3→2），
  群底部按钮仍在、底部菜单仍不在；连带视图模板 view-bot-welcome、
  allViews 里的 'bot-welcome'、navigateToView 分支、状态徽章 case、
  演示 mock 的 botWelcome 分支与 bw* 工具函数、populateBotWelcomeForm /
  saveBotWelcome、refreshAllGroupData 里的加载与 bwInitEditor() 调用
  全部删掉；
- 面板文字库不动（mod/view/ui/fuzzy.bot-welcome 等 key 仍在种子里，
  Space 的功能详情页与面板文字页还在用，种子与内嵌字典保持一致，
  面板文字总数仍是 718）；
- 后端不动：/api/bot-welcome 读写接口、私聊 /start 欢迎语的实际
  发送逻辑都在，Space 照常用；
- 收藏里万一已有 bot-welcome 的旧行：渲染时 HUB_MODULES.find 找
  不到就过滤掉，不报错不显示；POST 再收藏它会 400（不在白名单里）。
  test_v518（删底部菜单的测试）仍然有效，计数断言除外。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \
    ~/workspace/.venv-bot-test/bin/python -u tests/test_v519_remove_bot_welcome_20261204.py

覆盖：
1. 前端静态：HUB_MODULES 共 28 条、有 bottom-buttons、无 bot-welcome、
   无 bot-menu；面板 HTML 里没有 view-bot-welcome 视图、没有
   populateBotWelcomeForm / saveBotWelcome / bw* 函数、allViews 里
   没有它；主 <script> 块行号 1673–6379，node --check 通过。
2. node 实跑真实的 renderHubCards：默认视图 28 个卡片、机器人欢迎语
   不在、群底部按钮在；搜“机器人欢迎语”找不到卡片；收藏里有
   bot-welcome 旧行时不崩、28 个卡片都在。
"""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name, flush=True)
    if not cond:
        failures.append(name)
    return cond


def _read_html():
    with open(os.path.join(os.path.dirname(__file__), "..",
                           "app/web/templates/index.html"),
              encoding="utf-8") as f:
        return f.read()


def test_frontend_strings():
    html = _read_html()
    lines = html.splitlines()
    ok = True
    m = re.search(r"const HUB_MODULES = (\[.*?\n    \]);", html, re.S)
    assert m, "HUB_MODULES not found"
    ids = re.findall(r"id: '([^']+)'", m.group(1))
    ok &= check("HUB_MODULES 共 28 条", len(ids) == 28)
    ok &= check("HUB_MODULES 里有 bottom-buttons", "bottom-buttons" in ids)
    ok &= check("HUB_MODULES 里没有 bot-welcome", "bot-welcome" not in ids)
    ok &= check("HUB_MODULES 里没有 bot-menu", "bot-menu" not in ids)
    ok &= check("智能 AI 2 个（机器人欢迎语已删）",
                sum(1 for _ in re.finditer(r"category: '智能 AI'", m.group(1))) == 2)
    ok &= check("内容互动 7 个不变",
                sum(1 for _ in re.finditer(r"category: '内容互动'", m.group(1))) == 7)
    ok &= check("面板 HTML 里没有 view-bot-welcome 视图",
                'id="view-bot-welcome"' not in html)
    ok &= check("没有 populateBotWelcomeForm/saveBotWelcome/bw* 函数",
                "populateBotWelcomeForm" not in html
                and "saveBotWelcome" not in html
                and "bwInitEditor" not in html
                and "bwCollectButtons" not in html
                and "bwUpdatePreview" not in html
                and "bwWrapFormat" not in html)
    ok &= check("allViews 里没有 bot-welcome",
                "'bot-welcome'" not in html.split("const allViews")[1].split(";")[0])
    ok &= check("面板文字 key 保留给 Space（mod/view/ui/fuzzy.bot-welcome 还在）",
                '"mod.bot-welcome.title"' in html
                and '"view.bot-welcome.title"' in html
                and '"fuzzy.bot-welcome"' in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1673 行",
                script_opens and script_opens[-1] + 1 == 1673)
    ok &= check("主 </script> 在 6379 行",
                script_closes and script_closes[-1] + 1 == 6379)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v519_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v519_main_script.js"],
                          capture_output=True, text=True, timeout=60)
    ok &= check("node --check 主 <script> 块通过", proc.returncode == 0)
    return ok


def _extract_fn(lines, name):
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


def test_render_hub_cards_node():
    """node 实跑真实的 renderHubCards：28 卡片 + 欢迎语不在 + 旧收藏行不崩。"""
    html = _read_html()
    lines = html.splitlines()
    ok = True
    tx_src = _extract_fn(lines, "tx")
    esc_src = _extract_fn(lines, "escapeHtml")
    match_src = _extract_fn(lines, "moduleMatchesSearch")
    mod_src = _extract_fn(lines, "moduleIconHtml")
    badge_src = _extract_fn(lines, "getModuleStatusBadge")
    render_src = _extract_fn(lines, "renderHubCards")
    m = re.search(r"const HUB_MODULES = (\[.*?\n    \]);", html, re.S)
    assert m, "HUB_MODULES not found"
    modules_src = m.group(1)
    m2 = re.search(r"const DEFAULT_PANEL_TEXTS = (\{.*?\});", html)
    assert m2, "embedded DEFAULT_PANEL_TEXTS not found"
    m3 = re.search(r"const PANEL_CATEGORY_KEYS = (\{.*?\});", html, re.S)
    assert m3, "PANEL_CATEGORY_KEYS not found"
    harness = """
let panelTexts = {};
const DEFAULT_PANEL_TEXTS = %s;
const HUB_MODULES = %s;
const PANEL_CATEGORY_KEYS = %s;
const appState = { searchQuery: '', categoryFilter: 'all', favorites: [],
  overview: {}, blacklist: [], bottomButtons: [] };
const grid = { innerHTML: '' };
const emptyBox = { classList: { add(){}, remove(){} } };
const emptyText = { textContent: '' };
const emptyReset = { classList: { add(){}, remove(){} } };
const document = { getElementById: (id) => ({
  'hub-cards-grid': grid, 'hub-search-empty': emptyBox,
  'hub-search-empty-text': emptyText, 'hub-search-empty-reset': emptyReset }[id] || null) };
%s
%s
%s
%s
%s
%s
const count = (h, s) => (h.split(s).length - 1);
function renderWith(cat, q, favs) {
  appState.categoryFilter = cat; appState.searchQuery = q; appState.favorites = favs;
  grid.innerHTML = '';
  renderHubCards();
  return grid.innerHTML;
}
let failed = 0;
function eq(name, got, want) {
  if (got === want) { console.log('PASS ' + name); }
  else { console.log('FAIL ' + name + ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)); failed++; }
}
let h = renderWith('all', '', []);
eq('默认视图 28 个卡片', count(h, 'navigateToView('), 28);
eq('机器人欢迎语不在面板里', h.indexOf('bot-welcome') === -1, true);
eq('面板里搜不到“机器人欢迎语”', h.indexOf('机器人欢迎语') === -1, true);
eq('底部按钮在面板里', count(h, "navigateToView('bottom-buttons')"), 1);
eq('底部菜单不在面板里', h.indexOf('bot-menu') === -1, true);
h = renderWith('all', '机器人欢迎语', []);
eq('搜“机器人欢迎语”无结果（空态）', count(h, 'navigateToView('), 0);
h = renderWith('all', '', ['bot-welcome', 'fortune']);
eq('收藏里有 bot-welcome 旧行也不崩，28 个卡片都在', count(h, 'navigateToView('), 28);
eq('fortune 只出现一次（收藏分区里）', count(h, "navigateToView('fortune')"), 1);
eq('旧行不进收藏分区', h.indexOf('bot-welcome') === -1, true);
process.exit(failed ? 1 : 0);
""" % (m2.group(1), modules_src, m3.group(1),
        tx_src, esc_src, match_src, mod_src, badge_src, render_src)
    with open("/tmp/test_v519_render_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v519_render_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑 renderHubCards v5.19 9 例全过", proc.returncode == 0)
    return ok


def main():
    results = []
    results.append(test_frontend_strings())
    results.append(test_render_hub_cards_node())
    ok = all(results)
    print(f"\n{'ALL PASS' if ok and not failures else 'FAILURES: ' + str(failures)}",
          flush=True)
    sys.exit(0 if ok and not failures else 1)


if __name__ == "__main__":
    main()

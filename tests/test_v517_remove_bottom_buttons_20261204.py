# -*- coding: utf-8 -*-
"""v5.17 回归测试：面板删掉“群底部按钮”，只留 Space 里管。

pao 2026-12-04 21:04 定：面板（Mini App）里的底部按钮卡片删除，
这个功能只能在 Space 里配。删的是面板 UI，不是功能本身：
- HUB_MODULES 里删掉 bottom-buttons 条目（29 个卡片），连带视图模板
  view-bottom-buttons、allViews 里的 'bottom-buttons'、navigateToView
  分支、状态徽章 case、演示 mock 的 bottomButtons 分支与 load/add/
  toggle/delete 四个函数全部删掉；
- 面板文字库不动（mod/view/ui/fuzzy.bottom-buttons 等 key 仍在种子里，
  Space 的功能详情页与面板文字页还在用，种子与内嵌字典保持一致，
  面板文字总数仍是 718）；
- 后端不动：/api/group/{id}/bottom-buttons 三个接口、导出/导入分类、
  群内「广告」弹按钮的逻辑都在，Space 照常用；
- 收藏里万一已有 bottom-buttons 的旧行：渲染时 HUB_MODULES.find 找
  不到就过滤掉，不报错不显示；POST 再收藏它会 400（不在白名单里）。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \
    ~/workspace/.venv-bot-test/bin/python -u tests/test_v517_remove_bottom_buttons_20261204.py

覆盖：
1. 前端静态：HUB_MODULES 无 bottom-buttons 且共 29 条；面板 HTML 里
   没有 view-bottom-buttons 视图、没有 loadBottomButtons/addBottomButton
   等函数、allViews 里没有它；主 <script> 块行号 1745–6837，
   node --check 通过。
2. node 实跑真实的 renderHubCards：默认视图 29 个卡片；收藏列表里有
   bottom-buttons 旧行时不崩、只显示其余收藏；搜“底部按钮”找不到卡片。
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
    ok &= check("HUB_MODULES 共 29 条", len(ids) == 29)
    ok &= check("HUB_MODULES 里没有 bottom-buttons", "bottom-buttons" not in ids)
    ok &= check("内容互动剩 7 个（原 8 个）",
                sum(1 for _ in re.finditer(r"category: '内容互动'", m.group(1))) == 7)
    ok &= check("面板 HTML 里没有 view-bottom-buttons 视图",
                'id="view-bottom-buttons"' not in html)
    ok &= check("没有 loadBottomButtons/addBottomButton/toggleBottomButton/deleteBottomButton",
                "loadBottomButtons" not in html
                and "addBottomButton" not in html
                and "toggleBottomButton" not in html
                and "deleteBottomButton" not in html)
    ok &= check("allViews 里没有 bottom-buttons",
                "'bottom-buttons'" not in html.split("const allViews")[1].split(";")[0])
    ok &= check("面板文字 key 保留给 Space（mod/view/ui/fuzzy.bottom-buttons 还在）",
                '"mod.bottom-buttons.title"' in html
                and '"view.bottom-buttons.title"' in html
                and '"fuzzy.bottom-buttons"' in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1745 行",
                script_opens and script_opens[-1] + 1 == 1745)
    ok &= check("主 </script> 在 6837 行",
                script_closes and script_closes[-1] + 1 == 6837)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v517_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v517_main_script.js"],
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
    """node 实跑真实的 renderHubCards：29 卡片 + 旧收藏行不崩 + 搜不到底部按钮。"""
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
  overview: {}, blacklist: [], bottomButtons: [], botWelcome: null, botMenu: null };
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
eq('默认视图 29 个卡片', count(h, 'navigateToView('), 29);
eq('面板里搜不到底部按钮', h.indexOf('bottom-buttons') === -1, true);
eq('面板里搜不到“群底部按钮”', h.indexOf('群底部按钮') === -1, true);
h = renderWith('all', '底部按钮', []);
eq('搜“底部按钮”无结果（空态）', count(h, 'navigateToView('), 0);
h = renderWith('all', '', ['bottom-buttons', 'fortune']);
eq('收藏里有 bottom-buttons 旧行也不崩，29 个卡片都在', count(h, 'navigateToView('), 29);
eq('fortune 只出现一次（收藏分区里）', count(h, "navigateToView('fortune')"), 1);
eq('旧行不进收藏分区', h.indexOf('bottom-buttons') === -1, true);
eq('fortune 在收藏分区里', h.indexOf('⭐️我的收藏') !== -1, true);
process.exit(failed ? 1 : 0);
""" % (m2.group(1), modules_src, m3.group(1),
        tx_src, esc_src, match_src, mod_src, badge_src, render_src)
    with open("/tmp/test_v517_render_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v517_render_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑 renderHubCards v5.17 7 例全过", proc.returncode == 0)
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

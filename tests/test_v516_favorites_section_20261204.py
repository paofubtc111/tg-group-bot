# -*- coding: utf-8 -*-
"""v5.16 回归测试：分类栏只横滑 + 星星可点 + 首页“我的收藏”分区。

pao 2026-12-04 18:40 对 v5.15 的三点反馈（带截图）：
1. 分类栏滑动会往别的地方滑，要只能横向——原因：全局 button 规则是
   touch-action: manipulation（横+纵都许），iOS 上手指从芯片出发斜着一划
   会把整页也带走。修法：.chip 加 touch-action: pan-x（类选择器优先于
   button 元素选择器，盖掉 manipulation），容器 overscroll-behavior 改 none，
   行滑到头也不把手势传给整页。
2. 星星没办法点击收藏——原因：v5.15 的星星是嵌在卡片 <button> 里的 <span>，
   iOS Safari 点它只触发卡片本身的跳转，星星收不到点击。修法：星星改成
   卡片外的独立 <button>（relative 包裹 div + 绝对定位叠在卡片右上角、
   chevron 左边），卡片按钮加 pr-16 让文字不滑到星星下面。
3. 在安全防护上面加个“我的收藏”模块——首页默认视图（全部+无搜索）时，
   收藏的卡片提到最上方一个“⭐️我的收藏”分区，下面各分类里不再重复出现；
   筛选/搜索时不做分区；没收藏时不显示该分区。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \
    ~/workspace/.venv-bot-test/bin/python -u tests/test_v516_favorites_section_20261204.py

覆盖：
1. 前端静态：.chip 有 touch-action: pan-x；容器 overscroll-behavior: none；
   星星是独立 button（卡片外、absolute 定位、pr-16）；renderHubCards 有
   收藏分区逻辑（__favorites__ + hub.chip_favorites 表头）；主 <script> 块
   行号 1717–6710，node --check 通过。
2. node 实跑真实的 renderHubCards + HUB_MODULES + 内嵌字典（DOM 打桩）：
   默认视图有收藏时分区在安全防护之前、收藏卡片只出现一次、下面分类里
   不重复；无收藏时无分区；“⭐️我的收藏”筛选与搜索、分类筛选时无分区；
   星星是独立 button 且收藏态显示 ★、未收藏显示 ☆。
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
    ok &= check(".chip 有 touch-action: pan-x（盖掉全局 button 的 manipulation）",
                re.search(r"\.chip \{[^}]*touch-action: pan-x;", html, re.S) is not None)
    ok &= check("分类栏容器 overscroll-behavior: none",
                "overscroll-behavior: none" in html)
    ok &= check("星星是卡片外的独立 button（absolute 定位）",
                re.search(r"\.fav-star \{[^}]*position: absolute;", html, re.S) is not None
                and '<button type="button" class="fav-star' in html)
    ok &= check("星星不在卡片 button 里（无嵌套 span + 无 stopPropagation）",
                "event.stopPropagation();toggleFavorite(" not in html
                and '<span class="fav-star' not in html)
    ok &= check("卡片按钮加 pr-16，文字不滑到星星下面",
                'class="hub-card w-full text-left p-3 pr-16 flex items-center gap-3 group"' in html)
    ok &= check("卡片包在 relative div 里（星星绝对定位的锚点）",
                '<div class="relative">\n          <button' in html)
    ok &= check("renderHubCards 有收藏分区逻辑（__favorites__）",
                "key: '__favorites__'" in html
                and "showFavSection" in html)
    ok &= check("收藏分区表头用 hub.chip_favorites（⭐️我的收藏）",
                "g.key === '__favorites__' ? 'hub.chip_favorites'" in html)
    ok &= check("分区只在默认视图（全部+无搜索）且有收藏时出现",
                "const showFavSection = (cat === 'all' && !q && favSet.size > 0);" in html)
    ok &= check("分区里的卡片下面分类不再重复",
                "filtered.filter(item => !favSet.has(item.id))" in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1717 行",
                script_opens and script_opens[-1] + 1 == 1717)
    ok &= check("主 </script> 在 6710 行",
                script_closes and script_closes[-1] + 1 == 6710)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v516_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v516_main_script.js"],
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


def test_render_hub_cards_node():
    """node 实跑真实的 renderHubCards：收藏分区位置/去重/不出现条件 + 星星结构。"""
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
// 默认视图 + 有收藏：分区在安全防护之前，收藏卡片只出现一次
let h = renderWith('all', '', ['fortune', 'captcha']);
eq('默认视图有收藏分区', h.indexOf('⭐️我的收藏') !== -1, true);
eq('收藏分区在安全防护之前', h.indexOf('⭐️我的收藏') < h.indexOf('安全防护'), true);
eq('收藏的 fortune 只出现一次（分区里有、内容互动里没有）', count(h, "navigateToView('fortune')"), 1);
eq('收藏的 captcha 只出现一次（分区里有、入群管理里没有）', count(h, "navigateToView('captcha')"), 1);
eq('没收藏的 moderation 仍在安全防护里出现一次', count(h, "navigateToView('moderation')"), 1);
eq('收藏态星星是金色 ★ 独立按钮', h.indexOf('<button type="button" class="fav-star on"') !== -1, true);
eq('未收藏星星是 ☆ 独立按钮', h.indexOf('<button type="button" class="fav-star"') !== -1, true);
eq('星星按钮调 toggleFavorite', h.indexOf("onclick=\\"toggleFavorite('fortune')\\"") !== -1, true);
eq('卡片包在 relative div 里', count(h, '<div class="relative">'), 29);
// 无收藏：无分区
h = renderWith('all', '', []);
eq('无收藏时无收藏分区', h.indexOf('⭐️我的收藏') === -1, true);
eq('无收藏时 29 个卡片都在', count(h, 'navigateToView('), 29);
// “⭐️我的收藏”筛选：无分区（列表本身就是收藏），按分类分组
h = renderWith('favorites', '', ['fortune', 'captcha']);
eq('收藏筛选时无收藏分区', h.indexOf('⭐️我的收藏') === -1, true);
eq('收藏筛选时只剩 2 个卡片', count(h, 'navigateToView('), 2);
// 搜索时无分区
h = renderWith('all', '验证进群', ['fortune', 'captcha']);
eq('搜索时无收藏分区', h.indexOf('⭐️我的收藏') === -1, true);
eq('搜索“验证进群”只剩 captcha', count(h, 'navigateToView('), 1);
// 分类筛选时无分区
h = renderWith('安全防护', '', ['moderation']);
eq('分类筛选时无收藏分区', h.indexOf('⭐️我的收藏') === -1, true);
eq('安全防护筛选 5 个卡片都在', count(h, 'navigateToView('), 5);
process.exit(failed ? 1 : 0);
""" % (m2.group(1), modules_src, m3.group(1),
        tx_src, esc_src, match_src, mod_src, badge_src, render_src)
    with open("/tmp/test_v516_render_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v516_render_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑 renderHubCards 收藏分区 15 例全过", proc.returncode == 0)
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

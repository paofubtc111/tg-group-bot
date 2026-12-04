# -*- coding: utf-8 -*-
"""图片失败回退 + 打开面板预加载（v5.13）测试。

背景：pao 2026-12-04 04:36 截图里功能卡出现坏图标记。实查：31 个图标
文件都在服务器上、31 个链接逐个测全是 200（共 12MB，单个 148–767KB），
坏图不是文件丢了，是加载失败留下的——图大 + 懒加载，手机网络稍差就
有几张超时；且三处 <img>（功能卡/中枢/群头像）都没有失败回退，失败
一次就一直显示坏图标记，直到重开面板。另：面板没有任何预加载，新人
第一次打开要边看边等 31 张图。

修法（v5.13，纯前端，index.html）：
1. 捕获阶段的 document error 监听：带 data-fallback 的 <img> 加载失败
   时换成回退内容（功能卡回写死 emoji，中枢回 🛡️，群头像回字母），
   fbDone  guard 防重复触发。
2. 面板打开时 preloadPanelImages() 预热全部图片（功能卡 30 张 +
   中枢 1 张 + 各群头像），去重，只预热 http(s) 链接；initApp 末尾、
   首屏数据齐了之后调用。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \\
    ~/workspace/.venv-bot-test/bin/python tests/test_v513_icon_fallback_preload_20261204.py

覆盖：
1. 前端字符串：error 监听（捕获阶段 + data-fallback + fbDone +
   outerHTML 替换）；三处渲染函数都带 data-fallback；preloadPanelImages
   已定义且在 initApp 里 renderHubCards() 之后调用。
2. 主 <script> 块行号 1673–6379，node --check 通过。
3. node 实跑真实的 tx / escapeHtml / moduleIconHtml / hubIconHtml /
   groupAvatarHtml：URL 值带 data-fallback；emoji/无图值不变。
4. node 实跑真实的 preloadPanelImages：只收 http(s) 链接、去重、
   含中枢+功能卡+群头像、跳过 emoji 与缺 key。
5. node 实跑真实的 error 监听回调：失败的 <img> 被换成回退内容，
   第二次失败不再动；非 <img> 与无 fallback 的 <img> 不动。
"""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name, flush=True)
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
    ok &= check("error 监听存在（捕获阶段）",
                "document.addEventListener('error', function (ev) {" in html
                and "}, true);" in html)
    ok &= check("error 回调读 data-fallback 并换 outerHTML，fbDone 防重复",
                "el.dataset.fallback" in html
                and "el.outerHTML = el.dataset.fallback" in html
                and "el.dataset.fbDone" in html)
    ok &= check("moduleIconHtml：URL 分支带 data-fallback（写死 emoji）",
                "data-fallback=\"' + escapeHtml(item.icon) + '\"" in html)
    ok &= check("hubIconHtml：URL 分支带 data-fallback=\"🛡️\"",
                "data-fallback=\"🛡️\"" in html)
    ok &= check("groupAvatarHtml：URL 分支带 data-fallback（字母）",
                "data-fallback=\"${initials}\"" in html)
    ok &= check("preloadPanelImages 已定义",
                "function preloadPanelImages()" in html)
    ok &= check("initApp 末尾 renderHubCards() 之后调用 preloadPanelImages()",
                "loadCurrentViewModule();" in html
                and html.index("preloadPanelImages();")
                > html.index("loadCurrentViewModule();"))
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1673 行",
                script_opens and script_opens[-1] + 1 == 1673)
    ok &= check("主 </script> 在 6379 行",
                script_closes and script_closes[-1] + 1 == 6379)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v513_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v513_main_script.js"],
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


def _extract_error_listener(lines):
    """抽 document.addEventListener('error', function (ev) {...}, true); 整句。"""
    start = next(i for i, ln in enumerate(lines)
                 if "document.addEventListener('error'" in ln)
    depth = 0
    out = []
    for ln in lines[start:]:
        out.append(ln)
        depth += ln.count("{") - ln.count("}")
        if ln.strip() == "}, true);":
            break
    return "\n".join(out)


def test_render_logic_node():
    """node 实跑真实的渲染函数 + 预加载 + error 回调。"""
    html = _read_html()
    lines = html.splitlines()
    ok = True
    tx_src = _extract_fn(lines, "tx")
    esc_src = _extract_fn(lines, "escapeHtml")
    mod_src = _extract_fn(lines, "moduleIconHtml")
    hub_src = _extract_fn(lines, "hubIconHtml")
    av_src = _extract_fn(lines, "groupAvatarHtml")
    preload_src = _extract_fn(lines, "preloadPanelImages")
    listener_src = _extract_error_listener(lines)
    harness = """
const DEFAULT_PANEL_TEXTS = {};
let panelTexts = {
  'hub.icon': 'https://cdn.example.com/hub.png',
  'mod.stats.icon': 'https://cdn.example.com/x.png?u=1&v=2',
  'mod.llm.icon': 'http://img.example.com/a.png',
  'mod.moderation.icon': '🛡️',
  'mod.members.icon': ''
};
const HUB_MODULES = [
  { id: 'stats', icon: '📊' },
  { id: 'llm', icon: '🤖' },
  { id: 'moderation', icon: '🛡️' },
  { id: 'members', icon: '👥' },
  { id: 'fortune', icon: '🎋' }
];
const appState = { groups: [
  { group_title: '拥抱A i', photo_url: 'https://zeustg.xyz/static/group-photos/-1001.jpg' },
  { group_title: 'FoxAI', photo_url: 'https://cdn.example.com/x.png?u=1&v=2' },
  { group_title: 'NoPhoto', photo_url: null }
]};
const preloaded = [];
class Image { set src(u) { preloaded.push(u); } }
globalThis.Image = Image;
const document = { addEventListener: (t, fn, cap) => { globalThis.__errFn = fn; globalThis.__errCap = cap; } };
%s
%s
%s
%s
%s
%s
%s
const item = (id, icon) => ({ id, icon });
const cases = [
  ['功能卡 https 值带 data-fallback（写死 emoji）',
   moduleIconHtml(item('stats', '📊')),
   '<img src="https://cdn.example.com/x.png?u=1&amp;v=2" alt="" loading="lazy" data-fallback="📊" />'],
  ['功能卡 http 值带 data-fallback',
   moduleIconHtml(item('llm', '🤖')),
   '<img src="http://img.example.com/a.png" alt="" loading="lazy" data-fallback="🤖" />'],
  ['功能卡 emoji 值原样出（无 img）', moduleIconHtml(item('moderation', '🛡️')), '🛡️'],
  ['功能卡缺 key 回退写死 emoji', moduleIconHtml(item('fortune', '🎋')), '🎋'],
  ['中枢 URL 值带 data-fallback="🛡️"', hubIconHtml(),
   '<img src="https://cdn.example.com/hub.png" alt="" loading="lazy" data-fallback="🛡️" />'],
  ['群头像 URL 值带 data-fallback（字母）',
   groupAvatarHtml({group_title: '拥抱A i', photo_url: 'https://zeustg.xyz/static/group-photos/-1001.jpg'}, 'rounded-2xl'),
   '<img src="https://zeustg.xyz/static/group-photos/-1001.jpg" alt="" class="w-full h-full object-cover rounded-2xl" data-fallback="拥抱" />'],
  ['群头像无图回退字母', groupAvatarHtml({group_title: 'FoxAI', photo_url: null}, 'rounded-xl'), 'FO'],
];
// 预加载：去重 + 只收 http(s) + 含中枢/功能卡/群头像
preloadPanelImages();
const want = new Set([
  'https://cdn.example.com/hub.png',
  'https://cdn.example.com/x.png?u=1&v=2',
  'http://img.example.com/a.png',
  'https://zeustg.xyz/static/group-photos/-1001.jpg'
]);
const got = new Set(preloaded);
const preloadOk = preloaded.length === 4 && [...want].every(u => got.has(u));
cases.push(['预加载收齐 4 个去重 URL（中枢+功能卡+群头像，跳过 emoji/缺 key）', preloadOk, true]);
// error 回调：失败的 <img> 换成回退内容，第二次不再动
const img = { tagName: 'IMG', dataset: { fallback: '📊' }, outerHTML: '<img src="x" />' };
__errFn({ target: img });
cases.push(['error 回调：失败 <img> 换成回退 emoji', img.outerHTML, '📊']);
cases.push(['error 回调：fbDone 已置位', img.dataset.fbDone, '1']);
img.outerHTML = '📊-sentinel';
__errFn({ target: img });
cases.push(['error 回调：第二次失败不再动', img.outerHTML, '📊-sentinel']);
const div = { tagName: 'DIV', dataset: { fallback: 'x' }, outerHTML: '<div/>' };
__errFn({ target: div });
cases.push(['error 回调：非 <img> 不动', div.outerHTML, '<div/>']);
const nofb = { tagName: 'IMG', dataset: {}, outerHTML: '<img src="y" />' };
__errFn({ target: nofb });
cases.push(['error 回调：无 fallback 的 <img> 不动', nofb.outerHTML, '<img src="y" />']);
cases.push(['error 监听是捕获阶段', __errCap, true]);
let failed = 0;
for (const [name, got2, want2] of cases) {
  if (got2 === want2) { console.log('PASS ' + name); }
  else { console.log('FAIL ' + name + ' got=' + JSON.stringify(got2) + ' want=' + JSON.stringify(want2)); failed++; }
}
process.exit(failed ? 1 : 0);
""" % (tx_src, esc_src, mod_src, hub_src, av_src, preload_src, listener_src)
    with open("/tmp/test_v513_icon_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v513_icon_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑渲染+预加载+error 回调 15 例全过",
                proc.returncode == 0)
    return ok


def main():
    results = []
    try:
        results.append(test_frontend_strings())
        results.append(test_render_logic_node())
    finally:
        pass
    ok = all(results)
    print(f"\n{'ALL PASS' if ok else 'FAILURES PRESENT'}", flush=True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

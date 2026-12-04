# -*- coding: utf-8 -*-
"""v5.20 回归测试：电脑端分类栏鼠标按住拖拽横向滚动。

pao 2026-12-05 00:39（电脑端截图）：分类栏在电脑上也要能按住拖、
向左向右滑。手机端手指滑动本来就是原生的，电脑端鼠标拖动默认不会
滚动 overflow 容器，所以加指针拖拽：
- initCategoryBarDrag()：只接管 mouse 左键（pointerType === 'mouse'
  且 button === 0），pointerdown 记起点 + 初始 scrollLeft，
  pointermove 超过 5px 才算拖动，scrollLeft = startLeft - dx，
  同时加 dragging 样式（抓紧的手 + 拖动中禁选文字）；
- 拖动结束后的那次 click 在捕获阶段拦掉，不触发芯片的
  filterHubByCategory；小幅度点按（<=5px）照常点芯片；
- CSS：容器与芯片默认抓手光标，拖动时抓紧的手。
手机端不动：touch 指针不进拖拽分支，原生滑动与 pan-x 照旧。

v5.21 回归：setPointerCapture 不能在 pointerdown 里调——捕获会把
pointerup 重定向到容器，click 事件的目标就变成容器、芯片收不到点击
（v5.20 上线后点不了芯片就是这个原因）。改成只在真正拖动（超过 5px）
时才捕获，普通点按全程不捕获，click 正常落在芯片上。本测试补了捕获
时序断言：按下时不捕获、超过 5px 捕获一次、再移动不重复捕获、直接点
芯片全程不捕获。

跑法：
  NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1 \
    ~/workspace/.venv-bot-test/bin/python -u tests/test_v520_category_bar_drag_20261204.py

覆盖：
1. 前端静态：initCategoryBarDrag 函数存在、在 initApp 里被调用；
   grab/grabbing 样式在；容器 id 在；主 <script> 块行号 1673–6383，
   node --check 通过。
2. node 实跑真实的 initCategoryBarDrag（模拟元素 + 指针事件）：
   向左拖 scrollLeft 变大、向右拖变小、拖动加 dragging 样式、拖后
   click 被拦、3px 小移动不滚动不拦 click、不拖直接点不拦、touch
   按下不进拖拽、右键不进拖拽、松开后移动不再滚动。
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
    ok &= check("initCategoryBarDrag 函数存在",
                "function initCategoryBarDrag()" in html)
    ok &= check("initApp 里调用 initCategoryBarDrag()",
                "initCategoryBarDrag();" in html)
    ok &= check("容器 #category-tabs-container 存在",
                'id="category-tabs-container"' in html)
    ok &= check("抓手光标样式（grab）",
                "#category-tabs-container, #category-tabs-container .chip { cursor: grab; }" in html)
    ok &= check("拖动时抓紧的手 + 禁选文字（grabbing）",
                "#category-tabs-container.dragging, #category-tabs-container.dragging .chip { cursor: grabbing; }" in html
                and "#category-tabs-container.dragging { user-select: none; }" in html)
    ok &= check("只接管 mouse 左键",
                "e.pointerType !== 'mouse' || e.button !== 0" in html)
    ok &= check("拖动阈值 5px",
                "Math.abs(dx) > 5" in html)
    down_src = html.split("bar.addEventListener('pointerdown'")[1].split("bar.addEventListener('pointermove'")[0]
    move_src = html.split("bar.addEventListener('pointermove'")[1].split("bar.addEventListener('pointerup'")[0]
    ok &= check("v5.21：pointerdown 里不调 setPointerCapture（否则 click 落不到芯片上）",
                "setPointerCapture" not in down_src)
    ok &= check("v5.21：超过 5px 才捕获一次",
                "if (!moved) { try { bar.setPointerCapture(e.pointerId); } catch (_) {} }" in move_src)
    ok &= check("拖后 click 在捕获阶段拦掉",
                "bar.addEventListener('click', (e) => {" in html
                and "e.preventDefault(); e.stopPropagation(); moved = false;" in html)
    script_opens = [i for i, ln in enumerate(lines) if "<script>" in ln]
    script_closes = [i for i, ln in enumerate(lines) if "</script>" in ln]
    ok &= check("主 <script> 块行号：最后一个 <script> 在 1673 行",
                script_opens and script_opens[-1] + 1 == 1673)
    ok &= check("主 </script> 在 6383 行",
                script_closes and script_closes[-1] + 1 == 6383)
    script = "\n".join(lines[script_opens[-1] + 1:script_closes[-1]])
    with open("/tmp/test_v520_main_script.js", "w", encoding="utf-8") as f:
        f.write(script)
    proc = subprocess.run(["node", "--check", "/tmp/test_v520_main_script.js"],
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


def test_drag_logic_node():
    """node 实跑真实的 initCategoryBarDrag：模拟容器 + 指针事件。"""
    html = _read_html()
    lines = html.splitlines()
    ok = True
    fn_src = _extract_fn(lines, "initCategoryBarDrag")
    harness = """
const listeners = {};
const cls = new Set();
let captureCalls = 0;
const bar = {
  scrollLeft: 0,
  classList: { add(c){cls.add(c)}, remove(c){cls.delete(c)}, contains(c){return cls.has(c)} },
  addEventListener(type, fn){ (listeners[type] = listeners[type] || []).push(fn); },
  setPointerCapture(){ captureCalls++; },
};
const document = { getElementById: (id) => id === 'category-tabs-container' ? bar : null };
%s
initCategoryBarDrag();
function fire(type, e) { (listeners[type] || []).forEach(fn => fn(e)); }
function clickEvent() {
  const ev = { prevented: false, stopped: false,
    preventDefault(){this.prevented = true}, stopPropagation(){this.stopped = true} };
  fire('click', ev);
  return ev;
}
let failed = 0;
function eq(name, got, want) {
  if (got === want) { console.log('PASS ' + name); }
  else { console.log('FAIL ' + name + ' got=' + JSON.stringify(got) + ' want=' + JSON.stringify(want)); failed++; }
}
// 向左拖：scrollLeft 变大（内容向左走）
fire('pointerdown', { pointerType: 'mouse', button: 0, clientX: 100, pointerId: 1 });
eq('v5.21：按下时不捕获（click 才能落在芯片上）', captureCalls, 0);
fire('pointermove', { pointerType: 'mouse', clientX: 60 });
eq('v5.21：超过 5px 才捕获一次', captureCalls, 1);
eq('向左拖 40px，scrollLeft = 40', bar.scrollLeft, 40);
fire('pointermove', { pointerType: 'mouse', clientX: 50 });
eq('v5.21：再移动不重复捕获', captureCalls, 1);
eq('继续向左拖，scrollLeft = 50', bar.scrollLeft, 50);
eq('拖动中加 dragging 样式', cls.has('dragging'), true);
fire('pointerup', {});
eq('松开后 dragging 样式去掉', cls.has('dragging'), false);
let ev = clickEvent();
eq('拖动后的 click 被拦掉', ev.prevented && ev.stopped, true);
// 向右拖：scrollLeft 变小
fire('pointerdown', { pointerType: 'mouse', button: 0, clientX: 100, pointerId: 1 });
fire('pointermove', { pointerType: 'mouse', clientX: 150 });
eq('向右拖 50px，scrollLeft = 50 - 50 = 0', bar.scrollLeft, 0);
fire('pointerup', {});
clickEvent();
// 3px 小移动：不算拖动，不滚动，不拦 click
bar.scrollLeft = 0;
fire('pointerdown', { pointerType: 'mouse', button: 0, clientX: 100, pointerId: 1 });
fire('pointermove', { pointerType: 'mouse', clientX: 103 });
eq('3px 小移动不滚动', bar.scrollLeft, 0);
eq('3px 小移动不加 dragging', cls.has('dragging'), false);
fire('pointerup', {});
ev = clickEvent();
eq('小移动后的 click 不拦（照常点芯片）', ev.prevented === false && ev.stopped === false, true);
// 不拖直接点：不拦，且全程不捕获
let capBefore = captureCalls;
fire('pointerdown', { pointerType: 'mouse', button: 0, clientX: 100, pointerId: 1 });
fire('pointerup', {});
ev = clickEvent();
eq('直接点芯片不拦', ev.prevented === false && ev.stopped === false, true);
eq('v5.21：直接点芯片全程不捕获', captureCalls, capBefore);
// touch 按下：不进拖拽
bar.scrollLeft = 0;
fire('pointerdown', { pointerType: 'touch', button: 0, clientX: 100, pointerId: 2 });
fire('pointermove', { pointerType: 'touch', clientX: 40 });
eq('touch 按下不拖拽（手机端走原生滑动）', bar.scrollLeft, 0);
fire('pointerup', {});
// 右键：不进拖拽
fire('pointerdown', { pointerType: 'mouse', button: 2, clientX: 100, pointerId: 1 });
fire('pointermove', { pointerType: 'mouse', clientX: 40 });
eq('右键按下不拖拽', bar.scrollLeft, 0);
fire('pointerup', {});
// 松开后移动不再滚动
fire('pointerdown', { pointerType: 'mouse', button: 0, clientX: 100, pointerId: 1 });
fire('pointerup', {});
fire('pointermove', { pointerType: 'mouse', clientX: 20 });
eq('松开后移动不再滚动', bar.scrollLeft, 0);
process.exit(failed ? 1 : 0);
""" % fn_src
    with open("/tmp/test_v520_drag_logic.js", "w", encoding="utf-8") as f:
        f.write(harness)
    proc = subprocess.run(["node", "/tmp/test_v520_drag_logic.js"],
                          capture_output=True, text=True, timeout=60)
    print(proc.stdout, end="", flush=True)
    if proc.stderr:
        print(proc.stderr, end="", flush=True)
    ok &= check("node 实跑 initCategoryBarDrag v5.21 16 例全过", proc.returncode == 0)
    return ok


def main():
    results = []
    results.append(test_frontend_strings())
    results.append(test_drag_logic_node())
    ok = all(results)
    print(f"\n{'ALL PASS' if ok and not failures else 'FAILURES: ' + str(failures)}",
          flush=True)
    sys.exit(0 if ok and not failures else 1)


if __name__ == "__main__":
    main()

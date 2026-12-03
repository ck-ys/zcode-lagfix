#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""report 多会话归因/补页明细的边界：旧样本、暂停回退、空数组、坏行。

覆盖三审里暴露的边界：
- JSONL 行是 null/数组/字符串时 load_lines 不能崩；
- _fmt_ts(0/None) 不能显示成 1970 年；
- sessions 里有非 dict 元素时按 dict 计数、逐行跳过；
- loadOlderDetail 未变化时发 []，要向前找最近一次非空；
- trigger 是 list 等非 hashable 值时归入 unknown；
- rowsBefore==rowsAfter 标“无变化”，ok 只叫“正常/异常”。
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "plugins" / "zcode-lagfix"
sys.path.insert(0, str(PLUGIN_DIR))
import lagfix_report as lr  # noqa: E402

ok = True


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f"  {detail}" if detail else ""))
    ok = ok and cond


def run_print(rows: list[dict]) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        lr.print_session_diag(rows)
    return buf.getvalue()


def run_pane(rows: list[dict]) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        lr.print_pane_diag(rows)
    return buf.getvalue()


def run_browser(rows: list[dict]) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        lr.print_browser_diag(rows)
    return buf.getvalue()


def run_scroll(rows: list[dict]) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        lr.print_scroll_diag(rows)
    return buf.getvalue()


def run_with(fn, rows: list[dict]) -> str:
    """v0.4.6：新段落都是「(rows) -> 打印」的纯函数，统一用这个跑。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(rows)
    return buf.getvalue()


def main() -> int:
    print("-- _fmt_ts --")
    check("None/0/负数都显示 -",
          lr._fmt_ts(None) == "-" and lr._fmt_ts(0) == "-" and lr._fmt_ts(-5) == "-")
    check("有效时间戳显示 HH:MM:SS",
          bool(re.fullmatch(r"\d\d:\d\d:\d\d", lr._fmt_ts(1730000000000))))

    normal = {
        "settings": {"sessionDiagOn": True, "scrollDiagOn": True},
        "sessions": [
            {"sid": "sess_real", "visible": True, "lastActive": 1730000000000,
             "frames": 12, "commitRate": 2.5, "mountedTurns": 3, "dom": 900,
             "scrollP95": 48},
            {"sid": "draft", "visible": False, "lastActive": 0, "frames": 0,
             "commitRate": None, "mountedTurns": 0, "dom": 0, "scrollP95": None},
            {"sid": "", "visible": True, "lastActive": None, "frames": 1,
             "commitRate": None, "mountedTurns": 1, "dom": 10, "scrollP95": None},
            "bad-row",
        ],
        "loadOlderDetail": [
            {"t": 1730000001000, "ms": 7298, "ok": True,
             "rowsBefore": 60, "rowsAfter": 120, "trigger": "scroll"},
            {"t": 1730000002000, "ms": 0, "ok": True,
             "rowsBefore": 60, "rowsAfter": 60, "trigger": "initial"},
            {"t": 1730000003000, "ms": 120, "ok": False,
             "rowsBefore": 120, "rowsAfter": 120, "trigger": ["bad"]},
        ],
    }

    print("-- 正常样本 --")
    out = run_print([{"ver": "0.3.1"}, normal])
    check("会话桶按 dict 计数（忽略坏行）", "3 个会话桶" in out, out.splitlines()[0])
    check("draft 与空 sid 都能显示", "draft" in out and "(空)" in out)
    check("Top 慢补页取最大 ms", "Top 慢补页：7298ms" in out)
    check("trigger 三态计数（坏值归 unknown）",
          "触发来源：scroll 1 / initial 1 / unknown 1" in out)
    check("逐行坏 trigger 也归一为 unknown", "触发 unknown" in out)
    check("无行数变化标出「无变化」", out.count("（无变化）") == 2)
    check("失败叫「异常」且明细行不再叫「失败」",
          "异常" in out and "  失败" not in out)
    check("ok 语义有提示", "正常仅表示 promise 结算无异常" in out)

    print("-- 暂停/未变化：向前回退到最近有效样本 --")
    paused = {"settings": {"sessionDiagOn": True, "scrollDiagOn": True},
              "sessions": None, "loadOlderDetail": []}
    out = run_print([normal, paused])
    check("暂停时 sessions 回退到上一份数据",
          "3 个会话桶（最近一次有效样本）" in out)
    check("明细为空时向前找到最近一次非空",
          "补页明细：最近 3 次（最近一次有效样本）" in out and "7298ms" in out)

    print("-- 开关关闭 --")
    disabled = {"settings": {"sessionDiagOn": False, "scrollDiagOn": False},
                "sessions": None, "loadOlderDetail": None}
    out = run_print([disabled])
    check("明确提示多会话归因已关闭", "多会话归因已关闭" in out)
    check("明确提示滚动诊断已关闭", "滚动诊断已关闭，无补页明细" in out)
    # 关闭样本必须阻断向前回退，不能把关闭前的旧明细当当前数据。
    out = run_print([normal, {"settings": {"scrollDiagOn": True},
                              "loadOlderDetail": []}, disabled])
    check("关闭边界阻断明细向前回退",
          "滚动诊断已关闭，无补页明细" in out and "7298ms" not in out)
    check("关闭边界阻断会话桶向前回退",
          "多会话归因已关闭" in out and "sess_rea" not in out)
    # 更新的暂停样本在上、关闭样本在下：回退必须停在关闭边界，不能穿透到更早的数据。
    out = run_print([normal, disabled, paused])
    check("暂停回退遇到关闭边界即停（会话桶）",
          "多会话归因已关闭" in out and "sess_rea" not in out, out)
    check("暂停回退遇到关闭边界即停（补页明细）",
          "未记录到补页明细" in out and "7298ms" not in out, out)

    print("-- 空/坏数据 --")
    out = run_print([{"sessions": [1, "x", None], "loadOlderDetail": [1]}])
    check("全是非 dict 时显示 0 个桶", "0 个会话桶" in out)
    check("明细全是坏行时不崩", "未记录到补页明细" in out)
    out = run_print([])
    check("空 rows 不崩", "无多会话归因数据" in out and "无补页明细" in out)
    out = run_print([{"sessions": ["x"], "loadOlderDetail": []}])
    check("空明细 + 无旧数据给出尚未调用", "尚未调用 loadOlder" in out)

    print("-- v0.3.3 侧栏开合 / 回前台 --")
    pane_closed = {
        "settings": {"paneDiagOn": True},
        "frameP50": 30, "frameP95": 40, "longTasks": 2, "dom": 1000,
        "hidden": False, "miss": False,
        "pane": {"detected": True, "open": False, "panelPx": 0, "switches": 1,
                 "switchP95": 60, "switchMax": 90, "guardHits": 1},
        "refocus": {"hiddenMs": None, "sinceVisibleMs": None, "p95": None,
                    "max": None, "flushes": 0, "guardHits": 0},
    }
    pane_open = {
        "settings": {"paneDiagOn": True},
        "frameP50": 60, "frameP95": 120, "longTasks": 20, "dom": 5000,
        "hidden": False, "miss": False,
        "pane": {"detected": True, "open": True, "panelPx": 720, "switches": 3,
                 "switchP95": 84, "switchMax": 190, "guardHits": 3},
        "refocus": {"hiddenMs": 8200, "sinceVisibleMs": 240, "p95": 96,
                    "max": 210, "flushes": 2, "guardHits": 1},
    }
    out = run_pane([pane_closed, pane_open])
    check("侧栏最近一次 open/宽度/开合次数",
          "open=true" in out and "宽度=720px" in out and "开合 3 次" in out, out)
    check("最近一次开合 P95/最长", "帧 P95=84ms" in out and "最长=190ms" in out)
    check("open/closed 分组帧 P95 中位数",
          "open 样本 1 条：帧 P95 中位 120" in out
          and "closed 样本 1 条：帧 P95 中位 40" in out, out)
    check("open/closed 分组长任务与 DOM",
          "长任务中位 20" in out and "DOM 中位 5000" in out)
    check("open/closed 分组并列 P50 中位",
          "P50 中位 60ms" in out and "P50 中位 30ms" in out, out)
    check("回前台 hiddenMs/p95/max/flushes",
          "上次后台 8200ms" in out and "帧 P95=96ms" in out
          and "合并补发 2 个" in out, out)

    pane_no_p50 = {
        "settings": {"paneDiagOn": True},
        "frameP95": 40, "longTasks": 1, "dom": 100, "hidden": False, "miss": False,
        "pane": {"detected": True, "open": False, "panelPx": 0, "switches": 1,
                 "switchP95": 50, "switchMax": 60, "guardHits": 1},
        "refocus": {"hiddenMs": None, "sinceVisibleMs": None, "p95": None,
                    "max": None, "flushes": 0, "guardHits": 0},
    }
    out = run_pane([pane_no_p50])
    check("旧样本缺 frameP50 时显示 -", "P50 中位 -" in out, out)

    pane_p50_only = {
        "settings": {"paneDiagOn": True},
        "frameP50": 25, "frameP95": 40, "longTasks": 1, "dom": 100,
        "hidden": False, "miss": False,
        "pane": {"detected": True, "open": True, "panelPx": 600,
                 "switches": 1, "switchP95": 50, "switchMax": 60, "guardHits": 1},
        "refocus": {"hiddenMs": None, "sinceVisibleMs": None, "p95": None,
                    "max": None, "flushes": 0, "guardHits": 0},
    }
    pane_p95_only = {
        "settings": {"paneDiagOn": True},
        "frameP95": 60, "longTasks": 2, "dom": 200,
        "hidden": False, "miss": False,
        "pane": {"detected": True, "open": True, "panelPx": 600,
                 "switches": 1, "switchP95": 50, "switchMax": 60, "guardHits": 1},
        "refocus": {"hiddenMs": None, "sinceVisibleMs": None, "p95": None,
                    "max": None, "flushes": 0, "guardHits": 0},
    }
    out = run_pane([pane_p50_only, pane_p95_only])
    check("P50 只覆盖部分样本时样本数仍按全部行计",
          "open 样本 2 条" in out and "P50 中位 25ms" in out, out)

    missing = {"settings": {"paneDiagOn": True},
               "pane": {"detected": False, "open": False, "panelPx": None,
                        "switches": 0, "switchP95": None, "switchMax": None,
                        "guardHits": 0},
               "refocus": {"hiddenMs": None, "sinceVisibleMs": None, "p95": None,
                           "max": None, "flushes": 0, "guardHits": 0}}
    out = run_pane([missing])
    check("detected=false 明确提示宿主标记缺失",
          "detected=false" in out and "无法归因" in out, out)

    disabled = {"settings": {"paneDiagOn": False}, "pane": None, "refocus": None}
    out = run_pane([pane_open, disabled])
    check("paneDiagOn=false 明确提示已关闭",
          "侧栏 + 回前台归因已关闭" in out, out)
    check("关闭边界阻断旧 pane/refocus 回退",
          "720px" not in out and "8200ms" not in out, out)

    paused = {"settings": {"paneDiagOn": True}, "pane": None, "refocus": None}
    out = run_pane([pane_open, paused])
    check("暂停时 pane 回退到最近有效样本",
          "（最近一次有效样本）" in out and "720px" in out, out)
    check("暂停时 refocus 回退到最近有效样本",
          "8200ms" in out and "（最近一次有效样本）" in out)

    old = {"frameP95": 30, "longTasks": 0, "dom": 100}
    out = run_pane([old])
    check("旧样本没有 pane/refocus 字段时提示，不报错",
          "无侧栏 + 回前台归因数据" in out, out)
    out = run_pane([])
    check("空 rows 不崩", "无侧栏 + 回前台归因数据" in out, out)

    print("-- v0.4.5 浏览器面板与焦点归因 --")
    def browser_row(p50, p95, lt, laf_max, focus=True, webview=1,
                    pane_open=True, hidden=False, since=None, t=None,
                    switch_items=None):
        row = {
            "settings": {"paneDiagOn": True},
            "frameP50": p50, "frameP95": p95, "longTasks": lt,
            "laf": {"supported": 1, "count": 1, "max": laf_max},
            "focus": focus, "webview": webview,
            "paneOpen": pane_open, "hidden": hidden, "miss": False,
            "refocus": {"hiddenMs": 0, "sinceVisibleMs": since, "p95": None,
                        "max": None, "flushes": 0, "guardHits": 0},
        }
        if t is not None:
            row["t"] = t
        if switch_items is not None:
            row["switch"] = {"on": 1, "items": switch_items}
        return row

    stable_rows = [
        browser_row(6, 6, 8, 337, since=5000),
        browser_row(6, 12, 36, 200, since=5000),
        browser_row(8, 18, 10, 150, since=5000),
    ]
    refocus_row = browser_row(80, 232, 30, 300, since=115)
    unfocused_row = browser_row(120, 200, 20, 250, focus=False, since=None)
    no_guest_row = browser_row(40, 60, 5, 120, webview=0, since=5000)
    guest_closed_row = browser_row(30, 30, 3, 100, pane_open=False, since=5000)
    out = run_browser(stable_rows + [refocus_row, unfocused_row,
                                     no_guest_row, guest_closed_row])
    check("稳定浏览器组要求 webview+paneOpen+focus，排除回前台窗口",
          "稳定浏览器：3 条样本" in out, out)
    check("稳定浏览器并列宿主 P50/P95、长任务与宿主 LoAF",
          "宿主帧 P50/P95 中位 6ms / 12ms" in out
          and "长任务中位 10 / 最多 36" in out
          and "宿主 LoAF 最长帧 337ms" in out, out)
    check("宿主平滑 + LoAF 高时不把长帧归因到 guest 内部",
          "宿主主线程仍有 ≥100ms 长帧" in out
          and "不能据此认定是 guest 页面内部" in out, out)
    check("回前台 3 秒单独分组，不混入稳定浏览器",
          "回前台 3 秒（不限浏览器）：1 条样本" in out
          and "232ms" in out, out)
    check("无焦点样本单独显示且不计入浏览器结论",
          "无焦点：1 条样本" in out and "不计入浏览器性能结论" in out, out)
    check("检测到 guest 但文档无焦点时单独说明可能抢焦点",
          "检测到选中的浏览器 guest 但文档无焦点" in out
          and "可能 guest 抢焦点或窗口失焦" in out, out)
    check("侧栏开但没有选中的浏览器 guest 时中性说明",
          "侧栏打开但没有选中的浏览器 guest：1 条样本" in out
          and "本文件其他样本曾检测到 guest" in out, out)
    check("检测到 guest 但侧栏标记关闭时单独提示",
          "侧栏标记为关闭：1 条样本" in out, out)

    # 拍板页证据里的 12:16:02 尖峰出现在回前台后 2375ms；2 秒窗口会漏掉它。
    refocus_2375 = browser_row(70, 267, 25, 250, since=2375)
    out = run_browser([refocus_2375])
    check("2375ms 的回前台尖峰归入回前台窗口，不污染稳定组",
          "回前台 3 秒（不限浏览器）：1 条样本" in out
          and "267ms" in out
          and "稳定浏览器：1 条样本" not in out, out)
    stable_3001 = browser_row(6, 6, 2, 120, since=3001)
    out = run_browser([stable_3001])
    check("超过 3 秒后恢复正常稳定浏览器分组",
          "稳定浏览器：1 条样本" in out
          and "本文件没有样本落在回前台 3 秒窗口内" in out, out)

    # 启动/刚开归因时 sinceVisibleMs=null，回前台窗口不可判断；不能当成
    # “不在回前台”而塞进稳定组。
    refocus_unknown_row = browser_row(6, 6, 2, 120, since=None)
    out = run_browser([refocus_unknown_row])
    check("sinceVisibleMs=null 时不进入稳定浏览器组",
          "稳定浏览器：1 条样本" not in out
          and "refocus.sinceVisibleMs 缺失" in out
          and "回前台窗口不可判断" in out, out)
    out = run_browser([stable_3001, refocus_unknown_row])
    check("稳定组有数据时单独说明多少条因回前台窗口不可判断被排除",
          "稳定浏览器：1 条样本" in out
          and "另有 1 条检测到选中的浏览器 guest" in out
          and "回前台窗口不可判断" in out, out)

    pane_off = browser_row(6, 6, 2, 120, since=None)
    pane_off["settings"] = {"paneDiagOn": False}
    pane_off["refocus"] = None
    pane_off["paneOpen"] = None
    out = run_browser([pane_off])
    check("侧栏归因关闭时不把样本算进稳定浏览器，并说明回前台窗口不可判断",
          "最新样本的侧栏/回前台归因已关闭" in out
          and "回前台窗口不可判断" in out
          and "稳定浏览器：1 条样本" not in out, out)

    # v0.4.5 终审 P1：paneDiagOn 是逐样本设置。历史样本有效、最新样本
    # 因 __lagfixOff/关开关而为 false 时，历史稳定样本必须保留，不能被全局丢弃。
    pane_latest_off = browser_row(6, 6, 2, 120, since=None)
    pane_latest_off["settings"] = {"paneDiagOn": False}
    pane_latest_off["refocus"] = None
    pane_latest_off["paneOpen"] = None
    out = run_browser([browser_row(6, 6, 2, 120, since=5000),
                       pane_latest_off])
    check("最新样本关闭归因不丢弃更早的稳定浏览器样本",
          "稳定浏览器：1 条样本" in out
          and "以上稳定样本来自更早的有效样本" in out, out)
    check("最新样本关闭归因时不输出矛盾的侧栏计数",
          "侧栏打开但没有选中的浏览器 guest" not in out
          and "侧栏是否打开未知" not in out, out)

    pane_unknown = browser_row(6, 6, 2, 120, since=5000)
    pane_unknown["paneOpen"] = None
    out = run_browser([pane_unknown])
    check("侧栏标记不可用时单独提示，不伪装成侧栏关闭",
          "侧栏是否打开未知：1 条样本" in out
          and "侧栏标记为关闭" not in out, out)

    slow_stable = [browser_row(120, 180, 30, 300, since=5000) for _ in range(3)]
    out = run_browser(slow_stable)
    check("宿主 P95 超 50ms 时给出宿主也被拖慢的结论",
          "宿主也被拖慢" in out and "本段不归因到 guest" in out, out)
    out = run_browser([browser_row(6, 6, 2, 120, since=5000)])
    check("稳定浏览器样本少于 3 条时标注结论仅供参考",
          "样本少于 3 条，结论仅供参考" in out, out)

    no_laf = browser_row(6, 6, 2, 0, since=5000)
    no_laf.pop("laf")
    out = run_browser([no_laf])
    check("LoAF 缺失时不输出宿主 LoAF 指标",
          "宿主 LoAF 最长帧" not in out, out)

    only_refocus = browser_row(80, 232, 30, 300, since=115)
    out = run_browser([only_refocus])
    check("回前台分组不输出宿主 LoAF（spec 只把 LoAF 归稳定组）",
          "回前台 3 秒（不限浏览器）：1 条样本" in out
          and "宿主 LoAF 最长帧" not in out, out)

    win_a = browser_row(6, 6, 2, 120, since=5000)
    win_b = browser_row(8, 8, 3, 130, since=5000)
    win_a["win"], win_b["win"] = "win-a", "win-b"
    out = run_browser([win_a, win_b])
    check("多窗口样本明确标注跨窗口汇总",
          "窗口 win-a, win-b" in out and "跨窗口汇总" in out, out)

    out = run_browser([{"frameP95": 30, "longTasks": 0}])
    check("旧样本无 webview 字段时明确提示",
          "本版本未记录浏览器标记（v0.4.5 前的旧样本）" in out, out)
    out = run_browser([{"webview": None, "focus": None}])
    check("有字段但全为 null 时提示标记不可用",
          "浏览器标记不可用" in out, out)
    out = run_browser([no_guest_row])
    check("没有稳定浏览器样本时说明可见样本里没有选中的 guest",
          "可见样本中没有检测到选中的浏览器 guest" in out, out)
    check("从未出现 guest 时按普通面板说明，不吓成宿主结构变化",
          "预览/终端等普通面板也会如此" in out
          and "不能据此说“没有卡顿”" in out
          and "可能已卸载" not in out, out)

    hidden_guest = browser_row(6, 6, 2, 120, hidden=True, since=5000)
    out = run_browser([hidden_guest])
    check("只在隐藏样本检测到 guest 时不谎称整个文件没有 guest",
          "只在隐藏/丢锚点样本中检测到选中的浏览器 guest" in out
          and "本文件没有检测到" not in out, out)

    # 切换后 30 秒内的候选样本排除；30 秒后仍可进入稳定组。
    switch_t = 1_760_000_000_000
    switch_item = {"t": switch_t, "from": "aaa", "to": "bbb"}
    near = browser_row(6, 6, 2, 120, since=5000, t=switch_t + 5000,
                       switch_items=[switch_item])
    far = browser_row(6, 6, 2, 120, since=5000, t=switch_t + 31000,
                      switch_items=[])
    out = run_browser([near, far])
    check("稳定浏览器排除切换后 30 秒内的候选样本",
          "已排除同窗口切换后 30 秒内的 1 条候选样本" in out
          and "稳定浏览器：1 条样本" in out, out)

    # v0.4.5 终审 P2：切换时间必须按窗口隔离。win-a 的切换不能把
    # win-b 同一时刻的干净样本排除掉。
    win_a_near = browser_row(6, 6, 2, 120, since=5000, t=switch_t + 5000,
                             switch_items=[switch_item])
    win_a_near["win"] = "win-a"
    win_b_clean = browser_row(8, 8, 3, 130, since=5000, t=switch_t + 5000)
    win_b_clean["win"] = "win-b"
    out = run_browser([win_a_near, win_b_clean])
    check("切换排除按窗口隔离，不误伤其他窗口的干净样本",
          "稳定浏览器：1 条样本" in out
          and "已排除同窗口切换后 30 秒内的 1 条候选样本" in out, out)

    all_excluded = browser_row(6, 6, 2, 120, since=5000, t=switch_t + 5000,
                               switch_items=[switch_item])
    out = run_browser([all_excluded])
    check("候选全被切换窗口排除时说明真实原因",
          "候选样本都在同窗口切换后 30 秒内" in out
          and "请等切换后 30 秒再看" in out
          and "需要侧栏打开、有焦点" not in out, out)

    out = run_browser([browser_row(6, 6, 2, 120, since=5000)])
    check("没有切换时间时明说无法排除切换后尖峰",
          "未记录到切换时间" in out and "无法排除切换后尖峰" in out, out)

    check("稳定浏览器提示帧窗口与回前台窗口不完全重合",
          "帧 P50/P95 为最近 30 秒窗口" in out
          and "窗口内仍可能含更早的回前台/加载尖峰" in out, out)

    out = run_browser([])
    check("空 rows 不崩", "无浏览器面板数据" in out, out)

    bucket_rows = []
    for ms in (500, 5000, 30000, 90000):
        bucket_rows.append({
            "settings": {"paneDiagOn": True},
            "pane": {"detected": True, "open": True, "panelPx": 600,
                     "switches": 1, "switchP95": 50, "switchMax": 60, "guardHits": 1},
            "refocus": {"hiddenMs": ms, "sinceVisibleMs": 100, "p95": 70,
                        "max": 120, "flushes": 1, "guardHits": 1},
        })
    out = run_pane(bucket_rows)
    check("回前台按 hiddenMs 四档分桶",
          "<1s 1 / 1–10s 1 / 10–60s 1 / >60s 1" in out, out)

    # hiddenMs 是持久字段：同一次回前台会在后续每个样本重复出现，不能按行计数。
    repeat_rows = [dict(bucket_rows[1], refocus=dict(bucket_rows[1]["refocus"],
                                                     hiddenMs=8200, sinceVisibleMs=s))
                   for s in (100, 5000, 10000)]
    out = run_pane(repeat_rows)
    check("同一次回前台重复样本只计一次",
          "1–10s 1 /" in out and "1–10s 3" not in out, out)
    # 两次回前台恰好都是 8.2s：sinceVisibleMs 回退要能识别成新事件。
    out = run_pane([repeat_rows[0], repeat_rows[2], dict(repeat_rows[0],
                                                         refocus=dict(repeat_rows[0]["refocus"],
                                                                      hiddenMs=8200,
                                                                      sinceVisibleMs=100))])
    check("相同后台时长的新回前台仍计一次",
          "1–10s 2" in out, out)
    check("缺 refocus 字段时明确提示而不是静默",
          "无回前台数据" in run_pane([{"settings": {"paneDiagOn": True},
                                        "pane": pane_open["pane"]}]), out)

    print("-- load_lines 坏行 --")
    with tempfile.TemporaryDirectory(prefix="lagfix-report-") as td:
        p = Path(td) / "observe-20261111.jsonl"
        p.write_text("\n".join([
            "not-json",
            "null",
            "[1,2]",
            "\"str\"",
            json.dumps({"win": 1, "t": 2, "d": {"sessions": []}}),
        ]), "utf-8")
        rows = lr.load_lines(p)
        check("非 dict 的 JSONL 行被跳过", len(rows) == 1, f"n={len(rows)}")
        check("有效行保留 d 字段", rows and rows[0].get("sessions") == [])

    print("-- v0.3.4 LoAF 归因 + pace 计数 --")

    def run_laf(rows2):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            lr.print_laf_diag(rows2)
        return buf.getvalue()

    def run_timer(rows2):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            lr.print_timer_diag(rows2)
        return buf.getvalue()

    def run_switch(rows2):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            lr.print_switch_diag(rows2)
        return buf.getvalue()

    def run_switch_page(rows2):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            lr.print_switch_page(rows2)
        return buf.getvalue()

    laf_entry = {
        "t": 1730000099000, "ms": 812, "styleMs": 143,
        "scripts": [
            {"src": "index-a1b2.js", "invoker": "SCRIPT.getElementById:onclick", "ms": 402},
            {"src": "vendor.js", "invoker": "Promise.then", "ms": 90},
            "bad-script",
            {"src": None, "invoker": None, "ms": None},
        ],
    }
    laf_on = {
        "settings": {"lafDiagOn": True, "loadOlderPaceOn": True},
        "laf": {"supported": 1, "count": 3, "max": 812, "detail": [laf_entry]},
        "pace": {"minRows": 3000, "intervalMs": 600, "allowed": 4, "skipped": 9},
    }
    out = run_laf([laf_on])
    check("laf 归因打印本周期计数与最长值",
          "本周期长帧 3 次" in out and "812ms" in out, out)
    check("明细行带脚本 top3 与强制布局占比",
          "index-a1b2.js 402ms" in out and "强制布局 143ms" in out, out)
    agg_line = next((ln for ln in out.splitlines() if "窗口内脚本耗时聚合" in ln), "")
    check("脚本耗时聚合行内容与排序正确（402 在前，坏行/None 不进聚合）",
          "index-a1b2.js 402ms" in agg_line
          and "vendor.js 90ms" in agg_line
          and "?" not in agg_line
          and agg_line.index("index-a1b2.js") < agg_line.index("vendor.js"), agg_line)
    check("非 dict 脚本行被跳过不炸", "bad-script" not in out and "Traceback" not in out, out)
    detail_line = next((ln for ln in out.splitlines() if "←" in ln), "")
    check("None src 在明细行归到 ?（且 None ms 显示为 -）",
          "?" in detail_line and "-" in detail_line, detail_line)

    # 实机口径（2026-11-11）：宿主脚本 sourceURL 实测全空，改由 invoker 归类，
    # 否则明细和聚合会整片塌成 "?"，归因等于没用。
    laf_nosrc = {
        "settings": {"lafDiagOn": True},
        "laf": {"supported": 1, "count": 2, "max": 140, "detail": [{
            "t": 1730000099000, "ms": 140, "styleMs": 34,
            "scripts": [
                {"src": "", "invoker": "TimerHandler:setTimeout", "ms": 59},
                {"src": "", "invoker": "TimerHandler:setInterval", "ms": 45},
            ],
        }]},
    }
    out_nosrc = run_laf([laf_nosrc])
    check("sourceURL 为空时明细行用 invoker 归类",
          "TimerHandler:setTimeout 59ms" in out_nosrc
          and "TimerHandler:setInterval 45ms" in out_nosrc, out_nosrc)
    agg_nosrc = next((ln for ln in out_nosrc.splitlines() if "窗口内脚本耗时聚合" in ln), "")
    check("空 src 的聚合按 invoker 分组而不是塌成 ?",
          "TimerHandler:setTimeout 59ms" in agg_nosrc
          and "TimerHandler:setInterval 45ms" in agg_nosrc
          and "?" not in agg_nosrc, agg_nosrc)
    check("pace 打印参数与放行/跳过计数",
          "触发间隔 600ms" in out and "放行 4 次" in out and "跳过 9 次" in out, out)

    # detail 未变化发 []：向前找最近一次非空
    out = run_laf([laf_on, dict(laf_on, laf=dict(laf_on["laf"], detail=[]))])
    check("detail=[] 时回退到最近非空样本并标注",
          "index-a1b2.js" in out and "最近一次有效明细" in out, out)

    # 开启但没有任何 ≥100ms 记录
    out = run_laf([{"settings": {"lafDiagOn": True},
                    "laf": {"supported": 1, "count": 1, "max": 60, "detail": []}}])
    check("开启但无长帧记录时如实提示",
          "没有 ≥100ms 的长帧记录" in out, out)

    # 浏览器不支持
    out = run_laf([{"settings": {"lafDiagOn": True},
                    "laf": {"supported": 0, "count": 0, "max": None, "detail": []}}])
    check("supported=0 明确提示不支持",
          "不支持 long-animation-frame" in out, out)

    # 开关关闭：明确「已关闭」，不把旧数据当当前数据
    out = run_laf([{"settings": {"lafDiagOn": False, "loadOlderPaceOn": False},
                    "laf": None, "pace": None}])
    check("lafDiagOn=false 时提示已关闭", "卡顿来源定位已关闭" in out, out)
    check("loadOlderPaceOn=false 时提示已关闭（实验项）",
          "翻页降频已关闭" in out, out)

    # 旧样本没有字段
    out = run_laf([{"settings": {}, "ver": "0.3.3"}])
    check("旧样本（无 laf/pace 字段）不报错",
          "无卡顿来源数据" in out and "无翻页降频数据" in out and "Traceback" not in out, out)

    # pace 开启但还没触发过
    out = run_laf([{"settings": {"lafDiagOn": True, "loadOlderPaceOn": True},
                    "laf": None,
                    "pace": {"minRows": 3000, "intervalMs": 600, "allowed": 0, "skipped": 0}}])
    check("pace 0/0 时如实说明包装未装上或本周期无调用",
          "放行 0 次" in out and "跳过 0 次" in out
          and "包装可能尚未装上，或本周期内没有补页调用" in out, out)

    # v0.4.3：双口径（本轮 + 全天累计）并列显示；旧样本没有累计字段时回退。
    out = run_laf([{"settings": {"lafDiagOn": True, "loadOlderPaceOn": True},
                    "laf": None,
                    "pace": {"minRows": 3000, "intervalMs": 600, "allowed": 2,
                             "skipped": 1, "totalAllowed": 9, "totalSkipped": 4}}])
    check("pace 双口径并列显示",
          "本轮放行 2 次 / 跳过 1 次" in out
          and "全天累计放行 9 次 / 跳过 4 次" in out, out)
    out = run_laf([{"settings": {"lafDiagOn": True, "loadOlderPaceOn": True},
                    "laf": None,
                    "pace": {"minRows": 3000, "intervalMs": 600,
                             "allowed": 2, "skipped": 1}}])
    check("旧 pace 样本没有累计口径时如实标注",
          "旧样本没有全天累计口径" in out and "全天累计放行" not in out, out)

    # 暂停样本（laf=None 且 lafDiagOn 仍开）：向前回退找有效数据
    out = run_laf([laf_on, dict(laf_on, laf=None, pace=None)])
    check("暂停样本回退到最近一次有效 laf",
          "index-a1b2.js" in out, out)

    print("-- v0.4.3 P0 会话切换归因 --")
    sw_item = {
        "t": 1730000100000, "from": "sess_tes", "to": "sess_d7d",
        "afterMax2s": 530, "afterP95": 320, "lafN2s": 2, "styleMs2s": 156,
        "lafN30s": 5, "styleMs30s": 300, "loadOlderN30s": 10,
        "loadOlderMs30s": 1500, "loadOlderRows30s": 600,
        "domBefore": 5000, "domAfter": 6000,
        "turnsBefore": 40, "turnsAfter": 45, "blockedLoadAll": 1, "settled": 1,
    }
    sw_on = {"settings": {"switchDiagOn": True},
             "switch": {"on": 1, "items": [sw_item]}}
    out = run_switch([sw_on])
    check("switch 正常形状打印双窗口与最重一次",
          "切换会话归因：最近 1 次切换" in out and "2s 最重 530ms" in out
          and "补页 10 次 / 600 行" in out and "sess_tes" in out and "sess_d7d" in out
          and "最重一次" in out, out)
    # v0.4.4：旧样本没有行数口径时显示 -，不能拿补页次数或 0 冒充。
    sw_no_rows = dict(sw_item)
    sw_no_rows.pop("loadOlderRows30s")
    out = run_switch([{"settings": {"switchDiagOn": True},
                    "switch": {"on": 1, "items": [sw_no_rows]}}])
    check("旧样本没有 loadOlderRows30s 时显示 - 行",
          "补页 10 次 / - 行" in out, out)
    # v0.4.3：滚动诊断关闭时，补页与 DOM/回合都取自它的采集缓存，必须一起标未测量。
    out = run_switch([{"settings": {"switchDiagOn": True, "scrollDiagOn": False,
                                 "lafDiagOn": True},
                    "switch": {"on": 1, "items": [sw_item]}}])
    check("滚动诊断关闭时提示补页与 DOM/回合未测量",
          "补页与 DOM/回合列为未测量" in out, out)
    # items=[] 表示未变化：向前找最近一次非空（与 loadOlderDetail 同约定）。
    out = run_switch([sw_on, {"settings": {"switchDiagOn": True},
                           "switch": {"on": 1, "items": []}}])
    check("switch items=[] 时回退到最近非空样本",
          "sess_d7d" in out and "切换会话归因：最近 1 次切换" in out, out)
    # 未满 30 秒：必须标注窗口未满，不能把半截数据当最终结论。
    sw_partial = dict(sw_item, settled=0, domAfter=None, turnsAfter=None,
                      blockedLoadAll=None)
    out = run_switch([{"settings": {"switchDiagOn": True},
                    "switch": {"on": 1, "items": [sw_partial]}}])
    check("settled=0 时标注 30 秒窗口未满",
          "30 秒窗口未满" in out and "2s 最重 530ms" in out, out)
    # 关闭态优先：不打印旧记录。
    out = run_switch([sw_on, {"settings": {"switchDiagOn": False}, "switch": None}])
    check("最新样本关闭时提示已关闭且不打印旧记录",
          "切换会话归因已关闭" in out and "sess_d7d" not in out, out)
    # 开着但本文件没有切换。
    out = run_switch([{"settings": {"switchDiagOn": True},
                    "switch": {"on": 1, "items": []}}])
    check("开启但无切换记录时如实提示",
          "本文件内没有切换记录" in out, out)
    # 旧样本没有该字段。
    out = run_switch([{"settings": {}, "ver": "0.3.5"}])
    check("旧样本无 switch 字段时提示本版本未记录",
          "本版本未记录切换归因" in out and "Traceback" not in out, out)
    # 坏形状：switch 是数字、items 混入非 dict → 不抛异常。
    out = run_switch([{"settings": {"switchDiagOn": True}, "switch": 7}])
    check("switch 非字典时不炸", "Traceback" not in out, out)
    out = run_switch([{"settings": {"switchDiagOn": True},
                    "switch": {"on": 1, "items": [7, "x", {"t": "bad"}]}}])
    check("switch items 坏形状不炸", "Traceback" not in out, out)
    # v0.4.3 三审：数值字段被写成字符串/NaN 时按 0 处理，不能吓崩整段。
    sw_badnum = dict(sw_item, afterMax2s="bad", afterP95=None, lafN2s="x",
                     styleMs2s=float("nan"), loadOlderN30s="?", loadOlderMs30s=None,
                     domBefore="no", domAfter=6000)
    out = run_switch([{"settings": {"switchDiagOn": True},
                    "switch": {"on": 1, "items": [sw_badnum]}}])
    check("switch 数值坏形状按 0/未测量处理",
          "Traceback" not in out and "2s 无帧切片" in out
          and "长帧 0 次" in out and "补页 0 次" in out
          and "DOM" not in out, out)
    # 被下一次切换截断：冻结但窗口不满 30 秒，必须标注，不能当完整结论。
    sw_early = dict(sw_item, settled=1, settledEarly=1)
    out = run_switch([{"settings": {"switchDiagOn": True},
                    "switch": {"on": 1, "items": [sw_early]}}])
    check("settledEarly=1 时标注窗口被下一次切换截断",
          "窗口被下一次切换截断" in out and "30 秒窗口未满" not in out, out)
    # 中途关过又重开、但还没有新切换：既不能说「已关闭」，也不能说「没有记录」。
    out = run_switch([
        {"settings": {"switchDiagOn": False}, "switch": None},
        {"settings": {"switchDiagOn": True}, "switch": {"on": 1, "items": []}},
    ])
    check("关闭过又重开时提示「曾关闭；重开后还没有新的切换记录」",
          "曾关闭" in out and "重开后还没有新的切换记录" in out
          and "已关闭" not in out and "没有切换记录" not in out, out)
    # 暂停/自禁用：明说状态，但历史记录仍展示。
    out = run_switch([sw_on, {"settings": {"switchDiagOn": True, "observe": False},
                           "switch": None}])
    check("暂停时提示已暂停并保留历史记录",
          "切换会话归因已暂停" in out and "sess_d7d" in out, out)
    out = run_switch([sw_on, {"settings": {"switchDiagOn": True}, "dead": True,
                           "switch": None}])
    check("自禁用时提示观测器已自禁用并保留历史记录",
          "观测器已自禁用" in out and "sess_d7d" in out, out)

    print("-- v0.4.4 切换回填大页实验 --")
    page_on = {
        "settings": {"switchBackfillPageOn": True, "observe": True},
        "switchPage": {"limit": 120, "applied": 3, "passthrough": 2, "installed": True},
    }
    out = run_switch_page([page_on])
    check("实验开启时打印页大小与两类计数",
          "每页 120 行" in out and "按 120 请求 3 次 / 按原样 2 次" in out
          and "Traceback" not in out, out)
    out = run_switch_page([{
        "settings": {"switchBackfillPageOn": True},
        "switchPage": {"limit": 120, "applied": 0, "passthrough": 0, "installed": True},
    }])
    check("applied=0 时提示检查真实会话、行数与 30 秒窗口",
          "还没有按 120 的请求" in out and "真实会话" in out
          and "≤3000" in out and "30 秒内发生过无参补页" in out, out)
    out = run_switch_page([{
        "settings": {"switchBackfillPageOn": True},
        "switchPage": {"limit": 120, "applied": None, "passthrough": None,
                       "installed": False},
    }])
    check("包装未装上时如实标注计数不可用",
          "包装未装上" in out and "计数不可用" in out, out)
    out = run_switch_page([{"settings": {"switchBackfillPageOn": False}, "switchPage": None}])
    check("关闭时提示已关闭", "已关闭" in out, out)
    out = run_switch_page([{"settings": {}, "ver": "0.4.3"}])
    check("旧样本没有该键时提示本版本未记录",
          "本版本未记录切换回填页" in out and "Traceback" not in out, out)
    out = run_switch_page([{
        "settings": {"switchBackfillPageOn": True, "observe": False},
        "paused": True, "switchPage": None,
    }])
    check("暂停时提示计数暂停上报", "暂停上报" in out, out)
    # 真实自禁用样本：disable() 已把内存开关置 false，dead 必须先判，
    # 否则报告会把“观测器崩了”误读成“实验从未开启”。
    out = run_switch_page([page_on, {
        "settings": {"switchBackfillPageOn": False}, "dead": True, "switchPage": None,
    }])
    check("自禁用时提示计数停止（即使设置快照已是 false）",
          "已自禁用" in out and "计数不可用" in out
          and "已关闭（默认关闭）" not in out, out)
    out = run_switch_page([{
        "settings": {"switchBackfillPageOn": True},
        "switchPage": {"limit": "bad", "applied": "x", "passthrough": float("nan"),
                        "installed": True},
    }])
    check("计数坏形状按 0 处理且不炸",
          "Traceback" not in out and "按 120 请求 0 次" in out, out)

    print("-- v0.3.4 终审：状态判定看最新样本 / 坏形状不炸 --")
    # P1-3：先关闭过、后来重开但暂停 —— 不能被判成「已关闭」
    off_then_paused = [
        {"settings": {"lafDiagOn": False}, "laf": None},
        {"settings": {"lafDiagOn": True, "observe": False}, "laf": None},
    ]
    out = run_laf(off_then_paused)
    check("重开后暂停：报「已暂停」而不是「已关闭」",
          "卡顿来源定位已暂停" in out and "已关闭" not in out, out)
    # 自禁用同理
    off_then_dead = [
        {"settings": {"lafDiagOn": False}, "laf": None},
        {"settings": {"lafDiagOn": True}, "laf": None, "dead": True},
    ]
    out = run_laf(off_then_dead)
    check("重开后自禁用：报「已自禁用」而不是「已关闭」",
          "观测器已自禁用" in out and "已关闭" not in out, out)
    # 最新样本真的是关闭态 → 报已关闭
    out = run_laf([laf_on, {"settings": {"lafDiagOn": False}, "laf": None}])
    check("最新样本是关闭态才报「已关闭」", "卡顿来源定位已关闭" in out, out)
    # P2-1：detail/scripts 是数字时不能抛异常
    bad_shapes = {"settings": {"lafDiagOn": True, "loadOlderPaceOn": True},
                  "laf": {"supported": 1, "count": 1, "max": 200, "detail": 5},
                  "pace": {"minRows": 3000, "intervalMs": 600, "allowed": 0, "skipped": 0}}
    out = run_laf([bad_shapes])
    check("detail 非列表时不炸", "Traceback" not in out, out)
    bad_scripts = {"settings": {"lafDiagOn": True},
                   "laf": {"supported": 1, "count": 1, "max": 200,
                           "detail": [{"t": 1730000099000, "ms": 200, "styleMs": 0,
                                       "scripts": 7}]}}
    out = run_laf([bad_scripts])
    check("scripts 非列表时不炸", "Traceback" not in out, out)

    print("-- v0.3.5 P0 长帧上下文归因 --")
    ctx_entry = {
        "t": 1730000100000, "ms": 180, "styleMs": 20,
        "src": "flush", "sinceFlush": 0, "sinceNotify": 3,
        "sinceScroll": 240, "sinceCommit": 18,
        "scripts": [{"src": "index-a1b2.js", "invoker": "TimerHandler:setTimeout", "ms": 90}],
    }
    laf_ctx = {
        "settings": {"lafDiagOn": True, "lafCtxOn": True},
        "paneOpen": True, "panelQuiet": 1,
        "laf": {"supported": 1, "count": 4, "max": 180,
                "ctx": {"flush": 2, "notify": 1, "scroll": 1, "other": 0},
                "detail": [ctx_entry]},
    }
    out = run_laf([laf_ctx])
    check("来源分布按中文打印四类计数",
          "节流补发 2" in out and "通知到达 1" in out and "滚动 1" in out and "其它 0" in out,
          out)
    check("面板状态行打印打开 + 面板期合并生效",
          "当前面板：打开" in out and "面板期进一步合并已生效" in out, out)
    check("明细行带来源与四个时间差",
          "来源=节流补发" in out and "距补发 0ms" in out and "距通知 3ms" in out
          and "距滚动 240ms" in out and "距提交 18ms" in out, out)
    # other + sinceCommit<=50：提示紧跟宿主提交，帮助判断宿主渲染成本。
    other_entry = dict(ctx_entry, src="other", sinceCommit=20)
    out = run_laf([dict(laf_ctx, laf=dict(laf_ctx["laf"], detail=[other_entry]))])
    check("other 且提交很近时提示「紧跟宿主提交」",
          "来源=其它" in out and "紧跟宿主提交" in out, out)
    # P0 关闭：ctx=null，报告提示来源细分关闭而不是「没有卡顿」。
    out = run_laf([{"settings": {"lafDiagOn": True, "lafCtxOn": False},
                    "laf": {"supported": 1, "count": 0, "max": None,
                            "ctx": None, "detail": []}}])
    check("lafCtxOn=false 时提示来源细分已关闭",
          "长帧来源细分已关闭" in out, out)
    # 旧样本没有 ctx：只提示版本未记录，不炸。
    out = run_laf([{"settings": {"lafDiagOn": True},
                    "laf": {"supported": 1, "count": 1, "max": 120, "detail": []}}])
    check("旧样本无 ctx 时提示本版本未记录",
          "本版本未记录长帧来源细分" in out, out)
    # 三审 P1 回归：旧样本有 detail+ctx，最新样本关闭细分 → 必须报「已关闭」，
    # 不能把旧 ctx 当本周期，也不能继续打印旧明细的 src。
    rows_old_then_off = [
        {"settings": {"lafDiagOn": True, "lafCtxOn": True},
         "laf": {"supported": 1, "count": 3, "max": 180,
                 "ctx": {"flush": 2, "notify": 1, "scroll": 0, "other": 0},
                 "detail": [ctx_entry]}},
        {"settings": {"lafDiagOn": True, "lafCtxOn": False},
         "laf": {"supported": 1, "count": 0, "max": None,
                 "ctx": None, "detail": []}},
    ]
    out = run_laf(rows_old_then_off)
    check("最新样本关闭时不打印旧来源分布/旧来源明细",
          "长帧来源细分已关闭" in out
          and "本周期长帧来源" not in out
          and "来源=节流补发" not in out, out)
    # NaN / Infinity：json.loads 默认接受，报告不能因此 traceback。
    nan_ctx = {
        "settings": {"lafDiagOn": True, "lafCtxOn": True},
        "laf": {"supported": 1, "count": 1, "max": float("inf"),
                "ctx": {"flush": float("nan"), "notify": 1,
                        "scroll": 1, "other": 1},
                "detail": [{
                    "t": 1730000100000, "ms": float("inf"), "styleMs": float("nan"),
                    "src": "flush", "sinceFlush": float("nan"), "sinceNotify": 1,
                    "sinceScroll": 2, "sinceCommit": float("inf"),
                    "scripts": [{"src": "x.js", "invoker": "f", "ms": float("inf")}],
                }]},
    }
    out = run_laf([nan_ctx])
    check("NaN/Infinity 不炸", "Traceback" not in out, out)
    # 坏形状：ctx 是数字、paneOpen 是字符串 → 不抛异常。
    bad_ctx = {"settings": {"lafDiagOn": True, "lafCtxOn": True},
               "paneOpen": "yes", "panelQuiet": "1",
               "laf": {"supported": 1, "count": 1, "max": 120,
                       "ctx": 5, "detail": []}}
    out = run_laf([bad_ctx])
    check("ctx/paneOpen 坏形状不炸", "Traceback" not in out, out)

    print("-- v0.4.3 O8b 退役：补页批量历史计数 --")
    page_ok = {"settings": {"loadOlderPageLimitOn": True},
               "page": {"limit": 120, "minRows": 3000, "burstMs": 600,
                        "installed": True, "applied": 12, "downgraded": 5,
                        "small": 2, "passthrough": 3}}
    out = run_laf([page_ok])
    check("旧 page 计数照常显示并统一标注已退役",
          "已退役" in out and "每页最多 120 行" in out
          and "已生效 12 次" in out and "连续补页降回 60 行 5 次" in out
          and "窗口未超过 3000 行按 60 行 2 次" in out
          and "显式参数放行 3 次" in out, out)
    # 旧样本（v0.3.6，200 行、没有 downgraded/small）只显示已有字段。
    out = run_laf([{"settings": {"loadOlderPageLimitOn": True},
                    "page": {"limit": 200, "installed": True,
                             "applied": 4, "passthrough": 1}}])
    check("旧 page 样本不把缺失字段当 0",
          "已退役" in out and "每页最多 200 行" in out and "已生效 4 次" in out
          and "显式参数放行 1 次" in out
          and "降回 60 行" not in out and "按 60 行" not in out, out)
    # 包装没装上：必须明说计数不可用，不能显示成 0 次生效。
    out = run_laf([{"settings": {"loadOlderPageLimitOn": True},
                    "page": {"limit": 120, "installed": False,
                             "applied": 0, "passthrough": 0}}])
    check("installed=false 时提示包装尚未装上",
          "包装尚未装上，计数不可用" in out, out)
    # 退役前生效 0 次：说明这只是历史记录，不是当前生效的缓解。
    out = run_laf([{"settings": {"loadOlderPageLimitOn": True},
                    "page": {"limit": 120, "installed": True,
                             "applied": 0, "downgraded": 0, "small": 1,
                             "passthrough": 0}}])
    check("applied=0 时提示退役前没有生效记录",
          "退役前该日志里没有大窗口无参补页生效记录" in out, out)
    # 新样本不再产出 page：历史计数仍然显示（已退役标注），不当成当前状态。
    out = run_laf([page_ok,
                   {"settings": {"switchDiagOn": True}, "page": None}])
    check("新样本无 page 时仍显示历史计数并标注已退役",
          "已退役" in out and "已生效 12 次" in out, out)
    # dead 样本也不抹掉历史：它不是"当前计数"，只是退役前的记录。
    out = run_laf([page_ok,
                   {"settings": {}, "dead": True, "page": None}])
    check("dead 样本仍显示退役前历史计数",
          "已生效 12 次" in out and "已退役" in out, out)
    # 完全没有 page 字段：明说已退役，不报错。
    out = run_laf([{"settings": {}, "ver": "0.3.5"}])
    check("旧样本无 page 字段时提示已于 v0.4.3 退役",
          "补页批量已于 v0.4.3 退役" in out and "Traceback" not in out, out)
    # 坏形状：page 是数字/字符串、字段为负或非数值 → 不抛异常。
    out = run_laf([{"settings": {}, "page": 7}])
    check("page 非字典时不炸", "Traceback" not in out, out)
    out = run_laf([{"settings": {},
                    "page": {"limit": "many", "applied": -3, "passthrough": None}}])
    check("page 坏字段回退为默认值且不炸",
          "每页最多 120 行" in out and "已生效 0 次" in out
          and "显式参数放行 0 次" in out and "Traceback" not in out, out)

    print("-- v0.4.0 T1 第三方定时器归因 --")
    timer_on = {
        "settings": {"timerDiagOn": True, "observe": True},
        "timer": {"supported": 1, "count": 2, "max": 96, "detail": [
            {"t": 1730000099000, "ms": 96, "delay": 100, "kind": "interval",
             "src": "bridgeTick", "invoker": "bridgeTick (overlay.js:13440:5)"},
            {"t": 1730000099100, "ms": 60, "delay": 0, "kind": "timeout",
             "src": "bridgeTick", "invoker": "flush (overlay.js:99:1)"},
            {"t": 1730000099200, "ms": 55, "delay": 5, "kind": "interval",
             "src": "otherTick", "invoker": "otherTick (a.js:1:2)"},
        ]},
    }
    out = run_timer([timer_on])
    check("timer 正常形状：本周期次数/最长/明细",
          "本周期 2 次 >=50ms 回调" in out and "最长 96ms" in out
          and "bridgeTick" in out and "interval" not in out
          and "间隔" in out and "一次性" in out
          and "overlay.js:13440:5" in out, out)
    check("timer 按回调名聚合 top3",
          "按回调名聚合" in out and "bridgeTick：合计 156ms / 2 次" in out
          and "otherTick：合计 55ms / 1 次" in out, out)
    # 开关关闭 → 只报关闭，不回显旧明细。
    out = run_timer([timer_on, {"settings": {"timerDiagOn": False}, "timer": None}])
    check("timer 关闭态不回显旧明细",
          "第三方定时器归因已关闭" in out and "bridgeTick" not in out, out)
    # 旧样本没有该设置。
    out = run_timer([{"settings": {}, "ver": "0.3.10"}])
    check("timer 旧样本提示本版本未记录",
          "本版本未记录第三方定时器归因" in out and "Traceback" not in out, out)
    # 暂停 / 自禁用。
    out = run_timer([timer_on, {"settings": {"timerDiagOn": True, "observe": False},
                                "timer": None}])
    check("timer 暂停时说明已暂停", "第三方定时器归因已暂停" in out, out)
    out = run_timer([timer_on, {"settings": {"timerDiagOn": True}, "timer": None,
                                "dead": True}])
    check("timer 自禁用时说明已停止", "观测器已自禁用" in out and "bridgeTick" not in out, out)
    # 包装未装上：不能把 0 条说成没有卡顿。
    out = run_timer([{"settings": {"timerDiagOn": True},
                      "timer": {"supported": 0, "count": 0, "max": None, "detail": []}}])
    check("timer supported=0 时明确包装未装上",
          "包装未装上" in out and "计数不可用" in out, out)
    # 本周期 0 条：明确「不等于没有卡顿」。
    out = run_timer([{"settings": {"timerDiagOn": True},
                      "timer": {"supported": 1, "count": 0, "max": None, "detail": []}}])
    check("timer 0 条时提示不等于没有卡顿",
          "不等于没有卡顿" in out, out)
    # 关掉再打开：不能越过中间显式 timer=null 的样本，把上一轮旧明细当成现在的。
    out = run_timer([
        timer_on,
        {"settings": {"timerDiagOn": False}, "timer": None},
        {"settings": {"timerDiagOn": True},
         "timer": {"supported": 1, "count": 0, "max": None, "detail": []}},
    ])
    check("timer 重开后不隔着关闭样本回显旧明细",
          "bridgeTick" not in out and "不等于没有卡顿" in out, out)
    # 坏形状：detail 非列表、条目非字典、ms 非数值 → 不抛异常。
    out = run_timer([{"settings": {"timerDiagOn": True},
                      "timer": {"supported": 1, "count": 1, "max": 80,
                                "detail": 7}}])
    check("timer detail 非列表时不炸", "Traceback" not in out, out)
    out = run_timer([{"settings": {"timerDiagOn": True},
                      "timer": {"supported": 1, "count": 1, "max": 80,
                                "detail": [7, {"src": None, "ms": None,
                                               "delay": None, "kind": None,
                                               "invoker": None, "t": None}]}}])
    check("timer 条目坏字段回退且不炸",
          "Traceback" not in out and "anonymous" in out, out)

    # 包装失配必须和「未装上」分开说明。
    out = run_timer([{"settings": {"timerDiagOn": True},
                      "timer": {"supported": 0, "lost": 1, "count": 0,
                                "max": None, "detail": []}}])
    check("timer lost=1 时说明归因包装已失效",
          "归因包装已失效" in out and "全局定时器被替换" in out, out)

    print("-- v0.4.2 报告一致性 --")
    scroll_on = {
        "settings": {"scrollDiagOn": True, "inputLagOn": True},
        "scroll": {"p95": 48, "max": 210, "frames": 120, "events": 9,
                   "anyEvents": 12, "loadOlderCalls": 3, "loadOlderP95": 500,
                   "loadOlderMax": 7298, "loadOlderErrors": 0,
                   "mountedTurns": 4, "domPeak": 3200, "lafCount": 2,
                   "lafMax": 180},
        "input": {"p95": 32, "max": 90, "samples": 20},
    }
    scroll_off = {"settings": {"scrollDiagOn": False, "inputLagOn": False},
                  "scroll": None, "input": None}
    out = run_scroll([scroll_on, scroll_off])
    check("最新样本关闭滚动诊断时明示、不回显旧 P95",
          "滚动诊断已关闭" in out and "48ms" not in out, out)
    check("最新样本关闭输入观测时明示、不回显旧 P95",
          "输入延迟观测已关闭" in out and "32ms" not in out, out)

    paused_scroll = {"settings": {"scrollDiagOn": True, "inputLagOn": True},
                     "scroll": None, "input": None}
    out = run_scroll([scroll_on, paused_scroll])
    check("暂停时滚动数据回退并标注最近一次有效样本",
          "滚动诊断：窗口内帧 P95=48ms" in out and "（最近一次有效样本）" in out, out)
    check("暂停时输入数据回退并标注最近一次有效样本",
          "输入延迟：按键→下一帧 P95=32ms" in out and out.count("（最近一次有效样本）") >= 2, out)

    # 补页明细跨代际：新样本 epoch 不同且明细为空，不能回退到上一轮。
    old_detail = {
        "settings": {"scrollDiagOn": True},
        "scroll": {"p95": 50, "loadOlderEpoch": 1},
        "loadOlderDetail": [{"t": 1730000001000, "ms": 7298, "ok": True,
                             "rowsBefore": 60, "rowsAfter": 120, "trigger": "scroll"}],
    }
    new_epoch = {
        "settings": {"scrollDiagOn": True},
        "scroll": {"p95": 40, "loadOlderEpoch": 2},
        "loadOlderDetail": [],
    }
    out = run_print([old_detail, new_epoch])
    check("loadOlder 明细跨代际停止回退",
          "7298ms" not in out and "未记录到补页明细" in out, out)

    # LAF / timer 明细跨代际同理。
    laf_old = {
        "settings": {"lafDiagOn": True},
        "laf": {"supported": 1, "count": 1, "max": 200, "epoch": 1,
                "detail": [{"t": 1730000099000, "ms": 200, "styleMs": 0,
                            "scripts": [{"src": "old.js", "invoker": "f", "ms": 200}]}]},
    }
    laf_new = {"settings": {"lafDiagOn": True},
               "laf": {"supported": 1, "count": 0, "max": None, "epoch": 2,
                       "detail": []}}
    out = run_laf([laf_old, laf_new])
    check("LAF 明细跨代际停止回退", "old.js" not in out, out)

    timer_old = {
        "settings": {"timerDiagOn": True, "observe": True},
        "timer": {"supported": 1, "count": 1, "max": 96, "epoch": 1,
                  "detail": [{"t": 1730000099000, "ms": 96, "delay": 100,
                              "kind": "timeout", "src": "oldTimer", "invoker": "f"}]},
    }
    timer_new = {"settings": {"timerDiagOn": True, "observe": True},
                 "timer": {"supported": 1, "count": 0, "max": None, "epoch": 2,
                           "detail": []}}
    out = run_timer([timer_old, timer_new])
    check("timer 明细跨代际停止回退", "oldTimer" not in out, out)

    # 结构合法但语义越界的时间戳不能让报告崩，也不能显示 1970。
    check("越界时间戳返回 -",
          lr._fmt_ts_full(1e300) == "-" and lr._fmt_ts_full(None) == "-"
          and lr._fmt_ts_full(0) == "-")
    check("正常时间戳带日期显示",
          bool(re.fullmatch(r"\d\d-\d\d \d\d:\d\d:\d\d",
                            lr._fmt_ts_full(1730000099000))))
    bad_ts = {"settings": {"timerDiagOn": True},
              "timer": {"supported": 1, "count": 1, "max": 60,
                        "detail": [{"t": 1e300, "ms": 60, "delay": 0,
                                    "kind": "timeout", "src": "badTs", "invoker": "f"}]}}
    out = run_timer([bad_ts])
    check("t=1e300 不抛异常且显示 -", "Traceback" not in out and "badTs" in out, out)

    # 帧汇总：窗口值与历史值必须分两行，旧样本没有窗口字段时明确标注。
    with tempfile.TemporaryDirectory(prefix="lagfix-frame-") as td:
        p = Path(td) / "observe-20261112.jsonl"
        p.write_text("\n".join(json.dumps({"win": 1, "t": 1, "d": r}) for r in [
            {"frames": 300, "dt": 5, "frameP95": 40,
             "frameMax": 816, "frameMaxAll": 816, "frameMaxWindow": 120},
            {"frames": 300, "dt": 5, "frameP95": 50, "frameMax": 640},
        ]), "utf-8")
        old_dir = lr.pi.DATA_DIR
        old_diag = lr.diagnose
        old_logs = lr.print_logs
        buf = io.StringIO()
        try:
            lr.pi.DATA_DIR = Path(td)
            lr.diagnose = lambda: None
            lr.print_logs = lambda: None
            with contextlib.redirect_stdout(buf):
                lr.main()
        finally:
            lr.pi.DATA_DIR = old_dir
            lr.diagnose = old_diag
            lr.print_logs = old_logs
        out = buf.getvalue()
        check("帧汇总优先打印 30s 窗口最长",
              "单帧最长（30s 窗口）：120ms" in out, out)
        check("帧汇总另行打印历史最长",
              "历史最长（attach/切会话以来）：816ms" in out, out)

    with tempfile.TemporaryDirectory(prefix="lagfix-frame-old-") as td:
        p = Path(td) / "observe-20261112.jsonl"
        p.write_text(json.dumps(
            {"win": 1, "t": 1, "d": {"frames": 300, "dt": 5,
                                     "frameP95": 50, "frameMax": 640}}), "utf-8")
        old_dir = lr.pi.DATA_DIR
        old_diag = lr.diagnose
        old_logs = lr.print_logs
        buf = io.StringIO()
        try:
            lr.pi.DATA_DIR = Path(td)
            lr.diagnose = lambda: None
            lr.print_logs = lambda: None
            with contextlib.redirect_stdout(buf):
                lr.main()
        finally:
            lr.pi.DATA_DIR = old_dir
            lr.diagnose = old_diag
            lr.print_logs = old_logs
        out = buf.getvalue()
        check("旧样本帧汇总标注历史值",
              "单帧最长（旧样本为历史值）：640ms" in out, out)
        check("报告版本摘要更新为 v0.4.6",
              "[lagfix] v0.4.6" in out and "画面跳动归因" in out and "日志轮转不再覆盖" in out, out)
        check("旧样本：宿主版本与遮罩项都明示未记录，不补值",
              "宿主版本：-（旧样本未记录）" in out
              and "本版本未记录遮罩项状态" in out, out)

    print("-- v0.4.6 文件选择：自然顺序 + 不足 20 条并入上一代 --")

    def run_main_in(files: dict) -> str:
        with tempfile.TemporaryDirectory(prefix="lagfix-v046-") as td:
            for name, frows in files.items():
                p = Path(td) / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("\n".join(
                    json.dumps({"win": r.get("win", 1), "t": r.get("t", 1), "d": r}) for r in frows
                ) + "\n", "utf-8")
            old_dir = lr.pi.DATA_DIR
            old_diag = lr.diagnose
            old_logs = lr.print_logs
            buf = io.StringIO()
            try:
                lr.pi.DATA_DIR = Path(td)
                lr.diagnose = lambda: None
                lr.print_logs = lambda: None
                with contextlib.redirect_stdout(buf):
                    lr.main()
            finally:
                lr.pi.DATA_DIR = old_dir
                lr.diagnose = old_diag
                lr.print_logs = old_logs
            return buf.getvalue()

    def mk(n: int, t0: int) -> list[dict]:
        return [{"frames": 0, "dt": 5, "t": t0 + i * 5000} for i in range(n)]

    base_t = 1730000000000
    day = "observe-20261203"

    def write(d: Path, name: str, frows: list[dict]) -> None:
        (d / name).write_text("\n".join(
            json.dumps({"win": 1, "t": r.get("t", 1), "d": r}) for r in frows), "utf-8")

    with tempfile.TemporaryDirectory(prefix="lagfix-v046-sel-") as td:
        d = Path(td)
        # 主进程的轮转是「下一个空闲序号」：.1 最早生成，.2、.10 依次更新；当前文件最新。
        plan = {
            f"{day}.jsonl": mk(3, base_t + 10 * 10 ** 6),         # 当前文件：最新
            f"{day}.jsonl.10": mk(5, base_t + 9 * 10 ** 6),       # 最近一次轮转出来的归档
            f"{day}.jsonl.2": mk(30, base_t + 8 * 10 ** 6),
            f"{day}.jsonl.1": mk(50, base_t + 7 * 10 ** 6),       # 最早的一代
            "observe-20261101.jsonl": mk(100, base_t),
            "observe-20261101.jsonl.3": mk(100, base_t - 10 ** 6),
            "notes.txt": [{"x": 1}],
            "observe-20261203.jsonl.bak": mk(100, base_t),       # 不是日志
            "observe-20261203.jsonl.tmp-123": mk(100, base_t),   # 不是日志
        }
        for name, frows in plan.items():
            write(d, name, frows)
        rows, used, remaining = lr.select_rows(d)
        check("最新文件不足 20 条时按新→旧并入（.10 比 .2 新，.1 最早），够了就停",
              used == [f"{day}.jsonl", f"{day}.jsonl.10", f"{day}.jsonl.2"] and len(rows) == 38,
              f"used={used} rows={len(rows)}")
        check("未纳入的文件数只数日志（不含 notes/bak/tmp）", remaining == 3, str(remaining))
        check("合并后的样本按时间戳升序",
              all(rows[i]["t"] <= rows[i + 1]["t"] for i in range(len(rows) - 1)))

    with tempfile.TemporaryDirectory(prefix="lagfix-v046-sel2-") as td:
        d = Path(td)
        for gen in ("", ".1", ".2", ".10"):
            write(d, f"{day}.jsonl{gen}", mk(2, base_t))
        _, used, remaining = lr.select_rows(d)
        check("同一天按代际自然顺序：当前 → .10 → .2 → .1（序号越大越新，不是 .10 排在 .2 前）",
              used == [f"{day}.jsonl", f"{day}.jsonl.10", f"{day}.jsonl.2",
                       f"{day}.jsonl.1"] and remaining == 0, str(used))

    # 阈值边界：当前文件正好 20 条时不再并入上一代；19 条时并入。
    for n, expect in ((19, 2), (20, 1)):
        with tempfile.TemporaryDirectory(prefix="lagfix-v046-sel3-") as td:
            d = Path(td)
            write(d, f"{day}.jsonl", mk(n, base_t + 10 ** 6))
            write(d, f"{day}.jsonl.1", mk(5, base_t))
            _, used, _ = lr.select_rows(d)
            check(f"当前文件 {n} 条时纳入 {expect} 个文件", len(used) == expect, str(used))

    with tempfile.TemporaryDirectory(prefix="lagfix-v046-sel4-") as td:
        d = Path(td)
        write(d, "observe-99999999.jsonl", mk(25, base_t + 10 ** 7))   # 不是真实日期
        write(d, "observe-20261340.jsonl.2", mk(25, base_t + 10 ** 7))
        write(d, f"{day}.jsonl.0", mk(25, base_t + 10 ** 7))           # 序号从 1 起
        write(d, "observe-20191231.jsonl", mk(25, base_t + 10 ** 7))   # 年份不在 2020–2100
        write(d, "observe-21010101.jsonl.3", mk(25, base_t + 10 ** 7))
        rows, used, remaining = lr.select_rows(d)
        check("日期不真实、序号为 0、年份越界的文件不当作观测日志",
              used == [] and rows == [], f"used={used} rows={len(rows)}")
        write(d, f"{day}.jsonl", mk(25, base_t))
        rows, used, remaining = lr.select_rows(d)
        check("有合法文件时只认合法的", used == [f"{day}.jsonl"] and remaining == 0,
              f"used={used} remaining={remaining}")

    out = run_main_in({f"{day}.jsonl": mk(3, base_t + 10 ** 7),
                       f"{day}.jsonl.2": mk(30, base_t + 9 * 10 ** 6),
                       f"{day}.jsonl.1": mk(30, base_t + 8 * 10 ** 6)})
    check("报告首行写明实际纳入的文件（并入较新的 .2，不是最早的 .1）",
          f"数据文件：{day}.jsonl + {day}.jsonl.2（33 条采样）" in out, out.splitlines()[0])
    check("更早的数据文件只报数量",
          "另有 1 个更早的数据文件未纳入本报告" in out, out)

    print("-- v0.4.6 归档新旧按文件里第一条样本的时间，不靠序号 --")
    # 轮转序号被复用时（按「下一个空闲序号」命名的构建：清理删掉 .1 之后新的归档
    # 又叫 .1），序号最大的反而最旧。报告不能靠序号，要看文件内容的时间。
    reuse = {
        f"{day}.jsonl.3": mk(50, base_t),                 # 最旧的一代
        f"{day}.jsonl.2": mk(30, base_t + 50 * 5000),
        f"{day}.jsonl.1": mk(5, base_t + 80 * 5000),      # 最新的一代（序号被复用）
        f"{day}.jsonl": mk(18, base_t + 85 * 5000),       # 当前文件
    }
    with tempfile.TemporaryDirectory(prefix="lagfix-v046-sel5-") as td:
        d = Path(td)
        for name, frows in reuse.items():
            write(d, name, frows)
        rows, used, remaining = lr.select_rows(d)
        check("序号被复用时并入内容最新的 .1，不是序号最大的 .3",
              used == [f"{day}.jsonl", f"{day}.jsonl.1"] and len(rows) == 23
              and remaining == 2,
              f"used={used} rows={len(rows)} remaining={remaining}")
        gaps = [rows[i + 1]["t"] - rows[i]["t"] for i in range(len(rows) - 1)]
        check("合并后相邻样本间隔仍是 5 秒（没有把更早的归档接在最新几条后面）",
              all(g == 5000 for g in gaps), str(gaps[:10]))
    with tempfile.TemporaryDirectory(prefix="lagfix-v046-sel6-") as td:
        d = Path(td)
        for name in (f"{day}.jsonl.3", f"{day}.jsonl.2", f"{day}.jsonl.1"):
            write(d, name, reuse[name])
        write(d, f"{day}.jsonl", mk(18, base_t + 85 * 5000))
        # 文件头读不出时间戳（写坏了）：排在同一天最后，不能挤到真实日志前面。
        (d / f"{day}.jsonl.9").write_text("not json\n{broken\n", "utf-8")
        rows, used, remaining = lr.select_rows(d)
        check("读不出首行时间戳的文件排在同一天最后：够 20 条就停，不会先并入它",
              used == [f"{day}.jsonl", f"{day}.jsonl.1"] and len(rows) == 23 and remaining == 3,
              f"used={used} rows={len(rows)} remaining={remaining}")
    out = run_main_in(reuse)
    check("报告首行按内容时间纳入最新的一代（.1），不是序号最大的 .3",
          f"数据文件：{day}.jsonl + {day}.jsonl.1（23 条采样）" in out, out.splitlines()[0])

    print("-- v0.4.6 宿主版本 / 遮罩项状态 --")
    on = {"observe": True, "maskOffOnScroll": True}
    out = run_with(lr.print_host_mask, [{"host": "4.1.2", "mask": 0, "settings": on}])
    check("宿主版本正常显示；mask=0 写明自动停用",
          "宿主版本：4.1.2" in out and "宿主已移除消息层遮罩，该项自动停用" in out, out)
    out = run_with(lr.print_host_mask, [{"host": None, "mask": 1, "settings": on}])
    check("主进程没读到版本时明示；mask=1 写明按原逻辑生效",
          "宿主版本：-（主进程未读到应用版本）" in out
          and "宿主消息层仍有遮罩，滚动期按原逻辑生效" in out, out)
    out = run_with(lr.print_host_mask, [{"host": "", "mask": None, "settings": on}])
    check("空版本串按未读到处理；开关开着但还没判断时明示",
          "宿主版本：-（主进程未读到应用版本）" in out
          and "尚未判断（本文件内没有时间线滚动）" in out, out)
    out = run_with(lr.print_host_mask, [
        {"host": "4.1.2", "mask": 0, "settings": on},
        {"host": "4.1.2", "mask": None, "settings": {**on, "maskOffOnScroll": False}}])
    check("只看最新样本：开关已关闭就说已关闭，不回显旧判断",
          "遮罩项：已关闭" in out and "自动停用" not in out, out)
    out = run_with(lr.print_host_mask, [{"host": "4.1.2", "mask": None,
                                         "settings": {**on, "observe": False}}])
    check("暂停时明示状态不可用", "观测已暂停，状态不可用" in out, out)
    out = run_with(lr.print_host_mask, [{"host": "4.1.2", "mask": None, "dead": True,
                                         "settings": on}])
    check("自禁用时明示状态不可用", "观测器已自禁用，状态不可用" in out, out)
    out = run_with(lr.print_host_mask, [{"host": "4.1.2", "mask": "x", "settings": on}])
    check("mask 不是 0 / 1 / null 时按字段形状异常说明，不说「尚未判断」",
          "遮罩项字段形状异常" in out and "尚未判断" not in out, out)

    print("-- v0.4.6 长帧构成：四类并排、self 对账、旧样本 - --")
    lt = 1730000100000

    def frame(t, ms, src, fn, pre, render, scripts):
        return {"t": t, "ms": ms, "src": src, "fn": fn, "type": "user-callback",
                "preMs": pre, "renderMs": render, "styleMs": 0, "scripts": scripts}

    plug = {"src": "lagfix-observe.js", "invoker": "fire (lagfix-observe.js:1:2)", "ms": 120}
    frames = [
        frame(lt + 1000, 200, "flush", "fire", 10, 5, [dict(plug, ms=180)]),        # 补发窗口内
        frame(lt + 5000, 300, "other", "fire", 290, 10,                            # 插件自身回调
              [plug, {"src": "", "invoker": "TimerHandler:setTimeout", "ms": 100}]),
        frame(lt + 9000, 250, "other", "hbTick", 240, 10,                           # 第三方
              [{"src": "", "invoker": "TimerHandler:setInterval", "ms": 200}]),
        frame(lt + 13000, 160, None, None, 20, 140, []),                            # 无脚本：样式布局
        frame(lt + 17000, 150, "other", "x", 140, 10,                               # 无 ≥50ms 脚本
              [{"src": "", "invoker": "z", "ms": 20}]),
    ]

    def laf(detail, **extra):
        return {"settings": {"lafDiagOn": True},
                "laf": {"supported": 1, "count": len(detail), "max": 300, "epoch": 1,
                        "detail": detail}, **extra}

    self_row = {"count": 1, "max": 120, "detail": [{"t": lt + 4990, "ms": 120, "fn": "fire"}]}
    out = run_with(lr.print_laf_composition, [
        laf(frames, self=self_row), laf([]),
        laf(frames[:2], self={"count": 0, "max": 0, "detail": []}), laf([]),
    ])
    check("四类次数与占比（重发的明细已去重）",
          "插件补发窗口内 1 次 / 200ms（18%）；插件自身回调 1 次 / 300ms（28%）；"
          "第三方 1 次 / 250ms（23%）；无脚本帧 2 次 / 310ms（29%）" in out, out)
    check("插件自身回调：同帧脚本拆成插件 / 非插件",
          "插件自身回调 1 帧：同帧脚本里插件 120ms / 非插件 100ms" in out, out)
    check("与 self 环按时间范围对账，差值标为回调之后的其它工作",
          "匹配到 1 次回调共 120ms；帧时长减去它后的差值 180ms = 回调之后同一任务里的其它工作"
          in out and "回调名前 3：fire 1 次 / 120ms" in out, out)
    check("第三方按函数名聚合", "第三方前 3（函数名 / 旧样本为调用点）：hbTick 1 帧 / 200ms" in out, out)
    check("无脚本帧按 renderMs 占比拆分", "无脚本帧：样式 / 布局 1 次 / 脚本之外的任务 1 次" in out, out)
    check("明细里认得出插件时不出「源码地址未生效」", "源码地址未生效" not in out, out)
    # 上下文是 notify 的帧同样算「插件补发窗口内」；插件脚本哪怕不到 50ms 也优先归「插件自身回调」。
    out = run_with(lr.print_laf_composition, [laf([
        frame(lt + 1000, 200, "notify", "fire", 10, 5, [{"src": "", "invoker": "t", "ms": 150}]),
        frame(lt + 5000, 300, "other", "hbTick", 290, 5,
              [dict(plug, ms=10), {"src": "", "invoker": "TimerHandler:setInterval", "ms": 200}]),
    ])])
    check("notify 上下文归「插件补发窗口内」；插件脚本不足 50ms 时仍优先归「插件自身回调」",
          "插件补发窗口内 1 次 / 200ms" in out and "插件自身回调 1 次 / 300ms" in out
          and "插件 10ms / 非插件 200ms" in out and "第三方 0 次" in out, out)
    # 无脚本帧的拆分线在 renderMs 占帧时长 50%：49% 算脚本之外，50% / 51% 算样式布局。
    out = run_with(lr.print_laf_composition, [laf([
        frame(lt + 1000, 200, "other", None, 102, 98, []),
        frame(lt + 5000, 200, "other", None, 100, 100, []),
        frame(lt + 9000, 200, "other", None, 98, 102, []),
    ])])
    check("无脚本帧按 renderMs 占比 50% 拆分（49% / 50% / 51%）",
          "无脚本帧：样式 / 布局 2 次 / 脚本之外的任务 1 次" in out, out)

    no_src = [frame(lt + 1000, 200, "other", "fire", 190, 10,
                    [{"src": "", "invoker": "fire (VM1:1:2)", "ms": 180}])]
    out = run_with(lr.print_laf_composition, [
        laf(no_src, self={"count": 2, "max": 60,
                          "detail": [{"t": lt + 1000, "ms": 60, "fn": "fire"}]}),
    ])
    check("认不出插件而 self 有记录时提示源码地址未生效",
          "源码地址未生效" in out and "看函数名" in out, out)
    out = run_with(lr.print_laf_composition, [
        laf(no_src, self={"count": 0, "max": 0, "detail": []}),
    ])
    check("self 没有记录时不冤枉提示", "源码地址未生效" not in out, out)

    old = [{"t": lt + 1000, "ms": 210, "src": "other", "sinceFlush": None, "sinceNotify": 40,
            "sinceScroll": None, "sinceCommit": None, "styleMs": 4,
            "scripts": [{"src": "old.js", "invoker": "f", "ms": 200}]},
           {"t": lt + 2000, "ms": 150, "src": None, "styleMs": 0, "scripts": []}]
    out = run_with(lr.print_laf_composition, [{"settings": {"lafDiagOn": True},
                                               "laf": {"detail": old}}])
    check("旧样本：第三方按调用点归类、无脚本帧标未拆分，并明示旧样本",
          "第三方前 3（函数名 / 旧样本为调用点）：old.js 1 帧 / 200ms" in out
          and "未拆分 1 次（旧样本没有前后两段）" in out
          and "旧样本：长帧明细没有函数名与前后两段" in out
          and "0 次 / 0ms（0%）" in out, out)
    old_plug = [dict(old[0], scripts=[{"src": "lagfix-observe.js", "invoker": "g", "ms": 200}])]
    out = run_with(lr.print_laf_composition, [{"settings": {"lafDiagOn": True},
                                               "laf": {"detail": old_plug}}])
    check("有插件帧但没有 self 字段：对账处显示 -",
          "self：-（旧样本未记录插件自身回调，无法对账）" in out, out)
    out = run_with(lr.print_laf_composition, [
        {"settings": {"lafDiagOn": True}, "laf": {"detail": []}},
        {"settings": {"lafDiagOn": True}, "laf": {"detail": 7}},
        {"settings": {"lafDiagOn": True}, "laf": {"detail": [7, None, {"ms": "x"}]}},
    ])
    check("明细形状坏掉时不崩（只剩一条没有时长的帧）",
          "Traceback" not in out and "无脚本帧 1 次 / 0ms" in out, out)
    out = run_with(lr.print_laf_composition, [{"settings": {"lafDiagOn": True},
                                               "laf": {"detail": []}}])
    check("没有长帧明细时显示 -", "构成为 -" in out, out)
    out = run_with(lr.print_laf_composition, [])
    check("空日志不崩", "构成为 -" in out, out)

    print("-- v0.4.6 画面跳动 / 左栏 --")
    js = {"jumpDiagOn": True, "throttleOn": True, "loadOlderPaceOn": False,
          "switchBackfillPageOn": False, "scrollDiagOn": True, "observe": True}
    jumps = [{"t": lt + 1000, "px": 500, "kind": "follow"},
             {"t": lt + 2000, "px": 300, "kind": "other"},
             {"t": lt + 3000, "px": 145, "kind": "loadOlder"},
             {"t": lt + 4000, "px": 2000, "kind": "follow"}]
    out = run_with(lr.print_jump_diag, [
        {"settings": js, "jump": {"n": 4, "max": 2000, "detail": jumps}},
        {"settings": js, "jump": {"n": 0, "max": 0, "detail": []}},
        {"settings": js, "jump": {"n": 4, "max": 2000, "detail": jumps}},   # 重发：去重
    ])
    check("按类别给次数与最大位移（重发已去重）",
          "共 4 次" in out and "跟随输出推到底部：2 次，最大位移 2000px" in out
          and "紧跟补页：1 次，最大位移 145px" in out
          and "回到底部 / 跳到某一轮：-" in out and "其它：1 次，最大位移 300px" in out, out)
    check("与当时的开关状态并排，并标明次数为下界",
          "当时开关 合并刷新开 / 翻页降频关 / 切换回填页关 / 滚动诊断开" in out
          and "次数为下界" in out, out)
    out = run_with(lr.print_jump_diag, [
        {"settings": {**js, "scrollDiagOn": False}, "jump": {"n": 0, "max": 0, "detail": []}}])
    check("滚动诊断关闭时提示「紧跟补页」无法识别",
          "紧跟补页」一类无法识别" in out and "本文件内没有记录到画面跳动" in out, out)
    for patch, expect in (({"jumpDiagOn": False}, "画面跳动归因已关闭"),
                          ({"observe": False}, "画面跳动归因已暂停"),
                          ({"dead": True}, "观测器已自禁用，画面跳动归因停止")):
        row = {"settings": dict(js), "dead": patch.get("dead", False)}
        row["settings"].update({k: v for k, v in patch.items() if k != "dead"})
        out = run_with(lr.print_jump_diag, [row])
        check(f"状态 {patch} →「{expect}」", expect in out and "当时开关" not in out, out)
    out = run_with(lr.print_jump_diag, [{"settings": {"observe": True}}])
    check("旧样本明示未记录", "本版本未记录画面跳动归因" in out, out)
    out = run_with(lr.print_jump_diag, [
        {"settings": js, "jump": {"n": 2, "max": 300, "detail": [
            {"t": lt + 1000, "px": 300, "kind": "other"},
            {"t": lt + 1000, "px": 300, "kind": "follow"}]}}])
    check("时间戳相同但内容不同的两条明细各算一次（按整条内容去重）",
          "共 2 次" in out and "跟随输出推到底部：1 次" in out and "其它：1 次" in out, out)

    navs = [{"t": lt + 1000, "moved": 1, "px": 0}, {"t": lt + 2000, "moved": 2, "px": 100},
            {"t": lt + 3000, "moved": 1, "px": None}]
    out = run_with(lr.print_nav_diag, [
        {"settings": js, "nav": {"reorder": 2, "moved": 3, "scrollJump": 2, "maxPx": 100,
                                 "detail": navs[:2]}},
        {"settings": js, "nav": {"reorder": 1, "moved": 1, "scrollJump": 1, "maxPx": 40,
                                 "detail": navs}},
        {"settings": js, "nav": {"reorder": 0, "moved": 0, "scrollJump": 0, "maxPx": 0,
                                 "detail": []}},
    ])
    check("左栏：顺序变化 / 错位条数 / 滚动跳变 / 最大位移（周期计数相加，明细去重）",
          "顺序变化 3 次 / 错位 4 条" in out and "滚动位置跳变 3 次，最大 100px" in out, out)
    check("两者同时发生的次数与中性说明",
          "有 1 次顺序变化同时伴随左栏滚动位置大幅变化" in out
          and "单看采集间隔分不出来" in out, out)
    out = run_with(lr.print_nav_diag, [
        {"settings": js, "nav": {"reorder": 1, "moved": 1, "scrollJump": 0, "maxPx": 0,
                                 "detail": [navs[0]]}}])
    check("只有顺序变化 → 更像重新排序",
          "更像列表在重新排序" in out and "同时伴随" not in out, out)
    out = run_with(lr.print_nav_diag, [
        {"settings": js, "nav": {"reorder": 0, "moved": 0, "scrollJump": 2, "maxPx": 300,
                                 "detail": []}}])
    check("只有滚动位置变化 → 说明分不出来",
          "只有滚动位置变化" in out and "单看采集间隔分不出来" in out, out)
    out = run_with(lr.print_nav_diag, [{"settings": {**js, "jumpDiagOn": False}}])
    check("关 jumpDiagOn 后左栏段明示关闭", "左栏观测已关闭（随「画面跳动归因」开关）" in out, out)
    out = run_with(lr.print_nav_diag, [{"settings": {"observe": True}}])
    check("旧样本左栏段明示未记录", "本版本未记录左栏观测" in out, out)
    out = run_with(lr.print_nav_diag, [{"settings": js, "nav": "bad"}])
    check("nav 形状坏掉时按字段形状异常说明，不说「可能一直没有开启过」",
          "Traceback" not in out and "左栏字段形状异常" in out and "没有开启过" not in out, out)

    print("-- v0.4.6 自动补页：三类聚合、按 t 去重、下界提示 --")
    lo = [{"t": lt + 1000, "ms": 100, "ok": True, "rowsBefore": 60, "rowsAfter": 120,
           "trigger": "scroll"},
          {"t": lt + 2000, "ms": 300, "ok": False, "rowsBefore": 120, "rowsAfter": 180,
           "trigger": "scroll"},
          {"t": lt + 3000, "ms": 50, "ok": True, "rowsBefore": 0, "rowsAfter": 60,
           "trigger": "initial"},
          {"t": lt + 4000, "ms": 70, "ok": True, "rowsBefore": 180, "rowsAfter": 240,
           "trigger": None}]
    ctx = {"sid": "sess_abcdef12", "dom": 5000, "longTasks": 3,
           "laf": {"supported": 1, "count": 2, "max": 180, "detail": []}}
    out = run_with(lr.print_loadolder_agg, [
        {"settings": {"scrollDiagOn": True}, "loadOlderDetail": lo, **ctx},
        {"settings": {"scrollDiagOn": True}, "loadOlderDetail": [], **ctx},
        {"settings": {"scrollDiagOn": True}, "loadOlderDetail": lo, **ctx},   # 重发：去重
    ])
    check("滚动触发：次数 / 加载行数 / 总耗时 / 中位（偶数条取中间两值的平均）/ 最长",
          "滚动触发：2 次  加载 120 行  总耗时 400ms  中位 200ms  最长 300ms" in out, out)
    check("异常次数单列", "其中异常 1 次" in out, out)
    check("并排上下文按样本去重：同一条样本带出多条明细时，长帧 / 长任务只计一次",
          "DOM 峰值 5000  长帧 2 次  长任务 3 次  窗口行数 120–180  会话 sess_abc" in out, out)
    check("初始与非滚动各一行，触发缺失归非滚动",
          "初始：1 次  加载 60 行" in out and "非滚动：1 次" in out, out)
    check("标明本段为下界", "本段为下界" in out, out)
    # 10 条滚动明细挂在同一条样本上：次数是 10，长帧 / 长任务仍是那一条样本的周期值。
    many = [{"t": lt + 1000 + i, "ms": 10, "ok": True, "rowsBefore": i, "rowsAfter": i + 60,
             "trigger": "scroll"} for i in range(10)]
    out = run_with(lr.print_loadolder_agg, [
        {"settings": {"scrollDiagOn": True}, "loadOlderDetail": many, **ctx}])
    check("多条明细共享一条样本时长帧 / 长任务不按明细条数放大",
          "滚动触发：10 次" in out and "长帧 2 次  长任务 3 次" in out, out)
    out = run_with(lr.print_loadolder_agg, [
        {"settings": {"scrollDiagOn": True}, "loadOlderDetail": [
            {"t": lt + 1000, "ms": 50, "ok": True, "trigger": "initial"},
            {"t": lt + 2000, "ok": True, "trigger": "initial"}]}])
    check("明细缺耗时时按已有值求和并写明有几条缺，不把缺的说成 0",
          "初始：2 次  加载 0 行  总耗时 50ms（1 条缺耗时）  中位 50ms" in out, out)
    out = run_with(lr.print_loadolder_agg, [{"settings": {"scrollDiagOn": True},
                                             "loadOlderDetail": []}])
    check("没有明细时显示 -", "自动补页汇总为 -" in out, out)
    out = run_with(lr.print_loadolder_agg, [{"settings": {"scrollDiagOn": False},
                                             "loadOlderDetail": None}])
    check("滚动诊断关闭时明示", "滚动诊断已关闭，无补页明细" in out, out)
    out = run_with(lr.print_loadolder_agg, [{"settings": {"observe": True}}])
    check("旧样本明示未记录", "本版本未记录补页明细（旧样本）" in out, out)
    out = run_with(lr.print_loadolder_agg, [
        {"settings": {"scrollDiagOn": True}, "loadOlderDetail": [7, None, {"t": 1, "trigger": ["x"]}],
         "sessions": "bad", "laf": 5, "dom": "x"}])
    check("明细与上下文字段形状坏掉时不崩", "非滚动：1 次" in out and "Traceback" not in out, out)

    print("-- v0.4.6 节流窗口 --")
    st = {"stormGuardOn": True, "lafDiagOn": True, "observe": True}
    out = run_with(lr.print_storm_diag, [
        {"settings": st, "fix": {"on": True, "applied": True, "eff": 300},
         "storm": {"on": 1, "active": 1, "hits": 1}, "dt": 5, "dom": 4000,
         "laf": {"count": 6}, "loadOlderDetail": [{"t": 1}]},
        {"settings": st, "fix": {"on": True, "applied": True, "eff": 120},
         "storm": {"on": 1, "active": 0, "hits": 1}, "dt": 5,
         "laf": {"count": 1}, "loadOlderDetail": []},
        {"settings": st, "fix": {"on": False, "applied": False, "eff": 120}, "storm": None},
    ])
    check("各窗口档位的样本数与平均长帧（节流未生效的样本不计）",
          "300ms：1 条样本，平均长帧 6.0 次/样本" in out
          and "120ms：1 条样本，平均长帧 1.0 次/样本" in out, out)
    check("风暴期命中次数、占用时长、DOM 与补页并排",
          "单次开启期间最多进入 1 次（计数在关→开 / 暂停时清零，多次开启不累加）" in out
          and "占用约 5 秒（1 条样本 × 采集间隔）" in out
          and "DOM 中位 4000" in out and "带补页明细的样本 1 条" in out, out)
    # 窗口按真实生效值分组，不就近归到 250ms 档；样本没有 dt 时占用时长显示 -。
    out = run_with(lr.print_storm_diag, [
        {"settings": st, "fix": {"on": True, "applied": True, "eff": 260},
         "storm": {"on": 1, "active": 1, "hits": 2}}])
    check("生效窗口 260ms 按 260ms 显示，不四舍五入成 250ms；缺 dt 时占用时长为 -",
          "260ms：1 条样本" in out and "250ms" not in out
          and "占用时长 -（样本没有采集间隔）" in out, out)
    out = run_with(lr.print_storm_diag, [
        {"settings": st, "storm": {"on": 1, "active": 0, "hits": 0}, "fix": {}},
        {"settings": {**st, "stormGuardOn": False}, "storm": None},
    ])
    check("曾开启、现已关闭：给历史统计并说明当前已关闭",
          "当前已关闭" in out and "没有落在风暴期里的样本" in out
          and "开关现已关闭，下一条通知起按原窗口处理" in out, out)
    out = run_with(lr.print_storm_diag, [{"settings": {**st, "stormGuardOn": False},
                                          "storm": None}])
    check("从未开启：提示实验项默认关闭，分段为 -", "实验项，默认关闭" in out and "为 -" in out, out)
    out = run_with(lr.print_storm_diag, [{"settings": {"observe": True}}])
    check("旧样本明示未记录", "本版本未记录节流窗口" in out, out)
    out = run_with(lr.print_storm_diag, [{"settings": st, "storm": "bad", "fix": None, "laf": 3}])
    check("字段形状坏掉时按字段形状异常说明，不说「没有开启过」",
          "Traceback" not in out and "节流窗口字段形状异常" in out and "没有开启过" not in out, out)
    # 面板里「合并刷新」关掉后实验项那一行会禁用，但设置值还在、风暴期照常识别。
    # 这时通知本来就即时送达：不能把「进入 N 次 / 占用 X 秒」写成实验起过作用。
    no_merge = {**st, "throttleOn": False}
    out = run_with(lr.print_storm_diag, [
        {"settings": no_merge, "fix": {"on": False, "applied": False}, "dt": 5, "dom": 4000,
         "storm": {"on": 1, "active": 1, "hits": 3}},
        {"settings": no_merge, "fix": {"on": False, "applied": False}, "dt": 5,
         "storm": {"on": 1, "active": 0, "hits": 3}},
    ])
    check("「合并刷新」关闭时不报风暴期占用，明说这一项当时不起作用",
          "风暴期：1 条样本落在风暴期里，但当时「合并刷新」已关闭，这一项不起作用" in out
          and "占用" not in out and "单次开启期间最多进入 3 次" in out, out)
    out = run_with(lr.print_storm_diag, [
        {"settings": st, "storm": {"on": 1, "active": 1, "hits": 3}, "dt": 5},
        {"settings": no_merge, "storm": {"on": 1, "active": 1, "hits": 3}, "dt": 5},
    ])
    check("一部分样本当时「合并刷新」已关闭：占用只算生效的样本，并写明其余几条",
          "占用约 5 秒（1 条样本 × 采集间隔）" in out
          and "另有 1 条落在风暴期里的样本当时「合并刷新」已关闭，这一项不起作用" in out, out)
    # 样本没带 throttleOn（旧样本）：不说它关闭过，照常统计。
    out = run_with(lr.print_storm_diag, [
        {"settings": {"stormGuardOn": True}, "storm": {"on": 1, "active": 1, "hits": 1}, "dt": 5}])
    check("样本没带「合并刷新」开关时不误报为已关闭",
          "占用约 5 秒（1 条样本 × 采集间隔）" in out and "已关闭，这一项不起作用" not in out, out)

    print("-- v0.4.6 输出状态：可见会话 DOM 增长也算在输出 --")

    def sess(dom, sid="s1"):
        return [{"sid": sid, "visible": True, "dom": dom}]

    growth_rows = [
        {"t": base_t, "frames": 0, "dt": 5, "sessions": sess(100)},
        {"t": base_t + 5000, "frames": 0, "dt": 5, "sessions": sess(150)},     # 增长 → 计入
        {"t": base_t + 10000, "frames": 0, "dt": 5, "sessions": sess(150)},    # 没变
        {"t": base_t + 15000, "frames": 0, "dt": 5, "sessions": sess(300, sid="s2")},  # 换会话
        {"t": base_t + 20000, "frames": 0, "dt": 5, "hidden": True, "sessions": sess(900)},  # 后台
        {"t": base_t + 25000, "frames": 0, "dt": 5, "sessions": sess(950)},    # 上一条是后台：不计
        {"t": base_t + 30000, "frames": 0, "dt": 5, "sessions": sess(1000)},   # 增长 → 计入
    ]
    out = run_main_in({f"{day}.jsonl": growth_rows})
    check("DOM 比上一条可见样本增长的，计入活跃采样；上一条在后台的不计",
          "活跃采样：2 条（可见窗口），其中 2 条按「可见会话 DOM 比上次增长」计入" in out, out)
    check("按 DOM 增长计入的样本不再同时算静止，并写明它们没有投影提交",
          "这 2 条无投影提交，不计入提交率" in out and "静止占比：71%" in out
          and "静止占比：100%" not in out, out)
    # 数值也要对：只有一条样本有投影提交（10 帧 / 5 秒）时 P50 就是 2.0；
    # 把按 DOM 增长计入的两条 0 混进去会变成 1.0。
    out = run_main_in({f"{day}.jsonl": [
        {"t": base_t, "frames": 0, "dt": 5, "sessions": sess(100)},
        {"t": base_t + 5000, "frames": 0, "dt": 5, "sessions": sess(150)},     # 增长 → 计入
        {"t": base_t + 10000, "frames": 0, "dt": 5, "sessions": sess(150)},    # 没变
        {"t": base_t + 15000, "frames": 10, "dt": 5, "sessions": sess(150)},   # 有提交
    ]})
    check("提交率的数值只按有投影提交的样本算（P50=2.0 次/s，不是被 0 拉低的 1.0）",
          "P50=2.0 次/s" in out and "P95=2.0 次/s" in out
          and "这 1 条无投影提交，不计入提交率" in out, out)
    out = run_main_in({f"{day}.jsonl": [
        {"t": base_t, "frames": 0, "dt": 5, "sessions": sess(100)},
        {"t": base_t + 5000, "frames": 0, "dt": 5, "sessions": sess(100)},
    ]})
    check("DOM 没增长时仍然提示没有活跃采样",
          "没有活跃采样" in out and "DOM 比上次增长" not in out, out)
    # 「上一条」指同窗口的上一条样本：中间隔了一条后台样本时，即使比上一条可见样本大也不算。
    out = run_main_in({f"{day}.jsonl": [
        {"t": base_t, "frames": 0, "dt": 5, "sessions": sess(150)},
        {"t": base_t + 5000, "frames": 0, "dt": 5, "hidden": True, "sessions": sess(900)},
        {"t": base_t + 10000, "frames": 0, "dt": 5, "sessions": sess(500)},
    ]})
    check("上一条是后台样本时不拿上一条可见样本作比较",
          "没有活跃采样" in out and "DOM 比上次增长" not in out, out)
    # 分屏：两个可见会话里第二个在增长也算。
    out = run_main_in({f"{day}.jsonl": [
        {"t": base_t, "frames": 0, "dt": 5,
         "sessions": [{"sid": "s1", "visible": True, "dom": 100},
                      {"sid": "s2", "visible": True, "dom": 200}]},
        {"t": base_t + 5000, "frames": 0, "dt": 5,
         "sessions": [{"sid": "s1", "visible": True, "dom": 100},
                      {"sid": "s2", "visible": True, "dom": 300}]},
    ]})
    check("分屏时任一可见会话的 DOM 增长都计入",
          "活跃采样：1 条（可见窗口），其中 1 条按「可见会话 DOM 比上次增长」计入" in out, out)
    # 坏样本：frames 缺失 / 为 null / 是字符串，不能让整份报告崩掉。
    for bad in ({}, {"frames": None}, {"frames": "5"}):
        out = run_main_in({f"{day}.jsonl": [
            {**bad, "t": base_t, "dt": 5, "sessions": sess(100)},
            {**bad, "t": base_t + 5000, "dt": 5, "sessions": sess(150)}]})
        check(f"frames {bad or '缺失'} 的增长样本不崩", "Traceback" not in out
              and "活跃采样：1 条" in out, out[-300:] if "Traceback" in out else "")
    check("日志清单写明多代归档",
          "为轮转归档" in lr.LOG_KINDS[0][1], lr.LOG_KINDS[0][1])

    print("== report_session_diag 结果：", "PASS" if ok else "FAIL", "==")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

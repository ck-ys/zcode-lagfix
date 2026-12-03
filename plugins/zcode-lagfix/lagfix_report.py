#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""zcode-lagfix 观测报告：读 ~/.zcode/zcode-lagfix/observe-*.jsonl，打印画像。

v0.1.2 修订（三轮终审落地）：
- 强制 stdout UTF-8：中文 Windows 的 GBK 控制台下，✅/⚠ 等符号会抛
  UnicodeEncodeError 让整个命令崩溃（实测复现）。同时把符号换成纯 ASCII，
  即使重定向到管道/被别的进程解码也不会炸。
- 帧率改用采样自带 dt（主进程写入真实时间差）。之前固定除以 5.0，在主进程
  被拖慢时会把帧率算错——而那正是最该准的场景。
- 严格区分两个指标：commitP95（投影提交间隔 = 对宿主重渲染负载的度量）
  与 frameP95（rAF 真实帧间隔 = 卡不卡的度量）。旧版把前者叫"帧率"，
  会让人把"提交越频繁"误读成"越流畅"。
- 小样本不报 P95：n<=11 时 P95 索引恒等于最大值，输出毫无统计意义。
- 诊断分三态：未注入 / 已注入但 observer 无响应 / 有数据。
"""

from __future__ import annotations

import datetime
import json
import math
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import patch_install as pi  # noqa: E402


OK = "[OK]"
WARN = "[!]"
BAD = "[x]"
INFO = "[i]"

# v0.4.5：回前台归因的排除窗口。实机 12:16:02 的宿主尖峰出现在回前台后
# 2375ms，2 秒窗口会漏进「稳定浏览器」；默认采集间隔 5 秒，取 3 秒
# 既能覆盖这条样本，也不会把长时间驻留误算成刚回前台。
REFOCUS_CLASSIFY_MS = 3000

# v0.4.6：长帧明细里的「有脚本」门槛（与 LoAF 脚本条目的披露阈值同量级）。
LAF_SCRIPT_MIN_MS = 50
# v0.4.6：自身回调与长帧按时间范围对齐时的容差（两边的时间戳都是回调结束时取的）。
SELF_MATCH_TOLERANCE_MS = 5
# v0.4.6：最新文件有效样本不足这个数时，继续并入上一代归档。
REPORT_MIN_ROWS = 20
# v0.4.6：观测日志与多代归档的文件名（observe-YYYYMMDD.jsonl / .1 / .2 …）。
OBSERVE_FILE_RE = re.compile(r"^observe-(\d{8})\.jsonl(?:\.(\d+))?$")

LOG_KINDS = [
    ("observe-*.jsonl*", "观测样本（每条一个采集周期，间隔可在面板调；.1、.2… 为轮转归档）"),
    ("main.log", "主进程加载器（注入、采集泵、自禁用原因）"),
    ("inject.log", "每窗口注入结果（ok=false 带原因）"),
    ("monitor.log", "值守进程（何时等到 / 为何收不了尾）"),
    ("install.log", "安装器（装/卸动作与退出码）"),
    ("hook-error.log", "SessionStart hook 异常"),
    ("elevated-finalize.log", "管理员权限收尾（tools/finalize_all_admin.py）"),
]


def print_logs() -> None:
    """列出所有日志的路径/大小/最后写入时间——排查永远从这里开始。"""
    d = pi.DATA_DIR
    print(f"[lagfix] 日志目录：{d}")
    rows = []
    for pattern, desc in LOG_KINDS:
        hits = sorted(d.glob(pattern)) if "*" in pattern else (
            [d / pattern] if (d / pattern).exists() else [])
        if not hits:
            rows.append((pattern, "—", "—", desc))
            continue
        size = sum(p.stat().st_size for p in hits)
        newest = max(p.stat().st_mtime for p in hits)
        stamp = time.strftime("%m-%d %H:%M", time.localtime(newest))
        names = pattern if len(hits) == 1 else f"{pattern} ×{len(hits)}"
        rows.append((names, f"{size / 1024:.0f} KB", stamp, desc))
    for name, size, stamp, desc in rows:
        print(f"  {name:22s} {size:>9s}  {stamp:>12s}  {desc}")


def load_lines(path: Path) -> list[dict]:
    rows = []
    try:
        # errors="replace"：日志被强杀/断电截断时会留下半个多字节字符，
        # 严格解码会抛 UnicodeDecodeError（ValueError 子类，不是 OSError）直接崩。
        text = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            row = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue   # 日志被截断/写坏时可能是 null、数组或字符串
        d = row.get("d")
        if isinstance(d, dict):
            rows.append({"win": row.get("win"), "t": row.get("t"), **d})
    return rows


def pct(vals: list, p: float):
    if not vals:
        return None
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, round((len(s) - 1) * p)))
    return s[idx]


def fmt(v, suffix=""):
    return "-" if v is None else f"{v}{suffix}"


def num(v):
    # JSON 允许 NaN/Infinity；它们进入 int() 会直接抛异常，报告不能因此崩掉。
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _monitor_alive() -> int:
    """当前有几个 lagfix 值守进程（-1 = 查询失败，不代表没在跑）。"""
    import subprocess
    try:
        if sys.platform == "win32":
            ps = ('Get-CimInstance Win32_Process -Filter "Name like \'%python%\'" | '
                  'Where-Object { $_.CommandLine -like "*lagfix*install_monitor*" } | '
                  'ForEach-Object { [int]$_.ProcessId }')
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               capture_output=True, text=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                               encoding="utf-8", errors="replace")
            if r.returncode != 0:
                return -1
            return sum(1 for ln in r.stdout.splitlines() if ln.strip().isdigit())
        r = subprocess.run(["pgrep", "-f", "lagfix.*install_monitor"],
                           capture_output=True, text=True, timeout=10)
        return sum(1 for ln in r.stdout.splitlines() if ln.strip().isdigit())
    except Exception:
        return -1


def diagnose() -> None:
    """没有观测数据时，把「卡在哪一步」讲清楚，并区分三种完全不同的故障。"""
    print("== 安装进度诊断 ==")
    injected = None
    asar_path = None
    try:
        asar_path = pi.resolve_target()
        injected = pi.injected_status(asar_path)
        if injected["present"] > 0 and injected["current"]:
            print(f"  {OK} asar 已注入（脚本会在窗口下次加载时运行）")
        elif injected["present"] > 0:
            print(f"  {WARN} asar 有注入行但指向旧目录，下次会话启动会自动修正")
        else:
            print(f"  {BAD} asar 未注入 —— 渲染端脚本还没机会运行")
    except SystemExit as e:
        print(f"  {BAD} 找不到 app.asar：{e}")
    except Exception as e:
        print(f"  {WARN} 读取 asar 失败：{e}")

    if asar_path is not None:
        try:
            tmp = asar_path.parent / pi.TMP_NAME
            sidecar = asar_path.parent / pi.SIDECAR_NAME
            if tmp.exists() and sidecar.exists():
                mb = tmp.stat().st_size // (1024 * 1024)
                print(f"  {INFO} 补丁包已排定（{mb} MB），等 ZCode 完全退出后自动替换")
                # 陈旧包检查：sidecar 记录的源指纹与当前 asar 不一致，说明这个包
                # 是旧版本 asar 打的，替换上去会丢掉期间别人写入的内容。
                try:
                    sc = json.loads(sidecar.read_text("utf-8"))
                    src = sc.get("source")
                    if isinstance(src, list) and len(src) == 4:
                        now_fp = list(pi.fingerprint(asar_path))
                        if now_fp != src:
                            print(f"  {WARN} 该补丁包基于旧版 asar 生成，下次安装会丢弃重建")
                except Exception:
                    pass
            elif injected and injected["present"] == 0:
                print(f"  {INFO} 没有排定的补丁包（安装未跑，或已收尾未生效）")
        except Exception:
            pass

        n = _monitor_alive()
        if n > 0:
            print(f"  {OK} 值守进程在跑（{n} 个），ZCode 全退后会自动收尾")
        elif n == 0:
            print(f"  {WARN} 没有值守进程；下次开新会话 hook 会重新拉起")
        else:
            print(f"  {WARN} 值守进程状态未知（查询失败，不代表没在跑）")

    print()
    if injected and injected["present"] > 0 and injected["current"]:
        print(f"  → 已注入但没有数据，可能是这几种情况之一：")
        print(f"    a) ZCode 是在注入之前启动的 —— 完全退出重开")
        print(f"    b) 还没打开过任何对话 —— 打开一个会话等几秒")
        print(f"    c) observer 找不到锚点已自禁用 —— 看下面「三态诊断」")
    elif injected and injected["present"] == 0:
        print(f"  → 下一步：完全退出 ZCode（含托盘，任务管理器确认没有 ZCode.exe "
              f"和 zcode-runtime-host.exe）再重新打开。")
    print()


def print_scroll_diag(rows: list[dict]) -> None:
    """v0.3.1 滚动/输入诊断：取最后一条带 scroll / input 的样本。

    dead / paused 的廉价样本里这两个字段是 null，会被跳过。
    独立于 active 判断：纯滚动不产生投影提交（frames=0），不能因此不打印。
    v0.4.2：最新设置已关闭时必须明示，不能回退旧样本冒充当前；回退时加后缀。
    """
    newest = rows[-1] if rows else {}
    newest_settings = _settings_of(newest)

    scroll_row = None
    scroll_idx = None
    if newest_settings.get("scrollDiagOn") is not False:
        for idx, r in enumerate(reversed(rows)):
            val = r.get("scroll")
            if isinstance(val, dict):
                scroll_row = val
                scroll_idx = idx
                break
    if newest_settings.get("scrollDiagOn") is False:
        print(f"  {INFO} 滚动诊断已关闭")
    elif scroll_row is not None:
        suffix = "（最近一次有效样本）" if scroll_idx else ""
        print(f"  滚动诊断：窗口内帧 P95={fmt(scroll_row.get('p95'), 'ms')}"
              f"  最长={fmt(scroll_row.get('max'), 'ms')}"
              f"  滚动帧={fmt(scroll_row.get('frames'))}"
              f"  时间线事件={fmt(scroll_row.get('events'))}"
              f"（会话区非时间线事件={fmt(scroll_row.get('anyEvents'))}）{suffix}")
        print(f"    loadOlder：累计 {fmt(scroll_row.get('loadOlderCalls'))} 次"
              f"  窗口内 P95={fmt(scroll_row.get('loadOlderP95'), 'ms')}"
              f"  窗口内最长={fmt(scroll_row.get('loadOlderMax'), 'ms')}"
              f"  失败={fmt(scroll_row.get('loadOlderErrors'))}")
        print(f"    挂载 turn={fmt(scroll_row.get('mountedTurns'))}"
              f"  DOM 峰值={fmt(scroll_row.get('domPeak'))}"
              f"  长动画帧={fmt(scroll_row.get('lafCount'))}"
              f"（最长 {fmt(scroll_row.get('lafMax'), 'ms')}）")
        if scroll_row.get("mismatch"):
            print(f"  {WARN} 有人在滚但没命中时间线选择器（mismatch=true），"
                  f"先确认宿主 DOM 是否改版")
    else:
        print(f"  {INFO} 无滚动诊断数据（旧样本，或滚动诊断已关闭）")

    input_row = None
    input_idx = None
    if newest_settings.get("inputLagOn") is not False:
        for idx, r in enumerate(reversed(rows)):
            val = r.get("input")
            if isinstance(val, dict):
                input_row = val
                input_idx = idx
                break
    if newest_settings.get("inputLagOn") is False:
        print(f"  {INFO} 输入延迟观测已关闭")
    elif input_row is not None:
        suffix = "（最近一次有效样本）" if input_idx else ""
        print(f"  输入延迟：按键→下一帧 P95={fmt(input_row.get('p95'), 'ms')}"
              f"  最长={fmt(input_row.get('max'), 'ms')}"
              f"  样本={fmt(input_row.get('samples'))}{suffix}")
    else:
        print(f"  {INFO} 无输入延迟数据（旧样本，或输入观测已关闭）")


def _fmt_ts(ms) -> str:
    # 0/缺失是「没有时间戳」，不能显示成 1970 年的 08:00:00。
    if not num(ms) or ms <= 0:
        return "-"
    try:
        return time.strftime("%H:%M:%S", time.localtime(ms / 1000))
    except Exception:
        return "-"


def _fmt_ts_full(ms) -> str:
    """v0.4.2：带日期的安全时间戳；结构合法但越界的值（如 1e300）返回 -。"""
    if not num(ms) or not (946684800000 <= ms <= 4102444800000):   # 2000–2100
        return "-"
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(ms / 1000))
    except Exception:
        return "-"


def _settings_of(row: dict) -> dict:
    st = row.get("settings")
    return st if isinstance(st, dict) else {}


def _laf_script_label(script: dict) -> str:
    """脚本条目的展示名：文件名优先，其次调用点。

    Electron 里宿主脚本的 PerformanceScriptTiming.sourceURL 实测常为空
    （2026-11-11 实机 449 条全空），此时 invoker（如 TimerHandler:setTimeout）
    才是唯一可用的归类信息，不能一律塌成 "?"。
    """
    return str(script.get("src") or script.get("invoker") or "?")[:24]


def _laf_src_label(src) -> str:
    """v0.3.5：长帧来源分类的中文展示名。"""
    return {
        "flush": "节流补发",
        "notify": "通知到达",
        "scroll": "滚动",
        "other": "其它",
    }.get(str(src or ""), "未标注")


def print_session_diag(rows: list[dict]) -> None:
    """v0.3.2 多会话归因 + loadOlder 明细。

    - sessions 取最近一条数组；暂停/dead 的 null 样本向前回退到最近一次有效数据。
    - loadOlderDetail 只在变化时携带完整数组，未变化样本是 []；向前找最近一次非空。
    - 开关关闭时不把旧数据当当前数据，明确打印“已关闭”。
    - 旧样本没有字段时给提示，不把「没采到」说成「没有会话」。
    """
    srow = None
    s_older = False
    s_disabled = False
    for idx, r in enumerate(reversed(rows)):
        val = r.get("sessions")
        if isinstance(val, list):
            srow = val
            s_older = idx > 0
            break
        if val is None and _settings_of(r).get("sessionDiagOn") is False:
            s_disabled = True
            break

    if srow is not None:
        entries = [x for x in srow if isinstance(x, dict)]
        suffix = "（最近一次有效样本）" if s_older else ""
        print(f"  多会话归因：{len(entries)} 个会话桶{suffix}"
              + ("（已达上限 5 个，更久未活跃的会被淘汰）" if len(entries) >= 5 else ""))
        for s in entries[:5]:
            sid = str(s.get("sid") or "")[:8] or "(空)"
            vis = "可见" if s.get("visible") else "隐藏"
            print(f"    {sid:8s} {vis}  提交 {fmt(s.get('frames'))} 次"
                  f" / {fmt(s.get('commitRate'), ' 次/s')}"
                  f"  DOM {fmt(s.get('dom'))}"
                  f"  挂载 turn {fmt(s.get('mountedTurns'))}"
                  f"  滚动 P95 {fmt(s.get('scrollP95'), 'ms')}"
                  f"  最近活跃 {_fmt_ts(s.get('lastActive'))}")
    elif s_disabled:
        print(f"  {INFO} 多会话归因已关闭")
    else:
        print(f"  {INFO} 无多会话归因数据（旧样本，或多会话归因已关闭）")

    # v0.4.2：补页明细带代际；跨代际停止回退，避免把上一轮/上一个 store 的
    # 明细贴到当前轮。旧样本没有 loadOlderEpoch 时沿用原有回退逻辑。
    newest_epoch = None
    for r in reversed(rows):
        sc = r.get("scroll")
        if isinstance(sc, dict) and "loadOlderEpoch" in sc:
            newest_epoch = sc.get("loadOlderEpoch")
            break

    drow = None
    d_older = False
    d_seen = False
    d_disabled = False
    for idx, r in enumerate(reversed(rows)):
        sc = r.get("scroll")
        epoch = sc.get("loadOlderEpoch") if isinstance(sc, dict) else None
        if newest_epoch is not None and epoch is not None and epoch != newest_epoch:
            break
        val = r.get("loadOlderDetail")
        if isinstance(val, list):
            d_seen = True
            if val:
                drow = val
                d_older = idx > 0
                break
        elif val is None and _settings_of(r).get("scrollDiagOn") is False:
            d_disabled = True
            break

    if drow is not None:
        details = [d for d in drow if isinstance(d, dict)][-10:]
        suffix = "（最近一次有效样本）" if d_older else ""
        if details:
            print(f"  补页明细：最近 {len(details)} 次{suffix}")
            for d in details:
                ok = bool(d.get("ok"))
                rb, ra = d.get("rowsBefore"), d.get("rowsAfter")
                same = num(rb) and num(ra) and rb == ra
                trig = str(d.get("trigger") or "unknown")
                if trig not in ("scroll", "initial", "unknown"):
                    trig = "unknown"
                print(f"    {_fmt_ts(d.get('t'))}  {fmt(d.get('ms'), 'ms'):>8s}"
                      f"  {'正常' if ok else '异常'}"
                      f"  行 {fmt(rb)}→{fmt(ra)}"
                      f"  触发 {trig}"
                      + ("  （无变化）" if same else ""))
            slow = max(details, key=lambda x: x.get("ms") if num(x.get("ms")) else -1)
            slow_trig = str(slow.get("trigger") or "unknown")
            if slow_trig not in ("scroll", "initial", "unknown"):
                slow_trig = "unknown"
            print(f"    Top 慢补页：{fmt(slow.get('ms'), 'ms')}"
                  f"（{slow_trig}，"
                  f"行 {fmt(slow.get('rowsBefore'))}→{fmt(slow.get('rowsAfter'))}）")
            counts = {"scroll": 0, "initial": 0, "unknown": 0}
            for d in details:
                k = str(d.get("trigger") or "unknown")
                counts[k if k in counts else "unknown"] += 1
            parts = [f"{k} {counts[k]}" for k in ("scroll", "initial", "unknown") if counts[k]]
            print("    触发来源：" + " / ".join(parts))
            print("    注：正常仅表示 promise 结算无异常；宿主内部失败可能被吞掉，"
                  "行数无变化也可能是 no-op。")
        else:
            print(f"  {INFO} 本文件内未记录到补页明细（可能尚未调用 loadOlder，或明细在上一个日志文件）")
    elif d_seen:
        print(f"  {INFO} 本文件内未记录到补页明细（可能尚未调用 loadOlder，或明细在上一个日志文件）")
    elif d_disabled:
        print(f"  {INFO} 滚动诊断已关闭，无补页明细")
    else:
        print(f"  {INFO} 无补页明细（旧样本，或滚动诊断已关闭）")


def print_pane_diag(rows: list[dict]) -> None:
    """v0.3.3 侧栏开合 + 回前台归因。

    - pane/refocus 取最近一条 dict；暂停/dead 的 null 向前回退。
    - paneDiagOn=false 时明确打印“已关闭”，不拿旧数据冒充当前。
    - 旧样本没有字段时只提示，不报错。
    """
    prow = None
    p_older = False
    p_disabled = False
    for idx, r in enumerate(reversed(rows)):
        val = r.get("pane")
        if isinstance(val, dict):
            prow = val
            p_older = idx > 0
            break
        if val is None and _settings_of(r).get("paneDiagOn") is False:
            p_disabled = True
            break

    if prow is not None:
        suffix = "（最近一次有效样本）" if p_older else ""
        detected = prow.get("detected") is True
        if detected:
            print(f"  侧栏开合：detected=true  open={str(bool(prow.get('open'))).lower()}"
                  f"  宽度={fmt(prow.get('panelPx'), 'px')}"
                  f"  开合 {fmt(prow.get('switches'))} 次"
                  f"  保护命中 {fmt(prow.get('guardHits'))} 次{suffix}")
            print(f"    最近一次开合：帧 P95={fmt(prow.get('switchP95'), 'ms')}"
                  f"  最长={fmt(prow.get('switchMax'), 'ms')}")
        else:
            print(f"  {WARN} 侧栏标记缺失（detected=false）：宿主改版或当前布局无桌面侧栏，"
                  f"本段无法归因{suffix}")

        # open/closed 分组的帧 P95、长任务、DOM 中位数。
        # 用所有可见、未丢锚点的样本：面板常开但没提交（frames=0）正是要看的场景。
        groups = {True: {"p50": [], "frame": [], "lt": [], "dom": []},
                  False: {"p50": [], "frame": [], "lt": [], "dom": []}}
        for r in rows:
            p = r.get("pane")
            if not isinstance(p, dict) or p.get("detected") is not True:
                continue
            if r.get("hidden") or r.get("miss"):
                continue
            key = bool(p.get("open"))
            if num(r.get("frameP50")):
                groups[key]["p50"].append(r["frameP50"])
            if num(r.get("frameP95")):
                groups[key]["frame"].append(r["frameP95"])
            if num(r.get("longTasks")):
                groups[key]["lt"].append(r["longTasks"])
            if num(r.get("dom")):
                groups[key]["dom"].append(r["dom"])
        for key, label in ((True, "open"), (False, "closed")):
            g = groups[key]
            n = max(len(g["frame"]), len(g["lt"]), len(g["dom"]), len(g["p50"]))
            if n <= 0:
                print(f"    {label}：本文件内没有可用样本")
                continue
            p50 = round(pct(g["p50"], 0.5), 1) if g["p50"] else None
            print(f"    {label} 样本 {n} 条：帧 P95 中位 "
                  f"{fmt(round(pct(g['frame'], 0.5), 1) if g['frame'] else None, 'ms')}"
                  f" / 长任务中位 {fmt(pct(g['lt'], 0.5))}"
                  f" / DOM 中位 {fmt(pct(g['dom'], 0.5))}"
                  f"；P50 中位 {fmt(p50, 'ms')}")
    elif p_disabled:
        print(f"  {INFO} 侧栏 + 回前台归因已关闭")
    else:
        print(f"  {INFO} 无侧栏 + 回前台归因数据（旧样本，或开关已关闭）")

    rrow = None
    r_older = False
    r_disabled = False
    for idx, r in enumerate(reversed(rows)):
        val = r.get("refocus")
        if isinstance(val, dict):
            rrow = val
            r_older = idx > 0
            break
        if val is None and _settings_of(r).get("paneDiagOn") is False:
            r_disabled = True
            break

    if rrow is not None:
        suffix = "（最近一次有效样本）" if r_older else ""
        if rrow.get("hiddenMs") is None and rrow.get("sinceVisibleMs") is None:
            print(f"  {INFO} 本文件内未记录到回前台样本{suffix}")
        else:
            print(f"  回前台：上次后台 {fmt(rrow.get('hiddenMs'), 'ms')}"
                  f"  回前台已 {fmt(rrow.get('sinceVisibleMs'), 'ms')}"
                  f"  帧 P95={fmt(rrow.get('p95'), 'ms')}"
                  f"  最长={fmt(rrow.get('max'), 'ms')}"
                  f"  合并补发 {fmt(rrow.get('flushes'))} 个"
                  f"  保护命中 {fmt(rrow.get('guardHits'))} 次{suffix}")
        buckets = {"<1s": 0, "1–10s": 0, "10–60s": 0, ">60s": 0}
        # hiddenMs 是“最近一次”的持久字段，回前台后每个采集样本都会重复携带。
        # 只在 sinceVisibleMs 回退（新一次回前台）或 hiddenMs 变化时计一次事件，
        # 否则一次 8 秒的 Alt-Tab 会被每个 5 秒样本重复计数几十次。
        prev_since = None
        prev_hidden = None
        for r in rows:
            if r.get("hidden") or r.get("miss"):
                continue
            rf = r.get("refocus")
            if not isinstance(rf, dict) or not num(rf.get("hiddenMs")):
                continue
            since = rf.get("sinceVisibleMs")
            if not num(since):
                continue
            ms = rf["hiddenMs"]
            fresh = (prev_since is None or since < prev_since or ms != prev_hidden)
            prev_since = since
            prev_hidden = ms
            if not fresh:
                continue
            if ms < 1000:
                buckets["<1s"] += 1
            elif ms < 10000:
                buckets["1–10s"] += 1
            elif ms < 60000:
                buckets["10–60s"] += 1
            else:
                buckets[">60s"] += 1
        if any(buckets.values()):
            print("    后台时长分布（按回前台次数）："
                  + " / ".join(f"{k} {v}" for k, v in buckets.items()))
    elif r_disabled:
        print(f"  {INFO} 回前台归因已关闭")
    else:
        print(f"  {INFO} 无回前台数据（旧样本，或开关已关闭）")


def print_browser_diag(rows: list[dict]) -> None:
    """v0.4.5 浏览器面板与回前台归因（只读）。

    focus/webview 是 v0.4.5 新增样本字段：focus=document.hasFocus()，
    webview=当前选中的内置浏览器 tab 里是否有 <webview> guest。这里只分组统计，
    不读页面内容，也不把 webview=1 直接说成“浏览器页面卡”。

    注意：LoAF 由宿主 renderer 的 PerformanceObserver 采集，看不到 guest 内部
    主线程；所以 laf.max 只能说明宿主主线程有长帧，不能证明是 guest 页面内部。

    - 稳定浏览器：webview=1 + paneOpen=true + focus=true，且不在回前台排除窗口；
      切换后 30 秒内的候选样本也会排除（有切换记录时）。
    - 回前台窗口：focus=true 且 refocus.sinceVisibleMs 在 0–3000ms，不限浏览器。
    - 无焦点：focus=false 且可见；不计入浏览器结论。检测到 guest 但文档无焦点
      的样本单独提示，可能是 guest 抢焦点或窗口失焦。
    - 旧样本没有 webview 字段时明示，不回退成 0。
    - paneDiagOn 按每条样本自己的设置判断，最新样本关闭归因不会否定历史有效样本。
    """
    if not rows:
        print(f"  {INFO} 无浏览器面板数据（空日志）")
        return

    newest = rows[-1]
    latest = None
    latest_older = False
    saw_field = False
    saw_null = False
    for idx, r in enumerate(reversed(rows)):
        if "webview" not in r:
            continue
        saw_field = True
        if r.get("webview") is not None:
            latest = r
            latest_older = idx > 0
            break
        saw_null = True

    if not saw_field:
        print(f"  {INFO} 本版本未记录浏览器标记（v0.4.5 前的旧样本）")
        return
    if latest is None:
        # 有字段但全是 null：最近样本暂停/自禁用/查询异常，别拿旧数据冒充当前。
        print(f"  {INFO} 浏览器标记不可用"
              + ("（最近样本为暂停/自禁用/查询异常）" if saw_null else ""))
        return

    def settings_of(r: dict) -> dict:
        st = r.get("settings")
        return st if isinstance(st, dict) else {}

    def row_pane_off(r: dict) -> bool:
        # v0.4.5 终审 P1：paneDiagOn 是逐样本设置。最新样本关闭归因，
        # 不能否定更早那条样本自己记录的 paneOpen/refocus。
        return settings_of(r).get("paneDiagOn") is False

    newest_settings = settings_of(newest)
    pane_diag_on = newest_settings.get("paneDiagOn")
    if pane_diag_on is None:
        pane_diag_on = settings_of(latest).get("paneDiagOn")

    scoped = [r for r in rows
              if "webview" in r and r.get("webview") in (0, 1)
              and not r.get("hidden") and not r.get("miss")]

    # 切换归因的 t 是 Date.now() 毫秒；样本 t 同域。旧样本/关闭切换归因时
    # 没有可用切换时间，报告要明说无法排除切换后尖峰，不能默认干净。
    # 按 win 分桶：多窗口汇总时，win-a 的切换不能把 win-b 的干净样本排除掉。
    switch_times: dict[object, list[float]] = {}
    for r in rows:
        sw = r.get("switch")
        items = sw.get("items") if isinstance(sw, dict) else None
        if not isinstance(items, list):
            continue
        for it in items:
            if isinstance(it, dict) and num(it.get("t")):
                switch_times.setdefault(r.get("win"), []).append(it["t"])

    def near_switch(r: dict, win_ms: int = 30000) -> bool:
        t = r.get("t")
        if not num(t):
            return False
        return any(0 <= t - st <= win_ms
                   for st in switch_times.get(r.get("win"), ()))

    def bucket() -> dict:
        return {"n": 0, "p50": [], "p95": [], "lt": [], "laf": []}

    def add(b: dict, r: dict) -> None:
        b["n"] += 1
        if num(r.get("frameP50")):
            b["p50"].append(r["frameP50"])
        if num(r.get("frameP95")):
            b["p95"].append(r["frameP95"])
        if num(r.get("longTasks")):
            b["lt"].append(r["longTasks"])
        laf = r.get("laf")
        if isinstance(laf, dict) and num(laf.get("max")):
            b["laf"].append(laf["max"])

    stable = bucket()
    refocus = bucket()
    unfocused = bucket()
    no_guest = 0
    guest_no_pane = 0
    pane_unknown = 0
    focus_unknown = 0
    browser_unfocused = 0
    stable_switch_excluded = 0
    refocus_unknown = 0
    saw_guest = False
    saw_guest_any = any(r.get("webview") == 1 for r in rows)
    for r in scoped:
        wv = r.get("webview")
        focus = r.get("focus")
        pane_open = r.get("paneOpen")
        rf = r.get("refocus")
        since = rf.get("sinceVisibleMs") if isinstance(rf, dict) else None
        in_refocus = isinstance(rf, dict) and num(since) and 0 <= since <= REFOCUS_CLASSIFY_MS
        pane_off = row_pane_off(r)

        if wv == 1:
            saw_guest = True
        # 稳定组必须确认 sinceVisibleMs 是数字且已超过排除窗口；null 表示
        # 启动/刚开归因/探针漏记，窗口不可判断，不能当成“不在回前台”。
        if (wv == 1 and pane_open is True and focus is True and not pane_off):
            if not num(since):
                refocus_unknown += 1
            elif since > REFOCUS_CLASSIFY_MS:
                if near_switch(r):
                    stable_switch_excluded += 1
                else:
                    add(stable, r)
        if focus is True and in_refocus and not pane_off:
            add(refocus, r)
        if focus is False:
            add(unfocused, r)
        if wv == 0 and pane_open is True and not pane_off:
            no_guest += 1
        if wv == 1 and pane_open is False and not pane_off:
            guest_no_pane += 1
        if wv == 1 and pane_open is None and not pane_off:
            pane_unknown += 1
        if wv == 1 and focus is None:
            focus_unknown += 1
        if wv == 1 and pane_open is True and focus is False and not pane_off:
            browser_unfocused += 1

    print("  浏览器面板归因（只读）：焦点/选中的浏览器 guest 标记")
    wins = []
    for r in scoped:
        w = r.get("win")
        if w is not None and w not in wins:
            wins.append(w)
    scope_bits = [f"{len(scoped)} 条可见有效样本"]
    if wins:
        shown = ", ".join(str(w) for w in wins[:5])
        more = f" 等 {len(wins)} 个" if len(wins) > 5 else ""
        scope_bits.append(f"窗口 {shown}{more}")
    if len(wins) > 1:
        scope_bits.append("跨窗口汇总，中位数可能混合窗口")
    print("    统计范围：" + "；".join(scope_bits))
    if latest_older:
        print(f"    {INFO} 最新样本为暂停/自禁用/查询异常；以下为历史有效样本汇总，不代表当前瞬间。")

    def host_pair(b: dict) -> str:
        p50 = round(pct(b["p50"], 0.5), 1) if b["p50"] else None
        p95 = round(pct(b["p95"], 0.5), 1) if b["p95"] else None
        return f"宿主帧 P50/P95 中位 {fmt(p50, 'ms')} / {fmt(p95, 'ms')}"

    def frame_line(label: str, b: dict, include_laf: bool = True) -> str:
        lt_med = pct(b["lt"], 0.5) if b["lt"] else None
        lt_max = max(b["lt"]) if b["lt"] else None
        laf_max = max(b["laf"]) if b["laf"] else None
        parts = [f"{b['n']} 条样本", host_pair(b),
                 f"长任务中位 {fmt(lt_med)} / 最多 {fmt(lt_max)}"]
        # 宿主 LoAF 是 renderer 自身的 PerformanceObserver，不能标成 guest 页面帧。
        if include_laf and laf_max is not None:
            parts.append(f"宿主 LoAF 最长帧 {fmt(laf_max, 'ms')}")
        return f"    {label}：" + "；".join(parts)

    if stable["n"]:
        print(frame_line("稳定浏览器", stable))
        if pane_diag_on is False:
            print(f"    {INFO} 最新样本的侧栏/回前台归因已关闭；"
                  f"以上稳定样本来自更早的有效样本。")
        if refocus_unknown:
            print(f"    {INFO} 另有 {refocus_unknown} 条检测到选中的浏览器 guest，"
                  f"但 refocus.sinceVisibleMs 缺失，回前台窗口不可判断，不进入稳定组。")
        if switch_times:
            if stable_switch_excluded:
                print(f"    {INFO} 已排除同窗口切换后 30 秒内的 "
                      f"{stable_switch_excluded} 条候选样本。")
        else:
            print(f"    {INFO} 未记录到切换时间（切换归因关闭或本文件无切换），"
                  f"稳定组无法排除切换后尖峰。")
        print(f"    {INFO} 帧 P50/P95 为最近 30 秒窗口，宿主 LoAF 为本采集周期值；"
              f"稳定组只按采样时刻排除回前台 "
              f"{REFOCUS_CLASSIFY_MS // 1000} 秒窗口，"
              f"窗口内仍可能含更早的回前台/加载尖峰。")
        p95 = round(pct(stable["p95"], 0.5), 1) if stable["p95"] else None
        laf_max = max(stable["laf"]) if stable["laf"] else None
        if num(p95) and num(laf_max):
            if p95 <= 16 and laf_max >= 100:
                print(f"    {INFO} 宿主 UI 帧平滑，但宿主主线程仍有 ≥100ms 长帧；"
                      f"来源未分（guest 合成/宿主定时器/样式），不能据此认定是 guest 页面内部。")
            elif p95 > 50 and laf_max >= 100:
                print(f"    {INFO} 宿主也被拖慢，需继续分回前台/切换/浏览器面板；"
                      f"本段不归因到 guest。")
        if stable["n"] < 3:
            print(f"    {INFO} 样本少于 3 条，结论仅供参考。")
    else:
        if pane_diag_on is False:
            print(f"    {INFO} 最新样本的侧栏/回前台归因已关闭；"
                  f"没有可用的历史稳定浏览器样本。")
        elif focus_unknown:
            print(f"    {INFO} 检测到选中的浏览器 guest，但焦点标记不可用："
                  f"{focus_unknown} 条；不进入稳定浏览器组。")
            if refocus_unknown:
                print(f"    {INFO} 另有 {refocus_unknown} 条检测到选中的浏览器 guest，"
                      f"但 refocus.sinceVisibleMs 缺失，回前台窗口不可判断，"
                      f"也不进入稳定组。")
        elif refocus_unknown:
            print(f"    {INFO} 检测到选中的浏览器 guest，但 refocus.sinceVisibleMs "
                  f"缺失：{refocus_unknown} 条；回前台窗口不可判断，"
                  f"不进入稳定浏览器组。")
        elif stable_switch_excluded:
            print(f"    {WARN} 稳定浏览器：候选样本都在同窗口切换后 30 秒内，"
                  f"已排除 {stable_switch_excluded} 条；请等切换后 30 秒再看。")
        elif saw_guest:
            print(f"    {WARN} 稳定浏览器：没有可用样本"
                  f"（需要侧栏打开、有焦点，且不在回前台 "
                  f"{REFOCUS_CLASSIFY_MS // 1000} 秒窗口）")
        elif saw_guest_any:
            print(f"    {INFO} 稳定浏览器：没有可见样本"
                  f"（只在隐藏/丢锚点样本中检测到选中的浏览器 guest）")
        else:
            print(f"    {INFO} 稳定浏览器：没有可用样本"
                  f"（可见样本中没有检测到选中的浏览器 guest；"
                  f"预览/终端等普通面板也会如此）")

    if refocus["n"]:
        print(frame_line(f"回前台 {REFOCUS_CLASSIFY_MS // 1000} 秒（不限浏览器）",
                         refocus, include_laf=False))
    elif pane_diag_on is False:
        print(f"    {INFO} 最新样本的侧栏/回前台归因已关闭，回前台窗口不可判断。")
    elif refocus_unknown:
        print(f"    {INFO} 部分样本的 refocus.sinceVisibleMs 缺失，"
              f"回前台窗口不可判断。")
    else:
        print(f"    {INFO} 本文件没有样本落在回前台 "
              f"{REFOCUS_CLASSIFY_MS // 1000} 秒窗口内。")
    if unfocused["n"]:
        print(f"    无焦点：{unfocused['n']} 条样本；{host_pair(unfocused)}；"
              f"不计入浏览器性能结论")
    if browser_unfocused:
        print(f"    {INFO} 其中 {browser_unfocused} 条检测到选中的浏览器 guest "
              f"但文档无焦点；可能 guest 抢焦点或窗口失焦，不计入稳定组。")
    if no_guest:
        if saw_guest_any:
            print(f"    {INFO} 侧栏打开但没有选中的浏览器 guest：{no_guest} 条样本；"
                  f"本文件其他样本曾检测到 guest，可能已关闭或切到其他面板。")
        else:
            print(f"    {INFO} 侧栏打开但没有选中的浏览器 guest：{no_guest} 条样本；"
                  f"预览/终端等普通面板也会如此，不能据此说“没有卡顿”。")
    if guest_no_pane:
        print(f"    {INFO} 检测到选中的浏览器 guest，但侧栏标记为关闭：{guest_no_pane} 条样本")
    if pane_unknown:
        print(f"    {INFO} 检测到选中的浏览器 guest，但侧栏是否打开未知：{pane_unknown} 条样本")


def print_laf_diag(rows: list[dict]) -> None:
    """v0.3.4 卡顿来源定位（LoAF 归因）+ v0.3.5 上下文分类 + v0.3.6 补页批量计数。

    - laf 取最近一条 dict；detail 为 [] 时向前找最近一次非空（与 loadOlderDetail 同约定）。
    - supported=0 明确提示浏览器不支持，不把「不支持」说成「没有卡顿」。
    - pace 是缓解项计数：开关关闭时打印「已关闭」，开启时打印参数与累计放行/跳过。
    - 旧样本没有字段时只提示，不报错。
    """
    # v0.3.4 终审 P1-3：状态判定只看**最新样本**，不能用反向扫描的结果决定
    # 「已关闭」——先关闭过、后来重开但处于暂停/自禁用的日志，扫描会命中更老的
    # 关闭样本，把「暂停」误报成「已关闭」，还 break 掉更早的有效明细。
    newest = rows[-1] if rows else {}
    newest_settings = _settings_of(newest)

    # v0.3.5 三审 P1：count/max/ctx/关闭状态必须取**最新一条 laf**，
    # 不能拿「最近一次有明细的旧样本」冒充本周期；明细表再单独向前回退。
    newest_laf = None
    newest_laf_idx = None
    for idx, r in enumerate(reversed(rows)):
        val = r.get("laf")
        if isinstance(val, dict):
            newest_laf = val
            newest_laf_idx = idx
            break
        if val is None and _settings_of(r).get("lafDiagOn") is False:
            break        # 遇到关闭样本就停止回退，不把关闭前的数据当当前数据

    # v0.4.2：明细代际和最新 laf 不一致时停止回退，避免把上一轮重置前的
    # 明细贴到当前轮。旧样本没有 epoch 时沿用原有逻辑。
    newest_epoch = newest_laf.get("epoch") if isinstance(newest_laf, dict) else None
    detail_row = None
    detail_idx = None
    for idx, r in enumerate(reversed(rows)):
        val = r.get("laf")
        if isinstance(val, dict):
            if (newest_epoch is not None and val.get("epoch") is not None
                    and val.get("epoch") != newest_epoch):
                break
            if val.get("detail"):
                detail_row = val
                detail_idx = idx
                break
        elif val is None and _settings_of(r).get("lafDiagOn") is False:
            break

    if newest_laf is not None:
        supported = newest_laf.get("supported")
        if supported == 0:
            print(f"  {INFO} 当前浏览器不支持 long-animation-frame，无法做卡顿来源定位")
        else:
            current_older = bool(newest_laf_idx)
            suffix = "（最近一次有效样本）" if current_older else ""
            print(f"  卡顿来源定位：本周期长帧 {fmt(newest_laf.get('count'))} 次"
                  f"，最长 {fmt(newest_laf.get('max'), 'ms')}{suffix}")
            # v0.3.5：P0 上下文（面板状态 + 来源分布）。旧样本没有这些字段，
            # 只提示、不把「没记录」说成「没有卡顿」。
            pane_open = newest.get("paneOpen")
            if isinstance(pane_open, bool):
                quiet = newest.get("panelQuiet") == 1
                print(f"    当前面板：{'打开' if pane_open else '收起'}"
                      + ("（面板期进一步合并已生效）" if quiet else ""))
            ctx = newest_laf.get("ctx")
            ctx_enabled_now = newest_settings.get("lafCtxOn") is not False
            if not ctx_enabled_now:
                print(f"    {INFO} 长帧来源细分已关闭")
            elif isinstance(ctx, dict):
                vals = {k: int(ctx.get(k) or 0) for k in
                        ("flush", "notify", "scroll", "other")
                        if num(ctx.get(k)) and ctx.get(k) >= 0}
                total = sum(vals.values())
                label = "最近一次有效样本的长帧来源" if current_older else "本周期长帧来源"
                if total:
                    print(f"    {label}："
                          + " / ".join(f"{_laf_src_label(k)} {vals.get(k, 0)}"
                                       for k in ("flush", "notify", "scroll", "other"))
                          + f"（共 {total} 次）")
                else:
                    print(f"    {INFO} 本周期还没有 ≥100ms 的长帧，来源分布为空")
            elif "ctx" not in newest_laf:
                print(f"    {INFO} 本版本未记录长帧来源细分（旧样本）")
            if (num(newest_laf.get("count")) and newest_laf.get("count") == 0
                    and detail_row is not None):
                print(f"    {INFO} 计数为 0 但已有明细：旧样本只开了卡顿归因、未开滚动诊断"
                      f"（v0.3.4 起两者共用计数，新样本不会再出现）")
            raw_detail = detail_row.get("detail") if isinstance(detail_row, dict) else None
            details = [d for d in (raw_detail if isinstance(raw_detail, list) else [])
                       if isinstance(d, dict)][-10:]
            if details:
                head = f"    最近 {len(details)} 次 ≥100ms 长帧"
                if detail_idx and detail_idx > 0:
                    head += "（最近一次有效明细，可能不是本周期）"
                print(head + "：")
                for d in details:
                    raw_scripts = d.get("scripts")
                    scripts = [s for s in (raw_scripts if isinstance(raw_scripts, list) else [])
                               if isinstance(s, dict)]
                    top = " / ".join(
                        f"{_laf_script_label(s)} {fmt(s.get('ms'), 'ms')}"
                        for s in scripts[:3]) or "（无脚本归属）"
                    style = d.get("styleMs")
                    style_note = f"，其中强制布局 {style}ms" if num(style) and style > 0 else ""
                    # v0.3.5：来源分类与四个时间差；老样本/已关闭时整段省略。
                    src_note = ""
                    if ctx_enabled_now and d.get("src") is not None:
                        bits = []
                        for key, label in (("sinceFlush", "补发"), ("sinceNotify", "通知"),
                                           ("sinceScroll", "滚动"), ("sinceCommit", "提交")):
                            if num(d.get(key)):
                                bits.append(f"距{label} {int(d[key])}ms")
                        src_note = f"｜来源={_laf_src_label(d.get('src'))}"
                        if bits:
                            src_note += "（" + "，".join(bits) + "）"
                        if (d.get("src") == "other" and num(d.get("sinceCommit"))
                                and d.get("sinceCommit") <= 50):
                            src_note += "（紧跟宿主提交）"
                    print(f"      {_fmt_ts(d.get('t'))}  {fmt(d.get('ms'), 'ms'):>8s}{style_note}"
                          f"  ← {top}{src_note}")
                agg: dict = {}
                for d in details:
                    raw_sc = d.get("scripts")
                    for s in (raw_sc if isinstance(raw_sc, list) else []):
                        if isinstance(s, dict) and num(s.get("ms")):
                            key = _laf_script_label(s)
                            agg[key] = agg.get(key, 0) + int(s.get("ms"))
                if agg:
                    tops = sorted(agg.items(), key=lambda kv: kv[1], reverse=True)[:3]
                    print("    窗口内脚本耗时聚合："
                          + " / ".join(f"{k} {v}ms" for k, v in tops))
            else:
                print(f"    {INFO} 本文件内没有 ≥100ms 的长帧记录（没卡到这个量级，"
                      f"或记录在上一个日志文件）")
    elif newest_settings.get("lafDiagOn") is False:
        print(f"  {INFO} 卡顿来源定位已关闭")
    elif newest_settings.get("observe") is False:
        print(f"  {INFO} 卡顿来源定位已暂停（开关仍开，恢复观测后继续记录）")
    elif newest.get("dead"):
        print(f"  {INFO} 观测器已自禁用，卡顿来源定位停止")
    else:
        print(f"  {INFO} 无卡顿来源数据（旧样本，或本文件内还没有开启过）")

    prow = None
    p_disabled = False
    p_seen = False
    for r in reversed(rows):
        val = r.get("pace")
        if isinstance(val, dict):
            prow = val
            p_seen = True
            break
        if val is None and _settings_of(r).get("loadOlderPaceOn") is False:
            p_disabled = True
            break

    if prow is not None:
        # v0.4.3：修复了在 ZCode 3.18.2 上永不生效的同步触发判定（旧样本可能是
        # 失灵期计数）；pace 新增全天累计口径，换会话不清零，旧样本没有则回退单口径。
        line = (f"  翻页降频（实验，v0.4.3 起修复触发口径）：窗口 >{fmt(prow.get('minRows'))} 行"
                f"时触发间隔 {fmt(prow.get('intervalMs'), 'ms')}，本轮放行 {fmt(prow.get('allowed'))} 次"
                f" / 跳过 {fmt(prow.get('skipped'))} 次")
        if "totalAllowed" in prow or "totalSkipped" in prow:
            line += (f"；全天累计放行 {fmt(prow.get('totalAllowed'))} 次"
                     f" / 跳过 {fmt(prow.get('totalSkipped'))} 次")
        print(line)
        if prow.get("skipped") == 0 and prow.get("allowed") == 0:
            print(f"    （包装可能尚未装上，或本周期内没有补页调用）")
        if "totalAllowed" not in prow:
            print(f"    {INFO} 旧样本没有全天累计口径（v0.4.3 前换会话会清零本轮计数）")
    elif p_disabled:
        print(f"  {INFO} 翻页降频已关闭（实验项，默认关闭）")
    else:
        print(f"  {INFO} 无翻页降频数据（旧样本）")

    # v0.4.3：O8b 补页批量已退役（两天实机 applied=0，连续上翻全被 600ms 降级
    # 窗口兜回 60 行）。日志里若还留着退役前的 page 计数，照常显示但统一标注
    # 「已退役」——开关本身已不存在，不区分当时的开关状态，也不把历史计数
    # 包装成"当前生效的缓解"。
    page_row = None
    for r in rows:
        val = r.get("page")
        if isinstance(val, dict):
            page_row = val
    retired_note = "（已退役，v0.4.3 起移除；以下是退役前的历史计数）"
    if page_row is None:
        print(f"  {INFO} 补页批量已于 v0.4.3 退役（两天实机 0 次生效，详见发布说明）")
    else:
        limit = page_row.get("limit")
        applied = page_row.get("applied")
        passthrough = page_row.get("passthrough")
        downgraded = page_row.get("downgraded")
        small = page_row.get("small")
        installed = page_row.get("installed")
        # 旧样本（v0.3.6）没有 downgraded/small，也没有 120 的新常量：
        # 只显示已有字段，不把缺失当 0，也不改写成新语义。
        page_limit = limit if num(limit) and limit > 0 else 120
        head = "  补页批量（实验）" + retired_note + f"：每页最多 {fmt(page_limit)} 行"
        if installed is False:
            print(head + "，但包装尚未装上，计数不可用")
        else:
            parts = [f"已生效 {fmt(applied if num(applied) and applied >= 0 else 0)} 次"]
            if "downgraded" in page_row:
                parts.append(f"连续补页降回 60 行 "
                             f"{fmt(downgraded if num(downgraded) and downgraded >= 0 else 0)} 次")
            if "small" in page_row:
                min_rows = page_row.get("minRows")
                gate = fmt(min_rows if num(min_rows) and min_rows > 0 else 3000)
                parts.append(f"窗口未超过 {gate} 行按 60 行 "
                             f"{fmt(small if num(small) and small >= 0 else 0)} 次")
            parts.append(f"显式参数放行 "
                         f"{fmt(passthrough if num(passthrough) and passthrough >= 0 else 0)} 次")
            print(head + "；" + "；".join(parts))
            if not (num(applied) and applied > 0):
                hint = "退役前该日志里没有大窗口无参补页生效记录"
                if installed is None:
                    hint += "；或包装当时尚未装上"
                print(f"    （{hint}）")


def print_timer_diag(rows: list[dict]) -> None:
    """v0.4.0 T1：第三方定时器归因（只读，默认关闭）。

    状态只看最新样本的设置；计数取最近一条非空 timer。遇到 dead 或显式
    timer=null 就停下，不越过它回显旧计数（与补页批量同一约定）。
    """
    newest = None
    for r in reversed(rows):
        if isinstance(r.get("settings"), dict):
            newest = r
            break
    if newest is None:
        print(f"  {INFO} 本版本未记录第三方定时器归因（旧样本）")
        return
    settings = _settings_of(newest)
    if settings.get("timerDiagOn") is False:
        print(f"  {INFO} 第三方定时器归因已关闭（实验项，默认关闭）")
        return
    if settings.get("timerDiagOn") is None:
        print(f"  {INFO} 本版本未记录第三方定时器归因（旧样本）")
        return
    if settings.get("observe") is False:
        print(f"  {INFO} 第三方定时器归因已暂停（开关仍开，恢复观测后继续记录）")
        return
    if newest.get("dead"):
        print(f"  {INFO} 观测器已自禁用，第三方定时器归因停止")
        return

    trow = None
    no_data = False
    for r in reversed(rows):
        if r.get("dead"):
            no_data = True
            break
        val = r.get("timer")
        if isinstance(val, dict):
            trow = val
            break
        if "timer" in r:
            no_data = True
            break
    if no_data or trow is None:
        print(f"  {INFO} 第三方定时器归因已开启，但本文件内还没有可用采样")
        return
    if trow.get("lost") == 1:
        print(f"  {INFO} 第三方定时器归因已开启，但归因包装已失效"
              f"（全局定时器被替换/包裹），计数不可用")
        return
    if trow.get("supported") == 0:
        print(f"  {INFO} 第三方定时器归因已开启，但包装未装上"
              f"（全局定时器不可写），计数不可用")
        return

    count = trow.get("count")
    mx = trow.get("max")
    print(f"  第三方定时器归因（实验）：本周期 "
          f"{fmt(count if num(count) and count >= 0 else 0)} 次 >=50ms 回调，"
          f"最长 {fmt(mx if num(mx) and mx > 0 else None, 'ms')}")
    # 明细只在变化时携带；向前找最近一次非空数组（与补页明细同约定）。
    # 遇到显式 timer=null（关闭/暂停/序列化失败）或 dead 必须停下：
    # 那表示当前这一轮已经结束，不能把上一轮开着的旧明细当成现在的。
    # v0.4.2：代际不一致也停下，避免关→快速重开后回显上一轮明细。
    newest_epoch = trow.get("epoch")
    detail = None
    for r in reversed(rows):
        if r.get("dead"):
            break
        tv = r.get("timer")
        if isinstance(tv, dict):
            if (newest_epoch is not None and tv.get("epoch") is not None
                    and tv.get("epoch") != newest_epoch):
                break
            d = tv.get("detail")
            if isinstance(d, list) and d:
                detail = [x for x in d if isinstance(x, dict)]
                break
            continue
        if "timer" in r:
            break
    if not detail:
        if num(count) and count > 0:
            print("    （本周期有耗时回调，但本文件内没有明细；可能刚轮转）")
        else:
            print("    （本周期没有 >=50ms 的定时任务；这不等于没有卡顿）")
        return

    kinds = {"timeout": "一次性", "interval": "间隔"}
    print("  最近记录的耗时定时任务（最多 10 条）：")
    for d in detail[-10:]:
        when = _fmt_ts_full(d.get("t"))
        kind = kinds.get(str(d.get("kind")), str(d.get("kind") or "-"))
        print(f"    {when}  {fmt(d.get('ms') if num(d.get('ms')) else None, 'ms')}"
              f"  原定 {fmt(d.get('delay') if num(d.get('delay')) else None, 'ms')}"
              f"  {kind}  {str(d.get('src') or 'anonymous')}")
        inv = str(d.get("invoker") or "").strip()
        if inv:
            print(f"      调用点：{inv}")
    agg: dict[str, list] = {}
    for d in detail:
        src = str(d.get("src") or "anonymous")
        ms = d.get("ms") if num(d.get("ms")) else 0
        slot = agg.setdefault(src, [0, 0])
        slot[0] += ms
        slot[1] += 1
    top = sorted(agg.items(), key=lambda kv: kv[1][0], reverse=True)[:3]
    if top:
        print("  按回调名聚合（合计耗时前 3）：")
        for src, (total, n) in top:
            print(f"    {src}：合计 {total}ms / {n} 次")


def _int0(v) -> int:
    """数值字段的防御式取整：坏形状/字符串/NaN 一律按 0，报告不能整段崩。"""
    return int(v) if num(v) else 0


def print_switch_diag(rows: list[dict]) -> None:
    """v0.4.3 P0：会话切换归因（只读）。

    - 关闭态只看最新样本的设置；items 为 [] 表示未变化，向前找最近一次非空
      （与 loadOlderDetail 同约定）。中途关过又打开时提示「曾关闭」而不是「已关闭」。
    - 暂停/自禁用要明说，与 laf/timer 段同一口径；历史记录仍展示但标注状态。
    - 每条记录两个窗口：切换后 2 秒的帧切片（首帧卡不卡）与 30 秒的
      补页/长帧累计（补页潮可能晚到 ~20 秒，2 秒窗口会漏）。
    - 旧样本没有 switch 字段时只提示，不报错。
    """
    newest = rows[-1] if rows else {}
    newest_settings = _settings_of(newest)

    sw_row = None
    sw_disabled = False
    for r in reversed(rows):
        val = r.get("switch")
        if isinstance(val, dict):
            items = val.get("items")
            if isinstance(items, list) and items:
                sw_row = val
                break
            continue    # items=[] 未变化，继续向前找最近一次非空
        if val is None and _settings_of(r).get("switchDiagOn") is False:
            sw_disabled = True
            break

    if newest_settings.get("switchDiagOn") is False:
        print(f"  {INFO} 切换会话归因已关闭")
        return
    paused = newest_settings.get("observe") is False
    dead = bool(newest.get("dead"))
    if paused:
        print(f"  {INFO} 切换会话归因已暂停（开关仍开，恢复观测后继续记录）")
    elif dead:
        print(f"  {INFO} 观测器已自禁用，切换归因停止")

    if sw_row is None:
        if "switchDiagOn" not in newest_settings:
            print(f"  {INFO} 本版本未记录切换归因（v0.4.3 前的旧样本）")
        elif sw_disabled:
            print(f"  {INFO} 本文件内切换归因曾关闭；重开后还没有新的切换记录")
        else:
            print(f"  {INFO} 本文件内没有切换记录"
                  f"（可能在上一个日志文件里，或观测期内没有切换会话）")
        return

    items = [d for d in (sw_row.get("items") or []) if isinstance(d, dict)]
    print(f"  切换会话归因：最近 {len(items)} 次切换（最多保留 10 条，双窗口：2 秒帧切片 + 30 秒累计）")
    deps = []
    if newest_settings.get("lafDiagOn") is False:
        deps.append("「卡顿来源定位」已关，长帧列为未测量")
    if newest_settings.get("scrollDiagOn") is False:
        deps.append("「滚动诊断」已关，补页与 DOM/回合列为未测量")
    if deps:
        print(f"    {INFO} " + "；".join(deps))
    heaviest = None
    for d in items:
        when = _fmt_ts_full(d.get("t"))
        frm = str(d.get("from") or "(首屏)") or "-"
        to = str(d.get("to") or "(空)") or "-"
        mx = d.get("afterMax2s")
        p95 = d.get("afterP95")
        seg1 = f"2s 最重 {fmt(mx, 'ms')}（P95 {fmt(p95, 'ms')}）" if num(mx) else "2s 无帧切片"
        laf2 = _int0(d.get("lafN2s"))
        style2 = _int0(d.get("styleMs2s"))
        seg2 = f"长帧 {laf2} 次" + (f"/强制布局 {style2}ms" if style2 else "") if laf2 else "长帧 0 次"
        lo_n = _int0(d.get("loadOlderN30s"))
        lo_ms = _int0(d.get("loadOlderMs30s"))
        lo_rows = d.get("loadOlderRows30s")
        rows_txt = str(_int0(lo_rows)) if num(lo_rows) else "-"
        laf30 = _int0(d.get("lafN30s"))
        style30 = _int0(d.get("styleMs30s"))
        seg3 = f"补页 {lo_n} 次 / {rows_txt} 行" + (f" / {lo_ms}ms" if lo_ms else "")
        if laf30:
            seg3 += f"，长帧 {laf30} 次" + (f"/强制布局 {style30}ms" if style30 else "")
        blocked = d.get("blockedLoadAll")
        if num(blocked) and blocked > 0:
            seg3 += f"，拦全量补拉 {int(blocked)} 次"
        dom_b, dom_a = d.get("domBefore"), d.get("domAfter")
        turn_b, turn_a = d.get("turnsBefore"), d.get("turnsAfter")
        seg4 = ""
        if num(dom_b) and num(dom_a):
            seg4 = f"｜DOM {dom_b}→{dom_a}"
            if num(turn_b) and num(turn_a):
                seg4 += f"（turn {turn_b}→{turn_a}）"
        if d.get("settledEarly"):
            note = "（窗口被下一次切换截断）"
        elif d.get("settled"):
            note = ""
        else:
            note = "（30 秒窗口未满）"
        print(f"    {when}  {frm} → {to}  {seg1}｜{seg2}｜30s：{seg3}{seg4}{note}")
        if num(mx) and (heaviest is None or mx > heaviest[0]):
            heaviest = (mx, when, frm, to)
    if heaviest:
        print(f"    最重一次：{heaviest[1]}  {heaviest[2]} → {heaviest[3]}"
              f"，切换后 2 秒最重帧 {fmt(heaviest[0], 'ms')}")
    else:
        print(f"    {INFO} 所有记录的 2 秒帧切片都为空（切换后 2 秒内没有采到帧，"
              f"可能窗口在后台）")


def print_switch_page(rows: list[dict]) -> None:
    """v0.4.4：切换回填大页实验的健康计数（A/B 权威口径仍是切换记录）。

    switchPage 是包装器生命周期内的累计值，每个样本都会重发；只看最新样本，
    不向前回退——关闭/换 store 会清零，回退旧数据会给出错误印象。
    """
    newest = rows[-1] if rows else {}
    s = _settings_of(newest)
    if "switchBackfillPageOn" not in s:
        print(f"  {INFO} 本版本未记录切换回填页（v0.4.4 前的旧样本）")
        return
    # 自禁用样本的 settings 已被 observer 在内存里置 false；必须先看 dead，
    # 否则会把“观测器崩了”误报成“实验从未开启”。
    if newest.get("dead"):
        print(f"  {INFO} 观测器已自禁用；切换回填页计数不可用"
              f"（若自禁用前开启，已随之停止）")
        return
    if s.get("switchBackfillPageOn") is not True:
        print(f"  {INFO} 切换回填页（实验）已关闭（默认关闭）")
        return
    if s.get("observe") is False or newest.get("paused"):
        print(f"  {INFO} 切换回填页计数已暂停上报（恢复观测后继续）")
        return
    page = newest.get("switchPage")
    if not isinstance(page, dict):
        print(f"  {INFO} 切换回填页（实验）：本样本没有计数"
              f"（包装可能尚未装上，或采集异常）")
        return
    limit = _int0(page.get("limit")) or 120
    applied = _int0(page.get("applied"))
    passthrough = _int0(page.get("passthrough"))
    if page.get("installed") is False:
        print(f"  {INFO} 切换回填页（实验）：每页 {limit} 行；"
              f"包装未装上，计数不可用")
        return
    win = newest.get("win")
    win_txt = f"，窗口 {win}" if win is not None else ""
    line = (f"  切换回填页（实验{win_txt}）：每页 {limit} 行；"
            f"按 120 请求 {applied} 次 / 按原样 {passthrough} 次")
    if applied == 0:
        line += (f"\n    {INFO} 当前包装周期内还没有按 120 的请求"
                 f"（换 store 或关→开会清零）；确认切换前后都是真实会话、"
                 f"已载行数 ≤3000，且 30 秒内发生过无参补页")
    print(line)


# ---- v0.4.6：文件选择、宿主/遮罩状态、长帧构成、画面跳动、左栏、自动补页、节流窗口 ----

def _observe_key(name: str):
    """观测日志文件名的合法性校验 + 文件名顺序键（越大越新，只作兜底）。

    同一天里当前文件（无序号）最新。主进程的轮转按「已有最大序号 + 1」命名，
    所以正常情况下 .1 最早生成、序号越大越新。日期必须是真实日期且年份在
    2020–2100（与主进程清理时的校验同口径），序号从 1 起；否则不认作日志：
    一个命名错误的文件不能把真实日志挤出报告。

    真正的新旧由 select_rows 按文件内容的时间排（见 _file_first_t）：更早的
    构建按「下一个空闲序号」命名，清理删掉 .1 之后新的归档又会占用 .1，
    这时序号最大的反而最旧。
    """
    m = OBSERVE_FILE_RE.match(str(name or ""))
    if not m:
        return None
    date_s, gen_s = m.group(1), m.group(2)
    year, month, day = int(date_s[:4]), int(date_s[4:6]), int(date_s[6:8])
    try:
        datetime.date(year, month, day)
    except ValueError:
        return None
    if year < 2020 or year > 2100:
        return None
    if not gen_s:
        return (int(date_s), 10 ** 9)
    gen = int(gen_s)
    if gen < 1:
        return None
    return (int(date_s), gen)


def _median(vals: list):
    """常规中位数：偶数条取中间两值的平均，结果是整数时按整数显示。"""
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    if n % 2:
        return s[n // 2]
    mid = (s[n // 2 - 1] + s[n // 2]) / 2
    return int(mid) if float(mid).is_integer() else round(mid, 1)


def _file_first_t(path: Path):
    """文件里第一条带时间戳的记录（epoch 毫秒）；开头 64 行都读不到返回 None。

    只读文件头：每个候选文件一次 open，不把整份日志读进来。日志只追加、不回写，
    第一条就是这份文件里最早的样本，拿它排文件的新旧足够。
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for _ in range(64):
                ln = f.readline()
                if not ln:
                    break
                try:
                    row = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(row, dict) and num(row.get("t")):
                    return float(row["t"])
    except OSError:
        return None
    return None


def select_rows(data_dir: Path):
    """v0.4.6：按（日期, 文件首条样本时间）取最新文件，不够时并入上一代归档。

    字符串顺序会把 .10 排在 .2 前面；序号本身也不可靠（被复用的序号会让 .1 比新）。
    所以同一天里按每个文件第一条样本的时间排新→旧，读不到时间的排在最后。
    最新文件有效样本少于 REPORT_MIN_ROWS 条时，继续并入上一代，直到够了或没有
    更早的文件。合并后的样本统一按时间戳排序。返回 (rows, 用到的文件名, 未纳入的文件数)。
    """
    cands = []
    try:
        names = [p.name for p in data_dir.glob("observe-*.jsonl*")]
    except OSError:
        names = []
    for name in names:
        key = _observe_key(name)
        if key is not None:
            cands.append((key, name))
    scored = []
    for key, name in cands:
        first_t = _file_first_t(data_dir / name)
        # 读不到首条时间戳的文件排在同一天最后；彼此之间仍按文件名序号。
        order = (key[0], first_t if first_t is not None else float("-inf"), key[1])
        scored.append((order, name))
    scored.sort(reverse=True)
    rows: list[dict] = []
    used: list[str] = []
    for _, name in scored:
        rows.extend(load_lines(data_dir / name))
        used.append(name)
        if len(rows) >= REPORT_MIN_ROWS:
            break
    rows.sort(key=lambda r: r.get("t") if num(r.get("t")) else 0)
    return rows, used, max(len(scored) - len(used), 0)


def _field_state(rows: list[dict], key: str):
    """某个开关在**最新样本**里的状态：absent / off / paused / dead / on。"""
    newest = rows[-1] if rows else {}
    s = _settings_of(newest)
    if key not in s:
        return "absent", s
    if s.get(key) is False:
        return "off", s
    if s.get("observe") is False or newest.get("paused"):
        return "paused", s
    if newest.get("dead"):
        return "dead", s
    return "on", s


def _dedup_details(rows: list[dict], field: str) -> list:
    """收集整个文件里某个明细环的全部条目并去重；返回 [(条目, 首次出现时的样本)]。

    明细环的内容会随后续样本重发，不去重会把次数算成两三倍。去重键用整条内容：
    同一帧被重发时字段完全相同；不同帧的时间戳不会相同。
    """
    seen = set()
    out = []
    for r in rows:
        holder = r.get(field)
        if not isinstance(holder, dict):
            continue
        items = holder.get("detail")
        if not isinstance(items, list):
            continue
        for d in items:
            if not isinstance(d, dict):
                continue
            key = json.dumps(d, sort_keys=True, default=str, ensure_ascii=False)
            if key in seen:
                continue
            seen.add(key)
            out.append((d, r))
    return out


def print_host_mask(rows: list[dict]) -> None:
    """v0.4.6：宿主版本与遮罩项状态，都只看最新样本。"""
    newest = rows[-1] if rows else {}
    s = _settings_of(newest)
    if "host" in newest:
        h = newest.get("host")
        host_txt = (str(h) if isinstance(h, str) and h
                    else "-（主进程未读到应用版本）")
    else:
        host_txt = "-（旧样本未记录）"
    print(f"  宿主版本：{host_txt}")

    if "mask" not in newest:
        print(f"  {INFO} 遮罩项：本版本未记录遮罩项状态（v0.4.6 前的旧样本）")
    elif newest.get("mask") == 0:
        print(f"  遮罩项：宿主已移除消息层遮罩，该项自动停用")
    elif newest.get("mask") == 1:
        print(f"  遮罩项：宿主消息层仍有遮罩，滚动期按原逻辑生效")
    elif newest.get("mask") is not None:
        # 正常只会是 0 / 1 / null；别的形状说明这一行写坏了，不能说成「尚未判断」。
        print(f"  遮罩项：{WARN} 遮罩项字段形状异常（应为 0 / 1 / null，日志行可能损坏），状态为 -")
    elif s.get("maskOffOnScroll") is False:
        print(f"  遮罩项：已关闭")
    elif s.get("observe") is False or newest.get("paused"):
        print(f"  遮罩项：{INFO} 观测已暂停，状态不可用")
    elif newest.get("dead"):
        print(f"  遮罩项：{INFO} 观测器已自禁用，状态不可用")
    else:
        print(f"  遮罩项：尚未判断（本文件内没有时间线滚动）")


def _is_plugin_script(s: dict) -> bool:
    return (str(s.get("src") or "") == "lagfix-observe.js"
            or "lagfix-observe.js" in str(s.get("invoker") or ""))


def print_laf_composition(rows: list[dict]) -> None:
    """v0.4.6：≥100ms 长帧的四类构成（只读）。

    - 插件补发窗口内：上下文是 flush / notify（v0.3.5 起的现有口径）。
    - 插件自身回调：脚本来源或调用点含 lagfix-observe.js。再用 self 环按时间范围
      对账：两边的时间戳都在回调/帧结束时取，所以落在 [帧结束-帧时长, 帧结束]
      里的 self 回调算这一帧里的；帧时长减去它，差值是「回调之后同一任务里的其它工作」。
    - 第三方：有 ≥50ms 的脚本且不含插件。按函数名（旧样本按调用点）聚合前 3。
    - 无脚本帧：没有 ≥50ms 的脚本。renderMs 占帧时长 ≥50% 标样式 / 布局。
    旧样本没有 fn / preMs / renderMs / self 时对应位置给提示，不回退成 0。
    """
    print("  长帧构成（≥100ms，本文件内去重）：")
    frames = _dedup_details(rows, "laf")
    if not frames:
        print(f"    {INFO} 本文件内没有 ≥100ms 的长帧明细，构成为 -")
        return

    cats = {"flush": [0, 0], "self": [0, 0], "third": [0, 0], "noscript": [0, 0]}
    self_frames = []        # (帧, 插件脚本耗时, 同帧非插件脚本耗时)
    third_agg: dict = {}    # 函数名 → [次数, 脚本耗时]
    style_n = other_n = unsplit_n = 0
    saw_fn = False
    saw_plugin_src = False
    for d, _ in frames:
        ms = int(d["ms"]) if num(d.get("ms")) else 0
        if "fn" in d:
            saw_fn = True
        raw = d.get("scripts")
        scripts = [s for s in (raw if isinstance(raw, list) else []) if isinstance(s, dict)]
        big = [s for s in scripts if num(s.get("ms")) and s["ms"] >= LAF_SCRIPT_MIN_MS]
        plugin = [s for s in scripts if _is_plugin_script(s)]
        if plugin:
            saw_plugin_src = True
        if d.get("src") in ("flush", "notify"):
            cat = "flush"
        elif plugin:
            cat = "self"
            self_frames.append((d,
                                sum(int(s["ms"]) for s in plugin if num(s.get("ms"))),
                                sum(int(s["ms"]) for s in scripts
                                    if not _is_plugin_script(s) and num(s.get("ms")))))
        elif big:
            cat = "third"
            top = max(big, key=lambda s: s["ms"])
            label = str(d.get("fn") or "") or _laf_script_label(top)
            slot = third_agg.setdefault(label, [0, 0])
            slot[0] += 1
            slot[1] += int(top["ms"])
        else:
            cat = "noscript"
            if not num(d.get("renderMs")):
                unsplit_n += 1
            elif ms > 0 and d["renderMs"] / ms >= 0.5:
                style_n += 1
            else:
                other_n += 1
        cats[cat][0] += 1
        cats[cat][1] += ms

    total_ms = sum(v[1] for v in cats.values())

    def line(label: str, key: str) -> str:
        n, ms = cats[key]
        share = f"{ms * 100 // total_ms}%" if total_ms else "-"
        return f"{label} {n} 次 / {ms}ms（{share}）"

    print("    " + "；".join([
        line("插件补发窗口内", "flush"), line("插件自身回调", "self"),
        line("第三方", "third"), line("无脚本帧", "noscript")]))

    saw_self = any(isinstance(r.get("self"), dict) for r in rows)
    if self_frames:
        self_entries = _dedup_details(rows, "self")
        hit_n = hit_ms = other_work = miss_n = 0
        by_fn: dict = {}
        plugin_ms = sum(p for _, p, _ in self_frames)
        other_ms = sum(o for _, _, o in self_frames)
        for d, _, _ in self_frames:
            t = d.get("t")
            ms = int(d["ms"]) if num(d.get("ms")) else 0
            hits = []
            if num(t):
                lo = t - ms - SELF_MATCH_TOLERANCE_MS
                hi = t + SELF_MATCH_TOLERANCE_MS
                hits = [s for s, _ in self_entries
                        if num(s.get("t")) and lo <= s["t"] <= hi]
            if not hits:
                miss_n += 1
                continue
            got = sum(int(s["ms"]) for s in hits if num(s.get("ms")))
            hit_n += len(hits)
            hit_ms += got
            other_work += max(0, ms - got)
            for s in hits:
                name = str(s.get("fn") or "anonymous")
                slot = by_fn.setdefault(name, [0, 0])
                slot[0] += 1
                slot[1] += int(s["ms"]) if num(s.get("ms")) else 0
        print(f"    插件自身回调 {len(self_frames)} 帧：同帧脚本里插件 {plugin_ms}ms / "
              f"非插件 {other_ms}ms")
        if saw_self:
            tops = sorted(by_fn.items(), key=lambda kv: kv[1][1], reverse=True)[:3]
            top_txt = ("；回调名前 3：" + " / ".join(f"{k} {n} 次 / {ms_}ms"
                                                   for k, (n, ms_) in tops)) if tops else ""
            print(f"      与 self 环按时间范围对账：匹配到 {hit_n} 次回调共 {hit_ms}ms；"
                  f"帧时长减去它后的差值 {other_work}ms = 回调之后同一任务里的其它工作"
                  + (f"；另有 {miss_n} 帧没匹配到 self 记录" if miss_n else "")
                  + top_txt)
        else:
            print(f"      {INFO} self：-（旧样本未记录插件自身回调，无法对账）")
    elif saw_self:
        print(f"    {INFO} 插件自身回调：0 帧（长帧明细里没有来源为 lagfix-observe.js 的脚本）")

    if third_agg:
        tops = sorted(third_agg.items(), key=lambda kv: kv[1][1], reverse=True)[:3]
        print("    第三方前 3（函数名 / 旧样本为调用点）："
              + " / ".join(f"{k} {n} 帧 / {ms_}ms" for k, (n, ms_) in tops))
    else:
        print(f"    第三方前 3：-")
    split = f"样式 / 布局 {style_n} 次 / 脚本之外的任务 {other_n} 次"
    if unsplit_n:
        split += f" / 未拆分 {unsplit_n} 次（旧样本没有前后两段）"
    print(f"    无脚本帧：{split}")
    if not saw_fn:
        print(f"    {INFO} 旧样本：长帧明细没有函数名与前后两段，以上按来源上下文与脚本条目归类")

    saw_self_count = any(isinstance(r.get("self"), dict)
                         and num(r["self"].get("count")) and r["self"]["count"] > 0
                         for r in rows)
    if saw_self_count and not saw_plugin_src:
        print(f"    {WARN} 整份日志的长帧明细里都没有出现 lagfix-observe.js，"
              f"而插件自身回调确有 ≥16ms 的记录：源码地址未生效，"
              f"插件自身回调无法在长帧里单独区分，看函数名。")


JUMP_KINDS = (("follow", "跟随输出推到底部"), ("loadOlder", "紧跟补页"),
              ("bottom", "回到底部 / 跳到某一轮"), ("other", "其它"))


def print_jump_diag(rows: list[dict]) -> None:
    """v0.4.6 画面跳动归因（只读）：按类别给次数与最大位移，并排当时的开关状态。"""
    state, s = _field_state(rows, "jumpDiagOn")
    if state == "absent":
        print(f"  {INFO} 本版本未记录画面跳动归因（v0.4.6 前的旧样本）")
        return
    if state == "off":
        print(f"  {INFO} 画面跳动归因已关闭")
        return
    if state == "paused":
        print(f"  {INFO} 画面跳动归因已暂停（开关仍开，恢复观测后继续记录）")
        return
    if state == "dead":
        print(f"  {INFO} 观测器已自禁用，画面跳动归因停止")
        return

    def on_off(key: str, label: str) -> str:
        v = s.get(key)
        return f"{label}{'开' if v is True else '关' if v is False else '未知'}"

    switches = " / ".join([on_off("throttleOn", "合并刷新"), on_off("loadOlderPaceOn", "翻页降频"),
                           on_off("switchBackfillPageOn", "切换回填页"),
                           on_off("scrollDiagOn", "滚动诊断")])
    print(f"  画面跳动（相邻两次滚动位移 ≥120px，且前 200ms 没有输入）：当时开关 {switches}")
    if s.get("scrollDiagOn") is False:
        print(f"    {INFO} 滚动诊断已关闭：「紧跟补页」一类无法识别，补页后的跳动会归入「其它」")
    details = _dedup_details(rows, "jump")
    if not details:
        print(f"    {INFO} 本文件内没有记录到画面跳动")
        return
    print(f"    共 {len(details)} 次（明细环只留最近 10 条，密集时会丢记录，次数为下界）")
    for kind, label in JUMP_KINDS:
        items = [d for d, _ in details if d.get("kind") == kind]
        if not items:
            print(f"      {label}：-")
            continue
        mx = max((d["px"] for d in items if num(d.get("px"))), default=None)
        print(f"      {label}：{len(items)} 次，最大位移 {fmt(mx, 'px')}")


def print_nav_diag(rows: list[dict]) -> None:
    """v0.4.6 左栏只读观测：顺序变化、错位条数、滚动跳变，以及两者同时发生的次数。"""
    state, _ = _field_state(rows, "jumpDiagOn")
    if state == "absent":
        print(f"  {INFO} 本版本未记录左栏观测（v0.4.6 前的旧样本）")
        return
    if state == "off":
        print(f"  {INFO} 左栏观测已关闭（随「画面跳动归因」开关）")
        return
    if state == "paused":
        print(f"  {INFO} 左栏观测已暂停（开关仍开，恢复观测后继续记录）")
        return
    if state == "dead":
        print(f"  {INFO} 观测器已自禁用，左栏观测停止")
        return
    saw = False
    bad = False
    scroll_jumps = 0
    max_px = 0
    for r in rows:
        nav = r.get("nav")
        if not isinstance(nav, dict):
            # null 是正常值（关闭 / 暂停）；别的形状说明这一行写坏了。
            if nav is not None:
                bad = True
            continue
        saw = True
        scroll_jumps += _int0(nav.get("scrollJump"))
        if num(nav.get("maxPx")) and nav["maxPx"] > max_px:
            max_px = int(nav["maxPx"])
    details = [d for d, _ in _dedup_details(rows, "nav")]
    if not saw and not details:
        if bad:
            print(f"  {WARN} 左栏字段形状异常（不是对象，日志行可能损坏），左栏观测为 -")
        else:
            print(f"  {INFO} 本文件内没有左栏观测数据（可能一直没有开启过）")
        return
    moved = sum(_int0(d.get("moved")) for d in details)
    both = sum(1 for d in details
               if num(d.get("px")) and d["px"] >= 32)
    print(f"  左栏：顺序变化 {len(details)} 次 / 错位 {moved} 条"
          f"（明细环只留最近 10 条，密集时会丢记录，次数为下界）；"
          f"滚动位置跳变 {scroll_jumps} 次，最大 {fmt(max_px if max_px else None, 'px')}")
    if details and not both:
        print(f"    {INFO} 顺序变化时左栏滚动位置没有大幅变化：更像列表在重新排序，"
              f"而不是滚动造成的")
    elif both:
        print(f"    {INFO} 有 {both} 次顺序变化同时伴随左栏滚动位置大幅变化："
              f"虚拟列表测高或滚动锚定也可能让条目换位，单看采集间隔分不出来")
    if scroll_jumps and not details:
        print(f"    {INFO} 只有滚动位置变化：可能是你自己滚动，也可能是滚动跳变，"
              f"单看采集间隔分不出来")


def print_loadolder_agg(rows: list[dict]) -> None:
    """v0.4.6 自动补页：把 loadOlderDetail 按触发方式聚合（只读，不改补页行为）。

    明细按 t 去重（环会随后续样本重发）。每条明细挂在第一次带出它的样本上，
    用那条样本的 DOM / 长帧 / 长任务 / 会话做并排上下文。
    """
    newest = rows[-1] if rows else {}
    s = _settings_of(newest)
    if "scrollDiagOn" not in s:
        print(f"  {INFO} 本版本未记录补页明细（旧样本），自动补页汇总为 -")
        return
    entries = []
    seen = set()
    for r in rows:
        val = r.get("loadOlderDetail")
        if not isinstance(val, list) or not val:
            continue
        for d in val:
            if not isinstance(d, dict):
                continue
            key = repr(d.get("t"))
            if key in seen:
                continue
            seen.add(key)
            entries.append((d, r))
    if not entries:
        if s.get("scrollDiagOn") is False:
            print(f"  {INFO} 滚动诊断已关闭，无补页明细，自动补页汇总为 -")
        else:
            print(f"  {INFO} 本文件内没有补页明细，自动补页汇总为 -")
        return

    groups = {"scroll": [], "initial": [], "unknown": []}
    for d, r in entries:
        trig = str(d.get("trigger") or "unknown")
        groups[trig if trig in groups else "unknown"].append((d, r))
    names = {"scroll": "滚动触发", "initial": "初始", "unknown": "非滚动"}
    print(f"  自动补页：本文件内去重后 {len(entries)} 次"
          f"（明细环每次只留最近 10 条，密集时会丢记录，本段为下界）")
    for k in ("scroll", "initial", "unknown"):
        items = groups[k]
        if not items:
            print(f"    {names[k]}：-")
            continue
        ms = sorted(int(d["ms"]) for d, _ in items if num(d.get("ms")))
        missing_ms = len(items) - len(ms)
        loaded = 0
        failed = 0
        for d, _ in items:
            rb, ra = d.get("rowsBefore"), d.get("rowsAfter")
            if num(rb) and num(ra):
                loaded += max(0, int(ra - rb))
            if d.get("ok") is False:
                failed += 1
        # 并排上下文按样本去重：一条样本带出多条明细时，DOM / 长帧 / 长任务只取一次
        # （它们是采集周期的值，不是每次补页的值，按明细条数累加会把数字放大）。
        ctx_rows = []
        seen_rows = set()
        for _, r in items:
            if id(r) in seen_rows:
                continue
            seen_rows.add(id(r))
            ctx_rows.append(r)
        dom = [r["dom"] for r in ctx_rows if num(r.get("dom"))]
        laf = []
        lt = []
        for r in ctx_rows:
            lv = r.get("laf")
            if isinstance(lv, dict) and num(lv.get("count")):
                laf.append(int(lv["count"]))
            if num(r.get("longTasks")):
                lt.append(int(r["longTasks"]))
        rows_after = sorted(int(d["rowsAfter"]) for d, _ in items if num(d.get("rowsAfter")))
        rows_txt = ("-" if not rows_after else
                    str(rows_after[0]) if len(rows_after) == 1 else
                    f"{rows_after[0]}–{rows_after[-1]}")
        sids = []
        for r in ctx_rows:
            sid = str(r.get("sid") or "")[:8]
            if sid and sid not in sids:
                sids.append(sid)
        sid_txt = " / ".join(sids[:3]) + (" 等" if len(sids) > 3 else "") if sids else "-"
        total_txt = f"总耗时 {sum(ms)}ms" + (f"（{missing_ms} 条缺耗时）" if missing_ms else "")
        line = (f"    {names[k]}：{len(items)} 次  加载 {loaded} 行  "
                f"{total_txt}  中位 {fmt(_median(ms), 'ms')}  最长 {fmt(ms[-1] if ms else None, 'ms')}")
        if failed:
            line += f"  其中异常 {failed} 次"
        line += (f"｜DOM 峰值 {fmt(max(dom) if dom else None)}"
                 f"  长帧 {sum(laf)} 次  长任务 {sum(lt)} 次"
                 f"  窗口行数 {rows_txt}  会话 {sid_txt}")
        print(line)


def print_storm_diag(rows: list[dict]) -> None:
    """v0.4.6 节流窗口：各窗口档位的样本数与长帧数；风暴期命中与占用（只读）。"""
    newest = rows[-1] if rows else {}
    s = _settings_of(newest)
    if "stormGuardOn" not in s:
        print(f"  {INFO} 本版本未记录节流窗口（v0.4.6 前的旧样本）")
        return
    saw = any(isinstance(r.get("storm"), dict) for r in rows)
    bad = any(r.get("storm") is not None and not isinstance(r.get("storm"), dict) for r in rows)
    if not saw:
        if bad:
            print(f"  {WARN} 节流窗口字段形状异常（不是对象，日志行可能损坏），分段统计为 -")
        else:
            print(f"  {INFO} 节流窗口：「连续卡顿时放慢刷新」是实验项，默认关闭，"
                  f"本文件内没有开启过，分段统计为 -")
        return
    # 窗口按真实生效值（fix.eff）分组：它可能是面板里的任意一档，就近归档会标错窗口。
    buckets: dict = {}
    active_rows = []      # 风暴期里、且「合并刷新」当时生效（实验真的放慢了刷新）的样本
    no_merge_rows = 0     # 风暴期里、但「合并刷新」当时已关闭的样本：实验不起作用
    hits = 0
    on_now = 0
    for r in rows:
        fix = r.get("fix")
        if isinstance(fix, dict) and fix.get("on") and fix.get("applied") and num(fix.get("eff")):
            eff = int(fix["eff"])
            slot = buckets.setdefault(eff, [0, []])
            slot[0] += 1
            lv = r.get("laf")
            if isinstance(lv, dict) and num(lv.get("count")):
                slot[1].append(int(lv["count"]))
        st = r.get("storm")
        if isinstance(st, dict):
            if num(st.get("hits")) and int(st["hits"]) > hits:
                hits = int(st["hits"])
            if st.get("active") == 1:
                # 面板里「合并刷新」关掉后实验项那一行会禁用，但设置值还在、风暴期照常
                # 识别。这时通知本来就即时送达，占用数字会让人以为实验起过作用。
                if _settings_of(r).get("throttleOn") is False:
                    no_merge_rows += 1
                else:
                    active_rows.append(r)
            on_now = 1 if st.get("on") == 1 else 0
    label = "开启" if s.get("stormGuardOn") is True else "已关闭"
    print(f"  节流窗口（实验「连续卡顿时放慢刷新」本文件内开启过，当前{label}）：")
    for eff in sorted(buckets):
        n, laf = buckets[eff]
        avg = round(sum(laf) / len(laf), 1) if laf else None
        extra = f"，平均长帧 {fmt(avg)} 次/样本" if laf else ""
        print(f"    {eff}ms：{n} 条样本{extra}")
    if active_rows:
        active_dts = [r["dt"] for r in active_rows if num(r.get("dt")) and r["dt"] > 0]
        dom = [r["dom"] for r in active_rows if num(r.get("dom"))]
        lo = sum(1 for r in active_rows
                 if isinstance(r.get("loadOlderDetail"), list) and r["loadOlderDetail"])
        # hits 取各样本里的最大值：计数在关→开 / 暂停时清零，多次开启不会累加。
        secs_txt = (f"占用约 {sum(active_dts):.0f} 秒（{len(active_rows)} 条样本 × 采集间隔）"
                    if active_dts else "占用时长 -（样本没有采集间隔）")
        print(f"    风暴期：单次开启期间最多进入 {hits} 次（计数在关→开 / 暂停时清零，多次开启不累加）；"
              f"{secs_txt}"
              f"｜DOM 中位 {fmt(pct(dom, 0.5) if dom else None)}"
              f"  带补页明细的样本 {lo} 条"
              + (f"；另有 {no_merge_rows} 条落在风暴期里的样本当时「合并刷新」已关闭，"
                 f"这一项不起作用" if no_merge_rows else ""))
    elif no_merge_rows:
        print(f"    风暴期：{no_merge_rows} 条样本落在风暴期里，但当时「合并刷新」已关闭，这一项不起作用"
              + (f"（风暴期本身照常识别，单次开启期间最多进入 {hits} 次）" if hits else ""))
    else:
        print(f"    风暴期：本文件内没有落在风暴期里的样本"
              + (f"（记录到单次开启期间最多进入 {hits} 次）" if hits else ""))
    if not buckets:
        print(f"    {INFO} 本文件内没有节流已生效的样本，窗口档位为 -")
    if s.get("stormGuardOn") is not True:
        print(f"    {INFO} 以上是开启期间的历史统计；开关现已关闭，下一条通知起按原窗口处理")


def _dom_growth_indices(rows: list[dict]) -> set:
    """v0.4.6：可见会话的 DOM 比上一次采集增长了的样本下标（同窗口、同 sid）。

    正在生成的一轮不走投影序号，只看 frames 会把输出中的时段标成空闲。
    「上一次采集」指同一窗口的上一条样本，且那一条必须可见：中间隔了一条后台
    样本时，增长可能发生在后台节流期间，不算「正在输出」的证据。
    DOM 每个 session 桶 60 秒才采一次，所以这只是补充信号，不是完整的输出判定。
    """
    out = set()
    prev_any: dict = {}      # win → 同窗口上一条样本的下标（不论可见与否）
    prev_vis: dict = {}      # 可见样本下标 → {sid: dom}（分屏时几个可见会话各记一份）
    for i, r in enumerate(rows):
        win = r.get("win")
        j = prev_any.get(win)
        prev_any[win] = i
        if r.get("hidden") or r.get("miss") or r.get("paused") or r.get("dead"):
            continue
        cur = {}
        sess = r.get("sessions")
        if isinstance(sess, list):
            for x in sess:
                if isinstance(x, dict) and x.get("visible") and x.get("sid"):
                    cur[str(x.get("sid"))] = x.get("dom")
        if not cur:
            continue
        # 分屏时任一可见会话在增长都算；换会话后没有可比的上一条，不计。
        grew = False
        for sid, dom in cur.items():
            if (num(dom) and j is not None and j in prev_vis
                    and num(prev_vis[j].get(sid)) and dom > prev_vis[j][sid]):
                grew = True
        if grew:
            out.add(i)
        snap = {sid: dom for sid, dom in cur.items() if num(dom)}
        if snap:
            prev_vis[i] = snap
    return out


def main() -> int:
    # 必须在任何 print 之前：中文 Windows 默认 GBK，符号会抛 UnicodeEncodeError
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    data_dir = pi.DATA_DIR
    # v0.4.6：多代归档之后，今天的多数样本在 .1/.2… 里；按（日期, 代际）自然顺序
    # 取最新文件，不足 20 条时并入上一代。字符串顺序会把 .10 排在 .2 前面。
    rows, used, remaining = select_rows(data_dir)
    if not used:
        print(f"[lagfix] 暂无观测数据（目录 {data_dir}）。")
        diagnose()
        print()
        print_logs()
        return 0

    if not rows:
        print(f"[lagfix] 最新数据文件 {used[0]} 无有效记录。")
        diagnose()
        print()
        print_logs()
        return 0

    label = (" + ".join(used) if len(used) <= 4
             else f"{used[0]} … {used[-1]}（共 {len(used)} 个）")
    print(f"[lagfix] 数据文件：{label}（{len(rows)} 条采样）")
    if remaining:
        print(f"[lagfix] 另有 {remaining} 个更早的数据文件未纳入本报告")
    print()

    # 只统计「活跃 + 可见 + 未丢锚点」的样本：后台窗口会被 Chromium 节流，
    # 混进来会把帧率算低；miss 样本是 observer 已经失效时的残值。
    # v0.4.6：可见会话的 DOM 比上一次采集增长也算活跃——正在生成的一轮不走投影序号。
    growth = _dom_growth_indices(rows)
    active = [r for i, r in enumerate(rows)
              if i in growth
              or (num(r.get("frames")) and r["frames"] > 0
                  and not r.get("hidden") and not r.get("miss"))]
    all_active = [r for r in rows if num(r.get("frames")) and r["frames"] > 0]
    frame_active = [r for r in active if num(r.get("frames")) and r["frames"] > 0]
    # 静止 = 既没有投影提交、也不是按 DOM 增长计入的样本；同一条样本不能既活跃又静止。
    idle = [r for i, r in enumerate(rows)
            if i not in growth and not (num(r.get("frames")) and r["frames"] > 0)]
    growth_only = len(active) - len(frame_active)     # 只有 DOM 增长、没有投影提交的样本

    # 帧率：优先用真实 dt；老数据没有 dt 才退回 5s 假设（并明示）。
    # frames 缺失或不是数字时按 0：一条坏样本不能让整份报告崩掉。
    def rate(r):
        frames = r.get("frames")
        if not num(frames):
            return 0.0
        dt = r.get("dt")
        if num(dt) and dt > 0:
            return frames / dt
        return frames / 5.0

    # 提交率只统计有投影提交的样本：按 DOM 增长计入的样本本来就没有提交，混进来会把 P50 拉成 0。
    rates = [rate(r) for r in frame_active]
    dts = [r["dt"] for r in active if num(r.get("dt")) and r["dt"] > 0]
    commit_p95 = [r["commitP95"] for r in active if num(r.get("commitP95"))]
    frame_p95 = [r["frameP95"] for r in active if num(r.get("frameP95"))]
    # v0.4.2：窗口值优先；旧样本只有 frameMax（历史值），单独标注，不能混用。
    frame_max_win = [r["frameMaxWindow"] for r in active if num(r.get("frameMaxWindow"))]
    frame_max_all = [
        r.get("frameMaxAll") if num(r.get("frameMaxAll")) else r.get("frameMax")
        for r in active
        if num(r.get("frameMaxAll")) or num(r.get("frameMax"))
    ]
    frame_max_legacy = [r["frameMax"] for r in active if num(r.get("frameMax"))]
    longtasks = [r["longTasks"] for r in active if num(r.get("longTasks"))]
    max_long = [r["maxLongTask"] for r in active if num(r.get("maxLongTask"))]
    heaps = [r["heapMB"] for r in rows if num(r.get("heapMB"))]
    doms = [r["dom"] for r in rows if num(r.get("dom"))]
    errs = [r["errs"] for r in rows if num(r.get("errs"))]
    miss = [r for r in rows if r.get("miss")]

    sampled = sum(r.get("samples") or 0 for r in active)
    print("== 汇总 ==")
    print_host_mask(rows)
    print(f"  活跃采样：{len(active)} 条（可见窗口）"
          + (f"，其中 {len(growth)} 条按「可见会话 DOM 比上次增长」计入" if growth else "")
          + (f"（这 {growth_only} 条无投影提交，不计入提交率）" if growth_only else "")
          + (f"，另有 {len(all_active) - len(frame_active)} 条后台窗口样本已排除"
             if len(all_active) > len(frame_active) else ""))
    if active:
        if dts:
            # 标称间隔以样本里的 settings.collectSec 为准（面板可调），
            # 不能硬编码 5s —— 否则用户改成 30s 后，报告会把正常偏差说成"主进程被拖慢"。
            nominal = None
            for r in reversed(rows):
                s = r.get("settings")
                if isinstance(s, dict) and num(s.get("collectSec")):
                    nominal = s["collectSec"]
                    break
            nominal_txt = f"{nominal}s" if nominal is not None else "未知"
            print(f"  采样实际间隔：中位 {pct(dts, 0.5):.1f}s（标称 {nominal_txt}，偏差=主进程被拖慢）")
        print(f"  投影提交率：P50={fmt(round(pct(rates, 0.5), 1) if rates else None, ' 次/s')}"
              f"  P95={fmt(round(pct(rates, 0.95), 1) if rates else None, ' 次/s')}")
        print(f"    （这是宿主每秒重渲染 pane 的次数，是负载指标；数值越高越吃力）")

        if frame_p95:
            print(f"  真实帧间隔（rAF）：P95={fmt(pct(frame_p95, 0.95), 'ms')}"
                  f"  最差样本={fmt(max(frame_p95), 'ms')}")
            if frame_max_win:
                print(f"  单帧最长（30s 窗口）：{fmt(max(frame_max_win), 'ms')}")
            elif frame_max_legacy:
                print(f"  单帧最长（旧样本为历史值）：{fmt(max(frame_max_legacy), 'ms')}")
            else:
                print("  单帧最长（30s 窗口）：-")
            if frame_max_all:
                print(f"  历史最长（attach/切会话以来）：{fmt(max(frame_max_all), 'ms')}")
        else:
            print(f"  {WARN} 无 rAF 帧数据（旧版本观测脚本写入的样本）")

        if longtasks:
            total_lt = sum(longtasks)
            print(f"  长任务（>50ms）：共 {total_lt} 次"
                  f"  最长 {fmt(max(max_long) if max_long else None, 'ms')}")
            if total_lt == 0:
                print(f"    （没有长任务说明主线程没被单次阻塞；卡感可能来自累计派生成本）")
        else:
            print(f"  {WARN} 无长任务数据")

        if sampled and sampled < 20:
            print(f"  {WARN} 样本仅 {sampled} 个，P95 无统计意义（需 >=20），建议跑久一点再看")
    else:
        print(f"  {INFO} 没有活跃采样：还没有会话在流式输出。发条消息让它跑起来再看。")

    # v0.3.1 滚动/输入诊断放在 active 判断之外：纯滚动不产生投影提交
    # （frames 恒为 0），放进去会被整体吞掉，正好错过滚动 A/B 的核心场景。
    print_scroll_diag(rows)
    # v0.3.2：多会话归因与 loadOlder 明细也独立于 active 判断。
    print_session_diag(rows)
    # v0.4.3 P0：切换归因独立于 active 判断（纯切换不产生投影提交）。
    print_switch_diag(rows)
    # v0.4.4：切换回填大页实验的健康计数（默认关闭）。
    print_switch_page(rows)
    # v0.3.3：侧栏开合与回前台同样独立，面板常开但 0 提交的样本也要纳入。
    print_pane_diag(rows)
    # v0.4.5：浏览器面板/焦点归因（只读；与侧栏段分开，避免把回前台当浏览器常开）。
    print_browser_diag(rows)
    # v0.3.4：卡顿来源定位与翻页降频计数同样独立于 active 判断。
    print_laf_diag(rows)
    # v0.4.0：第三方定时器的长回调归因（默认关闭的实验）。
    print_timer_diag(rows)
    # v0.4.6：长帧四类构成、画面跳动、左栏、自动补页、节流窗口（全部只读）。
    print_laf_composition(rows)
    print_jump_diag(rows)
    print_nav_diag(rows)
    print_loadolder_agg(rows)
    print_storm_diag(rows)

    if rows:
        print(f"  静止占比：{len(idle) * 100 // len(rows)}%")

    # v0.2 修复状态：只取最后一条带 fix 字段的样本
    fix_row = None
    for r in reversed(rows):
        if isinstance(r.get("fix"), dict):
            fix_row = r["fix"]
            break
    if fix_row:
        if not fix_row.get("on"):
            print(f"  性能开关：节流 关（用户关闭）")
        elif fix_row.get("applied"):
            print(f"  性能开关：节流 开 {fix_row.get('ms')}ms · 已生效")
        else:
            print(f"  性能开关：节流 开 {fix_row.get('ms')}ms · {WARN} 未生效"
                  f"（{fix_row.get('why') or '等待会话挂载'}）")
        # 装了不等于宿主走这条路：命中数才是"节流真的在拦通知"的证据
        hits = fix_row.get("hits")
        if fix_row.get("applied") and num(hits):
            if hits > 0:
                print(f"    包装命中：累计 {hits} 次通知（宿主确实经过被包装的 subscribe）")
            else:
                print(f"    {WARN} 包装已装但命中 0 次：宿主可能持有包装前的 subscribe 引用，"
                      f"节流实际未生效")
        # v0.3：实际窗口可能被自适应/切会话冷静期抬升
        eff = fix_row.get("eff")
        base = fix_row.get("ms")
        if fix_row.get("on") and num(eff) and num(base) and eff != base:
            print(f"    实际窗口：{eff}ms（基础 {base}ms，自适应/切会话冷静期已抬升）")
        # v0.3：大历史会话保护独立于节流，单独报状态与拦截次数
        if fix_row.get("big") is False:
            print("    大历史会话保护：关（用户关闭）")
        elif fix_row.get("bigApplied"):
            print(f"    大历史会话保护：已装 · 累计拦下 {fix_row.get('blocked') or 0} 次全量补拉")
        elif fix_row.get("big"):
            print("    大历史会话保护：待装（还没找到会话 store）")
    else:
        print(f"  性能开关：{INFO} 本版样本没带 fix 字段（观测脚本旧版本）")
    if heaps:
        print(f"  渲染进程 JS 堆：峰值 {max(heaps)} MB / 中位 {pct(heaps, 0.5)} MB")
        print(f"    （performance.memory 是 Chromium 粗粒度分桶值，仅供趋势参考）")
    if doms:
        print(f"  DOM 节点：峰值 {max(doms)}（会话时间线是虚拟化的，此值不随历史长度增长）")
    if errs:
        print(f"  observer 异常计数：峰值 {max(errs)}"
              + (f"  {BAD} 接近自禁用阈值" if max(errs) >= 40 else ""))
    if miss:
        reasons = {}
        for r in miss:
            raw = r.get("miss")
            k = "未注明原因" if raw is True else str(raw)
            reasons[k] = reasons.get(k, 0) + 1
        print(f"  {WARN} 锚点丢失采样：{len(miss)} 条 {reasons}")
    print()

    # 每窗口最近 10 条
    by_win: dict = {}
    for r in rows:
        by_win.setdefault(r.get("win"), []).append(r)
    for win, wrows in sorted(by_win.items(), key=lambda kv: (kv[0] is None, kv[0])):
        print(f"== 窗口 {win} 最近 10 条 ==")
        print("  时间      会话      提交/s  提交间隔P95ms  帧P95ms  帧MAXms  堆MB  长任务")
        for r in wrows[-10:]:
            import time as _t
            ts = _t.strftime("%H:%M:%S", _t.localtime((r.get("t") or 0) / 1000))
            sid = str(r.get("sid") or "-")[:8]
            fr = r.get("frames")
            dt = r.get("dt")
            rate_v = (round(fr / dt, 1) if num(fr) and num(dt) and dt > 0
                      else (round(fr / 5.0, 1) if num(fr) else "-"))
            print(f"  {ts}  {sid:8s}  {str(rate_v):>6s}  {str(r.get('commitP95')):>13s}  "
                  f"{str(r.get('frameP95')):>7s}  {str(r.get('frameMax')):>7s}  "
                  f"{str(r.get('heapMB')):>4s}  {str(r.get('longTasks')):>5s}")
        print()

    print("[lagfix] 判读口径：")
    print("  · 真实帧间隔 P95 > 50ms 或 单帧最长 > 200ms  → 用户能感知到卡")
    print("  · 长任务次数 > 0 → 主线程被单次阻塞，与卡顿直接相关")
    print("  · 投影提交率高但帧间隔正常 → 宿主在勤快重渲染，暂未卡死")
    print("[lagfix] v0.4.6：宿主升到 4.0 / 4.1 之后，时间线消息层已经没有渐隐——「滚动时关闭消息层遮罩」在新宿主上会自己检查并停用（开关保留，说明文字写明「自动停用」）。归因更可信：长帧明细补上最贵脚本的函数名、触发类型，以及「样式布局之前 / 之后」两段时长；插件自己的回调单独计时（self），样本带宿主版本；整份日志里都认不出插件自己的帧时，报告会提示「源码地址未生效」。新增「画面跳动归因」（只读、默认开）：相邻两次滚动位移 ≥120px 且前 200ms 没有输入时记一次，分成跟随输出 / 紧跟补页 / 回到底部 / 其它，用来回答「卡的时候画面为什么跳」；同时只读左栏条目的顺序和滚动位置，不改滚动位置、不拦截按键、不读标题与项目名。报告新增「长帧构成」「画面跳动」「左栏」「自动补页」「节流窗口」，「是否在输出」补上「可见会话 DOM 在增长」。日志轮转不再覆盖旧归档（.1、.2…），同样的上限下留存从「每天的最后几小时」变成「最近约半天的连续数据」，更早的几天会先被清掉；想留更久把上限调到 100MB。新增实验「连续卡顿时放慢刷新」（默认关闭）：10 秒内 ≥6 帧 ≥100ms 长帧时，通知窗口至少 300ms，不跳过、不丢通知。不改任何现有缓解项的行为与默认值。")
    print("[lagfix] v0.4.5：新增「浏览器面板与回前台归因」（只读）——样本记录窗口是否有前台焦点、当前选中的浏览器标签页里是否有 guest，报告把稳定浏览器、回前台 3 秒、无焦点分开，并并列宿主帧与宿主 LoAF，避免把回前台/加载尖峰误判成浏览器常开，也不把宿主长帧冒充 guest 页面内部；不新增开关、不改任何行为。v0.4.4：新增「切换后大页补页 · 实验」（默认关闭）——真实会话切换后的 30 秒内，每次自动补历史从 60 行提到 120 行，减少来回次数；超过 3000 行或 30 秒后自动回到 60 行，不跳过、不合并、不改会话数据。切换记录新增实际补页行数，用于按每 1000 行归一化对比；报告新增该实验的生效/原样计数。v0.4.3：新增「切换会话归因」（只读、默认开）——每次切换记一条：切换后 2 秒的帧切片、30 秒内的长帧与补页次数，以及切换前后的 DOM/回合对比，用来回答「切换后卡了多久、之后补了多少历史」；不改切换行为。修复「大会话翻页降频」在 ZCode 3.18.2 上永不生效的触发判定（改为距最近一次时间线滚动 2 秒内才计时，首调与挂载 5 秒内一律放行以保护宿主的冷快照补拉），并增加全天累计计数；补页批量（O8b）退役，旧日志里的历史计数仍显示并标注已退役。默认开关与 v0.4.2 一致，仅新增只读的 switchDiagOn。v0.4.2：修正观测口径与包装器生命周期——帧统计按最近 30 秒窗口计算并区分「窗口最长 / 历史最长」；宿主运行期替换订阅或全量补拉实现时不再误覆盖，定时器归因失配时如实标记「计数不可用」；报告对关闭态、明细代际和异常时间戳做了一致性处理。没有新增缓解项，默认开关与 v0.4.1 一致。v0.4.1：角标「有新版本」红点移到设置齿轮右上角，像未读提醒一样贴在按钮角上，不占文字空间、不挡点击；显示条件与检查逻辑不变。v0.4.0：新增「第三方定时器归因 · 实验」（默认关闭）——只记录单次运行超过 50ms 的定时任务：耗时、原定间隔、回调名和调用点（只留文件名与行号），用来判断卡顿是否来自外部插件的定时刷新；不改定时器时机，不读任务参数或对话内容。补页批量改为自适应（v0.4.3 已退役）：已显示超过 3000 行时每页最多 120 行，连续快速上翻（间隔不到 600ms）自动回到 60 行，不跳过、不删除、不改消息顺序。v0.3.10：修复更新红点实际不可见。v0.3.9：设置面板保持滚动位置、打开时接管键盘焦点并在关闭后归还；修复宿主替换 subscribe 时被误覆盖的风险。v0.3.8：日志清理加固——只删白名单内的旧日志，校验真实日期、目录类型、普通文件非链接与 10 分钟最小年龄；宁可超预算也不误删。v0.3.7 起支持小红点与可选自动检查更新（默认关闭、24 小时内最多一次，只请求公开 GitHub Releases）。仍不读消息正文、不写 store；角标常驻，Ctrl+Alt+L 或 __lagfixSettings() 随时打开设置。")
    print()
    print_logs()
    return 0


if __name__ == "__main__":
    sys.exit(main())

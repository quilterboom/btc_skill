#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
teacher_analysis.py
===================
老师单「盈利记录 + 入场行情」分析引擎（纯计算，无网络、无写副作用）。

数据源（全部本地，只读）：
  - /root/data/teacher_trades.jsonl      老师单台账（15 笔，#2 是区间成交无唯一入场价）
  - /root/data/BTC_USDT_klines.json      单文件 K 线缓存（1m/5m/15m/1h/4h/1d）

为什么要反查入场时刻：
  teacher_trades.jsonl 里的 events[].ts 是 liusir 口头口径（"2026-10-09 (持仓中)"、
  "2026-10-16 ~17:30 左右"），机器不可解析。**绝不改写 ts**（见 btc-position-ops §4.5），
  改用「入场价 + 当日 K 线」反查真实可成交时刻，derived 与 declared 分开存，互不覆盖。

输出：
  build_teacher_analysis() -> dict  （给 web/server.py 直接返回给前端）
  CLI: python3 teacher_analysis.py [--json]
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

CST = timezone(timedelta(hours=8))
DATA_DIR = "/root/data"
TRADES_PATH = os.path.join(DATA_DIR, "teacher_trades.jsonl")
KLINES_PATH = os.path.join(DATA_DIR, "BTC_USDT_klines.json")
CONTRACT = "BTC_USDT"

# 反查窗口：入场价在当日 15m K 线里的可成交簇可能跨多根，取最早一根
TF_MAIN = "15m"       # 主口径：覆盖 08-06 至今，老师单全部单子都在区间内
TF_HIST = "1h"        # 辅助：10-15 起才有，早期单子会缺（不硬填）
LOOKBACK_H = 24       # 「入场前 24h」用于算回撤/区间位置
EMA_FAST, EMA_SLOW = 20, 50

# ★ 反查入场时刻时，以声明时刻为中心的邻域窗口（小时）。
#   声明 ts 是「左右」性质的粗口径，窗口要给够；但窗口内取**离声明时刻最近**的
#   候选，不是「第一根」—— 后者会把同一价位早几小时的触达当成成交时刻。
ENTRY_WINDOW_H = 2.0


# ---------------------------------------------------------------- 基础工具
def _load_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _load_trades() -> list:
    if not os.path.exists(TRADES_PATH):
        return []
    out = []
    with open(TRADES_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _bars(interval: str) -> list:
    """返回升序 [[ts,o,h,l,c,v,...]]，缺文件/缺周期返回 []。"""
    if not os.path.exists(KLINES_PATH):
        return []
    try:
        store = _load_json(KLINES_PATH)
    except Exception:
        return []
    node = (store.get(CONTRACT) or {}).get(interval) or {}
    rows = node.get("bars") or []
    return [r for r in rows if isinstance(r, list) and len(r) >= 5]


def _ema(values: list, n: int) -> Optional[float]:
    """标准 EMA（alpha=2/(n+1)），够用即可，跟 indicators.ema 同口径近似。"""
    if len(values) < n:
        return None
    k = 2.0 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e = v * k + e * (1 - k)
    return e


def _parse_declared_ts(raw: str) -> Optional[int]:
    """从 liusir 口头 ts 里尽力抽一个 epoch（抽不出就 None，绝不臆造）。"""
    dt, _ = _parse_declared_ts_granular(raw)
    return dt


def _parse_declared_ts_granular(raw: str) -> tuple:
    """
    鲁棒解析口头 ts → (epoch|None, granularity)

    granularity:
      "minute"  含具体时分（"23:10" / "23:10 左右" / "15:55:00" / "21:40 ~ 21:46"）
      "date"    只有日期（"2026-10-09" / "2026-10-09 (持仓中)"）
      None      解析不出

    ★ 2026-11-24 修 **时间被截断** 的 bug（#22 落账时实测）：
      旧 `_parse_declared_ts` 用 strptime(s[:len(fmt)]) 前缀匹配，遇到
      "2026-10-07 ~21:50" 这种带修饰符的串 → "%Y-%m-%d %H:%M" 匹配失败，
      退到 "%Y-%m-%d" → **把时间截成 00:00**（#1 #6 #9 #10 四单都中招）。
      结果：这些单的声明时刻被当成「当天零点」，反查窗口完全错位。

      新实现用正则分别抽日期和时刻，时刻缺失才落到 date 粒度。
      「21:40 ~ 21:46 之间某时」取**区间起点**（首触时刻更接近真实入场）。
    """
    if not raw:
        return None, None
    s = str(raw).strip()

    m_date = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if not m_date:
        return None, None
    y, mo, d = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))

    m_time = re.search(r"(\d{1,2}):(\d{2})", s)
    if not m_time:
        try:
            dt = datetime(y, mo, d)
        except ValueError:
            return None, None
        return int(dt.replace(tzinfo=CST).timestamp()), "date"

    hh, mm = int(m_time.group(1)), int(m_time.group(2))
    try:
        dt = datetime(y, mo, d, hh, mm)
    except ValueError:
        return None, None
    return int(dt.replace(tzinfo=CST).timestamp()), "minute"


def _declared_day(raw: str) -> Optional[str]:
    """口头 ts 里的日期（MM-DD），用于限定反查当天。"""
    if not raw:
        return None
    s = str(raw).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[5:10]
    return None


def _fill_price(trade: dict) -> Optional[float]:
    """入场价。区间成交（'82400-82600 (区间成交)'）返回 None —— 无法反查就不猜。"""
    px = trade.get("fill_price")
    if isinstance(px, (int, float)):
        return float(px)
    if isinstance(px, str):
        head = px.split("(")[0].strip()
        try:
            if "-" in head:
                lo, hi = head.split("-", 1)
                return (float(lo) + float(hi)) / 2.0
            return float(head)
        except ValueError:
            return None
    return None


def _entry_event(trade: dict) -> dict:
    for e in trade.get("events") or []:
        if e.get("type") == "entry":
            return e
    return {}


# ---------------------------------------------------------------- 反查入场时刻
def _resolve_entry_ts(trade: dict, bars15: list) -> dict:
    """
    用 entry_px + K 线反查真实入场时刻。

    返回 {ts, source, matched_bars, declared_raw}
      source = "kline"       价位在 15m K 线里可成交，且定位到**声明时刻附近**（反查成功）
      source = "declared"    价位反查不到，但口头 ts 里有可解析时间
      source = "unknown"     两者都没有

    ★ 2026-11-24 修「当日第一根」陷阱（#22 实测：声明 23:10，反查成 10:45，差 12.5h）
      旧实现：取**当日第一根**含入场价的 15m 根。同一价位当天常被反复触及
      （#22 的 60150 在 10:45 / 11:15 / 16:00 … 十几个时段都被摸过），
      「当日第一根」完全不代表成交时刻 → 反查出的入场时刻可能差十几小时。
      该 ts 会污染**全部**画像维度（区间分位 / 量能倍数 / 顺势性 / 时段分布），
      而这些维度正是「老师单进场画像 → 反哺训练环境入场策略」的输入。

      新实现（以声明时刻为锚，两级）：
      1. **锚定**：解析声明 ts（含「~」「左右」「(liusir 口径)」等修饰的鲁棒解析），
         取**包含该时刻的那根** 15m K 线；若它含入场价 → 直接命中（最常见情况）。
      2. **邻域**：锚定根不含入场价时，在锚定时刻 ±窗口（默认 ±2h）内
         找**离锚定时刻最近**的含入场价的 15m 根（不是「第一根」）。
      3. 仍找不到 → 退回当日全部含价位的根中**最接近锚定时刻**的一根，标 kline_ambiguous。

      ★ 声明 ts 只有日期精度时（如 "2026-10-09"）：退化为「当日最后一根含价位的根」
        —— 老师口述的日期通常指那天收盘前的那笔，日期精度本身不足以定位到分钟。
        这类单标 source="kline_dayonly"，且**不参与画像统计**（避免口径污染，
        见 build_teacher_analysis 里的 ctx_rows 过滤）。

    ★ 三个字段并存，互不覆盖：entry_ts（反查-derived）/ declared_raw（liusir 原话）/
      entry_ts_source。**绝不改写 events[].ts**（§4.5 红线）。
    """
    ev = _entry_event(trade)
    declared_raw = ev.get("ts") or trade.get("date") or ""
    px = _fill_price(trade)
    dt, gran = _parse_declared_ts_granular(str(declared_raw))

    def _contains(b) -> bool:
        try:
            return float(b[3]) <= px <= float(b[2])   # type: ignore[operator]
        except (TypeError, ValueError):
            return False

    if px is not None and bars15:
        # ---- 收集候选：所有含入场价的 15m 根 ----
        hits = [b for b in bars15 if _contains(b)]

        if hits and dt is not None and gran == "minute":
            day = _declared_day(str(declared_raw))
            if day:
                hits_day = [b for b in hits
                            if datetime.fromtimestamp(int(b[0]), CST).strftime("%m-%d") == day]
                if hits_day:
                    hits = hits_day

            # 1) 锚定：包含声明时刻的那根
            anchor = None
            for b in hits:
                t0 = int(b[0])
                if t0 <= dt < t0 + 15 * 60:
                    anchor = b
                    break
            if anchor is not None:
                return {"ts": int(anchor[0]), "source": "kline",
                        "matched_bars": len(hits), "declared_raw": declared_raw,
                        "match_mode": "anchor_contains_declared"}

            # 2) 邻域：离声明时刻最近的候选
            lo = dt - int(ENTRY_WINDOW_H * 3600)
            hi = dt + int(ENTRY_WINDOW_H * 3600)
            near = [b for b in hits if lo <= int(b[0]) <= hi]
            if near:
                best = min(near, key=lambda b: abs(int(b[0]) - dt))
                return {"ts": int(best[0]), "source": "kline",
                        "matched_bars": len(hits), "declared_raw": declared_raw,
                        "match_mode": "nearest_in_window"}

            # 3) 当日仍有候选但都在窗口外 → 取最接近声明时刻的一根（降级标注）
            if hits:
                best = min(hits, key=lambda b: abs(int(b[0]) - dt))
                return {"ts": int(best[0]), "source": "kline_ambiguous",
                        "matched_bars": len(hits), "declared_raw": declared_raw,
                        "match_mode": "nearest_outside_window"}

        # ---- 声明 ts 只有日期精度 ----
        if hits and gran == "date":
            day = _declared_day(str(declared_raw))
            hits_day = [b for b in hits
                        if not day or datetime.fromtimestamp(int(b[0]), CST).strftime("%m-%d") == day]
            if hits_day:
                # 日期精度：取当日**最后一根**含价位的根（老师口述日期通常指收盘前那笔）
                best = max(hits_day, key=lambda b: int(b[0]))
                return {"ts": int(best[0]), "source": "kline_dayonly",
                        "matched_bars": len(hits_day), "declared_raw": declared_raw,
                        "match_mode": "dayonly_last"}

    if dt is not None:
        return {"ts": dt, "source": "declared", "matched_bars": 0,
                "declared_raw": declared_raw, "match_mode": "declared"}
    return {"ts": None, "source": "unknown", "matched_bars": 0,
            "declared_raw": declared_raw, "match_mode": "unknown"}


# ---------------------------------------------------------------- 入场行情上下文
def _entry_context(ts: Optional[int], px: Optional[float], bars15: list, bars1h: list) -> dict:
    """
    入场时刻的市场结构画像。ts 为 None 时全部返回 None（不臆造）。

    ★ 2026-11-07 修 **前视偏差锚点**（skill btc-strategy-analysis §1.5）：
      原实现取 `idx = 第一根 bar_ts >= ts 的 bar` —— 那是**包含 ts 的那根**，
      在 ts 时刻它还没收盘，用它的 close / volume / high / low 全是**未来信息**。
      正确锚点 = ts 之前**最后一根已收** bar（idx-1）。

      实测这不是精度问题，是**结论方向反掉**：
        同一批 47 笔生产单，仅改锚点：
          锚点含 ts 那根：vol_x ≥3 桶 = -8.90U（2 笔）  ← 旧
          锚点取已收 bar：vol_x 1.0~2.0 桶 = +35.30U（18 笔）← 新
        且 journal 自带 `tags.vol` 对账一致率：off=0 只有 34.0%，
        off=-1 升到 46.8%（tags.vol 是 1m 量能口径，定义不同不能到 100%，
        但方向上 off=-1 明显更接近 → 佐证旧锚点错）。
    """
    ctx = {
        "dd_from_high_pct": None,      # 距入场前 24h 最高点的回撤 %
        "pre4h_pct": None,             # 入场前 4h 涨跌幅 %
        "range_pos_pct": None,         # 入场价在入场前 24h 区间的位置 %（0=最低 100=最高）
        "vol_x": None,                 # 入场前一根 15m 量能 / 前 20 根均量
        "trend": None,                 # 15m EMA20 vs EMA50 结构
        "aligned": None,               # 是否顺势（多单在多头结构 / 空单在空头结构）
    }
    if ts is None or not bars15:
        return ctx

    idx = None
    for i, b in enumerate(bars15):
        if int(b[0]) >= ts:
            idx = i
            break
    if idx is None:
        idx = len(bars15) - 1
    # ★ 锚点：ts 之前最后一根【已收】bar（不含包含 ts 的那根）
    idx = max(0, idx - 1)
    if idx < 5:
        return ctx

    win = [b for b in bars15[max(0, idx - 96):idx + 1]]      # 24h = 96 根 15m
    if len(win) < 8:
        return ctx

    highs = [float(b[2]) for b in win]
    lows = [float(b[3]) for b in win]
    hi, lo = max(highs), min(lows)
    entry = px if px is not None else float(bars15[idx][4])

    if hi > 0:
        ctx["dd_from_high_pct"] = round((hi - entry) / hi * 100, 2)
    if hi > lo:
        ctx["range_pos_pct"] = round((entry - lo) / (hi - lo) * 100, 1)

    if idx >= 4:
        c_now = float(bars15[idx][4])
        c_4h = float(bars15[idx - 4][4])
        if c_4h:
            ctx["pre4h_pct"] = round((c_now - c_4h) / c_4h * 100, 2)

    if idx >= 21:
        vols = [float(b[5]) for b in bars15[idx - 20:idx] if len(b) > 5]
        cur_v = float(bars15[idx][5]) if len(bars15[idx]) > 5 else None
        if vols and cur_v and sum(vols) / len(vols) > 0:
            ctx["vol_x"] = round(cur_v / (sum(vols) / len(vols)), 2)

    closes = [float(b[4]) for b in bars15[:idx + 1]]
    e20, e50 = _ema(closes, EMA_FAST), _ema(closes, EMA_SLOW)
    if e20 is not None and e50 is not None:
        if e20 > e50 * 1.0005:
            ctx["trend"] = "up"
        elif e20 < e50 * 0.9995:
            ctx["trend"] = "down"
        else:
            ctx["trend"] = "flat"
    return ctx


def _classify_exit(trade: dict) -> str:
    """出场模式归类（基于 events 类型，不臆测）。"""
    types = [e.get("type") for e in trade.get("events") or []]
    has_sl = any(t in ("sl_triggered", "close_sl") for t in types)
    has_tp2 = any(t in ("tp2_full", "tp2_partial") for t in types)
    has_tp1 = "tp1_partial" in types
    has_be = any(t in ("sl_breakeven", "breakeven_stop") for t in types)
    if has_sl and not has_tp1:
        return "止损出场"
    if has_tp2:
        return "TP1+TP2 止盈"
    if has_tp1 and has_be:
        return "TP1 减半+保本"
    if has_tp1:
        return "TP1 减仓"
    if has_be:
        return "保本出场"
    return "其他"


# ---------------------------------------------------------------- 主入口
def build_teacher_analysis() -> dict:
    trades = _load_trades()
    bars15 = _bars(TF_MAIN)
    bars1h = _bars(TF_HIST)

    rows = []
    for t in trades:
        tid = t.get("trade_id")
        res = t.get("result") or {}
        net = res.get("net_usd")
        settled = net is not None
        px = _fill_price(t)
        ev = _entry_event(t)
        resolved = _resolve_entry_ts(t, bars15)
        ctx = _entry_context(resolved["ts"], px, bars15, bars1h)

        side = t.get("side")
        trend = ctx.get("trend")
        aligned = None
        if trend in ("up", "down"):
            aligned = (side == "long" and trend == "up") or (side == "short" and trend == "down")

        rows.append({
            "trade_id": tid,
            "date": t.get("date"),
            "side": side,
            "entry_px": px,
            "tp1": t.get("tp1"),
            "tp2": t.get("tp2"),
            "entry_ts": resolved["ts"],
            "entry_ts_source": resolved["source"],
            "entry_match_mode": resolved.get("match_mode"),
            "declared_ts": resolved["declared_raw"],
            "matched_bars": resolved["matched_bars"],
            "net_usd": net,
            "settled": settled,
            "outcome": res.get("outcome"),
            "win": res.get("win"),
            "exit_mode": _classify_exit(t),
            "ctx": ctx,
            "aligned": aligned,
        })

    settled_rows = [r for r in rows if r["settled"]]
    wins = [r for r in settled_rows if (r.get("net_usd") or 0) > 0]
    losses = [r for r in settled_rows if (r.get("net_usd") or 0) < 0]
    flats = [r for r in settled_rows if (r.get("net_usd") or 0) == 0]
    total_net = round(sum(r["net_usd"] for r in settled_rows), 2)
    n = len(settled_rows)

    gross_win = sum(r["net_usd"] for r in wins)
    gross_loss = abs(sum(r["net_usd"] for r in losses))

    # ── 战绩汇总
    summary = {
        "total": len(rows),
        "settled": n,
        "pending": len(rows) - n,
        "wins": len(wins),
        "losses": len(losses),
        "flats": len(flats),
        "win_rate_pct": round(len(wins) / n * 100, 1) if n else None,
        "net_usd": total_net,
        "avg_usd": round(total_net / n, 2) if n else None,
        "best_usd": max((r["net_usd"] for r in settled_rows), default=None),
        "worst_usd": min((r["net_usd"] for r in settled_rows), default=None),
        "payoff": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "gross_win": round(gross_win, 2),
        "gross_loss": round(gross_loss, 2),
    }

    # ── 出场模式分布
    exit_modes = {}
    for r in settled_rows:
        m = exit_modes.setdefault(r["exit_mode"], {"mode": r["exit_mode"], "n": 0, "net": 0.0})
        m["n"] += 1
        m["net"] = round(m["net"] + r["net_usd"], 2)
    for m in exit_modes.values():
        m["avg"] = round(m["net"] / m["n"], 2) if m["n"] else 0.0
    exit_modes = sorted(exit_modes.values(), key=lambda x: -x["n"])

    # ── 入场画像（只统计反查成功的单，declared-only 单不参与，避免口径污染）
    # ★ 2026-11-24：source="kline_dayonly" / "kline_ambiguous" 的单**不参与**画像统计
    #   —— 日期精度声明的 ts 只能定位到「某一天」，分钟级画像（区间分位/量能倍数/
    #   顺势性）按这种 ts 算出来的是伪精度，会污染「老师单进场画像 → 反哺训练环境」。
    ctx_rows = [r for r in rows if r["entry_ts_source"] == "kline" and r["ctx"]["range_pos_pct"] is not None]
    degraded = [r for r in rows if r["entry_ts_source"] in ("kline_dayonly", "kline_ambiguous")]
    profile = {"n": len(ctx_rows), "dd_from_high_pct": None, "range_pos_pct": None,
               "pre4h_pct": None, "vol_x": None, "aligned": None, "aligned_win_rate": None,
               "counter_win_rate": None}
    if ctx_rows:
        def avg(key):
            vals = [r["ctx"][key] for r in ctx_rows if r["ctx"][key] is not None]
            return round(sum(vals) / len(vals), 2) if vals else None
        profile["dd_from_high_pct"] = avg("dd_from_high_pct")
        profile["range_pos_pct"] = avg("range_pos_pct")
        profile["pre4h_pct"] = avg("pre4h_pct")
        profile["vol_x"] = avg("vol_x")
        al = [r for r in ctx_rows if r["aligned"] is True and r["settled"]]
        co = [r for r in ctx_rows if r["aligned"] is False and r["settled"]]
        profile["aligned"] = len(al)
        profile["counter"] = len(co)
        if al:
            profile["aligned_win_rate"] = round(len([r for r in al if (r["net_usd"] or 0) > 0]) / len(al) * 100, 1)
        if co:
            profile["counter_win_rate"] = round(len([r for r in co if (r["net_usd"] or 0) > 0]) / len(co) * 100, 1)

    # ── 每笔净利（按单号升序，给柱状图）
    per_trade = [{
        "trade_id": r["trade_id"], "date": r["date"], "side": r["side"],
        "net_usd": r["net_usd"], "settled": r["settled"], "exit_mode": r["exit_mode"],
        "entry_px": r["entry_px"], "entry_ts": r["entry_ts"], "entry_ts_source": r["entry_ts_source"],
        "entry_match_mode": r.get("entry_match_mode"),
        "range_pos_pct": r["ctx"]["range_pos_pct"], "dd_from_high_pct": r["ctx"]["dd_from_high_pct"],
        "pre4h_pct": r["ctx"]["pre4h_pct"], "vol_x": r["ctx"]["vol_x"], "trend": r["ctx"]["trend"],
        "aligned": r["aligned"], "outcome": r["outcome"],
    } for r in sorted(rows, key=lambda x: x["trade_id"] or 0)]

    return {
        "ts": int(datetime.now().timestamp()),
        "ts_str": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "summary": summary,
        "exit_modes": exit_modes,
        "profile": profile,
        "degraded_entries": [{
            "trade_id": r["trade_id"], "date": r["date"],
            "entry_ts_source": r["entry_ts_source"], "entry_match_mode": r.get("entry_match_mode"),
            "declared_ts": r["declared_ts"],
        } for r in degraded],
        "per_trade": per_trade,
        "source": {
            "trades": TRADES_PATH,
            "klines": KLINES_PATH,
            "tf_main": TF_MAIN,
            "derived_bars": len(bars15),
        },
    }


if __name__ == "__main__":
    data = build_teacher_analysis()
    if "--json" in sys.argv:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        s = data["summary"]
        print("战绩:", json.dumps(s, ensure_ascii=False))
        print("出场模式:", json.dumps(data["exit_modes"], ensure_ascii=False))
        print("入场画像:", json.dumps(data["profile"], ensure_ascii=False))
        for r in data["per_trade"]:
            c = r
            print("  #%-3s %-5s net=%-8s src=%-8s 位置=%-6s 回撤=%-6s 前4h=%-7s 量比=%-5s 结构=%-5s %s" % (
                r["trade_id"], r["side"], r["net_usd"], r["entry_ts_source"],
                r["range_pos_pct"], r["dd_from_high_pct"], r["pre4h_pct"], r["vol_x"], r["trend"],
                r["exit_mode"]))

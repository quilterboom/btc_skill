#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
weekly_diagnostics.py —— 周报诊断（全部走现成权威口径，不自建）

## 为什么需要

`weekly_sync.py` 原先生成的「优化建议」是**硬编码模板**（sl_pct 0.4%→0.1%、
tp2_pct 2.9%→2.5% 等），与本周数据无关，也没有回测数字。
liusir 2026-10-13 拍板：「策略改动落地前要回测数据，没数字不下结论」。

本模块提供**可复算的诊断数字**，让建议建立在账本事实上：

| 函数 | 回答的问题 |
|---|---|
| `fee_drag()` | 手续费吃掉了多少？每笔毛期望 vs 4.85U 手续费 |
| `path_breakdown()` | 按出场路径（TP1 / EMA预警 / guard / 其他）分组的毛净值与持仓时长 |
| `ema_entry_precondition()` | 进场时 EMA 跌破条件是否**已经成立**（=预警其实没在预警） |
| `ema_trigger_latency()` | 预警触发延迟 + 触发时浮盈（点数） |
| `tp1_path_stats()` | 唯一健康路径（TP1 命中）的毛收益与持仓时长 |

## 口径（与 skill 一致）

- 记录集 = `weekly_scope.trusted_records`（剔测试/幽灵成交/出场重写/双胞胎 ∩ 当前代）
- 净值 = `cost_basis_view.effective_net`（真实成交价口径）
- 毛盈亏 = `gross_usd_fill_basis` 优先、`gross_usd` 兜底
- EMA = `indicators.ema` 同口径（SMA 种子，不是首值）
- EMA 判定用**已收盘**的最后一根（bar_ts + step <= ts），避免用到未收盘 bar

## 用法

    cd /root/skills/btc-gate-intraday-strategy/scripts
    python3 weekly_diagnostics.py [--env prod|train|both] [--days 14]
"""
from __future__ import annotations

import argparse
import bisect
import json
import statistics
import sys
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
for _p in (ROOT / "scripts", ROOT / "web"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from cost_basis_view import effective_net  # noqa: E402
from weekly_scope import trusted_records, PROD_JOURNAL, TRAIN_JOURNAL  # noqa: E402

FEE_USD = 4.85
STEP = {"5m": 300, "15m": 900}


# ------------------------------------------------------------------ 基础取数
def _gross(r: dict) -> float:
    g = r.get("gross_usd_fill_basis")
    if g is None:
        g = r.get("gross_usd")
    try:
        return float(g) if g is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _net(r: dict) -> float:
    try:
        return float(effective_net(r) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _hold_h(r: dict) -> float | None:
    ft, et = r.get("fill_ts"), r.get("exit_ts")
    # ★ 用 `is None` 而不是真值判断：fill_ts=0（1970 纪元）虽罕见但合法，
    #   `not ft` 会把它当成「缺字段」静默丢掉 → 持仓时长统计少样本。
    if ft is None or et is None:
        return None
    try:
        return (int(et) - int(ft)) / 3600.0
    except (TypeError, ValueError):
        return None


def _path(r: dict) -> str:
    """出场路径分类（互斥，优先级 guard > TP1 > EMA > 其他）。"""
    if r.get("guard_partial_done"):
        return "guard 主动防御"
    if r.get("tp1_hit"):
        return "TP1 命中"
    if r.get("ema_warning_done"):
        return "EMA 预警"
    return "其他（直出 SL/TP）"


# ------------------------------------------------------------------ EMA 判定
def _ema(closes: list, n: int) -> float | None:
    """SMA 种子（与 indicators.ema 同口径）。"""
    if len(closes) < n:
        return None
    k = 2.0 / (n + 1.0)
    v = sum(closes[:n]) / n
    for x in closes[n:]:
        v = x * k + v * (1 - k)
    return v


class _EmaFrame:
    """某周期的 EMA 判定（只用**已收盘**的 bar）。"""

    def __init__(self, tf: str):
        import kline_store
        bars, _ = kline_store.load_bars("/root/data", "BTC_USDT", tf)
        self.tf = tf
        self.step = STEP[tf]
        self.ts = [int(b[0]) for b in bars]
        self.closes = [float(b[4]) for b in bars]

    def _closed_idx(self, ts: int) -> int:
        """最后一根 bar_ts + step <= ts 的下标（未收盘的不用）。"""
        lo, hi = 0, len(self.ts)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.ts[mid] + self.step <= ts:
                lo = mid + 1
            else:
                hi = mid
        return lo - 1

    def below(self, ts: int, side: str = "long") -> bool | None:
        i = self._closed_idx(ts)
        if i < 0:
            return None
        w = self.closes[max(0, i - 199): i + 1]
        if len(w) < 170:
            return None
        e144 = _ema(w, 144)
        e169 = _ema(w, 169)
        if e144 is None or e169 is None:
            return None
        c = w[-1]
        if side == "long":
            return c < e144 and c < e169
        return c > e144 and c > e169


# ------------------------------------------------------------------ 诊断
def fee_drag(records: list) -> dict:
    """手续费 vs 毛盈亏：策略有没有「每笔赚得够手续费」的 edge。"""
    n = len(records)
    gross = sum(_gross(r) for r in records)
    net = sum(_net(r) for r in records)
    fees = FEE_USD * n
    return {
        "n": n,
        "gross_usd": round(gross, 2),
        "net_usd": round(net, 2),
        "fees_usd": round(-fees, 2),
        "avg_gross_usd": round(gross / n, 2) if n else 0.0,
        "avg_net_usd": round(net / n, 2) if n else 0.0,
        "fee_per_trade": FEE_USD,
        "gross_above_fee": (gross / n) > FEE_USD if n else False,
    }


def path_breakdown(records: list) -> dict:
    """按出场路径分组：毛净值 / 净净值 / 持仓中位。"""
    agg: dict = {}
    for r in records:
        p = _path(r)
        a = agg.setdefault(p, {"n": 0, "gross": 0.0, "net": 0.0, "holds": []})
        a["n"] += 1
        a["gross"] += _gross(r)
        a["net"] += _net(r)
        h = _hold_h(r)
        if h is not None:
            a["holds"].append(h)
    out = {}
    for p, a in agg.items():
        holds = a["holds"]
        out[p] = {
            "n": a["n"],
            "gross_usd": round(a["gross"], 2),
            "net_usd": round(a["net"], 2),
            "avg_gross_usd": round(a["gross"] / a["n"], 2) if a["n"] else 0.0,
            "hold_median_h": round(statistics.median(holds), 2) if holds else None,
        }
    return out


def ema_entry_precondition(records: list, f5: _EmaFrame, f15: _EmaFrame) -> dict:
    """进场时 EMA 跌破条件是否**已经成立**。

    成立 = 预警的「前提」在进场那一刻就已满足 → 预警无法区分「刚跌破」和
    「一直在跌」，它退化成「第一个盈利 tick 就减仓」。
    """
    checkable = established = 0
    for r in records:
        ft = r.get("fill_ts")
        side = r.get("side")
        if not (ft and side):
            continue
        b5 = f5.below(int(ft), side)
        b15 = f15.below(int(ft), side)
        if b5 is None or b15 is None:
            continue
        checkable += 1
        established += 1 if (b5 and b15) else 0
    return {
        "checkable": checkable,
        "established": established,
        "pct": round(established / checkable * 100, 1) if checkable else None,
    }


def ema_trigger_latency(records: list) -> dict:
    """EMA 预警触发延迟 + 触发时浮盈（点数）。"""
    lat, pts = [], []
    for r in records:
        if not r.get("ema_warning_done"):
            continue
        ft, wt = r.get("fill_ts"), r.get("ema_warning_ts")
        if ft and wt:
            try:
                lat.append(int(wt) - int(ft))
            except (TypeError, ValueError):
                pass
        wp, fp = r.get("ema_warning_px"), r.get("fill_px")
        if wp and fp and r.get("side"):
            try:
                d = (float(wp) - float(fp)) * (1 if r.get("side") == "long" else -1)
                pts.append(round(d, 1))
            except (TypeError, ValueError):
                pass
    return {
        "n": len(lat),
        "latency_median_s": round(statistics.median(lat), 1) if lat else None,
        "latency_min_s": min(lat) if lat else None,
        "latency_max_s": max(lat) if lat else None,
        "profit_pts_median": round(statistics.median(pts), 1) if pts else None,
        "profit_pts_min": min(pts) if pts else None,
        "profit_pts_max": max(pts) if pts else None,
    }


def tp1_path_stats(records: list) -> dict:
    """TP1 命中 vs 未命中：毛收益 + 持仓时长（唯一健康路径的画像）。"""
    res = {}
    for label, sel in (("tp1_hit", lambda r: bool(r.get("tp1_hit"))),
                       ("no_tp1", lambda r: not r.get("tp1_hit"))):
        g = [r for r in records if sel(r)]
        holds = [h for h in (_hold_h(r) for r in g) if h is not None]
        res[label] = {
            "n": len(g),
            "gross_usd": round(sum(_gross(r) for r in g), 2),
            "avg_gross_usd": round(sum(_gross(r) for r in g) / len(g), 2) if g else 0.0,
            "hold_median_h": round(statistics.median(holds), 2) if holds else None,
        }
    return res


def diagnose(records: list) -> dict:
    """一次性跑完所有诊断。"""
    f5, f15 = _EmaFrame("5m"), _EmaFrame("15m")
    return {
        "fee_drag": fee_drag(records),
        "paths": path_breakdown(records),
        "ema_precondition": ema_entry_precondition(records, f5, f15),
        "ema_latency": ema_trigger_latency(records),
        "tp1": tp1_path_stats(records),
    }


# ------------------------------------------------------------------ CLI
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", choices=["prod", "train", "both"], default="both")
    ap.add_argument("--days", type=int, default=0, help="只看最近 N 天（0=全部）")
    args = ap.parse_args()

    import time
    envs = []
    if args.env in ("prod", "both"):
        envs.append(("生产", PROD_JOURNAL))
    if args.env in ("train", "both"):
        envs.append(("训练", TRAIN_JOURNAL))

    for label, path in envs:
        recs = trusted_records(path)
        if args.days:
            cut = time.time() - args.days * 86400
            recs = [r for r in recs if int(r.get("fill_ts") or 0) >= cut]
        d = diagnose(recs)
        print(f"\n{'=' * 68}\n### {label}（{len(recs)} 笔）\n{'=' * 68}")
        fd = d["fee_drag"]
        print(f"  手续费拖累: 毛 {fd['gross_usd']:+.2f}U  费 {fd['fees_usd']:.2f}U  "
              f"净 {fd['net_usd']:+.2f}U  每笔毛 {fd['avg_gross_usd']:+.2f}U "
              f"(手续费 {fd['fee_per_trade']}U/笔)")
        print("  出场路径:")
        for p, v in sorted(d["paths"].items(), key=lambda kv: -kv[1]["n"]):
            print(f"    {p:<18} n={v['n']:>3}  毛 {v['gross_usd']:>+9.2f}U  "
                  f"净 {v['net_usd']:>+9.2f}U  每笔毛 {v['avg_gross_usd']:>+7.2f}U  "
                  f"持仓中位 {v['hold_median_h']}h")
        ep = d["ema_precondition"]
        print(f"  EMA 预警前提在进场时已成立: {ep['established']}/{ep['checkable']} "
              f"({ep['pct']}%)  ← 越高说明预警越像「首个盈利 tick 就减仓」")
        el = d["ema_latency"]
        print(f"  EMA 预警延迟 中位 {el['latency_median_s']}s  触发时浮盈中位 "
              f"{el['profit_pts_median']} 点（{el['profit_pts_min']}~{el['profit_pts_max']}）")
        t = d["tp1"]
        print(f"  TP1 命中 n={t['tp1_hit']['n']} 每笔毛 {t['tp1_hit']['avg_gross_usd']:+.2f}U "
              f"持仓中位 {t['tp1_hit']['hold_median_h']}h | "
              f"未命中 n={t['no_tp1']['n']} 每笔毛 {t['no_tp1']['avg_gross_usd']:+.2f}U "
              f"持仓中位 {t['no_tp1']['hold_median_h']}h")
    return 0


if __name__ == "__main__":
    sys.exit(main())

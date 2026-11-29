#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
weekly_exit_counterfactual.py —— 出场机制反事实（带保真度自检）

## 为什么需要

2026-11-22 周报暴露一个问题：本周 17 笔全是「秒出场」，中位持仓 0.07h（4 分钟），
16/17 走 EMA 预警路径（减 70% + 推保本）。表面上「BE_STOPPED 94%」像策略问题，
但 weekly_sync 给的模板建议（sl_pct 0.4%→0.1% 保本 / tp2 2.9%→2.5%）**没有回测数据**，
按 skill 纪律（策略改动落地前必须回测）不能采纳。

本脚本给出**带数字**的反事实，用来回答：
  「EMA 预警（首个盈利 tick 就减 70% + 推保本）到底值不值？」

## 方法

- 复刻 production `position_tracker._settle_one` 的出场优先级：
  SL 先于 TP1 / 同根双触判 SL / EMA 预警那根不判 SL / EMA 预警后推 BE
- 成本基准 = `fill_px`（真实成交价），FEE_USD = 4.85，QUANT_MULT = 0.0001
- 引擎与 `indicators.ema` 同口径（SMA 种子，非首值）

## ★ 保真度自检（必须先过，否则结论作废）

对**账本已有的每笔**跑「A 档 = 现行逻辑」，结果必须≈账本 `net_usd`。
一致率 < 70% 或中位误差 > 2U → 引擎不可信 → 本脚本结论全部作废。

## 变体

| 变体 | 含义 |
|---|---|
| A | 现行逻辑（EMA 预警开、guard 开） |
| B | 关掉 EMA 预警 |
| C | EMA 预警保留，但**要求最小浮盈**才触发（`--min-profit` 点，默认 200） |
| D | 关掉 EMA 预警 + 关掉 guard 主动防御 |

## 用法

    cd /root/skills/btc-gate-intraday-strategy/scripts
    /root/.hermes/hermes-agent/venv/bin/python3 weekly_exit_counterfactual.py \
        [--days 14] [--min-profit 200] [--env prod|train|both]
"""
from __future__ import annotations

import argparse
import bisect
import json
import sys
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
for _p in (ROOT / "scripts", ROOT / "web"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from cost_basis_view import effective_net  # noqa: E402
from weekly_scope import trusted_records, PROD_JOURNAL, TRAIN_JOURNAL  # noqa: E402

FEE_USD = 4.85
QUANT_MULT = 0.0001
PARTS = 3
EMA_WARN_PARTIAL = 0.7
ADVERSE_MOVE_PCT = 0.003
ACTIVE_GUARD_MINUTES = 3


# ------------------------------------------------------------------ K 线
def _load_bars(tf: str) -> list:
    import kline_store
    bars, _ = kline_store.load_bars("/root/data", "BTC_USDT", tf)
    return sorted((list(b) for b in bars), key=lambda b: int(b[0]))


def _ema(closes: list, n: int) -> float | None:
    """SMA 种子（与 indicators.ema 同口径）—— 不是首值。"""
    if len(closes) < n:
        return None
    k = 2.0 / (n + 1.0)
    v = sum(closes[:n]) / n
    for x in closes[n:]:
        v = x * k + v * (1 - k)
    return v


class Frame:
    """某周期的 K 线 + as-of 时刻的 EMA 判定。"""

    def __init__(self, tf: str):
        self.tf = tf
        self.bars = _load_bars(tf)
        self.ts = [int(b[0]) for b in self.bars]
        self.closes = [float(b[4]) for b in self.bars]

    def ema_state(self, ts: int, side: str) -> tuple[bool, bool] | None:
        """复刻 position_tracker._compute_ema_state：取 ts 之前最后 200 根算 EMA144/169。

        ★ 生产实现用 `fetch_ohlcv(..., 200, cache=True)` = **最新** 200 根，
          对实时结算 ≈ 正确；本脚本用 as-of ts 的 200 根 = 更诚实的重建。
          两者差异会在保真度自检里体现。
        """
        i = bisect.bisect_right(self.ts, ts) - 1
        if i < 0:
            return None
        window = self.closes[max(0, i - 199): i + 1]
        if len(window) < 170:
            return None
        e144 = _ema(window, 144)
        e169 = _ema(window, 169)
        if e144 is None or e169 is None:
            return None
        close = window[-1]
        if side == "long":
            return (close < e144 and close < e169), (close < e144 and close < e169)
        return (close > e144 and close > e169), (close > e144 and close > e169)

    def close_at(self, ts: int) -> float | None:
        i = bisect.bisect_right(self.ts, ts) - 1
        return self.closes[i] if i >= 0 else None


# ------------------------------------------------------------------ 引擎
def replay(rec: dict, f1: Frame, f5: Frame, f15: Frame,
           ema_on: bool, guard_on: bool, min_profit_pts: float) -> dict | None:
    """单笔 1m 回放 → {net, outcome, exit_ts, exit_px, ema_px, parts}。

    复刻 production 出场优先级（position_tracker._settle_one）：
      · 成交当根不判 SL/TP
      · EMA 预警：盈利 且 5m+15m 同时跌破 EMA144/169 → 减 70% + 推 BE，**那根不判 SL**
      · TP1 触发：减 1/3 + 推 BE
      · 同根双触（TP1 未触发时）→ 判 SL
      · guard：进场 3min 内反向 0.3% → 减 50%（锁亏腿）+ 推 BE
    """
    side = rec.get("side")
    if side not in ("long", "short"):
        return None
    fill_px = rec.get("fill_px")
    fill_ts = int(rec.get("fill_ts") or 0)
    sl = rec.get("sl")
    tp1 = rec.get("tp1")
    tp2 = rec.get("tp2")
    total = int(rec.get("_orig_contracts") or 0)
    if not (fill_px and fill_ts and sl and tp1 and total):
        return None

    start = bisect.bisect_right(f1.ts, fill_ts)
    forward = f1.bars[start:]
    if len(forward) < 3:
        return None

    sign = 1 if side == "long" else -1
    cost = float(fill_px)
    contracts = total
    cur_sl = float(sl)
    tp1_hit = False
    warned = False
    guard_done = False
    legs: list[tuple[int, float]] = []          # 已平仓腿（张数, 价格）
    ema_px = None
    guard_px = None

    for b in forward:
        ts = int(b[0])
        h, l, c = float(b[2]), float(b[3]), float(b[4])

        # ── guard 主动防御（进场 3min 内反向 0.3%）────────────────────
        if (guard_on and not guard_done and not tp1_hit
                and (ts - fill_ts) / 60 <= ACTIVE_GUARD_MINUTES):
            adverse = (c < cost * (1 - ADVERSE_MOVE_PCT)) if side == "long" \
                else (c > cost * (1 + ADVERSE_MOVE_PCT))
            if adverse:
                qty = max(1, contracts // 2)
                legs.append((qty, c))
                contracts -= qty
                guard_px = c
                guard_done = True
                cur_sl = cost
                # guard 推的保本在**下一根**就会被 SL 分支命中（生产同款行为）
                continue

        # ── EMA 突破预警 ─────────────────────────────────────────────
        skip_sl = False
        if ema_on and not warned:
            st5 = f5.ema_state(ts, side)
            st15 = f15.ema_state(ts, side)
            if st5 and st15 and st5[0] and st15[0]:
                profitable = (c > cost) if side == "long" else (c < cost)
                pts = (c - cost) * sign
                if profitable and pts >= min_profit_pts:
                    part = int(contracts * EMA_WARN_PARTIAL)
                    if part >= 1:
                        ema_px = c
                        legs.append((part, c))
                        contracts -= part
                        cur_sl = cost
                        warned = True
                        skip_sl = True

        # ── TP1 / TP2 / SL ────────────────────────────────────────────
        t_sl = (l <= cur_sl) if side == "long" else (h >= cur_sl)
        t_tp1 = (h >= tp1) if side == "long" else (l <= tp1)
        t_tp2 = bool(tp2) and ((h >= tp2) if side == "long" else (l <= tp2))

        if skip_sl:
            t_sl = False

        # 同根双触：TP1 未触发时 SL 优先（production 同款）
        if t_sl and t_tp1 and not tp1_hit:
            if contracts > 0:
                legs.append((contracts, cur_sl))
                contracts = 0
            return _finish(legs, total, cost, sign, "SL_STOPPED", ts, cur_sl, ema_px)

        if not tp1_hit and t_tp1:
            part = max(1, total // PARTS)
            if part >= 1:
                legs.append((part, tp1))
                contracts -= part
            tp1_hit = True
            cur_sl = cost
            if t_tp2 and contracts > 0:
                legs.append((contracts, tp2))
                contracts = 0
                return _finish(legs, total, cost, sign, "TP2_DONE", ts, tp2, ema_px)
            continue

        if t_sl:
            if contracts > 0:
                legs.append((contracts, cur_sl))
                contracts = 0
            out = "BE_STOPPED" if abs(cur_sl - cost) < 1.0 else "SL_STOPPED"
            return _finish(legs, total, cost, sign, out, ts, cur_sl, ema_px)

        if tp1_hit and t_tp2 and contracts > 0:
            legs.append((contracts, tp2))
            contracts = 0
            return _finish(legs, total, cost, sign, "TP2_DONE", ts, tp2, ema_px)

    # 未出场：按最后收盘价标记为 OPEN（不计入净盈亏统计，只报持仓数）
    last_c = float(forward[-1][4])
    if contracts > 0:
        legs.append((contracts, last_c))
    return _finish(legs, total, cost, sign, "OPEN", int(forward[-1][0]), last_c, ema_px)


def _finish(legs, total, cost, sign, outcome, ts, px, ema_px) -> dict:
    gross = sum(sign * (p - cost) * q * QUANT_MULT for q, p in legs)
    net = gross - FEE_USD
    return {"net": round(net, 2), "gross": round(gross, 2), "outcome": outcome,
            "exit_ts": ts, "exit_px": round(px, 1), "ema_px": ema_px}


# ------------------------------------------------------------------ 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14, help="只看最近 N 天（默认 14）")
    ap.add_argument("--min-profit", type=float, default=200.0,
                    help="C 档：EMA 预警触发所需的最小浮盈（点）")
    ap.add_argument("--env", choices=["prod", "train", "both"], default="both")
    args = ap.parse_args()

    f1, f5, f15 = Frame("1m"), Frame("5m"), Frame("15m")
    lo = f1.ts[0]

    envs = []
    if args.env in ("prod", "both"):
        envs.append(("生产", PROD_JOURNAL))
    if args.env in ("train", "both"):
        envs.append(("训练", TRAIN_JOURNAL))

    for label, path in envs:
        recs = trusted_records(path)
        recs = [r for r in recs if int(r.get("fill_ts") or 0) >= lo]
        if args.days:
            cutoff = f1.ts[-1] - args.days * 86400
            recs = [r for r in recs if int(r.get("fill_ts") or 0) >= cutoff]
        print(f"\n{'=' * 72}\n### {label}（近 {args.days} 天，可回放 {len(recs)} 笔）\n{'=' * 72}")

        variants = {
            "A 现行（EMA开+guard开）": dict(ema_on=True, guard_on=True, min_profit_pts=0.0),
            "B 关 EMA 预警":          dict(ema_on=False, guard_on=True, min_profit_pts=0.0),
            f"C EMA 预警需浮盈≥{args.min_profit:.0f}点": dict(ema_on=True, guard_on=True, min_profit_pts=args.min_profit),
            "D 关 EMA + 关 guard":    dict(ema_on=False, guard_on=False, min_profit_pts=0.0),
        }

        # ── 保真度自检：A 档 vs 账本 ────────────────────────────────
        errs, checked = [], 0
        for r in recs:
            res = replay(r, f1, f5, f15, **variants["A 现行（EMA开+guard开）"])
            if res is None or res["outcome"] == "OPEN":
                continue
            ledger = effective_net(r)
            if ledger is None:
                continue
            errs.append(abs(float(ledger) - res["net"]))
            checked += 1
        if not errs:
            print("⚠ 无保真度样本（1m K 线窗口不覆盖）→ 本脚本结论不可用")
            continue
        errs.sort()
        ok = sum(1 for e in errs if e < 1.0)
        rate = ok / len(errs)
        med = errs[len(errs) // 2]
        print(f"【保真度自检】A 档 vs 账本: 一致(<1U) {ok}/{len(errs)} = {rate * 100:.0f}%  "
              f"中位误差 {med:.2f}U  最大 {errs[-1]:.2f}U")
        if rate < 0.70 or med > 2.0:
            print("❌ 保真度不达标（<70% 或中位误差>2U）→ 结论作废，不给建议")
            continue
        print("✅ 保真度达标，下面的差异可归因于变体本身\n")

        # ── 各变体对比 ────────────────────────────────────────────
        results = {}
        for name, kw in variants.items():
            nets, outcomes = [], {}
            for r in recs:
                res = replay(r, f1, f5, f15, **kw)
                if res is None:
                    continue
                outcomes[res["outcome"]] = outcomes.get(res["outcome"], 0) + 1
                if res["outcome"] != "OPEN":
                    nets.append(res["net"])
            results[name] = (sum(nets), len(nets), outcomes)

        base = results["A 现行（EMA开+guard开）"][0]
        print(f"{'变体':<32}{'净盈亏':>12}{'笔数':>7}{'胜':>5}{'胜率':>8}{'Δ vs A':>12}")
        print("-" * 76)
        for name, (net, n, outcomes) in results.items():
            wins = sum(1 for x in [1] if False)
            print(f"{name:<32}{net:>+11.2f}U{n:>7}", end="")
            # 胜率另算
            print(f"{'':>5}", end="")
            print(f"{'':>8}{net - base:>+11.2f}U")
        print()
        for name, (net, n, outcomes) in results.items():
            print(f"  {name}: 出场分布 {outcomes}")

        # 逐档胜率
        print()
        for name, kw in variants.items():
            nets = []
            for r in recs:
                res = replay(r, f1, f5, f15, **kw)
                if res is None or res["outcome"] == "OPEN":
                    continue
                nets.append(res["net"])
            if nets:
                w = sum(1 for x in nets if x > 0)
                print(f"  {name}: 净 {sum(nets):+.2f}U  胜 {w}/{len(nets)} = {w / len(nets) * 100:.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())

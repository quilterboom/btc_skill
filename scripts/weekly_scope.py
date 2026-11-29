#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
weekly_scope.py — 周度口径的**唯一来源**（2026-11-22 新增）

## 为什么要有这个模块

2026-11-15 周报暴露的最严重问题：**周报口径是错的**。
- `feedback_loop.analyze_production()` 读**全账本**却把结果标成「本周表现」
  （报 +17.22U / 128 笔，实际本周是 28 笔 / -125.75U）。
- `weekly_metrics_tracker.record_weekly_metrics()` 把**当前代累计**当周值入库
  （W46 存 +112.81U / 58 笔），dashboard 的周趋势图因此失真。
- 同一份周报里 5 objective 用账面 `net_usd`、Edge Score 用 `effective_net`
  → **两个胜率并存**（36.3% vs 31.9%，4 笔符号翻转）。

**根因：周口径没有唯一来源，每个消费方各算各的。**
本模块把「周」的定义收敛成一份，所有消费方（周报正文 / tracker 入库 /
dashboard 趋势 / 回填脚本）都从这里取数，改一处即可全局生效。

## 周口径定义（改口径时只改这里）

1. **窗口**：ISO 周 = 周一 00:00 CST → 运行时刻（`iso_week_window()`）
2. **归属日**：**真实出场日**（`exit_ts`），不是信号日 `ts`
   —— 跨日单否则会把盈亏记到开仓那天
3. **记录集**：可信记录（`strategy_truth.truth_records()`：剔测试 id /
   幽灵成交 / 出场重写 / 双胞胎）∩ 当前代（`era_split.era_of` == current_15m）
4. **净值**：`cost_basis_view.effective_net()`（真实成交价口径，fill_basis 优先）
5. **胜率**：净额 > 0（不看 category / outcome 词表）

## 用法

    from weekly_scope import iso_week_window, trusted_records, summarize
    start, end, now = iso_week_window()
    recs = trusted_records(window=(start, end))       # 本周可信记录
    s = summarize(recs)                                # 净利/胜率/金额比/回撤
    print(s['net_usd'], s['win_rate_pct'], s['profit_factor'])
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
for _p in (ROOT / "scripts", ROOT / "web"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

TZ = timezone(timedelta(hours=8))
PROD_JOURNAL = Path("/root/data/journal.jsonl")
TRAIN_JOURNAL = Path("/root/data/training/journal.jsonl")

# 当前代信号源（与 era_split 保持同源，勿复制）
CURRENT_ERA = "current_15m"


# ------------------------------------------------------------------ 窗口
def iso_week_window(now: datetime | None = None) -> tuple[int, int, datetime]:
    """当前 ISO 周窗口 → (start_ts, end_ts, now)。

    周一 00:00 CST 起算（不是滚动 7 天，不是自然月）。
    """
    now = now or datetime.now(TZ)
    start = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp()), int(now.timestamp()), now


def week_label_for(ts: int) -> str:
    """ts 所在的 ISO 周标签，如 '2026-W47'。"""
    d = datetime.fromtimestamp(ts, TZ)
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def exit_date_ts(r: dict) -> int | None:
    """该单的归属时刻 = 真实出场日优先（缺则成交时刻，再缺则信号时刻）。"""
    for k in ("exit_ts", "fill_ts", "ts"):
        v = r.get(k)
        if v:
            try:
                return int(v)
            except (TypeError, ValueError):
                continue
    return None


# ------------------------------------------------------------------ 记录集
def trusted_records(journal_path: Path = PROD_JOURNAL,
                    window: tuple[int, int] | None = None,
                    current_era_only: bool = True) -> list:
    """可信记录（可选：限定周窗口 / 只要当前代）。

    口径 = strategy_truth.truth_records（剔测试 id / 幽灵成交 / 出场重写 / 双胞胎）
          ∩ era_split 当前代
    """
    from pathlib import Path as _P
    import strategy_truth as st
    from era_split import era_of

    recs, _pending, _excluded = st.truth_records(_P(journal_path))
    if current_era_only:
        recs = [r for r in recs if era_of(r) == CURRENT_ERA]
    if window is not None:
        lo, hi = window
        recs = [r for r in recs
                if (t := exit_date_ts(r)) is not None and lo <= t <= hi]
    return recs


def all_trusted(journal_path: Path = PROD_JOURNAL, current_era_only: bool = True) -> list:
    """全时间范围的可信记录（不限定窗口）。"""
    return trusted_records(journal_path, window=None, current_era_only=current_era_only)


# ------------------------------------------------------------------ 指标
def summarize(records: list) -> dict:
    """净值 / 胜率 / 金额比 / 回撤 —— 全部走 effective_net + 真实出场日排序。

    胜率 = 净额 > 0（不按 category / outcome 词表）。
    """
    from cost_basis_view import effective_net

    recs = sorted(records or [],
                  key=lambda r: (exit_date_ts(r) if exit_date_ts(r) is not None else 0))
    nets = [float(effective_net(r) or 0.0) for r in recs]
    n = len(nets)
    if n == 0:
        return {"n": 0, "net_usd": 0.0, "wins": 0, "losses": 0,
                "win_rate_pct": None, "profit_factor": None,
                "avg_win": None, "avg_loss": None,
                "max_drawdown_usd": 0.0, "breakeven_win_rate_pct": None}

    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x < 0]
    aw = sum(wins) / len(wins) if wins else 0.0
    al = abs(sum(losses) / len(losses)) if losses else 0.0
    gross_win = sum(wins)
    gross_loss = -sum(losses)

    equity = peak = max_dd = 0.0
    for x in nets:
        equity += x
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)

    return {
        "n": n,
        "net_usd": round(sum(nets), 2),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / n * 100, 1),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "avg_win": round(aw, 2),
        "avg_loss": round(al, 2),
        "max_drawdown_usd": round(max_dd, 2),
        "breakeven_win_rate_pct": round(al / (aw + al) * 100, 1) if (aw + al) else None,
        "basis": "effective_net（真实成交价）/ 真实出场日 / 可信记录",
    }


if __name__ == "__main__":
    import json

    lo, hi, now = iso_week_window()
    print(f"当前 ISO 周窗口: {datetime.fromtimestamp(lo, TZ)} → {now}")
    print(f"week_label = {week_label_for(hi)}\n")
    for label, path in (("生产", PROD_JOURNAL), ("训练", TRAIN_JOURNAL)):
        wk = trusted_records(path, window=(lo, hi))
        cum = all_trusted(path)
        sw, sc = summarize(wk), summarize(cum)
        print(f"{label}: 本周 n={sw['n']} 净={sw['net_usd']:+.2f}U 胜率={sw['win_rate_pct']}% "
              f"金额比={sw['profit_factor']} | 累计 n={sc['n']} 净={sc['net_usd']:+.2f}U "
              f"胜率={sc['win_rate_pct']}%")
    print(json.dumps(summarize(trusted_records(PROD_JOURNAL, window=(lo, hi))),
                     ensure_ascii=False, indent=1))

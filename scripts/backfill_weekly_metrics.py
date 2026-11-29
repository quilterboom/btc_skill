#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backfill_weekly_metrics.py — 回填 weekly_metrics.jsonl 的**真周值**（2026-11-22）

## 为什么需要

`weekly_metrics.jsonl` 的历史 4 行全是**当前代累计**，却按周标签入库：
    W42 25.02U/40笔、W42 -7.98U/43笔、W43 -14.75U/55笔、W46 112.81U/58笔
dashboard 的「周趋势图」画的是累计曲线，不是周曲线 → 趋势失真。

11-15 那份周报把这个问题列为「最严重问题」，但只修了周报的**读取侧**
（`analyze_production` 读全账本却标本周），**写入侧**（tracker 存累计当周值）
和**历史行**都没修 → 今晚 22:00 cron 会再写一行错的。

本脚本按 `weekly_scope.py` 的周口径（ISO 周窗口 + 真实出场日 + 可信记录 +
真实成交净值）重算每个 ISO 周，写入 scope='week_iso' 的行。

## 纪律

- **不改账本**（journal / events 一律只读）
- 默认 dry-run；`--apply` 才落盘，落盘前自动备份
- 旧行（累计口径）**保留在备份里**，主文件只留真周值；
  旧行在 dashboard 上会被过滤掉（见 web/index.html 的 scope 过滤）

## 用法

    cd /root/skills/btc-gate-intraday-strategy/scripts
    /root/.hermes/hermes-agent/venv/bin/python3 backfill_weekly_metrics.py          # dry-run
    /root/.hermes/hermes-agent/venv/bin/python3 backfill_weekly_metrics.py --apply
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "web"))

from weekly_scope import (PROD_JOURNAL, TRAIN_JOURNAL, TZ, all_trusted,  # noqa: E402
                          summarize, trusted_records, week_label_for)

TRACKER_FILE = Path("/root/data/weekly_metrics.jsonl")


def iso_week_bounds(label: str) -> tuple[int, int]:
    """'2026-W47' → 该周的 [周一 00:00, 周日 23:59:59] CST 时间戳。"""
    y, w = label.split("-W")
    y, w = int(y), int(w)
    # ISO 周一 = 该年第 w 周的第一天
    jan4 = datetime(y, 1, 4, tzinfo=TZ)
    week1_monday = jan4 - timedelta(days=jan4.isoweekday() - 1)
    start = week1_monday + timedelta(weeks=w - 1)
    end = start + timedelta(days=7)
    return int(start.timestamp()), int(end.timestamp() - 1)


def week_row(label: str, trades: list, now_ts: int | None = None) -> dict:
    """按周口径组装一行 metrics（与 record_weekly_metrics 的字段保持一致）。"""
    from edge_score import compute_edge_score

    ws = summarize(trades)
    es = compute_edge_score(trades)
    lo, hi = iso_week_bounds(label)
    if now_ts is not None and hi > now_ts:
        hi = now_ts          # 当前周：窗口右边界 = 现在，不是周末（不写未来时间）
    pf = ws["profit_factor"] if ws["profit_factor"] is not None else (
        999.0 if ws["net_usd"] > 0 else 0.0)
    return {
        "week_label": label,
        "ts": hi,
        "ts_str": datetime.fromtimestamp(hi, TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "scope": "week_iso",
        "window_start": lo,
        "window_end": hi,
        "obj_net_profit": round(ws["net_usd"], 2),
        "obj_profit_factor": round(pf, 2),
        "obj_win_rate": round(ws["win_rate_pct"] or 0.0, 1),
        "obj_max_drawdown_pct": 0.0,
        "obj_trade_count": ws["n"],
        "obj_max_drawdown_usd": ws["max_drawdown_usd"],
        "obj_avg_win": ws["avg_win"],
        "obj_avg_loss": ws["avg_loss"],
        "obj_breakeven_win_rate_pct": ws["breakeven_win_rate_pct"],
        "edge_score_total": round(es.total, 2) if es else None,
        "edge_score_components": es.components if es else {},
        "edge_score_n": es.n_trades if es else 0,
        "edge_score_scope": "week_iso",
        "source": "backfill_weekly_metrics.py",
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="落盘（默认 dry-run）")
    ap.add_argument("--include-train", action="store_true",
                    help="把训练账本也并入周统计（默认只统计生产，与 tracker 原口径一致）")
    args = ap.parse_args()

    # 全部可信记录 → 按 ISO 周分组
    sources = [PROD_JOURNAL] + ([TRAIN_JOURNAL] if args.include_train else [])
    buckets: dict[str, list] = {}
    for path in sources:
        for r in all_trusted(path):
            t = r.get("exit_ts") or r.get("fill_ts") or r.get("ts")
            if not t:
                continue
            label = week_label_for(int(t))
            buckets.setdefault(label, []).append(r)

    print(f"周口径回填（生产{'+训练' if args.include_train else '仅生产'}）")
    print(f"发现 {len(buckets)} 个 ISO 周有可信成交\n")
    rows = []
    now_ts = int(datetime.now(TZ).timestamp())
    for label in sorted(buckets):
        row = week_row(label, buckets[label], now_ts=now_ts)
        rows.append(row)
        es = row["edge_score_total"]
        print(f"  {label}: n={row['obj_trade_count']:3d} 净={row['obj_net_profit']:+9.2f}U "
              f"胜率={row['obj_win_rate']:5.1f}% PF={row['obj_profit_factor']:6.2f} "
              f"回撤={row['obj_max_drawdown_usd']:7.2f}U "
              f"ES={'—' if es is None else f'{es:.2f}'}")

    old = []
    if TRACKER_FILE.exists():
        for line in TRACKER_FILE.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    old.append(json.loads(line))
                except Exception:
                    pass
    print(f"\n旧文件 {len(old)} 行（累计口径）：")
    for m in old:
        print(f"  {m.get('week_label')} {m.get('ts_str')} pnl={m.get('obj_net_profit')} "
              f"n={m.get('obj_trade_count')} scope={m.get('scope')}")

    if not args.apply:
        print("\n(dry-run，未落盘。加 --apply 执行)")
        return

    if TRACKER_FILE.exists():
        bak = TRACKER_FILE.with_name(
            f"{TRACKER_FILE.name}.bak-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(TRACKER_FILE, bak)
        print(f"\n已备份旧文件 → {bak}")

    TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(TRACKER_FILE, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"已写入 {len(rows)} 行真周值 → {TRACKER_FILE}")

    _backfill_baseline_dd_usd()


def _backfill_baseline_dd_usd() -> None:
    """给 baseline 行补 `obj_max_drawdown_usd`（同口径：按真实出场日排序的累计净值回撤）。

    为什么需要：周行现在回撤用 U（百分比对「从 0 起、多数为负」的周序列无意义），
    baseline 行只有 `obj_max_drawdown_pct` → dashboard 回撤卡两边单位不同。
    这里**只加字段不改旧值**（旧 pct 原样保留作审计线索）。

    记录集与 baseline_record.record_baseline 对齐：**全部已结算单**（不分代），
    截止 baseline 记录时刻 —— 否则 baseline 的 40 笔和新口径的 25 笔不可比。
    区别只有两点（且都是刻意的修正）：
      - 净值用 effective_net（真实成交价）而不是账面 net_usd
      - 排序按真实出场日而不是信号日 ts
    """
    import json as _json
    from cost_basis_view import effective_net

    bf = Path("/root/data/metrics_baselines.jsonl")
    if not bf.exists():
        return
    lines = [l for l in bf.read_text(encoding="utf-8").splitlines() if l.strip()]
    recs = []
    for l in lines:
        try:
            recs.append(_json.loads(l))
        except Exception:
            recs.append({})

    raw = []
    if PROD_JOURNAL.exists():
        for l in PROD_JOURNAL.read_text(encoding="utf-8").splitlines():
            if not l.strip():
                continue
            try:
                raw.append(_json.loads(l))
            except Exception:
                pass

    changed = False
    for rec in recs:
        if not isinstance(rec, dict) or rec.get("obj_max_drawdown_usd") is not None:
            continue
        ts_cap = int(rec.get("ts") or 0)
        sel = [r for r in raw
               if r.get("status") == "settled" and r.get("net_usd") is not None
               and (r.get("exit_ts") or r.get("fill_ts") or r.get("ts") or 0) <= ts_cap]
        equity = peak = max_dd = 0.0
        for r in sorted(sel, key=lambda z: (z.get("exit_ts") or z.get("fill_ts") or z.get("ts") or 0)):
            equity += float(effective_net(r) or 0.0)
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)
        rec["obj_max_drawdown_usd"] = round(max_dd, 2)
        rec["dd_basis"] = "effective_net / 真实出场日排序 / 截止 baseline 时刻的全部已结算单"
        rec["dd_scope_n"] = len(sel)
        changed = True
        print(f"  baseline [{rec.get('label')}] 补 obj_max_drawdown_usd="
              f"{rec['obj_max_drawdown_usd']}U（样本 {len(sel)} 笔）")
    if changed:
        bak = bf.with_name(f"{bf.name}.bak-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(bf, bak)
        with open(bf, "w", encoding="utf-8") as f:
            for rec in recs:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"已备份并更新 baseline → {bak}")


if __name__ == "__main__":
    main()

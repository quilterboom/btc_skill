#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
weekly_metrics_tracker.py — 每周记录 5 objective + Edge Score

每周日 cron 跑一次（跟 weekly_sync 同步），把数字存到 JSONL 文件。
后续 dashboard 可以画趋势线：Edge Score 是不是从 39.95 升到 50+。

数据流:
  weekly_sync.py → 5 objective + Edge Score → weekly_metrics.jsonl
  daily_report.py / 前端 → 读 trend 数据 → 画图

★ 2026-11-22 口径收敛（修 11-15 周报暴露的「周报口径是错的」）：
  原来这里算的是**当前代累计**（10 月起全量），却按周标签入库
  → W46 存的是 +112.81U / 58 笔，实际本周是 28 笔 / -125.75U，
    dashboard 的周趋势图画的是「累计曲线」而不是「周曲线」。
  现在：主数字 = **本周 ISO 周窗口**（周一 00:00 CST 起，按真实出场日归属），
        累计值单独放在 `cum_*` 字段备查，两者不混。

  **周口径的唯一来源是 `weekly_scope.py`** —— 别在这里重写一遍周定义。
"""
from __future__ import annotations
import sys
import os
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, List, Optional

# 路径
TZ = timezone(timedelta(hours=8))
TRACKER_FILE = Path('/root/data/weekly_metrics.jsonl')

_SD = Path(__file__).resolve().parent
if str(_SD) not in sys.path:
    sys.path.insert(0, str(_SD))


def record_weekly_metrics(week_label: Optional[str] = None) -> Dict:
    """
    记录本周 5 objective + Edge Score 到 TRACKER_FILE

    Returns: dict of all metrics
    """
    sys.path.insert(0, '/root/skills/btc-gate-intraday-strategy/scripts')
    from edge_score import compute_edge_score
    from weekly_scope import (iso_week_window, trusted_records, all_trusted,
                              summarize, week_label_for, PROD_JOURNAL)

    lo, hi, now = iso_week_window()
    if week_label is None:
        week_label = week_label_for(hi)          # 例 2026-W47（ISO 周，不是 %V 的周数混算）

    # ── 本周（ISO 周窗口，按真实出场日归属） ──
    week_trades = trusted_records(PROD_JOURNAL, window=(lo, hi))
    ws = summarize(week_trades)

    # ── 当前代累计（备查，不参与主分数） ──
    cum_trades = all_trusted(PROD_JOURNAL)
    cs = summarize(cum_trades)

    # ── 全部历史累计（跟 dashboard 的「总计」卡同口径，避免同屏两个总数） ──
    hist_trades = trusted_records(PROD_JOURNAL, window=None, current_era_only=False)
    hs = summarize(hist_trades)

    # ── 5 objective（本周口径） ──
    obj_net_profit = ws['net_usd']
    obj_pf = ws['profit_factor'] if ws['profit_factor'] is not None else (
        999.0 if ws['net_usd'] > 0 else 0.0)
    obj_wr = ws['win_rate_pct'] if ws['win_rate_pct'] is not None else 0.0
    obj_dd_pct = 0.0

    # ── Edge Score（同一批本周记录 → 不再出现两个胜率并存） ──
    es = compute_edge_score(week_trades)
    es_total = es.total if es else None
    es_components = es.components if es else {}

    # ── 分代明细（给 dashboard 展示用） ──
    from era_split import era_summary
    _era_rows = era_summary(cum_trades)

    metrics = {
        'week_label': week_label,
        'ts': int(now.timestamp()),
        'ts_str': now.strftime('%Y-%m-%d %H:%M:%S'),
        'scope': 'week_iso',          # ★ 标记口径，历史行没有这个 key
        'window_start': lo,
        'window_end': hi,

        # 5 objective（★ 本周口径）
        'obj_net_profit': round(obj_net_profit, 2),
        'obj_profit_factor': round(obj_pf, 2),
        'obj_win_rate': round(obj_wr, 1),
        'obj_max_drawdown_pct': round(obj_dd_pct, 1),
        'obj_trade_count': ws['n'],
        'obj_max_drawdown_usd': ws['max_drawdown_usd'],
        'obj_avg_win': ws['avg_win'],
        'obj_avg_loss': ws['avg_loss'],
        'obj_breakeven_win_rate_pct': ws['breakeven_win_rate_pct'],

        # 当前代累计（备查）
        'cum_net_profit': cs['net_usd'],
        'cum_win_rate': cs['win_rate_pct'],
        'cum_trade_count': cs['n'],
        # 全部历史累计（跟 dashboard「总计」同口径）
        'hist_net_profit': hs['net_usd'],
        'hist_win_rate': hs['win_rate_pct'],
        'hist_trade_count': hs['n'],

        # Edge Score（本周同一批记录）
        'edge_score_total': round(es_total, 2) if es_total is not None else None,
        'edge_score_components': es_components,
        'edge_score_n': es.n_trades if es else 0,
        'edge_score_scope': 'week_iso',

        # ★ 分代明细：旧代不再污染主数字，但保留可见
        'era_breakdown': _era_rows,
        'legacy_net_usd': next((r['net_usd'] for r in _era_rows
                                if r['era'] == 'legacy_1h_main'), 0.0),
        'legacy_n': next((r['n'] for r in _era_rows
                          if r['era'] == 'legacy_1h_main'), 0),
    }

    # 写到文件（★ 幂等：同一周的 week_iso 行只留一条 —— 重跑 cron 不追加重复行）
    TRACKER_FILE.parent.mkdir(parents=True, exist_ok=True)
    _existing: List[Dict] = []
    if TRACKER_FILE.exists():
        for _line in TRACKER_FILE.read_text(encoding='utf-8').splitlines():
            if not _line.strip():
                continue
            try:
                _existing.append(json.loads(_line))
            except Exception:
                pass
    _kept = [m for m in _existing
             if not (m.get('scope') == 'week_iso' and m.get('week_label') == week_label)]
    with open(TRACKER_FILE, 'w', encoding='utf-8') as f:
        for m in _kept:
            f.write(json.dumps(m, ensure_ascii=False) + '\n')
        f.write(json.dumps(metrics, ensure_ascii=False) + '\n')

    return metrics


def load_history() -> List[Dict]:
    """读所有历史 metrics"""
    if not TRACKER_FILE.exists():
        return []
    history = []
    for line in TRACKER_FILE.read_text().strip().split('\n'):
        if not line.strip(): continue
        try: history.append(json.loads(line))
        except: pass
    return history


def format_trend_report(history: List[Dict]) -> str:
    """生成趋势报告（看上周 vs 上上周）"""
    if not history:
        return "无历史数据"

    # ★ 2026-11-29：表头全中文（用户可见位置不出现 PF/WR/DD/ES 英文缩写）。
    #   中文是全角字符，Telegram 等宽字体里占 2 格 → 列宽按「显示宽度」算，
    #   否则表头和数据行会错位（用 len() 对齐会把中文算成 1 格）。
    lines = ["📈 *五维指标 + 边缘分趋势*", ""]

    def _w(s: str) -> int:
        """显示宽度：全角/中文算 2 格，其余算 1 格。"""
        import unicodedata
        return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)

    def _pad(s: str, width: int, right: bool = False) -> str:
        gap = max(0, width - _w(s))
        return (" " * gap + s) if right else (s + " " * gap)

    _cols = [("周次", 12, False), ("净盈亏", 9, True), ("盈亏比", 7, True),
             ("胜率", 7, True), ("回撤(U)", 9, True), ("笔数", 5, True), ("边缘分", 7, True)]
    lines.append(" ".join(_pad(h, w, r) for h, w, r in _cols))
    lines.append("─" * 62)

    for m in history[-8:]:  # 最近 8 周
        lines.append(" ".join([
            _pad(str(m.get('week_label', '?')), 12),
            _pad(f"{m.get('obj_net_profit', 0):+.1f}U", 9, True),
            _pad(f"{m.get('obj_profit_factor', 0):.2f}", 7, True),
            _pad(f"{m.get('obj_win_rate', 0):.1f}%", 7, True),
            _pad(f"{m.get('obj_max_drawdown_usd', 0):.1f}U", 9, True),
            _pad(f"{m.get('obj_trade_count', 0)}", 5, True),
            _pad(f"{m.get('edge_score_total', 0) or 0:.1f}", 7, True),
        ]))

    # 趋势判断
    if len(history) >= 2:
        last = history[-1]
        prev = history[-2]
        es_delta = (last.get('edge_score_total') or 0) - (prev.get('edge_score_total') or 0)
        pnl_delta = last.get('obj_net_profit', 0) - prev.get('obj_net_profit', 0)
        lines.append("")
        lines.append(f"周环比: 边缘分 {es_delta:+.2f}  净盈亏 {pnl_delta:+.2f}U")

        # ★ 2026-12-13 修：删掉「（改造有效）」这个**因果断言**。
        #   原逻辑只看 es_delta > 5 就写「改造有效」—— 但边缘分是**行情/样本的结果**，
        #   不是代码改动的函数。12-13 实测：W49→W50 边缘分 13.0 → 39.9（Δ+26.83），
        #   期间**零代码改动**（git log 12-06..12-13 无 commit、无未提交改动、
        #   scripts/ web/ 无 mtime 变化、systemd unit 无变化）。
        #   ⇒ 报告写「改造有效」= 把市场波动说成改造的功劳，方向性误导。
        #   ★ 通则：**没有可归因的改动，就不要写「改造有效」**。
        #     趋势只报「数字变了」，归因交给人 —— 或交给显式的改动记录。
        if es_delta > 5:
            lines.append("✅ 边缘分提升明显（本周无代码改动 → 归因待查，不等于改造有效）")
        elif es_delta > 0:
            lines.append("→ 边缘分微升（继续观察）")
        elif es_delta == 0:
            lines.append("→ 边缘分持平")
        else:
            lines.append("⚠️ 边缘分下降（需要分析原因）")

    return '\n'.join(lines)


if __name__ == '__main__':
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument('cmd', choices=['record', 'history', 'trend'])
    args = p.parse_args()

    if args.cmd == 'record':
        m = record_weekly_metrics()
        print(json.dumps(m, ensure_ascii=False, indent=2))
    elif args.cmd == 'history':
        h = load_history()
        print(json.dumps(h, ensure_ascii=False, indent=2))
    elif args.cmd == 'trend':
        h = load_history()
        print(format_trend_report(h))

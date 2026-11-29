#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_weekly_scope.py — 周口径回归测试（2026-11-22）

防的是什么：11-15 周报把**全账本**标成「本周」（报 128 笔/+17.22U，
实际本周 28 笔/-125.75U），tracker 又把**当前代累计**当周值入库
（W46 存 +112.81U/58 笔）。两条路都错，且**不会报错**——数字看着合理。

跑法（本项目用 unittest，不是 pytest）：
    cd /root/skills/btc-gate-intraday-strategy/scripts
    /root/.hermes/hermes-agent/venv/bin/python3 -m unittest tests.test_weekly_scope -v
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "web"))

from weekly_scope import (iso_week_window, week_label_for, summarize,  # noqa: E402
                          exit_date_ts, trusted_records)

TZ = timezone(timedelta(hours=8))


def _rec(net, exit_ts, side="long", **kw):
    """造一条最小可信记录。"""
    r = {
        "id": f"TEST-{exit_ts}-{side}",
        "status": "settled",
        "outcome": kw.pop("outcome", "BE_STOPPED"),
        "net_usd": net,
        "fill_ts": exit_ts - 60,
        "exit_ts": exit_ts,
        "fill_px": 60000.0,
        "entry": 60000.0,
        "side": side,
        "signal_source": "left_side_oversold_bounce",
        "meta": {"strategy_version": "v1_prod"},
    }
    r.update(kw)
    return r


class TestIsoWeekWindow(unittest.TestCase):
    """周窗口 = 周一 00:00 CST 起（不是滚动 7 天）。"""

    def test_window_starts_monday_midnight(self):
        # 2026-11-18 是周三
        now = datetime(2026, 11, 18, 13, 46, tzinfo=TZ)
        lo, hi, _ = iso_week_window(now)
        start = datetime.fromtimestamp(lo, TZ)
        self.assertEqual(start.weekday(), 0, "窗口起点必须是周一")
        self.assertEqual((start.hour, start.minute, start.second), (0, 0, 0))
        self.assertEqual(start.date().isoformat(), "2026-11-16")
        self.assertEqual(hi, int(now.timestamp()))

    def test_week_label_is_iso(self):
        # ISO 周号：2026-11-16 属于 2026-W47
        self.assertEqual(week_label_for(int(datetime(2026, 11, 16, tzinfo=TZ).timestamp())),
                         "2026-W47")
        self.assertEqual(week_label_for(int(datetime(2026, 11, 22, 23, 59, tzinfo=TZ).timestamp())),
                         "2026-W47")
        self.assertEqual(week_label_for(int(datetime(2026, 11, 23, tzinfo=TZ).timestamp())),
                         "2026-W48")

    def test_monday_belongs_to_new_week_not_old(self):
        """周一 00:00 属于**新**周（ISO 规则），不能算进上周。"""
        mon = int(datetime(2026, 11, 16, 0, 0, 1, tzinfo=TZ).timestamp())
        self.assertEqual(week_label_for(mon), "2026-W47")
        sunday_end = int(datetime(2026, 11, 15, 23, 59, 59, tzinfo=TZ).timestamp())
        self.assertEqual(week_label_for(sunday_end), "2026-W46")


class TestExitDateAttribution(unittest.TestCase):
    """归属日 = 真实出场日，不是信号日。"""

    def test_exit_ts_wins_over_ts(self):
        r = _rec(-10.0, exit_ts=int(datetime(2026, 11, 20, 3, 0, tzinfo=TZ).timestamp()))
        r["ts"] = int(datetime(2026, 11, 19, 10, 0, tzinfo=TZ).timestamp())
        self.assertEqual(exit_date_ts(r), r["exit_ts"])

    def test_falls_back_to_fill_then_ts(self):
        r = {"ts": 100, "fill_ts": 200}
        self.assertEqual(exit_date_ts(r), 200)
        r2 = {"ts": 100}
        self.assertEqual(exit_date_ts(r2), 100)
        self.assertIsNone(exit_date_ts({}))


class TestSummarize(unittest.TestCase):
    """汇总口径：赢 = 净额 > 0；净值走 effective_net。"""

    def test_win_is_net_positive_not_category(self):
        """category='profit' 但净值为负 → 必须算输（防「多数单赢却整体亏」）。"""
        r = _rec(-4.85, exit_ts=1)
        r["category"] = "profit"
        s = summarize([r])
        self.assertEqual(s["wins"], 0)
        self.assertEqual(s["losses"], 1)
        self.assertEqual(s["win_rate_pct"], 0.0)

    def test_fill_basis_takes_priority(self):
        """有 net_usd_fill_basis → 用它（账面 net_usd 只是审计线索）。"""
        r = _rec(-14.80, exit_ts=1)
        r["net_usd_fill_basis"] = -39.04
        s = summarize([r])
        self.assertAlmostEqual(s["net_usd"], -39.04, places=2)

    def test_empty_returns_none_not_zero(self):
        """0 笔 → 胜率 None（不是 0%），「无样本 ≠ 0 结果」。"""
        s = summarize([])
        self.assertEqual(s["n"], 0)
        self.assertIsNone(s["win_rate_pct"])
        self.assertIsNone(s["profit_factor"])

    def test_breakeven_win_rate_needed(self):
        """保本所需胜率 = 均亏/(均赢+均亏)。"""
        recs = [_rec(+10.0, 1), _rec(+10.0, 2), _rec(-10.0, 3), _rec(-10.0, 4)]
        s = summarize(recs)
        self.assertAlmostEqual(s["breakeven_win_rate_pct"], 50.0, places=1)

    def test_drawdown_is_usd(self):
        """回撤按 U 计（百分比对「从 0 起、多数为负」的周序列无意义）。"""
        recs = [_rec(-30.0, 1), _rec(-20.0, 2), _rec(+10.0, 3)]
        s = summarize(recs)
        self.assertEqual(s["max_drawdown_usd"], 50.0)


class TestWindowFilter(unittest.TestCase):
    """窗口过滤：只留窗口内的记录。"""

    def test_filters_by_window(self):
        from weekly_scope import PROD_JOURNAL
        lo, hi, _ = iso_week_window()
        recs = trusted_records(PROD_JOURNAL, window=(lo, hi))
        for r in recs:
            t = exit_date_ts(r)
            self.assertIsNotNone(t, f"记录 {r.get('id')} 没有出场/成交时刻")
            self.assertTrue(lo <= t <= hi,
                            f"记录 {r.get('id')} 的出场时刻 {t} 落在窗口外")
        self.assertTrue(all(r.get("status") == "settled" for r in recs))
        self.assertTrue(all(r.get("net_usd") is not None for r in recs))
        # 不许出现测试 id / MISSED
        for r in recs:
            self.assertNotIn(r.get("outcome"), ("MISSED", "NOISE_INVALIDATED"))
            self.assertFalse(r.get("id", "").startswith("v2-D-TEST"))


if __name__ == "__main__":
    unittest.main()

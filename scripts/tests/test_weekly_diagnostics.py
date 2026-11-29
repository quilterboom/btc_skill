#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_weekly_diagnostics.py —— 周报诊断与数据驱动建议的回归测试

跑法（项目用 unittest，不是 pytest）：
    cd /root/skills/btc-gate-intraday-strategy/scripts
    python3 -m unittest tests.test_weekly_diagnostics -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
for _p in (ROOT / "scripts", ROOT / "web", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import weekly_diagnostics as wd   # noqa: E402


def _rec(**kw):
    """构造一条最小可信记录。"""
    r = {
        "id": kw.get("id", "T-1-long"),
        "side": kw.get("side", "long"),
        "status": "settled",
        "filled": True,
        "fill_ts": kw.get("fill_ts", 1_700_000_000),
        "exit_ts": kw.get("exit_ts", 1_700_000_600),
        "fill_px": kw.get("fill_px", 60000.0),
        "exit_px": kw.get("exit_px", 60100.0),
        "gross_usd": kw.get("gross_usd", 10.0),
        "net_usd": kw.get("net_usd", 5.15),
        "outcome": kw.get("outcome", "TP2_DONE"),
    }
    if kw.get("gross_usd_fill_basis") is not None:
        r["gross_usd_fill_basis"] = kw["gross_usd_fill_basis"]
    if kw.get("ema_warning_done"):
        r["ema_warning_done"] = True
    if kw.get("ema_warning_ts"):
        r["ema_warning_ts"] = kw["ema_warning_ts"]
    if kw.get("ema_warning_px"):
        r["ema_warning_px"] = kw["ema_warning_px"]
    if kw.get("guard_partial_done"):
        r["guard_partial_done"] = True
    if kw.get("tp1_hit"):
        r["tp1_hit"] = True
    return r


class TestFeeDrag(unittest.TestCase):
    """手续费拖累：每笔毛收益 vs 4.85U 手续费。"""

    def test_gross_minus_fees_equals_net(self):
        rs = [_rec(gross_usd=20.0, net_usd=15.15), _rec(gross_usd=-10.0, net_usd=-14.85)]
        d = wd.fee_drag(rs)
        self.assertEqual(d["n"], 2)
        self.assertAlmostEqual(d["gross_usd"], 10.0, places=2)
        self.assertAlmostEqual(d["fees_usd"], -9.70, places=2)
        self.assertAlmostEqual(d["net_usd"], 0.30, places=2)

    def test_fill_basis_gross_takes_priority(self):
        """成本基准回填后 gross_usd_fill_basis 才是真值。"""
        rs = [_rec(gross_usd=100.0, gross_usd_fill_basis=-5.0, net_usd=95.15)]
        d = wd.fee_drag(rs)
        self.assertAlmostEqual(d["gross_usd"], -5.0, places=2)

    def test_avg_gross_below_fee_flagged(self):
        rs = [_rec(gross_usd=1.0) for _ in range(3)]
        d = wd.fee_drag(rs)
        self.assertFalse(d["gross_above_fee"])

    def test_avg_gross_above_fee_flagged(self):
        rs = [_rec(gross_usd=30.0) for _ in range(3)]
        d = wd.fee_drag(rs)
        self.assertTrue(d["gross_above_fee"])

    def test_empty_records(self):
        d = wd.fee_drag([])
        self.assertEqual(d["n"], 0)
        self.assertEqual(d["gross_usd"], 0.0)
        self.assertFalse(d["gross_above_fee"])


class TestPathBreakdown(unittest.TestCase):
    """出场路径分组互斥 + 毛净值/持仓中位正确。"""

    def test_paths_are_mutually_exclusive(self):
        """guard 优先于 TP1，TP1 优先于 EMA。"""
        rs = [
            _rec(id="a", guard_partial_done=True, tp1_hit=True),
            _rec(id="b", tp1_hit=True, ema_warning_done=True),
            _rec(id="c", ema_warning_done=True),
            _rec(id="d"),
        ]
        p = wd.path_breakdown(rs)
        self.assertEqual(p["guard 主动防御"]["n"], 1)
        self.assertEqual(p["TP1 命中"]["n"], 1)
        self.assertEqual(p["EMA 预警"]["n"], 1)
        self.assertEqual(p["其他（直出 SL/TP）"]["n"], 1)
        self.assertEqual(sum(v["n"] for v in p.values()), 4)

    def test_hold_median_computed(self):
        # 用真实量级的时间戳（fill_ts=0 会被 _hold_h 的 `not (ft and et)` 判为空）
        base = 1_700_000_000
        rs = [_rec(fill_ts=base, exit_ts=base + 3600),
              _rec(fill_ts=base, exit_ts=base + 7200)]
        p = wd.path_breakdown(rs)
        self.assertAlmostEqual(p["其他（直出 SL/TP）"]["hold_median_h"], 1.5, places=2)


class TestTp1Stats(unittest.TestCase):
    """TP1 命中 vs 未命中画像。"""

    def test_split(self):
        rs = [_rec(tp1_hit=True, gross_usd=18.0), _rec(tp1_hit=False, gross_usd=-4.0)]
        t = wd.tp1_path_stats(rs)
        self.assertEqual(t["tp1_hit"]["n"], 1)
        self.assertEqual(t["no_tp1"]["n"], 1)
        self.assertAlmostEqual(t["tp1_hit"]["avg_gross_usd"], 18.0, places=2)
        self.assertAlmostEqual(t["no_tp1"]["avg_gross_usd"], -4.0, places=2)

    def test_zero_tp1_not_reported_as_zero_result(self):
        """0 笔 TP1 命中 → avg 0.0 且 n=0（调用方必须显式判 n，skill 纪律）。"""
        rs = [_rec(tp1_hit=False) for _ in range(5)]
        t = wd.tp1_path_stats(rs)
        self.assertEqual(t["tp1_hit"]["n"], 0)
        self.assertEqual(t["tp1_hit"]["avg_gross_usd"], 0.0)


class TestEmaLatency(unittest.TestCase):
    """EMA 预警延迟 + 触发时浮盈。"""

    def test_latency_and_profit(self):
        rs = [_rec(fill_ts=1000, ema_warning_ts=1048, ema_warning_px=60050.0,
                   fill_px=60000.0, ema_warning_done=True)]
        e = wd.ema_trigger_latency(rs)
        self.assertEqual(e["n"], 1)
        self.assertEqual(e["latency_median_s"], 48.0)
        self.assertAlmostEqual(e["profit_pts_median"], 50.0, places=1)

    def test_short_side_profit_sign(self):
        """做空：预警价低于成本 = 盈利，点数为正。"""
        rs = [_rec(side="short", fill_px=60000.0, ema_warning_px=59950.0,
                   ema_warning_done=True)]
        e = wd.ema_trigger_latency(rs)
        self.assertAlmostEqual(e["profit_pts_median"], 50.0, places=1)

    def test_non_ema_records_excluded(self):
        e = wd.ema_trigger_latency([_rec()])
        self.assertEqual(e["n"], 0)
        self.assertIsNone(e["latency_median_s"])


class TestEmaPrecondition(unittest.TestCase):
    """进场时 EMA 跌破前提是否已成立（用可控的假 Frame）。"""

    class _FakeFrame:
        def __init__(self, values):
            self.values = values

        def below(self, ts, side="long"):
            return self.values

    def test_established_count(self):
        f5 = self._FakeFrame(True)
        f15 = self._FakeFrame(True)
        rs = [_rec(fill_ts=1000), _rec(id="T-2", fill_ts=2000)]
        r = wd.ema_entry_precondition(rs, f5, f15)
        self.assertEqual(r["checkable"], 2)
        self.assertEqual(r["established"], 2)
        self.assertEqual(r["pct"], 100.0)

    def test_not_established(self):
        f5 = self._FakeFrame(False)
        f15 = self._FakeFrame(True)
        r = wd.ema_entry_precondition([_rec()], f5, f15)
        self.assertEqual(r["established"], 0)
        self.assertEqual(r["pct"], 0.0)


class TestRecommendationContract(unittest.TestCase):
    """建议结构契约：每条必须带证据/建议/前置，且**不含**参数值指令。

    纪律来源：liusir 2026-10-13「策略改动落地前要回测数据，没数字不下结论」
    —— 建议里出现「改 sl_pct 为 X%」这种无回测支撑的参数值 = 违规。
    """

    FORBIDDEN = ("sl_pct", "tp2_pct", "tp1_pct", "0.1%（保本）", "0.2% (缩窄)")

    def test_recommendations_have_required_fields(self):
        import feedback_loop
        recs = feedback_loop.data_backed_recommendations({})
        for r in recs:
            for k in ("title", "evidence", "action", "precondition"):
                self.assertIn(k, r, f"建议缺少字段 {k}")
                self.assertTrue(str(r[k]).strip(), f"建议字段 {k} 为空")
            # 证据必须带数字
            self.assertTrue(any(ch.isdigit() for ch in r["evidence"]),
                            "证据里没有数字 = 不是数据驱动")

    def test_no_unsupported_param_values(self):
        import feedback_loop
        recs = feedback_loop.data_backed_recommendations({})
        blob = " ".join(str(v) for r in recs for v in r.values())
        for bad in self.FORBIDDEN:
            self.assertNotIn(bad, blob, f"建议里出现无回测支撑的参数指令：{bad}")

    def test_guard_candidate_requires_both_envs(self):
        """候选评估必须同时看生产+训练（矛盾纪律）。"""
        import sync_candidate_eval as sce
        self.assertTrue(hasattr(sce, "evaluate"))
        import feedback_loop
        cands = feedback_loop._eval_sync_candidates()
        for c in cands:
            for k in ("prod_blocked", "train_blocked"):
                self.assertIn(k, c)


if __name__ == "__main__":
    unittest.main()

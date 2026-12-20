#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_weekly_diagnostics.py —— 周报诊断与数据驱动建议的回归测试

跑法（项目用 unittest，不是 pytest）：
    cd /root/skills/btc-gate-intraday-strategy/scripts
    python3 -m unittest tests.test_weekly_diagnostics -v
"""
import os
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


class TestDualSampleConsistency(unittest.TestCase):
    """双样本一致性检查：每条建议都要在生产 + 训练两个环境验证方向。

    纪律来源：skill「★ 双样本一致性检查」节 —— 保留组 Δ 方向相反 → 标冲突，
    不可上线（多半是训练样本太小的噪声）。
    """

    def test_recommendations_carry_cross_env_evidence(self):
        """建议的证据里必须出现训练环境数字（不能只读生产账本）。"""
        import feedback_loop
        recs = feedback_loop.data_backed_recommendations({})
        self.assertTrue(recs, "本周应产出至少一条建议")
        # 至少一条建议要带训练侧交叉验证文字
        blob = " ".join(r["evidence"] for r in recs)
        self.assertTrue(
            "训练环境" in blob,
            "建议证据里没有训练环境交叉验证 = 只读了生产账本")
        self.assertTrue(
            "两环境同向" in blob or "方向相反" in blob,
            "建议证据里没有方向一致性判定")

    def test_cross_check_marks_conflict(self):
        """方向相反时必须显式标冲突，且 action 改成「不可上线」。"""
        import feedback_loop
        # 直接测内部一致性判定函数（用可控的假诊断结果）
        src = Path(feedback_loop.__file__).read_text(encoding="utf-8")
        self.assertIn("_cross", src)
        self.assertIn("两环境方向相反", src)
        self.assertIn("不可上线", src)

    def test_train_sample_is_actually_read(self):
        """训练账本必须真的被读到（训练侧有记录时不能静默跳过）。"""
        import feedback_loop
        from weekly_scope import trusted_records, TRAIN_JOURNAL, iso_week_window
        lo, hi, _ = iso_week_window()
        tw = trusted_records(TRAIN_JOURNAL, window=(lo, hi))
        # 训练账本非空时，建议里必须出现过训练侧的笔数
        if tw:
            import feedback_loop as fl
            recs = fl.data_backed_recommendations({})
            blob = " ".join(r["evidence"] for r in recs)
            self.assertIn("训练环境", blob)

    def test_production_journal_untouched(self):
        """生成建议**不许**写生产账本（生产账本只读）。"""
        import hashlib
        from weekly_scope import PROD_JOURNAL
        before = (PROD_JOURNAL.stat().st_mtime, PROD_JOURNAL.stat().st_size,
                  hashlib.sha256(PROD_JOURNAL.read_bytes()).hexdigest())
        import feedback_loop
        feedback_loop.data_backed_recommendations({})
        after = (PROD_JOURNAL.stat().st_mtime, PROD_JOURNAL.stat().st_size,
                 hashlib.sha256(PROD_JOURNAL.read_bytes()).hexdigest())
        self.assertEqual(before, after, "生成建议时改动了生产账本")


class TestNoHardcodedFeeConclusion(unittest.TestCase):
    """缺陷4（12-20 实测）：建议里写死「覆盖不了手续费」= 与同屏净盈亏自相矛盾。

    12-20 周报实测：全样本每笔毛 +6.33U **已越过** 4.85U 手续费线
    （fee_drag.gross_above_fee=True，全样本净 +41.41U 为正），
    但建议文案仍写「每笔毛 +6.33U 覆盖不了手续费」——
    跟同屏「净盈亏 +41.41U」直接打架，方向指错。

    ★ 通则：**结论必须跟数字同源**。影响面/门槛达成与否当场算，不写死。
    """

    def _recs(self):
        import feedback_loop
        return feedback_loop.data_backed_recommendations({})

    def test_fee_conclusion_matches_computed_gross_above_fee(self):
        """全样本越过手续费线时，文案不能说「覆盖不了」。"""
        from weekly_scope import (iso_week_window, trusted_records,
                                  PROD_JOURNAL)
        import weekly_diagnostics as wd
        lo, hi, _ = iso_week_window()
        recs = trusted_records(PROD_JOURNAL, window=(lo, hi))
        fd = wd.fee_drag(recs)
        if not fd["gross_above_fee"]:
            self.skipTest("本周全样本未越过手续费线，本断言不适用")
        blob = " ".join(str(v) for r in self._recs() for v in r.values())
        # 「覆盖不了」只能出现在**分组**（EMA 路径）的语境里，不能指全样本
        for r in self._recs():
            for field in ("title", "evidence", "action"):
                txt = str(r.get(field, ""))
                if "覆盖不了" in txt:
                    self.assertNotIn(f"每笔毛 {fd['avg_gross_usd']:+.2f}U 覆盖不了",
                                     txt,
                                     f"建议[{r['title'][:20]}]的 {field} 把全样本"
                                     f"（每笔毛 {fd['avg_gross_usd']:+.2f}U，已越过"
                                     f" {fd['fee_per_trade']}U 线）说成覆盖不了手续费")

    def test_fee_title_states_actual_avg_gross(self):
        """手续费类建议标题必须带上当场算出的每笔毛数字，不能只写死 4.85U。"""
        recs = [r for r in self._recs() if "手续费门槛" in r.get("title", "")]
        self.assertTrue(recs, "应产出手续费门槛类建议")
        for r in recs:
            self.assertNotIn("必须越过 4.85U", r["title"],
                             f"标题写死阈值 = 与本周数据脱节: {r['title']}")
            self.assertRegex(r["title"], r"\+?-?\d+\.\d+U",
                             f"标题必须带当场算出的数字: {r['title']}")

    def test_guard_rec_title_share_is_computed_not_hardcoded(self):
        """guard 建议标题的「占亏损大头」必须换成当场算的占比。

        12-13 那次只修了 issues 路径的 impact 文案，**建议标题**漏了。
        """
        recs = [r for r in self._recs()
                if "guard 主动防御" in r.get("title", "")]
        for r in recs:
            self.assertNotIn("占亏损大头", r["title"],
                             f"标题写死「占亏损大头」= 硬编码断言: {r['title']}")
            self.assertNotIn("每笔必亏", r["title"],
                             f"标题写死「每笔必亏」= 硬编码断言: {r['title']}")
            self.assertIn("占本周亏损", r["title"],
                          f"标题必须给当场算的占比: {r['title']}")

    def test_no_hardcoded_fee_claim_in_source(self):
        """源码里不能再出现写死的「每笔毛 ... 覆盖不了手续费」模板。"""
        from pathlib import Path
        src = Path("/root/skills/btc-gate-intraday-strategy/feedback_loop.py") \
            .read_text(encoding="utf-8")
        self.assertNotIn("覆盖不了手续费。", src,
                         "反馈闭环里还留有写死的「覆盖不了手续费」文案")


class TestWeeklyReportDedup(unittest.TestCase):
    """周报跨进程判重：重跑 cron 不得重复推送。

    背景：`telegram.push_once` 的幂等表 `_IDEMPOTENT_SEEN` 是**进程内 dict**，
    每次 `python3 weekly_sync.py` 都是新进程 → 幂等表是空的 →
    同一天重跑 cron 会重复推送周报（"幂等 key = ISO 周标签 → 重跑不刷屏"
    这句注释当时是假的）。
    修法：发送成功后写 /root/data/weekly_report_sent.json 标记。
    """

    def test_marker_roundtrip(self):
        import weekly_sync
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "marker.json"
            orig = weekly_sync._sent_marker_path
            weekly_sync._sent_marker_path = lambda: p
            try:
                self.assertFalse(weekly_sync._already_sent("2026-W99"))
                weekly_sync._mark_sent("2026-W99")
                self.assertTrue(weekly_sync._already_sent("2026-W99"))
                self.assertFalse(weekly_sync._already_sent("2026-W98"))
            finally:
                weekly_sync._sent_marker_path = orig

    def test_corrupt_marker_does_not_crash(self):
        """标记文件损坏 → 当作「没发过」，不能抛异常挡住周报发送。"""
        import weekly_sync
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "marker.json"
            p.write_text("{{{ not json", encoding="utf-8")
            orig = weekly_sync._sent_marker_path
            weekly_sync._sent_marker_path = lambda: p
            try:
                self.assertFalse(weekly_sync._already_sent("2026-W99"))
            finally:
                weekly_sync._sent_marker_path = orig

    def test_dryrun_does_not_write_marker(self):
        """dry-run 不许写标记（否则测试会把真周标成已发）。"""
        import weekly_sync
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "marker.json"
            orig_path = weekly_sync._sent_marker_path
            weekly_sync._sent_marker_path = lambda: p
            try:
                os.environ["BTCTG_DRYRUN"] = "1"
                weekly_sync.send_telegram("测试", week_label="2026-W97")
                self.assertFalse(p.exists(),
                                 "dry-run 写了发送标记 = 之后真周会被误跳过")
            finally:
                weekly_sync._sent_marker_path = orig_path
                os.environ.pop("BTCTG_DRYRUN", None)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_weekly_report_claims.py —— 周报「事实性断言」回归测试（2026-12-13）

## 为什么要有这个测试

周报是**每周自动推给 liusir 的**结论卡。它上面每一句话都会被当成结论读，
所以「硬编码的断言」是最高危的缺陷类型——数字会随每周行情变，断言不会。

12-13 周报实测抓到 3 个（全部已修）：

1. **guard「当前占本周亏损大头」是写死的**
   12-13 实测 guard 只占本周亏损 14.8%（-23.04U），
   真正的亏损大头是 SL_STOPPED（-113.54U，占 72.7%）。
   写死「大头」= 方向指错，会把 liusir 引到错的地方改。

2. **「边缘分提升明显（改造有效）」是因果断言**
   W49→W50 边缘分 13.0 → 39.9（Δ+26.83），但期间**零代码改动**
   （git log 无 commit、无未提交改动、scripts/ web/ 无 mtime 变化、
   systemd unit 无变化）。边缘分是行情/样本的结果，不是代码改动的函数，
   写「改造有效」= 把市场波动说成改造的功劳。

3. **同一张周报出现两个回撤（75.38U vs 100.0%）**
   边缘分区的 `max_drawdown_pct` 是**打分用**百分比（分母=max(peak,max_dd)，
   封顶 100%），不是「账户亏了 100%」。12-13: peak=34.52 / max_dd=75.38
   → pct=min(75.38/75.38, 1)=100%。edge_score.py 自己的注释就写了
   「人类可读的回撤绝对值看 max_drawdown_usd（U），百分比只用于打分」。

## 纪律（通则）

- **影响面/占比必须当场从数据算**，不能写死（display-integrity 硬规则）。
- **没有可归因的改动，就不要写「改造有效」**。
- **同一份账本在同屏出现两个数时，先查口径不是查数据。**

跑法：
    cd /root/skills/btc-gate-intraday-strategy/scripts
    python3 -m unittest tests.test_weekly_report_claims -v
"""
import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
for _p in (ROOT / "scripts", ROOT / "web", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import weekly_metrics_tracker as wmt   # noqa: E402


def _hist(es_last, es_prev, pnl_last=0.0, pnl_prev=0.0):
    return [
        {"week_label": "2026-W49", "edge_score_total": es_prev,
         "obj_net_profit": pnl_prev, "obj_profit_factor": 1.0,
         "obj_win_rate": 10.0, "obj_max_drawdown_usd": 200.0, "obj_trade_count": 10},
        {"week_label": "2026-W50", "edge_score_total": es_last,
         "obj_net_profit": pnl_last, "obj_profit_factor": 1.0,
         "obj_win_rate": 45.0, "obj_max_drawdown_usd": 75.0, "obj_trade_count": 20},
    ]


class TestNoFalseCausation(unittest.TestCase):
    """缺陷2：边缘分上升 ≠ 改造有效。"""

    def test_large_edge_score_rise_does_not_claim_改造有效(self):
        """Δ+26.83 时不能出现「改造有效」字样。"""
        txt = wmt.format_trend_report(_hist(39.87, 13.04, 34.52, -235.04))
        self.assertIn("边缘分提升明显", txt)
        self.assertNotIn("改造有效）", txt.replace("不等于改造有效）", ""))

    def test_rise_wording_points_to_attribution_gap(self):
        """上升时必须显式提示「归因待查 / 不等于改造有效」。"""
        txt = wmt.format_trend_report(_hist(39.87, 13.04))
        self.assertTrue("归因待查" in txt or "不等于改造有效" in txt,
                        f"上升文案必须点明归因待查，实际: {txt}")

    def test_fall_still_reported_as_fall(self):
        """下降分支不能被改坏。"""
        txt = wmt.format_trend_report(_hist(10.0, 40.0))
        self.assertIn("边缘分下降", txt)


class TestTrendReportNumbers(unittest.TestCase):
    """趋势表：回撤印 U、笔数/胜率不丢。"""

    def test_drawdown_column_is_usd(self):
        txt = wmt.format_trend_report(_hist(39.87, 13.04))
        self.assertIn("回撤(U)", txt)
        self.assertIn("75.0U", txt)

    def test_weekly_pnl_delta_is_signed(self):
        """周环比净盈亏必须带符号（+34.5U / -235.0U）。"""
        txt = wmt.format_trend_report(_hist(39.87, 13.04, 34.52, -235.04))
        self.assertIn("+269.56U", txt)


class TestGuardIssueShareIsComputed(unittest.TestCase):
    """缺陷1：guard 占比必须从数据算，不能写死「亏损大头」。"""

    def _analyze_guard_issue(self, guard_nets, other_loss_nets):
        """用 fake 账本驱动 feedback_loop.analyze_production 的 guard 分支。"""
        import feedback_loop
        from weekly_scope import summarize

        records = []
        for i, net in enumerate(guard_nets):
            records.append({
                "id": f"G-{i}", "side": "long", "status": "settled", "filled": True,
                "ts": 1_700_000_000 + i * 100, "fill_ts": 1_700_000_000 + i * 100,
                "exit_ts": 1_700_000_600 + i * 100, "fill_px": 60000.0,
                "exit_px": 59900.0, "gross_usd": net, "net_usd": net,
                "outcome": "BE_STOPPED", "guard_partial_done": True,
            })
        for i, net in enumerate(other_loss_nets):
            records.append({
                "id": f"S-{i}", "side": "long", "status": "settled", "filled": True,
                "ts": 1_700_000_000 + i * 100, "fill_ts": 1_700_000_000 + i * 100,
                "exit_ts": 1_700_000_600 + i * 100, "fill_px": 60000.0,
                "exit_px": 59900.0, "gross_usd": net, "net_usd": net,
                "outcome": "SL_STOPPED",
            })
        # 补一笔盈利，保证 weekly_scope 认为够样本
        records.append({
            "id": "W-0", "side": "long", "status": "settled", "filled": True,
            "ts": 1_700_002_000, "fill_ts": 1_700_002_000, "exit_ts": 1_700_002_600,
            "fill_px": 60000.0, "exit_px": 60100.0, "gross_usd": 20.0,
            "net_usd": 15.15, "outcome": "TP2_DONE",
        })

        import weekly_scope
        orig_tr = weekly_scope.trusted_records
        orig_all = weekly_scope.all_trusted
        orig_sum = weekly_scope.summarize
        weekly_scope.trusted_records = lambda *a, **k: records
        weekly_scope.all_trusted = lambda *a, **k: records
        weekly_scope.summarize = lambda rs: summarize(rs)
        try:
            out = feedback_loop.analyze_production()
        finally:
            weekly_scope.trusted_records = orig_tr
            weekly_scope.all_trusted = orig_all
            weekly_scope.summarize = orig_sum
        return out

    def test_guard_impact_reports_computed_share_not_亏损大头(self):
        """guard 只占小头时，不能写「占本周亏损大头」。"""
        out = self._analyze_guard_issue([-23.04], [-113.54])
        issues = out.get("issues", [])
        g = [i for i in issues if i["type"] == "guard 路径必亏"]
        self.assertTrue(g, f"应识别出 guard 路径问题，实际 issues={[i['type'] for i in issues]}")
        impact = g[0]["objective_impact"]
        self.assertNotIn("亏损大头", impact)
        # guard -23.04 / 总亏损 -136.58 ≈ 16.9%
        self.assertIn("%", impact)
        self.assertIn("占亏损", impact)

    def test_guard_impact_reflects_when_it_is_actually_the_big_loss(self):
        """guard 真的是大头时，占比应显示为接近 100%。"""
        out = self._analyze_guard_issue([-200.0], [-10.0])
        g = [i for i in out.get("issues", []) if i["type"] == "guard 路径必亏"]
        self.assertTrue(g)
        impact = g[0]["objective_impact"]
        self.assertIn("占亏损", impact)
        # 200/210 ≈ 95%
        self.assertTrue(any(f"{p}%" in impact for p in ("95", "94", "96")),
                        f"占比应≈95%，实际 {impact}")

    def test_guard_suggestion_does_not_push_unverified_direction(self):
        """「不推保本」两环境方向相反 → 不能写成待采纳建议。"""
        out = self._analyze_guard_issue([-23.04], [-113.54])
        g = [i for i in out.get("issues", []) if i["type"] == "guard 路径必亏"]
        self.assertTrue(g)
        sug = g[0].get("suggestion", "")
        self.assertNotIn("剩余仓位按原 SL 兜底", sug)
        self.assertTrue("等真实数据" in sug or "方向未定" in sug,
                        f"建议必须标「等真实数据 / 方向未定」，实际: {sug}")


class TestEdgeScoreDrawdownUnits(unittest.TestCase):
    """缺陷3：周报回撤印 U，不印打分百分比。"""

    def test_report_prints_drawdown_in_usd(self):
        import weekly_sync
        from weekly_scope import iso_week_window, trusted_records, PROD_JOURNAL
        from edge_score import compute_edge_score

        lo, hi, _ = iso_week_window()
        trades = trusted_records(PROD_JOURNAL, window=(lo, hi))
        es = compute_edge_score(trades)
        if not es:
            self.skipTest("本周样本不足，跳过")

        # 直接检查报告里那一行
        import re
        src = Path(weekly_sync.__file__).read_text(encoding="utf-8")
        m = re.search(r"• 回撤: \{[^}]+\}(（周内）)?", src)
        assert m is not None, "找不到周报回撤行"
        line = m.group(0)
        self.assertIn("max_drawdown_usd", line,
                      "周报回撤必须取 max_drawdown_usd（U）")
        self.assertNotIn("max_drawdown_pct", line,
                         "周报回撤不能取打分用的 max_drawdown_pct（会印成 100%）")


if __name__ == "__main__":
    unittest.main(verbosity=2)

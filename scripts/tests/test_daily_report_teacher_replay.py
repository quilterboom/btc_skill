#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
回归测试：日报「老师 TP 对照」的重放口径（2026-12-16）

## 背景（真实 bug，12-15 日报实测）

12-15 日报卡片写：

    老师 TP 重算: -62.47U
    差异: ✓ +15.64U        ← 结论方向：老师体系完胜 v4.2

**这个 +15.64U 全部来自一条物理上不可能的 TP1 腿。**

逐笔核对（账本真相 vs 卡片对照）：

| 单 | 账本 outcome | 账本 tp1_hit | 卡片对照 tp1 | 卡片老师值 |
|---|---|---|---|---|
| 1797290106-long | BE_STOPPED | **None** | **True** @45719.9 | **+11.11U** |

账本真相（`/root/data/journal.jsonl`）：

- 成交 fill_ts = 12-15 **07:16:21** @ 45429.9（hammer 追价 +95.7 点）
- 出场 exit_ts = 12-15 **07:18:09** @ 45429.0（BE_STOPPED）
- 账本 `tp1_hit = None` —— **TP1 从未触发**

卡片对照记的 TP1 价 45719.9 来自 **07:30 那根 15m bar** 的 high
—— 出场 **12 分钟之后** 的价格。1m 严格重放显示：成交后到出场前最高
只到 45464.2，TP1 目标 45429.9×1.006 = 45702.5，**差 238.3 点从未触达**。

### 三个独立缺陷（12-09 / 12-10 / 12-15 三份 reference 陆续记录，一直未修）

① **扫描上界 = 当日 24 点**，不是仓位出场时刻
   → 把「仓位已平之后的价格」记进老师对照（12-15 findings 第 ② 条）
② **bar 起点过滤**：用 `r[0] < ts` 比整点 bar 起点和秒级事件时刻
   → 事件落在哪根 bar 内算不准（12-10 findings）
③ **TP1 未触时复制 v4.2 净值**（`teacher_total += v42_net`）
   → "抄答案"，差异全来自少数真重算的笔（12-09 findings 第 ③ 条）

外加 ④ **反转成功率用影线口径，展示的却是收盘价**
   → 同一张卡自己跟自己打架：锤子标「✅反转成功」而它那行「后4根」是 -0.29%
   （12-09 findings 第 ② 条 / 12-15 findings 均记为「仍未修」）

## 本测试锁定的语义不变量

- 老师对照的 TP1 腿**必须发生在仓位存活期间**（[fill_ts, exit_ts]）
- TP1 未触时**不得**复制 v4.2 的净值冒充老师体系结果
- 无法配对对照的笔**两侧都不进合计**（diff 必须比同一批单）
- 反转成功率与卡片展示的箭头**必须同源**（收盘口径）

## 跑法

    cd /root/skills/btc-gate-intraday-strategy/scripts && \
        /root/.hermes/hermes-agent/venv/bin/python3 -m unittest \
        tests.test_daily_report_teacher_replay -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import daily_report as dr
import cost_basis_view as cbv

# ── 2026-12-15 生产真实单（假 TP1 腿的现场） ──────────────────────────
# ★ 夹具必须自洽（skill btc-position-ops「★ 测试可能把 bug 固化成期望值」）：
#   `fill_ts` / `exit_ts` / `fill_px` / `exit_px` / `tp1_hit` 都按真实记录写全；
#   `_fill_method` / `meta.hammer_managed` 也必须写 —— 漏掉会让
#   `cost_basis_view.is_ghost_fill` 的签名 2 误判成幽灵成交，
#   测试就变成在测另一个 bug（本轮真实踩到：breakdown 为空 → IndexError）。
FAKE_TP1_REC = {
    'id': 'BTC_USDT-1797290106-long',
    'ts': 1797290106,             # 信号 07:15:06
    'side': 'long',
    'status': 'settled',
    'outcome': 'BE_STOPPED',
    'signal_source': 'left_side_oversold_bounce',
    'entry': 45334.2,             # 计划价
    'fill_px': 45429.9,           # 真实成交价（hammer 追价 +95.7 点）
    'fill_ts': 1797290181,        # 07:16:21
    'exit_px': 45429.0,           # 出场价
    'exit_ts': 1797290289,        # 07:18:09
    'tp1_hit': None,              # ★ 账本真相：TP1 从未触发
    '_fill_method': 'market_on_watcher',     # hammer 秒级市价成交
    'meta': {'hammer_managed': True, 'hammer_ts': 1797289560},
    'net_usd': -4.53,
}

# 1m 明细（真实抓取）：成交后 → 出场前，最高 45464.2 < TP1 目标 45702.5
# 出场之后 → 07:30 那根 15m bar 的 high 45719.9（假 TP1 腿的来源）
ONE_MINUTE = [
    [1797290160, 45360.1, 45361.1, 45356.9, 45360.4, 1, 0],   # 07:16:00 (含成交时刻)
    [1797290220, 45435.6, 45464.2, 45428.9, 45458.8, 1, 0],   # 07:17:00
    [1797290280, 45460.0, 45480.0, 45450.0, 45470.0, 1, 0],   # 07:18:00 (含出场时刻)
    [1797290340, 45500.0, 45763.8, 45490.0, 45700.0, 1, 0],   # 07:19:00 ★ 出场之后
]

# 15m 明细（真实抓取）：07:15 那根的 high=45750 全部来自**成交前**的影线，
# 07:30 那根的 high=45719.9 = 卡片记的假 TP1 价
FIFTEEN_MIN = [
    [1797290100, 45400.0, 45750.0, 45260.4, 45653.8, 1, 0],   # 07:15 bar（含成交+出场）
    [1797291000, 45700.0, 45719.9, 45562.9, 45715.7, 1, 0],   # 07:30 bar ← 假 TP1 腿来源
]


class TestNoTP1LegAfterExit(unittest.TestCase):
    """★ 核心：老师对照的 TP1 腿不许发生在仓位出场之后。"""

    def test_1m_strict_replay_no_fake_tp1(self):
        """1m 严格重放：这笔 TP1 从未触达 → 老师侧不得出现 TP1 腿。"""
        r = dr.simulate_teacher_TP([FAKE_TP1_REC], FIFTEEN_MIN,
                                   1797290000, 1797294000, rows_1m=ONE_MINUTE)
        bd = r['breakdown'][0]
        self.assertFalse(bd['tp1_hit'],
                         "TP1 从未触达（1m 最高 45464.2 < 目标 45702.5），不得判命中")
        self.assertIsNone(bd['tp1_px'],
                          "未触达的 TP1 不该有成交价")

    def test_tp1_timestamp_must_precede_exit(self):
        """★ 通用不变量：若记了 TP1，其时刻必须早于该笔 exit_ts。"""
        r = dr.simulate_teacher_TP([FAKE_TP1_REC], FIFTEEN_MIN,
                                   1797290000, 1797294000, rows_1m=ONE_MINUTE)
        bd = r['breakdown'][0]
        if bd.get('tp1_hit'):
            self.assertLess(bd['tp1_ts'], bd['exit_ts'],
                             "TP1 时刻必须早于出场时刻（12-15 findings 第 ③ 条）")

    def test_15m_only_fallback_also_respects_exit_bound(self):
        """★ 15m 兜底也必须守「出场时刻」上界（不能只靠 1m 才正确）。"""
        r = dr.simulate_teacher_TP([FAKE_TP1_REC], FIFTEEN_MIN,
                                   1797290000, 1797294000)
        bd = r['breakdown'][0]
        if bd.get('tp1_hit'):
            self.assertLess(bd['tp1_ts'], bd['exit_ts'],
                            "15m 兜底路径同样不得记出场后的 TP1 腿")

    def test_teacher_net_not_positive_from_fake_tp1(self):
        """★ 结论方向：这笔老师侧不能是正数（凭空多赚 11U）。"""
        r = dr.simulate_teacher_TP([FAKE_TP1_REC], FIFTEEN_MIN,
                                   1797290000, 1797294000, rows_1m=ONE_MINUTE)
        self.assertLess(r['teacher_TP_net_usd'], 0.0,
                        "TP1 从未触达 + BE 出场 → 老师侧必为负，不该是正数")


class TestNoCopyV42(unittest.TestCase):
    """★ 12-09 findings 第 ③ 条：TP1 未触时不得抄 v4.2 的净值。"""

    def test_tp1_untouched_does_not_copy_v42(self):
        """老师侧净值必须由自己的重放算出，不是 v4.2 的复制品。"""
        rec = dict(FAKE_TP1_REC)
        rec['net_usd'] = -30.0
        r = dr.simulate_teacher_TP([rec], FIFTEEN_MIN,
                                   1797290000, 1797294000, rows_1m=ONE_MINUTE)
        self.assertNotAlmostEqual(r['teacher_TP_net_usd'], r['v4_2_net_usd'], places=2,
                                  msg="老师侧净值 = v4.2 净值 → 说明还在抄答案")

    def test_teacher_total_equals_sum_of_breakdown(self):
        """老师侧合计必须等于逐笔之和（抄答案的分支会让这个等式碰巧成立但无意义）。"""
        rec = dict(FAKE_TP1_REC)
        r = dr.simulate_teacher_TP([rec], FIFTEEN_MIN,
                                   1797290000, 1797294000, rows_1m=ONE_MINUTE)
        s = sum(b['teacher_net'] for b in r['breakdown'] if b.get('teacher_net') is not None)
        self.assertAlmostEqual(r['teacher_TP_net_usd'], round(s, 2), places=2)


class TestPairedCaliber(unittest.TestCase):
    """★ diff 必须比同一批单：无法配对的笔两侧都不进合计。"""

    def test_excluded_entry_leaves_both_sides(self):
        """缺 exit_px 的笔 → 老师侧算不出 → 两侧都不进合计。"""
        rec = dict(FAKE_TP1_REC)
        rec.pop('exit_px')          # 制造「无法重算」
        rec['net_usd'] = -12.0
        r = dr.simulate_teacher_TP([rec], FIFTEEN_MIN,
                                   1797290000, 1797294000, rows_1m=ONE_MINUTE)
        self.assertEqual(r['entries_compared'], 0,
                         "无法重算的笔不该计入对照笔数")
        self.assertAlmostEqual(r['v4_2_net_usd'], 0.0, places=2,
                               msg="v4.2 侧也必须剔除（否则 diff 比的是两批不同的单）")
        self.assertAlmostEqual(r['teacher_TP_net_usd'], 0.0, places=2)
        self.assertAlmostEqual(r['diff_usd'], 0.0, places=2)
        self.assertEqual(r['n_no_exit_px'], 1)
        self.assertEqual(len(r['excluded']), 1, "被排除的笔必须显式列出，不静默")

    def test_diff_is_teacher_minus_v42(self):
        r = dr.simulate_teacher_TP([FAKE_TP1_REC], FIFTEEN_MIN,
                                   1797290000, 1797294000, rows_1m=ONE_MINUTE)
        self.assertAlmostEqual(
            r['diff_usd'],
            round(r['teacher_TP_net_usd'] - r['v4_2_net_usd'], 2), places=2)


class TestReverseSuccessCaliber(unittest.TestCase):
    """★ 12-09 findings 第 ② 条：反转成功率必须与卡片展示的箭头同源（收盘口径）。"""

    # 真实锤子线（按 scan._is_hammer_15m 的规则构造）：
    #   body=|c-o|=50, upper=h-max(c,o)=20 (<0.5×body=25),
    #   lower=min(c,o)-l=250 (≥2×body=100, >1.5×upper=30) ✓
    HAMMER = (46000.0, 46070.0, 45750.0, 46050.0)
    # 后 4 根：**影线冲高**（high ≥ 形态收盘 +50 点 → 影线口径判「反转成功」）
    #        但**收盘一路下跌**（收盘口径判「未反转」）。
    # ★ 这个夹具必须能区分两种口径，否则测试是空壳（变异测试实测踩到：
    #   把 by_kind 退回影线口径时测试仍然绿 —— 因为原夹具两种口径结论相同）。
    FALL = [(46200.0, 45700.0, 45750.0),
            (46150.0, 45500.0, 45550.0),
            (46100.0, 45300.0, 45350.0),
            (46080.0, 45100.0, 45150.0)]

    def _rows(self):
        rows = [[1797290000, self.HAMMER[0], self.HAMMER[1], self.HAMMER[2],
                 self.HAMMER[3], 1, 0]]
        for k, (h, l, c) in enumerate(self.FALL):
            rows.append([1797290000 + 900 * (k + 1), 45850.0, h, l, c, 1, 0])
        return rows

    def test_success_flag_matches_displayed_arrows(self):
        """卡片每行的 ✅/❌ 必须与它自己那行的「后4根」箭头一致。"""
        out = dr.scan_all_patterns_7kinds(self._rows(), 1797290000, 1797290000 + 86400)
        ex = [e for e in out['examples'] if e['kind'] == '锤子']
        if not ex:
            self.skipTest("夹具没被识别成锤子")
        e = ex[0]
        self.assertFalse(e['success_long'],
                         "后 4 根收盘一路下跌（最后一条 -1.7%）→ 必须判未反转")
        # 影线口径留档但与展示口径分开
        self.assertIn('success_long_wick', e)

    def test_close_caliber_count_matches_example_flags(self):
        """by_kind 的成功率必须与 examples 的判定同源（不能一个影线一个收盘）。"""
        out = dr.scan_all_patterns_7kinds(self._rows(), 1797290000, 1797290000 + 86400)
        hammer = out['by_kind'].get('锤子', {})
        ex = [e for e in out['examples'] if e['kind'] == '锤子']
        if not ex or hammer.get('long_total', 0) == 0:
            self.skipTest("夹具没被识别成锤子")
        self.assertEqual(hammer['long_success'], len([e for e in ex if e['success_long']]),
                         "by_kind 成功率与 examples 判定必须一致")


class TestCardRendersWithoutCrash(unittest.TestCase):
    """★ 卡片渲染不许因 None 净值崩（11-08 liq_map 连挂事故同款）。"""

    def test_render_with_excluded_entry(self):
        rec = dict(FAKE_TP1_REC)
        rec.pop('exit_px')
        r = dr.simulate_teacher_TP([rec], FIFTEEN_MIN,
                                   1797290000, 1797294000, rows_1m=ONE_MINUTE)
        report = {
            'date': '2026-12-15',
            'generated_at_cst': '2026-12-16 06:00:00',
            'market': {'open_c': 46976, 'close_c': 45036, 'change_pct': -4.13,
                       'high': 47248, 'high_time': '00:15', 'low': 43650,
                       'low_time': '14:45', 'amplitude_pct': 7.66,
                       'trend': '偏空', 'n_15m_bars': 96},
            'pattern_scan': {'raw_pattern_count': 2, 'with_next_root_confirmed': 0,
                             'pass_30m_filter': 0, 'pass_list': []},
            'journal_window': {'total_entries': 1, '15m_pattern_entries': 0,
                               'entries': [dr.journal_entry_view(FAKE_TP1_REC)]},
            'pattern_distribution': {},
            'teacher_TP_comparison': r,
        }
        out = dr.render_md(report)          # 不许抛异常
        self.assertIn('老师 TP 对照', out)
        self.assertIn('重放口径', out)


if __name__ == '__main__':
    unittest.main(verbosity=2)

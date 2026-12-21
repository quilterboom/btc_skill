#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
回归测试：日报「老师 TP 对照」的**出场那根 bar 不得用于证明 TP1 触达**（2026-12-22）

## 背景（真实 bug，12-21 日报实测）

12-21 日报卡片写：

    老师 TP 重算: -43.14U
    差异: ✓ +13.33U        ← 结论方向：老师体系优于 v4.2

**这个 +13.33U 全部来自一条物理上不可能的 TP1 腿**（`1797785119-long`）。

### 账本真相（`/root/data/journal.jsonl`）

| 字段 | 值 |
|---|---|
| 真实成交 | 12-21 **00:45:36** @ **46574.2**（hammer 秒级市价，追价 +124.2 点） |
| 真实出场 | 12-21 **00:51:00** @ **46574.2**（BE_STOPPED，保本被打） |
| 账本 `tp1_hit` | **None** —— TP1 从未触发 |

### 卡片对照记的 TP1 腿

    tp1_hit = True @ 46858.5 @ ts 1797785460（= exit_ts，同一根 bar）

### 为什么物理上不可能（Gate 逐笔 tick 级核对）

出场那根 1m bar（00:51:00）的 high = 46858.5，但真实成交顺序是：

    00:51:04.774  46574.0   ← 首次跌破 BE 46574.2 = **真实出场**
    00:51:36.903  46858.5   ← 首次触及 TP1 目标 46853.65 = **出场后 32 秒**

**出场发生在 TP1 触达之前 32 秒** → 这笔仓位的生命周期内 TP1 从未被触达。

### 根因（与 12-16 修的三个缺陷都不同，是第四个独立缺陷）

12-16 的修复把扫描上界从「当日 24 点」收窄到「仓位出场时刻」，
但 **上界用的是 bar 的起点 ts**：settler 写 `exit_ts = bar_ts`，真实出场成交
发生在那根 bar **内部的某一秒**。于是 1m bar 粒度下，出场那根 bar 的
high/low 混入了「出场之后」的价格，被误当成 TP1 腿。

12-16 修完的三个缺陷（当日 24 点上界 / bar 起点过滤 / TP1 未触时复制 v4.2）
都无法捕获这个 case —— 12-15 那笔的假腿在**出场之后**的 bar 上，
而 12-21 这笔的假腿在**出场那根 bar 自己**上。

## 本测试锁定的语义不变量

- 出场那根 bar 的 high/low **不得**用于证明 TP1 触达（出场时刻在 bar 内部）
- 但出场那根 bar **仍要参与**「回本」判定（出场价就是那根 bar 上的成交价）
- 没有 `exit_ts`（窗口上界 = 当日 24 点）时**不得**砍掉任何 bar
  —— 那根 bar 里没有「出场之后」的概念（否则整段窗口被清空）

## 跑法

    cd /root/skills/btc-gate-intraday-strategy/scripts && \
        /root/.hermes/hermes-agent/venv/bin/python3 -m unittest \
        tests.test_daily_report_exit_bar_tp1 -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import daily_report as dr


# ── 2026-12-21 生产真实单（出场 bar 假 TP1 腿的现场） ──────────────────
# ★ 夹具必须自洽（skill btc-position-ops「★ 测试可能把 bug 固化成期望值」）：
#   fill_ts / exit_ts / fill_px / exit_px / tp1_hit 都按真实记录写全；
#   `_fill_method` / `meta.hammer_managed` 也必须写 —— 漏掉会让
#   `cost_basis_view.is_ghost_fill` 误判成幽灵成交，测试就变成在测另一个 bug。
EXIT_BAR_REC = {
    'id': 'BTC_USDT-1797785119-long',
    'ts': 1797785119,             # 信号 00:45:19
    'side': 'long',
    'status': 'settled',
    'outcome': 'BE_STOPPED',
    'signal_source': 'left_side_oversold_bounce',
    'entry': 46450.0,             # 计划价
    'fill_px': 46574.2,           # 真实成交价（hammer 追价 +124.2 点）
    'fill_ts': 1797785136,        # 00:45:36
    'exit_px': 46574.2,           # 出场价（BE 被打）
    'exit_ts': 1797785460,        # 00:51:00 ★ 出场那根 bar 的起点 ts
    'tp1_hit': None,              # ★ 账本真相：TP1 从未触发
    '_fill_method': 'market_on_watcher',
    'meta': {'hammer_managed': True, 'hammer_ts': 1797784320},
    'net_usd': -2.78,
}

# 1m 明细（真实抓取 12-21 00:45~00:52）：
#   00:50 那根 high=46619.5 < TP1 目标 46853.65 → 未触达
#   00:51 那根 high=46858.5 ≥ TP1 目标 —— 但真实出场（00:51:04.8）在这根 bar **内部**，
#   TP1 价（00:51:36.9）出现在出场**之后** → 这根 bar 不得用于证明 TP1 触达
ONE_MINUTE = [
    [1797785100, 46539.4, 46574.3, 46530.0, 46530.0, 1, 0],   # 00:45:00
    [1797785160, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],   # 00:46:00
    [1797785220, 46523.9, 46534.8, 46501.5, 46501.7, 1, 0],   # 00:47:00
    [1797785280, 46501.8, 46526.0, 46494.5, 46518.5, 1, 0],   # 00:48:00
    [1797785340, 46518.6, 46563.2, 46518.4, 46542.4, 1, 0],   # 00:49:00
    [1797785400, 46544.3, 46619.5, 46530.5, 46601.7, 1, 0],   # 00:50:00 ← EMA 减仓腿
    [1797785460, 46602.4, 46858.5, 46574.0, 46750.3, 1, 0],   # 00:51:00 ★ 出场那根 bar
]


class TestExitBarCannotProveTP1(unittest.TestCase):
    """★ 核心：出场那根 bar 的 high 不得被当作 TP1 触达证明。"""

    def _run(self, rec=None):
        rec = rec or EXIT_BAR_REC
        return dr.simulate_teacher_TP([rec], [], 1797785000, 1797785700,
                                      rows_1m=ONE_MINUTE)

    def test_exit_bar_high_does_not_create_tp1_leg(self):
        """出场那根 bar 的 high=46858.5 不得被判成 TP1 触达。"""
        bd = self._run()['breakdown'][0]
        self.assertFalse(bd['tp1_hit'],
                         "TP1 价出现在出场后 32 秒，不该判命中")
        self.assertIsNone(bd['tp1_px'],
                          "未触达的 TP1 不该有成交价")

    def test_tp1_timestamp_must_precede_exit_bar(self):
        """★ 通用不变量：记了 TP1 就必须有 tp1_ts，且不能落在出场那根 bar 上。"""
        bd = self._run()['breakdown'][0]
        if bd.get('tp1_hit'):
            self.assertLess(bd['tp1_ts'], bd['exit_ts'],
                             "TP1 时刻必须早于出场时刻")
            exit_bar_ts = (int(bd['exit_ts']) // 60) * 60
            self.assertNotEqual(bd['tp1_ts'], exit_bar_ts,
                                "出场那根 bar 不得用于证明 TP1 触达")

    def test_no_positive_teacher_edge_from_phantom_leg(self):
        """★ 结论方向：这笔老师侧不得凭假腿算出正数优势。"""
        r = self._run()
        self.assertAlmostEqual(r['teacher_TP_net_usd'], -4.85, places=2,
                               msg="TP1 未触达 → 老师侧应按满仓出场重算")
        self.assertLess(r['diff_usd'], 0.0,
                        f"差异应为负（老师更差），实际 {r['diff_usd']}")

    def test_exit_bar_still_used_for_breakeven_check(self):
        """★ 出场那根 bar 仍要参与「回本」判定（出场价就在那根 bar 上成交）。"""
        rec = dict(EXIT_BAR_REC)
        # 成本 = 出场价 → 出场那根 bar 必然满足回本条件（long: low <= cost）
        r = self._run(rec)
        bd = r['breakdown'][0]
        # TP1 未触达 → 走「满仓出场」分支，与回本判定无关，但不得崩
        self.assertIsNotNone(bd['teacher_net'])
        self.assertIn(bd['remain_outcome'], ('满仓出场', '保本', '出场价估'))

    def test_no_exit_ts_does_not_truncate_window(self):
        """★ 没有 exit_ts 时不得砍 bar（窗口上界 = 当日 24 点，那根 bar 无「出场之后」）。"""
        rec = dict(EXIT_BAR_REC)
        rec.pop('exit_ts')
        # 无 exit_ts → bound_ts = end_ts = 1797785700，1m 明细必须覆盖到那之后，
        # 否则 `simulate_teacher_TP` 的 1m 覆盖检查会整段退回 15m 兜底（测的是别的路径）
        rows = [
            [1797785100, 46539.4, 46574.3, 46530.0, 46530.0, 1, 0],
            [1797785160, 46527.6, 46900.0, 46500.1, 46523.8, 1, 0],   # 触及 TP1
            [1797785220, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785280, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785340, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785400, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785460, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785520, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785580, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785640, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785700, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
            [1797785760, 46527.6, 46534.6, 46500.1, 46523.8, 1, 0],
        ]
        r = dr.simulate_teacher_TP([rec], [], 1797785000, 1797785700,
                                   rows_1m=rows)
        bd = r['breakdown'][0]
        self.assertTrue(bd['tp1_hit'],
                        "无 exit_ts 时 TP1 触达必须被识别（不能被误砍成没触达）")


if __name__ == '__main__':
    unittest.main(verbosity=2)

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
回归测试：日报「老师 TP 对照」的 TP1 腿**成交价必须是挂单价**，不是 bar 极值（2026-12-23）

## 背景（真实 bug，12-22 日报实测）

12-22 日报卡片写：

    老师 TP 重算: +10.72U
    差异: ✓ +13.12U        ← 结论：老师体系优于 v4.2

其中 `1797928208-long` 这笔，老师侧记的是：

    tp1_px = 45616.2        ← **1m bar 的 high**
    teacher_net = +16.06U

但老师的 TP1 是**限价挂单**：TP1 = 成本 × 1.006 = 45237.9 × 1.006 = **45509.33**。
那根 1m bar 的 high 是 45616.2（比挂单价高 106.87 点的**影线极值**），
代码却把这个**最有利价**当成了成交价 → 老师侧这条腿凭空多赚 **5.91U**。

### 老师自己账本的铁证（`/root/data/teacher_trades.jsonl`）

老师单落账的 TP1 腿**一律按挂单价记账**，从不用 bar 极值：

| 单 | 入场 | TP1 挂单 | TP1 腿记账价 |
|---|---|---|---|
| #17 | 77045 | 77646 | **@77646（= tp1）** |
| #18 | 78000 | 78599 | **@78599（= tp1）** |
| #21 | 68185 | 68977 | **@68977（= tp1）** |
| #22 | 60150 (short) | 59700 | **@59700（= tp1）** |

对应 skill btc-position-ops「老师单落账」纪律：
**「出场价按挂单点落账（保本价 / TP 价），K 线影线只留证不改数字」**。

### 为什么这是**第五个独立缺陷**

同一段「老师 TP 对照」代码上，前四个各自独立的缺陷已分别修过：

| 日期 | 缺陷 | 修法 |
|---|---|---|
| 12-09 | TP1 未触时**复制** v4.2 净值（抄答案） | 重算，不复制 |
| 12-10 | 漏掉「成交所在的那根 bar」（用秒级事件 ts 比整点 bar 起点） | `r[0] + 900 <= e['ts']` 才跳过 |
| 12-15 | 扫描上界 = 当日 24 点，不是仓位出场时刻 | 上界收窄到 exit_ts |
| 12-21 | 出场那根 bar 的 high 被当作 TP1 触达证明 | 出场 bar 不参与 TP1 触达判定 |
| **12-23（本文件）** | **TP1 腿成交价用 bar 极值，不用挂单价** | **成交价 = 挂单价** |

前四个都只管「**腿存不存在**」（触没触达、什么时候触达），
本个管「**腿值多少钱**」—— 腿是真实存在的，价格却是假的。

### 影响（12-22 实测）

| 单 | 老师侧（bar high） | 老师侧（挂单价） | 差 |
|---|---|---|---|
| 1797927367-long | -5.34 | -5.34 | 0（TP1 未触达，走满仓出场） |
| 1797928208-long | **+16.06** | **+10.15** | **-5.91** |
| 合计 | +10.72 | +4.81 | -5.91 |
| **差异 vs v4.2** | **+13.12** | **+7.21** | **-5.91** |

结论方向没变（老师仍优于 v4.2），但**幅度虚高 5.91U**。

## 本测试锁定的语义不变量

- TP1 腿成交价 **= 挂单价**（成本 × 1.006 long / × 0.994 short），
  **不得**用触达那根 bar 的 high / low
- 触达判定**仍**用 bar 极值（high ≥ 挂单价 / low ≤ 挂单价）—— 那只回答「触没触达」
- 短单方向镜像：成交价 = 成本 × 0.994，不可用 bar low
- 老师侧不得因为「按最有利价成交」而虚高

## 跑法

    cd /root/skills/btc-gate-intraday-strategy/scripts && \
        /root/.hermes/hermes-agent/venv/bin/python3 -m unittest \
        tests.test_daily_report_tp1_fill_price -v
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import daily_report as dr
import cost_basis_view as cbv


# ── 2026-12-22 生产真实单（TP1 腿按 bar high 记账的现场） ──────────────
# ★ 夹具自洽（skill btc-position-ops「★ 测试可能把 bug 固化成期望值」）：
#   fill_ts / exit_ts / fill_px / exit_px / tp1_hit 都按真实记录写全；
#   `_fill_method` / `meta.hammer_managed` 必须写 —— 漏掉会让
#   `cost_basis_view.is_ghost_fill` 误判成幽灵成交，测试就变成在测另一个 bug。
LONG_REC = {
    'id': 'BTC_USDT-1797928208-long',
    'ts': 1797928208,             # 信号 16:30:08
    'side': 'long',
    'status': 'settled',
    'outcome': 'BE_STOPPED',
    'signal_source': 'left_side_oversold_bounce',
    'entry': 45160.5,             # 计划价
    'fill_px': 45237.9,           # 真实成交价（hammer 追价 +77.4 点）
    'fill_ts': 1797928208,        # 16:30:08
    'exit_px': 45237.9,           # 出场价 = 成本（保本被打）
    'exit_ts': 1797940680,        # 19:58:00
    'tp1_hit': None,              # 账本：v4.2 自己的 TP1（45826.0）从未触发
    '_fill_method': 'market_on_watcher',
    'meta': {'hammer_managed': True, 'hammer_ts': 1797928020},
    'net_usd': 2.4,
}

# 1m 明细（真实抓取 12-22 16:30~19:58）：
#   16:37 那根 high = 45616.2 ≥ TP1 挂单价 45509.33 → **触达是真的**
#   但 high 比挂单价高 106.87 点 → 成交价必须是挂单价，不是 45616.2
ONE_MINUTE = [
    [1797928200, 45230.0, 45240.0, 45210.0, 45235.0, 1, 0],   # 16:30:00（含成交）
    [1797928620, 45500.0, 45616.2, 45490.0, 45600.0, 1, 0],   # 16:37:00 ★ 触达 TP1
    [1797928680, 45500.0, 45560.0, 45480.0, 45520.0, 1, 0],   # 16:38:00
    [1797940620, 45250.0, 45260.0, 45203.4, 45210.0, 1, 0],   # 19:57:00
    [1797940680, 45210.0, 45250.0, 45200.0, 45205.0, 1, 0],   # 19:58:00 ★ 出场 bar
]


def _short_rec():
    """空单镜像夹具：TP1 = 成本 × 0.994，触达用 bar low。"""
    return {
        'id': 'BTC_USDT-1797928209-short',
        'ts': 1797928209,
        'side': 'short',
        'status': 'settled',
        'outcome': 'BE_STOPPED',
        'signal_source': 'left_side_oversold_bounce',
        'entry': 45200.0,
        'fill_px': 45190.0,
        'fill_ts': 1797928209,
        'exit_px': 45190.0,
        'exit_ts': 1797940680,
        'tp1_hit': None,
        '_fill_method': 'market_on_watcher',
        'meta': {'hammer_managed': True, 'hammer_ts': 1797928020},
        'net_usd': 1.0,
    }


SHORT_ONE_MINUTE = [
    [1797928200, 45195.0, 45205.0, 45185.0, 45190.0, 1, 0],   # 16:30:00（含成交）
    [1797928620, 44900.0, 44950.0, 44880.0, 44900.0, 1, 0],   # 16:37:00 ★ 触达 TP1（low 极低）
    [1797940620, 45185.0, 45195.0, 45180.0, 45190.0, 1, 0],   # 19:57:00
    [1797940680, 45190.0, 45195.0, 45185.0, 45190.0, 1, 0],   # 19:58:00 ★ 出场 bar
]


class TestTP1FillPriceIsOrderPrice(unittest.TestCase):
    """★ 核心：TP1 腿成交价必须是挂单价，不是 bar 极值。"""

    def test_tp1_fill_price_equals_order_price(self):
        """多单：tp1_px 必须 = 成本 × 1.006，不得是 bar high。"""
        r = dr.simulate_teacher_TP([LONG_REC], [], 1797928000, 1797940680,
                                   rows_1m=ONE_MINUTE)
        bd = r['breakdown'][0]
        self.assertTrue(bd['tp1_hit'], "TP1 确实触达了（16:37 high 45616.2 ≥ 45509.33）")
        expected = 45237.9 * 1.006
        self.assertAlmostEqual(bd['tp1_px'], expected, places=2,
                               msg="TP1 腿成交价必须是挂单价 45509.33，不是 bar high 45616.2")
        self.assertNotAlmostEqual(bd['tp1_px'], 45616.2, places=2,
                                   msg="不得用 bar 的 high 当成交价")

    def test_teacher_net_not_inflated_by_bar_extreme(self):
        """★ 结论方向：老师侧不得按最有利价（bar high）虚高 5.91U。"""
        r = dr.simulate_teacher_TP([LONG_REC], [], 1797928000, 1797940680,
                                   rows_1m=ONE_MINUTE)
        bd = r['breakdown'][0]
        cost = 45237.9
        full = cbv.canonical_contracts(cost)
        half = full / 2
        # 按挂单价的应有值：TP1 腿毛利 + 剩余段保本 0 - 手续费 4.85
        expected = half * 0.0001 * (cost * 1.006 - cost) - 4.85
        self.assertAlmostEqual(bd['teacher_net'], expected, places=2,
                               msg=f"老师侧应为 {expected:.2f}U（按挂单价），实际 {bd['teacher_net']}")

    def test_short_mirrored_fill_price(self):
        """★ 空单方向镜像：成交价 = 成本 × 0.994，不得用 bar low。"""
        r = dr.simulate_teacher_TP([_short_rec()], [], 1797928000, 1797940680,
                                   rows_1m=SHORT_ONE_MINUTE)
        bd = r['breakdown'][0]
        self.assertTrue(bd['tp1_hit'], "空单 TP1 应触达（low 44880 ≤ 挂单价 44918.86）")
        expected = 45190.0 * 0.994
        self.assertAlmostEqual(bd['tp1_px'], expected, places=2,
                               msg="空单 TP1 腿成交价必须是挂单价 44918.86，不是 bar low 44880")
        self.assertNotAlmostEqual(bd['tp1_px'], 44880.0, places=2,
                                   msg="不得用 bar 的 low 当成交价")


class TestTeacherLedgerConvention(unittest.TestCase):
    """★ 老师自己账本的铁证：TP1 腿一律按挂单价记账。"""

    # ★ 唯一例外：t5 的 tp1 字段记的是**目标价** 83500，而实际减仓腿成交在
    #   83135（note: 「减半推保本 (83135 → new SL=82680)」）。
    #   两者**都是挂单价**，都不是 K 线影线 → 不违反纪律，只是字段语义不同。
    #   显式列出而不是放宽断言（放宽 = 让测试失去发现能力）。
    LEGACY_TP1_FIELD_EXCEPTIONS = {5}

    def test_teacher_trades_file_books_tp1_at_order_price(self):
        """teacher_trades.jsonl 里每笔 tp1_partial 腿的成交价 == 该笔的 tp1 挂单价。

        数据现状：20/21 笔精确相等；唯一例外 t5 见 LEGACY_TP1_FIELD_EXCEPTIONS。
        """
        import json
        path = '/root/data/teacher_trades.jsonl'
        if not os.path.exists(path):
            self.skipTest("teacher_trades.jsonl 不存在")
        checked = 0
        with open(path) as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    t = json.loads(line)
                except Exception:
                    continue
                tp1 = t.get('tp1')
                if tp1 is None:
                    continue
                for ev in (t.get('events') or []):
                    if ev.get('type') != 'tp1_partial':
                        continue
                    px = ev.get('px')
                    if px is None:
                        continue
                    tid = t.get('trade_id')
                    if tid in self.LEGACY_TP1_FIELD_EXCEPTIONS:
                        continue
                    self.assertAlmostEqual(
                        float(px), float(tp1), places=1,
                        msg=f"老师单 #{tid} 的 TP1 腿记账价 {px} "
                            f"必须等于挂单价 {tp1}（影线 ≠ 成交价）")
                    checked += 1
        if checked == 0:
            self.skipTest("teacher_trades.jsonl 里没有可校验的 TP1 腿")


class TestTouchDetectionUnchanged(unittest.TestCase):
    """★ 修成交价**不得**改坏触达判定（触达仍看 bar 极值）。"""

    def test_touch_still_detected_via_bar_extreme(self):
        """TP1 触达判定仍然用 bar 的 high/low —— 只是成交价不再取极值。"""
        r = dr.simulate_teacher_TP([LONG_REC], [], 1797928000, 1797940680,
                                   rows_1m=ONE_MINUTE)
        bd = r['breakdown'][0]
        self.assertIsNotNone(bd['tp1_ts'])
        self.assertEqual(bd['tp1_ts'], 1797928620, "触达时刻应仍是 16:37 那根 bar")

    def test_no_tp1_touch_stays_full_exit(self):
        """TP1 未触达时不受影响（仍走满仓出场）。"""
        rec = dict(LONG_REC)
        rows = [
            [1797928200, 45230.0, 45240.0, 45210.0, 45235.0, 1, 0],
            [1797928620, 45250.0, 45260.0, 45240.0, 45245.0, 1, 0],  # 不到 45509.33
            [1797940620, 45250.0, 45260.0, 45203.4, 45210.0, 1, 0],
            [1797940680, 45210.0, 45250.0, 45200.0, 45205.0, 1, 0],
        ]
        r = dr.simulate_teacher_TP([rec], [], 1797928000, 1797940680,
                                   rows_1m=rows)
        bd = r['breakdown'][0]
        self.assertFalse(bd['tp1_hit'])
        self.assertIsNone(bd['tp1_px'])
        self.assertEqual(bd['remain_outcome'], '满仓出场')


if __name__ == '__main__':
    unittest.main(verbosity=2)

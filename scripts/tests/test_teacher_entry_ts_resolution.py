#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_teacher_entry_ts_resolution.py —— 老师单入场时刻反查的回归测试

跑法（本项目用 unittest，不是 pytest）：
    cd /root/skills/btc-gate-intraday-strategy/scripts
    /root/.hermes/hermes-agent/venv/bin/python3 -m unittest tests.test_teacher_entry_ts_resolution -v

★ 为什么有这个测试（2026-11-24 #22 落账时实测出的两个真 bug）：

  Bug 1「当日第一根」陷阱 —— `_resolve_entry_ts` 取**当日第一根**含入场价的 15m 根。
    同一价位当天常被反复触及（#22 的 60150 在 10:45 / 11:15 / 16:00 / 21:15 …
    十几个时段都被摸过），「当日第一根」完全不代表成交时刻。
    实测 #22 声明 23:10 → 反查成 10:45，**差 12.5 小时**。
    该 ts 会污染全部画像维度（区间分位 / 量能倍数 / 顺势性 / 时段分布），
    而这些正是「老师单进场画像 → 反哺训练环境入场策略」的输入。

  Bug 2「时间被截断」 —— `_parse_declared_ts` 用 strptime 前缀匹配，
    "2026-10-07 ~21:50" 这类带修饰符的串匹配 "%Y-%m-%d %H:%M" 失败，
    退到 "%Y-%m-%d" → **把时间截成 00:00**（#1 #6 #9 #10 四单中招）。

  修法：以声明时刻为锚
    1) 锚定：取**包含声明时刻的那根** 15m（最常见，直接命中）
    2) 邻域：锚定根不含价时，取 ±2h 内**离声明时刻最近**的候选（不是「第一根」）
    3) 窗口外仍无 → 标 kline_ambiguous
    日期精度声明（"2026-10-09"）→ kline_dayonly，**不参与画像统计**（伪精度）
"""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(SKILL_ROOT, "scripts"),
           os.path.join(SKILL_ROOT, "web")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import teacher_analysis as ta  # noqa: E402

CST = timezone(timedelta(hours=8))
LEDGER = "/root/data/teacher_trades.jsonl"


def _s(ts):
    return datetime.fromtimestamp(int(ts), CST).strftime("%Y-%m-%d %H:%M")


class TestDeclaredTsParsing(unittest.TestCase):
    """Bug 2：带修饰符的口头 ts 不能被截成 00:00。"""

    def test_tilde_prefix_keeps_minute(self):
        # #1 的原始 ts：旧实现会截成 2026-10-07 00:00
        dt, gran = ta._parse_declared_ts_granular("2026-10-07 ~21:50")
        self.assertEqual(gran, "minute")
        self.assertEqual(_s(dt), "2026-10-07 21:50")

    def test_around_suffix(self):
        dt, gran = ta._parse_declared_ts_granular("2026-11-24 23:10 左右 (liusir 口径)")
        self.assertEqual(gran, "minute")
        self.assertEqual(_s(dt), "2026-11-24 23:10")

    def test_date_only(self):
        dt, gran = ta._parse_declared_ts_granular("2026-10-09")
        self.assertEqual(gran, "date")
        self.assertEqual(_s(dt), "2026-10-09 00:00")

    def test_paren_noise(self):
        dt, gran = ta._parse_declared_ts_granular("2026-10-09 (持仓中)")
        self.assertEqual(gran, "date")

    def test_interval_takes_start(self):
        # #13：「21:40 ~ 21:46 之间某时」→ 取区间起点
        dt, gran = ta._parse_declared_ts_granular("2026-10-22 21:40 ~ 21:46 之间某时")
        self.assertEqual(gran, "minute")
        self.assertEqual(_s(dt), "2026-10-22 21:40")

    def test_unparseable(self):
        dt, gran = ta._parse_declared_ts_granular("近期")
        self.assertIsNone(dt)
        self.assertIsNone(gran)

    def test_backward_compat_wrapper(self):
        """旧签名 _parse_declared_ts(raw) 仍返回 epoch（不算颗粒度）。"""
        dt = ta._parse_declared_ts("2026-10-07 ~21:50")
        self.assertEqual(_s(dt), "2026-10-07 21:50")


class TestResolveEntryTs(unittest.TestCase):
    """Bug 1：反查必须锚定在声明时刻附近，不是「当日第一根」。"""

    @classmethod
    def setUpClass(cls):
        cls.bars15 = ta._bars("15m")
        cls.by_ts = {int(b[0]): b for b in cls.bars15}

    def _trade(self, tid):
        with open(LEDGER, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        return next(r for r in rows if r.get("trade_id") == tid)

    def test_t22_anchors_to_declared_time_not_first_hit(self):
        """#22：声明 23:10，60150 当天早盘就被摸过多次 → 必须锚定到 23:00 那根。"""
        t = self._trade(22)
        res = ta._resolve_entry_ts(t, self.bars15)
        self.assertEqual(res["source"], "kline")
        self.assertEqual(res["match_mode"], "anchor_contains_declared")
        self.assertEqual(_s(res["ts"]), "2026-11-24 23:00")
        # 反查到的根确实含入场价
        b = self.by_ts[res["ts"]]
        px = ta._fill_price(t)
        self.assertTrue(float(b[3]) <= px <= float(b[2]))

    def test_t20_anchors_to_declared_time(self):
        """#20：声明 23:10，旧实现反查成 07:00（差 16 小时）。"""
        t = self._trade(20)
        res = ta._resolve_entry_ts(t, self.bars15)
        self.assertEqual(_s(res["ts"]), "2026-11-06 23:00")
        self.assertEqual(res["source"], "kline")

    def test_tilde_trade_now_anchored(self):
        """#1：ts 是 '2026-10-07 ~21:50' → 旧实现截成 00:00 走「当日第一根」。"""
        t = self._trade(1)
        res = ta._resolve_entry_ts(t, self.bars15)
        self.assertEqual(_s(res["ts"]), "2026-10-07 21:45")
        self.assertEqual(res["source"], "kline")

    def test_all_kline_entries_contain_price(self):
        """不变量：所有 source=kline 的反查结果，那根 15m 必须真的含入场价。"""
        with open(LEDGER, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        checked = 0
        for t in rows:
            res = ta._resolve_entry_ts(t, self.bars15)
            if res["source"] != "kline":
                continue
            b = self.by_ts.get(res["ts"])
            self.assertIsNotNone(b, f"#{t['trade_id']} 反查到的 ts 不在 15m 缓存里")
            px = ta._fill_price(t)
            if px is None:
                continue
            self.assertTrue(
                float(b[3]) <= px <= float(b[2]),
                f"#{t['trade_id']} 反查根不含入场价 {px}（{_s(res['ts'])} "
                f"L={b[3]} H={b[2]}）")
            checked += 1
        self.assertGreaterEqual(checked, 15, "反查成功的样本太少，测试没意义")

    def test_no_entry_far_from_declared(self):
        """不变量：minute 粒度的单，反查 ts 与声明时刻的偏差必须 ≤ 2h 窗口。"""
        with open(LEDGER, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        window = ta.ENTRY_WINDOW_H * 3600
        for t in rows:
            ev = ta._entry_event(t)
            raw = str(ev.get("ts") or t.get("date") or "")
            dt, gran = ta._parse_declared_ts_granular(raw)
            if dt is None or gran != "minute":
                continue
            res = ta._resolve_entry_ts(t, self.bars15)
            if res["source"] != "kline":
                continue
            off = abs(int(res["ts"]) - int(dt))
            self.assertLessEqual(
                off, window,
                f"#{t['trade_id']} 反查 ts 偏离声明时刻 {off/60:.0f} 分钟 > 窗口")

    def test_dayonly_excluded_from_profile(self):
        """日期精度的单标 kline_dayonly，且不参与画像统计（伪精度）。"""
        with open(LEDGER, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        for t in rows:
            ev = ta._entry_event(t)
            raw = str(ev.get("ts") or t.get("date") or "")
            _, gran = ta._parse_declared_ts_granular(raw)
            if gran != "date":
                continue
            res = ta._resolve_entry_ts(t, self.bars15)
            self.assertEqual(res["source"], "kline_dayonly",
                             f"#{t['trade_id']} 日期精度应标 kline_dayonly")

    def test_source_values_are_known(self):
        """source 只允许已知取值（下游按 == 'kline' 过滤，脏值会静默丢样本）。"""
        allowed = {"kline", "kline_dayonly", "kline_ambiguous", "declared", "unknown"}
        with open(LEDGER, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        for t in rows:
            res = ta._resolve_entry_ts(t, self.bars15)
            self.assertIn(res["source"], allowed)
            self.assertIn(res["match_mode"], {
                "anchor_contains_declared", "nearest_in_window",
                "nearest_outside_window", "dayonly_last", "declared", "unknown"})

    def test_declared_raw_preserved(self):
        """★ §4.5 红线：反查不改写 liusir 原话。"""
        with open(LEDGER, encoding="utf-8") as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        for t in rows:
            ev = ta._entry_event(t)
            raw = str(ev.get("ts") or t.get("date") or "")
            res = ta._resolve_entry_ts(t, self.bars15)
            self.assertEqual(res["declared_raw"], raw,
                             f"#{t['trade_id']} declared_raw 被改写了")


class TestProfileCaliber(unittest.TestCase):
    """画像统计口径：降级单不参与，n 应等于 kline 源且画像非空的单数。"""

    def test_profile_n_matches_kline_rows(self):
        data = ta.build_teacher_analysis()
        kline_rows = [r for r in data["per_trade"] if r["entry_ts_source"] == "kline"]
        self.assertEqual(data["profile"]["n"], len(kline_rows))

    def test_degraded_listed(self):
        data = ta.build_teacher_analysis()
        degraded_ids = {d["trade_id"] for d in data["degraded_entries"]}
        for r in data["per_trade"]:
            if r["entry_ts_source"] in ("kline_dayonly", "kline_ambiguous"):
                self.assertIn(r["trade_id"], degraded_ids)
            else:
                self.assertNotIn(r["trade_id"], degraded_ids)


if __name__ == "__main__":
    unittest.main(verbosity=2)

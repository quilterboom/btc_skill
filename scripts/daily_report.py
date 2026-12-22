#!/usr/bin/env python3
"""
BTC 每日复盘 (liusir 2026-10-10 立)
- 拉取过去 24h (默认"昨天")的 BTC 行情 + 15m 形态信号扫描 + 主信号 score + journal 变更
- 输出 JSON 报告到 /root/data/daily_reports/report-YYYYMMDD.json
- 输出 Markdown 卡片到 stdout (供 cron agent 推送)

支持:
  python3 daily_report.py                 # 默认报告 "昨天" CST
  python3 daily_report.py --date 2026-10-09  # 指定日期
  python3 daily_report.py --json /tmp/x.json  # 自定义输出
"""
from __future__ import annotations
import argparse, json, os, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 让脚本能找到同级模块
SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from gate_fetch import fetch_ohlcv  # noqa: E402
import cost_basis_view as _cbv  # noqa: E402
from scan import (  # noqa: E402
    _detect_15m_pattern, _30m_trend_at,
    _is_shooting_star_15m, _is_hammer_15m,
    detect_all_patterns_15m, PATTERN_REGISTRY,
)

CST = timezone(timedelta(hours=8))
DATA_DIR = Path('/root/data')
JOURNAL = DATA_DIR / 'journal.jsonl'
REPORT_DIR = DATA_DIR / 'daily_reports'
REPORT_DIR.mkdir(parents=True, exist_ok=True)


# ---------- 数据拉取 ----------
def fetch_window(date_str: str) -> tuple[list, list, list, int, int]:
    """拉取指定日期的 15m / 30m / 1m K 线.

    返回 (rows_15m, rows_30m, rows_1m, start_ts, end_ts)

    ★ 2026-12-16 加 1m：**老师 TP 对照必须用 1m 严格重放**。
      15m 粒度根本分不清「成交前的影线」和「成交后的价格」——
      实测 12-15 那笔 07:16 成交的单，15m bar 的 high=45750 全部来自成交**之前**的
      影线（1m 明细显示成交后最高只到 45464.2），用它算 TP1 会凭空造出腿。
    """
    # date_str 形如 "2026-10-09"
    y, m, d = map(int, date_str.split('-'))
    start = int(datetime(y, m, d, 0, 0, tzinfo=CST).timestamp())
    # ★ 2026-12-01 修：月末溢出（d+1=31/32 会 ValueError: day is out of range for month）
    #   用 timedelta 加一天，跨月/跨年自动处理。
    end = int((datetime(y, m, d, 0, 0, tzinfo=CST) + timedelta(days=1)).timestamp())  # 次日 0 点
    rows_15m = fetch_ohlcv('BTC_USDT', '15m', total=200, end_ts=end)
    rows_30m = fetch_ohlcv('BTC_USDT', '30m', total=100, end_ts=end)
    # 1m 要多拉一天：跨日单（信号在 D，出场在 D+1）也要能覆盖到出场时刻
    rows_1m = fetch_ohlcv('BTC_USDT', '1m', total=8000, end_ts=end + 86400)
    return rows_15m, rows_30m, rows_1m, start, end


def filter_window(rows: list, start: int, end: int) -> list:
    """filter K 线到 [start, end) CST 窗口"""
    return [r for r in rows if start <= r[0] < end]


def scan_patterns(rows_15m: list, start: int, end: int) -> list[dict]:
    """扫描窗口内所有 15m 形态信号 (形态 + 后根 + 30m 趋势不逆势)"""
    out = []
    for i in range(1, len(rows_15m) - 1):
        row = rows_15m[i]
        ts_s = row[0]
        if not (start <= ts_s < end):
            continue
        o, h, l, c = row[1], row[2], row[3], row[4]
        is_ss = _is_shooting_star_15m(o, h, l, c)
        is_hm = _is_hammer_15m(o, h, l, c)
        if not (is_ss or is_hm):
            continue
        nxt = rows_15m[i + 1]
        # ★ 2026-10-30 修（口径与生产不一致）：报告原来对流星只要求「后根1 阴」，
        #   生产 scan.py::_detect_15m_pattern 要求「后根1 阴 + 后根2 阴 + 后根2.close < 后根1.close」
        #   （连续 2 阴线）。口径不一致 → 报告报出的"理论可触发"笔数虚高，
        #   实测 10-29 的 19:45 流星：后根2 是阳线，生产根本不会触发，报告却算进 3 笔。
        #   现在与生产口径对齐（见 references/2026-10-30-15m-pattern-stale-trigger-bug.md）。
        if is_ss:
            # 流星: 连续 2 阴线且后根2 收盘 < 后根1 收盘
            if i + 2 >= len(rows_15m):
                continue
            nxt2 = rows_15m[i + 2]
            confirmed = (nxt[4] < nxt[1] and nxt2[4] < nxt2[1] and nxt2[4] < nxt[4])
        else:
            # 锤: 后根阳线
            confirmed = nxt[4] > nxt[1]
        if not confirmed:
            continue
        try:
            tr = _30m_trend_at(ts_s)
        except Exception:
            tr = 0
        tr_str = {1: '▲多', -1: '▼空', 0: '─中'}.get(tr, '?')
        # 30m 不逆势
        blocked = (is_ss and tr == 1) or (is_hm and tr == -1)
        out.append({
            'ts': ts_s,
            'time_cst': datetime.fromtimestamp(ts_s, CST).strftime('%m-%d %H:%M'),
            'kind': 'short' if is_ss else 'long',
            'kind_label': '做空' if is_ss else '做多',
            'close': c,
            'next_change_pct': (nxt[4] - nxt[1]) / nxt[1] * 100,
            '30m_trend': tr_str,
            '30m_blocked': blocked,
        })
    return out


def scan_pattern_ungated(rows_15m: list, start: int, end: int) -> list[dict]:
    """只扫形态 (不看后根 + 30m), 用于报告"原始形态分布" """
    out = []
    for i in range(1, len(rows_15m) - 1):
        row = rows_15m[i]
        ts_s = row[0]
        if not (start <= ts_s < end):
            continue
        o, h, l, c = row[1], row[2], row[3], row[4]
        is_ss = _is_shooting_star_15m(o, h, l, c)
        is_hm = _is_hammer_15m(o, h, l, c)
        if not (is_ss or is_hm):
            continue
        out.append({
            'ts': ts_s,
            'time_cst': datetime.fromtimestamp(ts_s, CST).strftime('%m-%d %H:%M'),
            'kind': 'short' if is_ss else 'long',
            'kind_label': '做空' if is_ss else '做多',
            'close': c,
        })
    return out


def scan_all_patterns_7kinds(rows_15m: list, start: int, end: int,
                              forward_bars: int = 4,
                              abs_move_pts: float = 50.0) -> dict:
    """
    2026-10-11 加：扩展到 7 种 K 线形态 + 算"反转成功率".

    逻辑:
      - 扫窗口内每根 15m K 线, 用 detect_all_patterns_15m 识别 7 种形态
      - 对每个匹配, 计算未来 forward_bars 根 (默认 4 根 = 1h) 内:
          * bias='long'  形态 → 看后续 close 涨幅是否 ≥ abs_move_pts (默认 50 点)
          * bias='short' 形态 → 看后续 close 跌幅是否 ≥ abs_move_pts
          * bias=None    形态 (犹豫态) → 不算反转, 仅记分布频次
      - 每个形态的"反转成功率" = 反转成功数 / 总触发数
      - 反转成功对 bias 方向 (做多 vs 做空) 分开计

    返回 dict:
      {
        "by_kind": {
          "锤子":      {"count": N, "long_success": X, "long_total": Y, "short_success": 0, "short_total": 0, "bias": "long"},
          "蜻蜓十字":  {...},
          "墓碑十字":  {"bias": "short", ...},
          ...
        },
        "by_hour": {
          hour_0_3:  {... 各形态数 ...},
          hour_4_7:  {...},
          ...
        },
        "examples": [   # 取最强的 8 条样本（带成功/失败详情）
          {"ts": ..., "kind": "...", "bias": "...", "success": True/False, "move_pts": ..., "future_closes": [...]}
        ],
        "params": {"forward_bars": N, "abs_move_pts": M, "total_bars_scanned": K}
      }

    注：bias=None 的形态 (纺锤/十字星/长腿) 不算成功率, 只计入 by_kind['count']
    """
    out = {
        "by_kind": {},
        "by_hour": {},
        "examples": [],
        "params": {
            "forward_bars": forward_bars,
            "abs_move_pts": abs_move_pts,
            "total_bars_scanned": 0,
        },
    }
    # 初始化 by_kind
    for name_zh, name_en, fn, bias, strength in PATTERN_REGISTRY:
        out["by_kind"][name_zh] = {
            "name_en": name_en,
            "bias": bias,
            "strength": strength,
            "count": 0,
            "long_success": 0, "long_total": 0,
            "short_success": 0, "short_total": 0,
        }
    # 初始化 by_hour（4 个时间段）
    hour_buckets = [(0, 8, "00-08"), (8, 16, "08-16"), (16, 24, "16-24")]
    for _, _, tag in hour_buckets:
        out["by_hour"][tag] = {name_zh: 0 for name_zh, *_ in PATTERN_REGISTRY}

    matched_examples = []  # 全部匹配，带详情，最后按强度 / 移动点数排序取 top 8
    total_scanned = 0
    for i in range(len(rows_15m)):
        row = rows_15m[i]
        ts_s = row[0]
        if not (start <= ts_s < end):
            continue
        total_scanned += 1
        o, h, l, c = row[1], row[2], row[3], row[4]
        patterns = detect_all_patterns_15m(o, h, l, c)
        if not patterns:
            continue
        # 算未来 forward_bars 的最大变动
        future_max_above = 0.0
        future_max_below = 0.0
        future_closes = []
        for j in range(1, forward_bars + 1):
            if i + j >= len(rows_15m):
                break
            f = rows_15m[i + j]
            future_closes.append(float(f[4]))
            move_up = float(f[2]) - c   # future high - 当前 close (影线口径, 仅留档)
            move_dn = c - float(f[3])   # 当前 close - future low (影线口径, 仅留档)
            future_max_above = max(future_max_above, move_up)
            future_max_below = max(future_max_below, move_dn)
        if not future_closes:
            continue  # 没有后根数据，跳过
        # ★ 2026-12-16 修 **反转成功率口径自相矛盾**（12-09 finding ② / 12-15 finding 均记为「仍未修」）：
        #   旧口径用**影线**（future high/low）判成功，但卡片同一行展示的是**收盘价**涨跌幅
        #   → 一笔锤子标「✅反转成功」而它自己那行的「后4根」最后一条是 -0.29%（一路下跌）。
        #   实测 12-15：卡片写锤子 1/2 = 50%，收盘口径实为 0/2 = 0%。
        #   修法：成功判定改**收盘口径**（与展示的箭头同源），影线口径保留在 JSON 里留档。
        _last_close = future_closes[-1]
        close_move_up = _last_close - c      # 收盘口径上行点数
        close_move_dn = c - _last_close      # 收盘口径下行点数
        # 算 hour bucket
        hour_local = (datetime.fromtimestamp(ts_s, CST).hour)
        for h_lo, h_hi, tag in hour_buckets:
            if h_lo <= hour_local < h_hi:
                hour_tag = tag
                break
        else:
            hour_tag = "16-24"
        # 每个匹配的形态都计入一次（家族重叠允许）
        for p in patterns:
            name_zh = p["name_zh"]
            bias = p["bias"]
            strength = p["strength"]
            entry = out["by_kind"][name_zh]
            entry["count"] += 1
            out["by_hour"][hour_tag][name_zh] += 1
            # 算反转成功（★ 2026-12-16：收盘口径，与卡片展示的箭头同源）
            if bias == "long":
                entry["long_total"] += 1
                if close_move_up >= abs_move_pts:
                    entry["long_success"] += 1
            elif bias == "short":
                entry["short_total"] += 1
                if close_move_dn >= abs_move_pts:
                    entry["short_success"] += 1
            matched_examples.append({
                "ts": ts_s,
                "time_cst": datetime.fromtimestamp(ts_s, CST).strftime('%m-%d %H:%M'),
                "kind": name_zh,
                "bias": bias,
                "strength": strength,
                "success_long": close_move_up >= abs_move_pts,
                "success_short": close_move_dn >= abs_move_pts,
                # 影线口径留档（旧口径，勿用于展示）
                "success_long_wick": future_max_above >= abs_move_pts,
                "success_short_wick": future_max_below >= abs_move_pts,
                "close_move_up_pts": round(close_move_up, 1),
                "close_move_dn_pts": round(close_move_dn, 1),
                "move_up_pts": round(future_max_above, 1),
                "move_dn_pts": round(future_max_below, 1),
                "future_high_pcts": [round((cl - c) / c * 100, 2) for cl in future_closes],
            })

    out["params"]["total_bars_scanned"] = total_scanned

    # examples: 取最强的 8 条（强度高 + 移动点大）
    matched_examples.sort(
        key=lambda x: (-x["strength"], -max(x["move_up_pts"], x["move_dn_pts"]))
    )
    out["examples"] = matched_examples[:8]

    return out


def load_journal_window(start: int, end: int) -> list[dict]:
    """加载 journal 在 [start, end) 内的所有记录"""
    if not JOURNAL.exists():
        return []
    out = []
    for line in JOURNAL.read_text().splitlines():
        if not line.strip():
            continue
        s = json.loads(line)
        ts = s.get('ts', 0)
        if start <= ts < end:
            out.append(s)
    return out


# ---------- 老师策略 TP 对照 (非生产, 只算不算) ----------
def _teacher_tp_replay(e: dict, rows: list, step: int, anchor_ts: int, bound_ts: int,
                        cost_px: float, is_long: bool, exit_px, FEE: float = 4.85,
                        exit_ts: int = 0) -> dict:
    """在 [anchor_ts, bound_ts] 窗口内按老师 TP 体系重放一笔。

    ★ 2026-12-16 重写（修 12-09 / 12-10 / 12-15 三份 findings 记的三个独立缺陷）：

    ① **扫描上界 = 仓位真实出场时刻**（旧代码用当日 24 点）
       → 旧代码把「仓位已经平掉之后的价格」记成 TP1 腿。
       实测 12-15 的 `1797290106-long`：真实出场 07:18:09，卡片记的 TP1 腿
       成交价 45719.9 来自 **07:30 那根 15m bar**（出场 12 分钟之后），
       凭空多记 +11.11U → 整张卡的「老师优于 v4.2 +15.64U」全是这一条假腿撑起来的。
       （严格 1m 重放：该笔 TP1 目标 45702.5 在成交后到出场前从未触达，差 238.3 点）

    ② **起点锚定真实成交时刻 fill_ts**，且「整根 bar 都在成交之前」才跳过
       （旧代码拿信号 ts 去比 bar 起点 → 成交那根 bar 被误跳/误取）

    ③ **TP1 未触时重新计算**老师侧结果（满仓按真实出场价计），
       不再复制 v4.2 净值（旧代码 `teacher_total += v42_net` = 抄答案）
       —— 这是 12-09 findings 的第 ③ 条。

    ④ **15m 粒度分不清「成交前的影线」和「成交后的价格」** → 优先用 1m 严格重放；
       只有拿不到 1m 才退回 15m，并在 breakdown 里标注口径（caliber）。

    返回 teacher_net=None 表示「缺出场价，无法重算」→ 调用方显式标记，不静默抄答案。
    """
    sign = 1.0 if is_long else -1.0
    tp1_target = cost_px * (1.006 if is_long else 0.994)
    full = _cbv.canonical_contracts(cost_px)
    half = full / 2
    _tp1_touch = (lambda r: r[2] >= tp1_target) if is_long else (lambda r: r[3] <= tp1_target)
    _be_touch = (lambda r: r[3] <= cost_px) if is_long else (lambda r: r[2] >= cost_px)
    # ★ 2026-12-23 修 **TP1 腿的成交价必须是挂单价，不是那根 bar 的极值**：
    #   老师的 TP1 是**限价挂单**（成本 × 1.006 / × 0.994），触价即成交，
    #   成交价 = 挂单价。**K 线影线只留证，不改数字**（skill btc-position-ops
    #   「老师单落账」纪律：出场价按挂单点落账）。
    #   旧写法 `_tp1_px_of = bar.high / bar.low` 记的是**那根 bar 的最高/最低价**，
    #   → 老师侧每笔 TP1 腿都按最有利价成交 → 系统性虚高老师表现。
    #   实测 12-22（`1797928208-long`）：bar high 45616.2 vs 挂单价 45509.33
    #   → 老师侧 +16.06U，按挂单价应是 +10.15U，虚高 **5.91U**；
    #   整卡「老师优于 v4.2 +13.12U」应为 **+7.21U**。
    #   老师自己账本的铁证（teacher_trades.jsonl）：TP1 腿一律按挂单价记账
    #   —— #17 @77646（= tp1）、#18 @78599（= tp1）、#21 @68977（= tp1）、#22 @59700（= tp1）。
    #   ⚠️ 触达判定仍用 bar 的极值（high/low ≥/≤ 挂单价）—— 那只回答「触没触达」；
    #     成交价一律 = 挂单价。
    _tp1_fill_px = tp1_target

    # ★ 2026-12-22 修 **出场那根 bar 不能用来证明「TP1 触达」**（12-21 生产实测）：
    #   journal 的 `exit_ts` 记的是**出场那根 bar 的起点 ts**（settler 写 bar ts），
    #   真实出场成交发生在那根 bar **内部的某一秒** → 该 bar 里「出场之后」的价格
    #   （高点/影线）会被误记成 TP1 腿。
    #   实测 BTC_USDT-1797785119-long（12-21 生产真实单）：
    #     真实出场 = 00:51:04.8 @46574.2（Gate 逐笔 tick 级核对）
    #     卡片对照记的 TP1 = 46858.5 @00:51:36.9 = **出场后 32 秒**
    #     → 整条「老师优于 v4.2 +13.33U」是伪造的；修正后差异 = **-1.92U（老师更差）**
    #   修法：**出场那根 bar 不参与 TP1 触达判定** —— 宁可少算一条腿，
    #   不可造出一条物理上不可能的腿（同「重建不出来就不编」纪律）。
    #
    #   ★ 只有**真实出场**（exit_ts 存在）才需要排除出场 bar。
    #     没有 exit_ts 时 bound_ts = end_ts（当日 24 点），那根 bar 里没有
    #     「出场之后」的概念，不该被砍 —— 否则整段窗口被清空（null-net 回归）。
    #     这时退回旧口径：`r[0] > bound_ts` 才停。
    exit_bar_ts = (int(exit_ts) // step) * step if exit_ts else None

    tp1_hit = False; tp1_px = None; tp1_ts = None
    be_ts = None; last_close = None
    for r in rows:
        if r[0] + step <= anchor_ts:
            continue            # 整根 bar 都在成交之前 → 跳过
        # ★ 上界：出场之后停止（12-16 核心修复 ①）。
        #   出场那根 bar 本身**不参与 TP1 触达判定**（12-22 修），
        #   但它**仍要参与「回本」判定**（出场价就是那根 bar 上的成交价）。
        in_exit_bar = exit_bar_ts is not None and r[0] == exit_bar_ts
        if r[0] > bound_ts or (exit_bar_ts is not None and r[0] > exit_bar_ts):
            break               # 出场之后 → 停止
        if in_exit_bar:
            # 出场那根 bar：只用来判「回本」，不判 TP1 触达
            if tp1_hit and _be_touch(r):
                be_ts = r[0]
            continue
        last_close = r[4]
        if not tp1_hit:
            if _tp1_touch(r):
                tp1_hit = True; tp1_px = _tp1_fill_px; tp1_ts = r[0]
            continue
        # TP1 已触 → 剩余段找「回本」
        if _be_touch(r):
            be_ts = r[0]
            break

    if tp1_hit:
        tp1_pnl = half * 0.0001 * (tp1_px - cost_px) * sign
        if be_ts is not None:
            remain_pnl = 0.0; remain_desc = '保本'
        elif exit_px is not None:
            remain_pnl = half * 0.0001 * (exit_px - cost_px) * sign; remain_desc = '出场价估'
        elif last_close is not None:
            remain_pnl = half * 0.0001 * (last_close - cost_px) * sign; remain_desc = '窗口末估'
        else:
            remain_pnl = 0.0; remain_desc = '无法估值'
        teacher_net = tp1_pnl + remain_pnl - FEE
    elif exit_px is not None:
        # ★ 修复 ③：TP1 未触 → 老师体系不減半，满仓持有到真实出场时刻
        gross = full * 0.0001 * (exit_px - cost_px) * sign
        teacher_net = gross - FEE
        remain_desc = '满仓出场'
    else:
        teacher_net = None      # 缺出场价 → 无法重算（调用方显式标记）
        remain_desc = '无出场价'

    return {
        'teacher_net': teacher_net,
        'tp1_hit': tp1_hit,
        'tp1_px': tp1_px,
        'tp1_ts': tp1_ts,
        'remain_outcome': remain_desc,
        'be_ts': be_ts,
    }


def simulate_teacher_TP(journal_entries: list, rows_15m: list, start_ts: int, end_ts: int,
                        rows_1m: list = None) -> dict:
    """
    用老师 TP 体系重算 v4.2 同一批 entry 的 PnL:
      - TP1 = 成本 × 1.006 (long) / × 0.994 (short), 50% 减半
      - 推保本: SL 移到成本价
      - 剩余段: 不设 TP2, 看 8h 内是否回到成本 (打保本走)
    假设: notional = 5000U, fee = 4.85U, leverage = 100x

    ★ 2026-12-16：重放窗口 = **仓位真实生命周期** [fill_ts, exit_ts]，
      粒度优先 1m（rows_1m）。详见 _teacher_tp_replay 的注释。
    """
    FEE = 4.85
    teacher_total = 0.0; v42_total = 0.0
    breakdown = []
    null_net = []        # ★ 2026-10-25: 已结算但 net_usd 缺失的单，单独暴露不静默计 0
    ghost_skipped = []   # ★ 2026-11-06: 幽灵成交（从未发生），不参与对照
    caliber_used = set()  # 实际用到的粒度
    n_no_exit_px = 0      # 缺出场价 → 无法重算（不抄答案，显式计数）
    excluded = []        # 无法配对对照的单（两侧都不进合计，单列不藏）

    for e in journal_entries:
        if e.get('status') != 'settled' or e.get('outcome') in (None, ''):
            # pending 跳, 等下期再比
            continue
        # ★ 2026-11-06：幽灵成交（从未真正发生过的 hammer 交易）不参与对照。
        #   它没有真实成交价，teacher TP 体系无从复算；算进去等于给一笔
        #   不存在的交易编一个「老师 TP 表现」。
        if _cbv.is_ghost_fill(e):
            ghost_skipped.append({
                'journal_id': e.get('id'),
                'time_cst': datetime.fromtimestamp(e.get('ts') or 0, CST).strftime('%m-%d %H:%M'),
                'side': e.get('side'),
                'outcome': e.get('outcome'),
                'net_usd': e.get('net_usd'),
            })
            continue
        entry = e.get('entry')
        if not entry: continue
        # ★ 2026-11-07 成本基准：老师 TP 复算必须用**真实成交价**（fill_px 优先）。
        #   这笔是 hammer 秒级市价（计划 entry 75885.7 → 实际成交 76023.0，追价 +137.3 点）。
        #   用计划 entry 复算 = 假设老师以没成交的价格进场 = 两边口径不一致
        #   （v4.2 侧走 _cbv.net_of(e) 已是 fill 口径，老师侧却是 entry 口径）。
        cost_px = _cbv.cost_basis_of(e)
        if not cost_px:
            cost_px = float(entry)
        cost_px = float(cost_px)
        # ★ 2026-11-04：净值取真实成本基准（fill_basis 优先，账面兜底）。
        #   hammer 市价追价成交的记录账面 net_usd 按计划 entry 记（口径陈旧）。
        v42_net = _cbv.net_of(e)
        # ★ 2026-10-25 修：已结算但 net_usd 为 null 不许默默当 0 计入合计。
        #   老写法 `e.get('net_usd', 0) or 0` 会把 null 记成 0，v4.2 净利虚高、
        #   卡片上也看不到这笔（实测 10-24 23:15 那笔 -15.12U 就这样消失）。
        if e.get('net_usd') is None:
            null_net.append({
                'journal_id': e.get('id'),
                'time_cst': datetime.fromtimestamp(e.get('ts') or 0, CST).strftime('%m-%d %H:%M'),
                'side': e.get('side'),
                'outcome': e.get('outcome'),
                'exit_px': e.get('exit_px'),
                'exit_ts': e.get('exit_ts'),
            })
            continue          # 不计入 v4_2_total / teacher_total，单独列出

        # ★ 2026-12-16：v42_total 只在**配对成功**后累加（老师侧能重算的笔）。
        #   配对口径：diff 比较的必须是**同一批单**，否则数字没有意义。
        #   旧代码在这里先加 v42_total、老师侧 TP1 未触时又直接抄 v4.2 的净值，
        #   等于「抄答案」——12-09 findings 第 ③ 条。
        # ★ 2026-11-07：TP1 目标价与保本止损都必须挂在**真实成本基准** cost_px 上，
        #   不是计划 entry——老师 TP 体系是「进场后 +0.6% 减半、剩余推保本」，
        #   进场价就是实际成交价。挂错基准 = 整条 TP 路径偏移。
        # ★ 2026-11-07 修 **空单 TP1 目标价方向反了**：
        #   原来不管多空都写 `cost_px * 1.006`（在成本价**上方**）。
        #   空单要跌 0.6% 才到 TP1 = `cost_px * 0.994`。
        #   写成 1.006 时空单的 TP1 永远不可能被触及（价格要涨 0.6% 才对空单有利）。
        # ★ 2026-11-07 修 **仓位张数 100 倍错误**：
        #   老写法 `(NOTIONAL / LEV) / (entry * 0.0001) / 2` 把名义又除了一次杠杆。
        #   杠杆只决定保证金（50U），名义已经是 5000U——再除一次 = 仓位小 100 倍。
        #   实测：75885.7 入场 → 老写法只算出 3.29 张（半仓），真实是 329.44 张。
        #   后果：老师 TP 的毛利被压缩 100 倍 → 卡片「老师 TP vs v4.2」差异方向都反了
        #   （昨天那笔显示老师 TP 差 1.40U，实际老师 TP 明显更好）。
        #   交叉验证：teacher_trades.jsonl 里老师真实单 size_contracts 与本口径一致
        #   （#18: 78000 → 641 张）。
        _is_long = (e.get('side') or 'long') == 'long'

        # ★ 2026-12-16：重放窗口 = 仓位真实生命周期
        anchor_ts = e.get('fill_ts') or e.get('ts') or 0
        bound_ts = e.get('exit_ts') or end_ts
        exit_px = e.get('exit_px')

        # 粒度选择：1m 优先（能分清成交前影线 / 成交后价格），否则退回 15m
        rows = None; step = None; caliber = None
        if rows_1m:
            lo = rows_1m[0][0]; hi = rows_1m[-1][0]
            if lo <= anchor_ts and hi >= bound_ts:
                rows = rows_1m; step = 60; caliber = '1m严格'
        if rows is None:
            # 15m 兜底：只取覆盖 [anchor, bound] 的部分；覆盖不全要标出来
            cand = [r for r in rows_15m if r[0] >= anchor_ts - 900 and r[0] <= bound_ts]
            if cand:
                rows = cand; step = 900
                caliber = '15m近似' if (cand[0][0] <= anchor_ts and cand[-1][0] >= bound_ts) else '15m残缺'
            else:
                rows = []; step = 900; caliber = '无K线'

        rep = _teacher_tp_replay(e, rows, step, anchor_ts, bound_ts, cost_px, _is_long,
                                  exit_px, FEE, exit_ts=e.get('exit_ts') or 0)
        caliber_used.add(caliber)
        teacher_net = rep['teacher_net']

        bd = {
            'journal_id': e.get('id'),
            'entry': entry,
            'cost_basis': round(cost_px, 1),
            'v4_2_net': v42_net,
            'tp1_hit': rep['tp1_hit'],
            'tp1_px': rep['tp1_px'],
            'tp1_ts': rep['tp1_ts'],
            'exit_ts': e.get('exit_ts'),
            'exit_px': exit_px,
            'caliber': caliber,
            'remain_outcome': rep['remain_outcome'],
        }
        if teacher_net is None:
            # ★ 缺出场价 → 无法重算老师体系。**两侧都不计**（配对口径）：
            #   若老师侧剔除而 v4.2 侧保留，diff 就是在比两批不同的单 → 数字无意义。
            #   这笔的 v4.2 净值单列在 excluded 里，不藏差额。
            n_no_exit_px += 1
            excluded.append({
                'journal_id': e.get('id'),
                'time_cst': datetime.fromtimestamp(e.get('ts') or 0, CST).strftime('%m-%d %H:%M'),
                'side': e.get('side'),
                'outcome': e.get('outcome'),
                'v4_2_net': v42_net,
                'reason': '缺 exit_px, 无法重放老师体系',
            })
            bd['teacher_net'] = None
            bd['v4_2_net'] = None      # 不进配对合计
            bd['note'] = '缺 exit_px, 无法重算 (两侧均不计入对照)'
            breakdown.append(bd)
            continue
        teacher_total += teacher_net
        v42_total += v42_net
        bd['teacher_net'] = round(teacher_net, 2)
        breakdown.append(bd)

    n_compared = sum(1 for b in breakdown if b.get('teacher_net') is not None)
    return {
        'method': '老师 TP 体系 (50% 减半 + 推保本), 1m 严格重放 [fill_ts, exit_ts]',
        'entries_compared': n_compared,
        'entries_in_window': len(breakdown),
        'v4_2_net_usd': round(v42_total, 2),
        'teacher_TP_net_usd': round(teacher_total, 2),
        'diff_usd': round(teacher_total - v42_total, 2),
        'caliber': ' / '.join(sorted(caliber_used)) if caliber_used else '无',
        'n_no_exit_px': n_no_exit_px,
        'excluded': excluded,
        'note': '对照只算不算, 不污染 v4.2',
        'breakdown': breakdown,
        # ★ 2026-10-25: 显式暴露「已结算但 net 缺失」的单，不静默计 0
        'null_net_settlements': null_net,
        'null_net_count': len(null_net),
        # ★ 2026-11-06: 显式暴露「幽灵成交」（从未发生，不计入对照）
        'ghost_skipped': ghost_skipped,
        'ghost_skipped_count': len(ghost_skipped),
    }


# ---------- 主报告 ----------
def journal_entry_view(s: dict) -> dict:
    """journal 明细条目 → 展示视图（含三段式净值字段）。

    ★ 2026-11-05：净值三段式——账面 / 可信(fill_basis 优先) / 差额。
    `net_usd` 保留账面原值（审计线索），展示层取 `net_usd_effective`。

    ★ 2026-11-06：加 `ghost_fill` 标记 —— 该笔是「从未真正发生过的 hammer
    交易」（幽灵成交），**不计入统计**。账本 net_usd 保留（审计线索）。
    """
    return {
        'id': s.get('id'),
        'ts': s.get('ts'),
        'time_cst': datetime.fromtimestamp(s.get('ts', 0), CST).strftime('%H:%M'),
        'signal_source': s.get('signal_source'),
        'tp_mode': s.get('tp_mode'),
        'side': s.get('side'),
        'entry': s.get('entry'),
        'status': s.get('status'),
        'outcome': s.get('outcome'),
        'net_usd': s.get('net_usd'),
        'net_usd_book': _cbv.book_net(s) if s.get('net_usd') is not None else None,
        'net_usd_effective': _cbv.effective_net(s),
        'net_usd_fill_basis': s.get('net_usd_fill_basis'),
        'basis_diff': _cbv.basis_diff(s),
        'basis_stale': _cbv.is_stale(s),
        # ★ 2026-11-06：幽灵成交标记（从未发生 → 不计入统计）
        'ghost_fill': _cbv.is_ghost_fill(s),
    }


def build_report(date_str: str) -> dict:
    rows_15m, rows_30m, rows_1m, start, end = fetch_window(date_str)
    win_15m = filter_window(rows_15m, start, end)

    # 行情
    # ★ 2026-10-25 修：开盘价必须取第一根 15m 的 **open**（win_15m[0][1]），
    #   原来误用 win_15m[0][4]（第一根的 **close**）→ 开盘价/涨幅全错。
    if win_15m:
        first_c = win_15m[0][1]
        last_c = win_15m[-1][4]
        hi = max(r[2] for r in win_15m)
        lo = min(r[3] for r in win_15m)
        hi_t = datetime.fromtimestamp(next(r[0] for r in win_15m if r[2] == hi), CST).strftime('%H:%M')
        lo_t = datetime.fromtimestamp(next(r[0] for r in win_15m if r[3] == lo), CST).strftime('%H:%M')
        change = last_c - first_c
        if abs(change) < 200:
            trend = '震荡'
        elif change > 0:
            trend = '偏多'
        else:
            trend = '偏空'
        market = {
            'open_c': first_c,
            'close_c': last_c,
            'high': hi, 'high_time': hi_t,
            'low': lo, 'low_time': lo_t,
            'amplitude_pts': hi - lo,
            'amplitude_pct': (hi - lo) / first_c * 100,
            'change_pct': change / first_c * 100,
            'trend': trend,
            'n_15m_bars': len(win_15m),
        }
    else:
        market = {'n_15m_bars': 0, 'error': 'no data'}

    # 形态扫描
    patterns = scan_patterns(rows_15m, start, end)
    raw_patterns = scan_pattern_ungated(rows_15m, start, end)
    patterns_pass = [p for p in patterns if not p['30m_blocked']]
    # 2026-10-11 加: 7 种形态分布 + 反转成功率
    pattern_stats = scan_all_patterns_7kinds(rows_15m, start, end, forward_bars=4, abs_move_pts=50.0)

    # journal 窗口
    journal_window = load_journal_window(start, end)
    journal_15m = [s for s in journal_window if s.get('signal_source') == '15m_pattern']

    # 当前 score (实时, 不是昨天的; 只是给"今天"对比参考)
    real_score = {'note': '读不到历史 score, 当前仅实时'}

    return {
        'date': date_str,
        'window_cst': f"{date_str} 00:00 ~ {date_str} 23:59",
        'generated_at_cst': datetime.now(CST).strftime('%Y-%m-%d %H:%M:%S'),
        'market': market,
        'pattern_scan': {
            'raw_pattern_count': len(raw_patterns),
            'with_next_root_confirmed': len(patterns),
            'pass_30m_filter': len(patterns_pass),  # 这是"形态信号理论可触发数"
            'pass_list': patterns_pass,
            'raw_list': raw_patterns[:8],
            'note': ('触发后还需 1h score ≥ 4 + 形态 1 ≥ 5 守门才进 journal; '
                     '本报告只到"形态+后根+30m" 通过'),
        },
        # 2026-10-11 加: 7 种形态家族分布 + 反转成功率 (前瞻 4 根 / 50 点门槛)
        'pattern_distribution': pattern_stats,
        'journal_window': {
            'total_entries': len(journal_window),
            '15m_pattern_entries': len(journal_15m),
            'entries': [journal_entry_view(s) for s in journal_window],
        },
        'real_time_note': '当前 1h score 看 scan 输出; 昨天的历史 score 当前无法回放',
        'teacher_TP_comparison': simulate_teacher_TP(journal_window, rows_15m, start, end,
                                                     rows_1m=rows_1m),
    }


def render_md(report: dict) -> str:
    """生成 Telegram 友好的 Markdown 卡片 (上限 ~30 行)"""
    m = report['market']
    p = report['pattern_scan']
    j = report['journal_window']
    lines = []
    lines.append(f"📊 <b>BTC 每日复盘 · {report['date']}</b>")
    lines.append('')
    # 行情
    if 'error' not in m:
        lines.append(f"<b>行情</b>  开 {m['open_c']:.0f}  收 {m['close_c']:.0f}  ({m['change_pct']:+.2f}%)")
        lines.append(f"  高 {m['high']:.0f}@{m['high_time']}  低 {m['low']:.0f}@{m['low_time']}  振幅 {m['amplitude_pct']:.2f}%")
        lines.append(f"  整体: {m['trend']}  ({m['n_15m_bars']} 根 15m)")
    else:
        lines.append('行情: ❌ 无数据')
    lines.append('')
    # 形态信号
    lines.append(f"<b>15m 形态信号 (理论可触发)</b>")
    lines.append(f"  原始形态: {p['raw_pattern_count']} 笔")
    lines.append(f"  +后根确认: {p['with_next_root_confirmed']} 笔")
    lines.append(f"  +30m 不逆势: <b>{p['pass_30m_filter']}</b> 笔")
    if p['pass_list']:
        for x in p['pass_list']:
            lines.append(f"    · {x['time_cst']} {x['kind_label']} @ {x['close']:.0f} (30m:{x['30m_trend']})")
    lines.append('')
    # journal
    lines.append(f"<b>实盘 journal (昨日窗口)</b>")
    lines.append(f"  总新写入: {j['total_entries']} 条")
    if j['15m_pattern_entries'] > 0:
        lines.append(f"  其中 15m_pattern: {j['15m_pattern_entries']} 条 (策略已实盘触发)")
    if j['total_entries'] == 0:
        lines.append(f"  → watch 没出信号 = 守门未放行")
    if j['entries']:
        # ★ 2026-10-25 修：原来只取前 5 条，10-24 的 23:15 那笔 -15.12U 正好被截掉，
        #   卡片上看不见亏捧行。改为窗口内全列（上限 10 条），并标注 net 缺失的单。
        for e in j['entries'][:10]:
            # ★ 2026-11-05 修：这里原来直接读账面 net_usd，和同卡「老师 TP 对照」
            # 的 fill_basis 口径（_cbv.net_of）不一致 → 同一张卡上同一笔单
            # 显示两个净值（09:00 那笔：账面 -14.80U vs 可信 -39.04U）。
            # 统一走 cost_basis_view.effective_net（fill_basis 优先，账面兜底）。
            net = _cbv.effective_net(e)
            if net is None:
                # ★ 2026-11-06 修：`cancelled` 的单（如 HAMMER_EXPIRED 监测窗过期）
                #   不是「持仓中」——它从未进场。分三档说清楚，别让用户以为还挂着单。
                st = e.get('status')
                if st == 'settled':
                    net_s = '⚠️ net 缺失'
                elif st == 'cancelled':
                    net_s = '已作废（未进场）'
                elif st == 'pending':
                    net_s = '持仓中'
                else:
                    net_s = st or '未知'
            else:
                net_s = f"{net:+.2f}U"
                # 口径陈旧的单（hammer 追价成交）→ 账面/可信差额单列，不藏
                if e.get('basis_stale'):
                    net_s += f" (账面 {e.get('net_usd_book'):+.2f}U)"
            # ★ 2026-11-06：幽灵成交（从未真正发生过的 hammer 交易）→ 标注且不计入统计
            if e.get('ghost_fill'):
                net_s = f"⚠️ 幽灵成交（从未发生，未计入统计）账面 {net_s}"
            lines.append(f"    · {e['time_cst']} {e.get('side', '?'):4} {e.get('id', '?')[-15:]} → {e.get('outcome', '?')} ({net_s})")
        if len(j['entries']) > 10:
            lines.append(f"    … 共 {len(j['entries'])} 条，仅列前 10")
    lines.append('')
    # 待关注
    followups = []
    if m.get('trend') == '偏多' and p['pass_30m_filter'] > 0 and any(x['kind'] == 'long' for x in p['pass_list']):
        followups.append('⚠️ 多头形态触发但主信号 score 低 → 看 1h score 是否迟到')
    if p['pass_30m_filter'] == 0 and m.get('change_pct', 0) is not None and abs(m.get('change_pct', 0)) > 1:
        followups.append('⚠️ 行情有波动但形态信号 0 触发 → 验证形态定义是否过严')
    if j['total_entries'] > 0 and j['15m_pattern_entries'] == 0:
        followups.append('ℹ️ 主信号触发但 15m 形态未触发 → 两源独立性 OK')
    # ★ 2026-11-06：幽灵成交预警（从未真正发生过的 hammer 交易）
    n_ghost = sum(1 for e in j['entries'] if e.get('ghost_fill'))
    if n_ghost:
        gnet = sum(float(e.get('net_usd') or 0) for e in j['entries'] if e.get('ghost_fill'))
        followups.append(
            f'⚠️ {n_ghost} 笔幽灵成交（hammer 信号被 promoter 抢跑，从未进场）'
            f'账面 {gnet:+.2f}U 已从统计剔除 —— 昨天实盘实际没有这些单'
        )
    # 2026-10-11 加: 7 种形态家族的赢家/输家提示
    pd = report.get('pattern_distribution', {})
    if pd and pd.get('by_kind'):
        # 找形态样本 ≥ 3 + bias 明确 + 成功率 < 35% 或 > 65% 的家族
        for k, v in pd['by_kind'].items():
            if v['count'] < 3 or v['bias'] is None:
                continue
            tot = v['long_total'] if v['bias'] == 'long' else v['short_total']
            succ = v['long_success'] if v['bias'] == 'long' else v['short_success']
            if tot == 0:
                continue
            rate = succ / tot
            if rate >= 0.65:
                followups.append(f'✅ {k} 反转成功率 {rate*100:.0f}% ({succ}/{tot}) — 该形态在这段时间有效')
            elif rate <= 0.35:
                followups.append(f'❌ {k} 反转成功率 {rate*100:.0f}% ({succ}/{tot}) — 该形态失效, 别押')
    if followups:
        lines.append('<b>待关注</b>')
        for f in followups:
            lines.append(f'  {f}')
    lines.append('')
    # 2026-10-11 加: 7 种形态分布 + 反转成功率 (形态家族热力)
    pd = report.get('pattern_distribution', {})
    if pd and pd.get('by_kind'):
        lines.append('<b>形态家族分布 · 反转成功率</b> (前瞻 1h / ≥50 点)')
        lines.append(f'  扫了 {pd["params"]["total_bars_scanned"]} 根 15m K 线')
        lines.append('')
        lines.append('  | 形态       | 偏 | 强度 | 触发 | 反转成功率')
        lines.append('  |------------|----|------|------|----------')
        # 按 count 降序
        sorted_kinds = sorted(pd['by_kind'].items(), key=lambda kv: -kv[1]['count'])
        for k, v in sorted_kinds:
            if v['count'] == 0:
                continue
            bias_str = {'long': '多', 'short': '空', None: '—'}.get(v['bias'], '?')
            tot = v['long_total'] if v['bias'] == 'long' else v['short_total']
            succ = v['long_success'] if v['bias'] == 'long' else v['short_success']
            if v['bias'] is None or tot == 0:
                rate_str = 'n/a (犹豫态)'
            else:
                rate_str = f'{succ}/{tot} = {succ/tot*100:.0f}%'
            lines.append(f'  | {k:10} | {bias_str} | {v["strength"]}★ | {v["count"]:4} | {rate_str}')
        lines.append('')
        # 时段分布
        if pd.get('by_hour'):
            lines.append('  <b>时段分布 (CST)</b>')
            for tag in ('00-08', '08-16', '16-24'):
                bucket = pd['by_hour'].get(tag, {})
                if any(bucket.values()):
                    parts = [f'{k}={v}' for k, v in bucket.items() if v > 0]
                    lines.append(f'    {tag}: {" · ".join(parts) if parts else "(无)"}')
            lines.append('')
        # top examples (取最多 5 个, 跳过 moving 不够的)
        if pd.get('examples'):
            lines.append('  <b>最强形态样本 (top 5)</b>')
            for ex in pd['examples'][:5]:
                success = ex['success_long'] if ex['bias'] == 'long' else (ex['success_short'] if ex['bias'] == 'short' else None)
                if success is None:
                    tag = '⚪犹豫'
                elif success:
                    tag = '✅反转成功'
                else:
                    tag = '❌未反转'
                arrows = ' '.join(f'{p:+.2f}%' for p in ex['future_high_pcts'][:4])
                lines.append(f'    · {ex["time_cst"]} {ex["kind"]} 偏{ex["bias"] or "?"} {tag} 后4根:{arrows}')
            lines.append('')
    # 老师 TP 对照 (非生产, 不动 v4.2 真值)
    ttp = report.get('teacher_TP_comparison', {})
    if ttp and 'v4_2_net_usd' in ttp:
        lines.append('')
        lines.append(f"<b>老师 TP 对照</b> (监控, 非生产)")
        lines.append(f"  对照笔数: {ttp['entries_compared']}")
        lines.append(f"  v4.2 净: {ttp['v4_2_net_usd']:+.2f}U")
        lines.append(f"  老师 TP 重算: {ttp['teacher_TP_net_usd']:+.2f}U")
        diff = ttp['diff_usd']
        # ★ 2026-11-08 修：对照笔数 0 时 diff 恒为 0，原来的 `diff > 0 else '✗'`
        #   会打出「差异: ✗ +0.00U」——看着像「对照失败」，实际是**没东西可比**。
        #   0 笔对照时标「—（无对照样本）」，差异符号只在真有样本时给。
        if ttp['entries_compared'] == 0:
            diff_arrow = '—（无对照样本）'
        else:
            diff_arrow = '✓' if diff > 0 else ('✗' if diff < 0 else '=')
        lines.append(f"  差异: {diff_arrow} {diff:+.2f}U")
        # ★ 2026-12-16：口径标注 —— 重放粒度决定结论可信度，必须写在卡上
        cal = ttp.get('caliber')
        if cal:
            lines.append(f"  <i>重放口径: {cal} (窗口=[成交, 出场])</i>")
        # ★ 2026-12-16：缺出场价 → 无法重算的单必须显式列出（不抄 v4.2 冒充）
        n_nex = ttp.get('n_no_exit_px') or 0
        if n_nex:
            lines.append(f"  ⚠️ <b>{n_nex} 笔缺 exit_px 无法重算</b>（未计入老师侧合计）:")
            for b in ttp.get('breakdown') or []:
                if b.get('teacher_net') is None:
                    lines.append(f"    · {(b.get('journal_id') or '?')[-15:]} {b.get('remain_outcome', '')}")
        if ttp.get('breakdown'):
            for b in ttp['breakdown'][:3]:
                jid = (b.get('journal_id') or '?')[-15:]
                tnet = b.get('teacher_net')
                vnet = b.get('v4_2_net')
                # ★ None 安全格式化：被排除的笔两侧净值都是 None，
                #   直接 `{:+.2f}` 会抛 TypeError 把整张卡打挂（11-08 liq_map 事故同款）。
                tnet_s = f"{tnet:+.2f}" if tnet is not None else "—"
                vnet_s = f"{vnet:+.2f}" if vnet is not None else "—"
                lines.append(f"    · {jid} entry={b.get('entry')} v4.2={vnet_s} 老师={tnet_s} {b.get('remain_outcome', '')}")
        # ★ 2026-10-25：已结算但 net_usd 缺失的单必须显式列出，不许静默当 0
        nn = ttp.get('null_net_settlements') or []
        if nn:
            lines.append(f"  ⚠️ <b>{len(nn)} 笔已结算但 net_usd 缺失</b>（未计入 v4.2 合计）:")
            for x in nn:
                lines.append(f"    · {(x.get('journal_id') or '?')[-15:]} {x.get('time_cst')} "
                             f"{x.get('side')} → {x.get('outcome')} exit={x.get('exit_px')}")
        else:
            lines.append(f"  ✅ 已结算单 net_usd 全部齐全（0 笔缺失）")
        # ★ 2026-11-06：幽灵成交（从未发生）必须显式列出——它不是「缺 net」
        gs = ttp.get('ghost_skipped') or []
        if gs:
            lines.append(f"  ⚠️ <b>{len(gs)} 笔幽灵成交未参与对照</b>（从未真正进场，不计入 v4.2 合计）:")
            for x in gs:
                lines.append(f"    · {(x.get('journal_id') or '?')[-15:]} {x.get('time_cst')} "
                             f"{x.get('side')} → {x.get('outcome')} 账面 {x.get('net_usd')}")
        lines.append(f"  <i>{ttp['note']}</i>")
    
    lines.append(f'<i>数据时间: {report["generated_at_cst"]} CST</i>')
    return '\n'.join(lines)


# ---------- CLI ----------
def parse_date_arg(s: str) -> str:
    """支持 'yesterday' / 'today' / 'YYYY-MM-DD'"""
    if s in ('yesterday', 'yday'):
        d = (datetime.now(CST) - timedelta(days=1)).strftime('%Y-%m-%d')
        return d
    if s == 'today':
        return datetime.now(CST).strftime('%Y-%m-%d')
    # 校验格式
    datetime.strptime(s, '%Y-%m-%d')
    return s


def main():
    ap = argparse.ArgumentParser(description='BTC 每日复盘 (liusir 2026-10-10)')
    ap.add_argument('--date', default='yesterday', help='日期 (yesterday / today / YYYY-MM-DD)')
    ap.add_argument('--json', default=None, help='JSON 输出路径')
    args = ap.parse_args()

    date_str = parse_date_arg(args.date)
    report = build_report(date_str)
    md = render_md(report)

    json_path = args.json or str(REPORT_DIR / f"report-{date_str.replace('-', '')}.json")
    Path(json_path).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f'[saved] {json_path}')
    print()
    print(md)


if __name__ == '__main__':
    main()

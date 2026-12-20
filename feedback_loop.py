#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BTC 策略正反馈闭环系统
======================

核心流程：
  1. 生产环境发现问题（journal 分析）
  2. 训练环境优化策略（backtest + 参数调优）
  3. 每周同步训练版本到生产（cron job）

文件结构：
  - production_analysis.py  : 分析生产 journal，发现问题模式
  - training_optimize.py    : 在训练环境调参优化
  - sync_production.py      : 每周同步训练版本到生产
  - weekly_cron.py          : 周一凌晨自动执行完整闭环

使用方法：
  python3 feedback_loop.py analyze        # 分析生产问题
  python3 feedback_loop.py optimize       # 训练环境优化
  python3 feedback_loop.py sync           # 同步到生产
  python3 feedback_loop.py full           # 完整闭环
"""

import sys
import os
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 添加 scripts 路径
sys.path.insert(0, '/root/skills/btc-gate-intraday-strategy/scripts')

# 常量
DATA_DIR = Path('/root/data')
JOURNAL_FILE = DATA_DIR / 'journal.jsonl'
TEACHER_FILE = DATA_DIR / 'teacher_trades.jsonl'
PRODUCTION_SKILL_DIR = Path('/root/skills/btc-gate-intraday-strategy')
TRAINING_CONFIG = PRODUCTION_SKILL_DIR / 'scripts' / 'training_config.py'

# 时区
TZ = timezone(timedelta(hours=8))


def analyze_production():
    """分析生产环境 journal，发现问题模式

    2026-10-17 借鉴 HyperView (TrebuNamor/TradingView-Machine-Learning-GUI)
    5 objective 框架：
      1. net_profit (总盈亏)
      2. profit_factor (盈亏比) —— 你 Edge Score 权重 25%
      3. win_rate (胜率) —— Edge Score 权重 15%
      4. max_drawdown (回撤) —— Edge Score 权重 15%
      5. trade_count (样本量) —— 决策可信度前提

    ★ 2026-11-22 口径收敛（修 11-15 周报暴露的「周报口径是错的」）：
      原来这里读**全账本**却把结果标成「本周表现」
      → 报 128 笔 / +17.22U，实际本周是 28 笔 / -125.75U，结论方向都反。
      现在**周口径的唯一来源是 weekly_scope.py**：
        窗口 = ISO 周（周一 00:00 CST 起）· 归属日 = 真实出场日
        记录集 = 可信记录（剔测试/幽灵成交/出场重写/双胞胎）∩ 当前代
        净值 = effective_net（真实成交价）· 胜率 = 净额 > 0
      累计值单独放 `cum_*` 字段备查，与周值**不混**。
    """
    print("=" * 60)
    print("1. 生产环境问题分析（HyperView 5 objective 框架）")
    print("=" * 60)

    from weekly_scope import (iso_week_window, trusted_records, all_trusted,
                              summarize, week_label_for, exit_date_ts)

    lo, hi, now = iso_week_window()
    week_label = week_label_for(hi)
    print(f"\n周窗口: {datetime.fromtimestamp(lo, TZ):%Y-%m-%d %H:%M} → {now:%Y-%m-%d %H:%M} CST"
          f"（{week_label}，归属日 = 真实出场日）")

    # ── 本周可信记录（周口径） ──
    trades = trusted_records(window=(lo, hi))
    cum_trades = all_trusted()
    hist_trades = trusted_records(window=None, current_era_only=False)
    if not trades:
        print("✗ 本周无已结算可信记录")
        return {}

    print(f"本周已结算可信笔数: {len(trades)}（累计可信 {len(cum_trades)} 笔，备查）")

    # 统计结局分布
    outcomes = {}
    for t in trades:
        o = t.get('outcome', 'unknown')
        outcomes[o] = outcomes.get(o, 0) + 1

    print(f"\n结局分布:")
    for o, count in sorted(outcomes.items(), key=lambda x: -x[1]):
        pct = count / len(trades) * 100
        print(f"  {o:20s} {count:3d} ({pct:.1f}%)")

    # 计算盈亏（★ 走 weekly_scope.summarize：真实成交净值 + 按出场日排序）
    ws = summarize(trades)
    cs = summarize(cum_trades)
    hs = summarize(hist_trades)
    total_net = ws['net_usd']
    win_rate = ws['win_rate_pct'] or 0.0
    settled_trades = trades

    # === HyperView 5 objective 框架计算 ===
    # Objective #1: net_profit
    obj_net_profit = total_net

    # Objective #2: profit_factor
    obj_profit_factor = ws['profit_factor'] if ws['profit_factor'] is not None else (
        999.0 if total_net > 0 else 0.0)

    # Objective #3: win_rate
    obj_win_rate = win_rate

    # Objective #4: max_drawdown（★ 周内回撤，单位 U；百分比口径对负起点无意义 → 改报 U）
    obj_max_drawdown = ws['max_drawdown_usd']

    # Objective #5: trade_count
    obj_trade_count = len(trades)

    print(f"\n=== HyperView 5 Objective（本周 {week_label}）===")
    print(f"  #1 net_profit:    {obj_net_profit:+.2f}U")
    print(f"  #2 profit_factor: {obj_profit_factor:.2f} (PF=3.0 满分)")
    print(f"  #3 win_rate:      {obj_win_rate:.1f}% (WR=60% 满分)")
    print(f"  #4 max_drawdown:  {obj_max_drawdown:.2f}U (周内回撤)")
    print(f"  #5 trade_count:   {obj_trade_count} 笔")
    print(f"  ── 备查（当前代累计）: {cs['net_usd']:+.2f}U / {cs['n']} 笔 / 胜率 {cs['win_rate_pct']}%")
    print(f"  ── 备查（全部历史累计，同 dashboard 总计卡）: {hs['net_usd']:+.2f}U / {hs['n']} 笔 / 胜率 {hs['win_rate_pct']}%")

    # Edge Score（同一批本周记录 → 不再出现两个胜率并存）
    try:
        from edge_score import compute_edge_score
        es = compute_edge_score(trades)
        if es:
            print(f"\n=== Edge Score v2（本周 {week_label}）===")
            print(f"  Total: {es.total:.2f} / 100 (样本 {es.n_trades})")
            print(f"  胜率: {es.raw['win_rate']*100:.1f}%  PF: {es.raw['profit_factor']:.2f}  赢/亏: {es.raw['avg_win_loss']:.2f}:1")
            print(f"  回撤: {es.raw['max_drawdown_pct']*100:.1f}%  修复: {es.raw['recovery_factor']:.2f}  一致性: {es.raw['consistency_pct']*100:.1f}%")
            print(f"  （6 维归一化得分: {es.components}）")
    except Exception as e:
        print(f"⚠ Edge Score 计算失败: {e}")

    # 发现问题模式（基于 5 objective + Edge Score 维度）
    issues = []

    # 问题1: SL_STOPPED 太多（止损频繁）
    sl_count = outcomes.get('SL_STOPPED', 0)
    if obj_trade_count > 0 and sl_count / obj_trade_count > 0.3:
        issues.append({
            'type': '高止损率',
            'detail': f'SL_STOPPED（止损打满）{sl_count} 笔 ({sl_count/obj_trade_count*100:.1f}%)，止损过于频繁',
            'suggestion': '考虑放宽 SL 或调整入场时机',
            'objective_impact': '盈亏比↓ + 回撤↓',
        })

    # 问题2: MISSED 太多（信号未成交）
    missed_count = outcomes.get('MISSED', 0)
    if obj_trade_count > 0 and missed_count / obj_trade_count > 0.1:
        issues.append({
            'type': '高MISSED率',
            'detail': f'MISSED（未成交）{missed_count} 笔 ({missed_count/obj_trade_count*100:.1f}%)，入场触发但未成交',
            'suggestion': '考虑放宽入场条件或优化 entry 计算',
            'objective_impact': '交易笔数↓',
        })

    # 问题3: TP2_DONE 太少（止盈比例低）
    tp2_count = outcomes.get('TP2_DONE', 0)
    if obj_trade_count > 0 and tp2_count / obj_trade_count < 0.1:
        issues.append({
            'type': '低止盈率',
            'detail': f'TP2_DONE（打到第二止盈）{tp2_count} 笔 ({tp2_count/obj_trade_count*100:.1f}%)，达到第二止盈位的比例过低',
            'suggestion': '考虑调整 TP1/TP2 距离或趋势过滤',
            'objective_impact': '净盈亏↓',
        })

    # 问题4: BE_STOPPED 太多（保本止损频繁）
    be_count = outcomes.get('BE_STOPPED', 0)
    if obj_trade_count > 0 and be_count / obj_trade_count > 0.2:
        issues.append({
            'type': '高保本止损',
            'detail': f'BE_STOPPED（保本被打回）{be_count} 笔 ({be_count/obj_trade_count*100:.1f}%)，入场后快速回到入场价',
            'suggestion': '入场时机可能过早，考虑等待更明确的信号',
            'objective_impact': '胜率↓ + 回撤↓',
        })

    # === 新增 HyperView 5 objective 维度问题 ===
    # 问题5: PF 偏低（盈亏比 < 1.5）
    if obj_profit_factor < 1.5 and obj_profit_factor > 0 and obj_trade_count >= 5:
        issues.append({
            'type': '低盈亏比',
            'detail': f'盈亏比 = {obj_profit_factor:.2f} (< 1.5 警戒线)',
            'suggestion': '改造方向：拉长 TP1 / 缩窄 SL（但需控制 DD）',
            'objective_impact': '边缘分盈亏比维度↓',
        })

    # 问题6: 回撤过大（★ 现在是 U 不是 %）
    if obj_max_drawdown > 30 and obj_trade_count >= 5:
        issues.append({
            'type': '高回撤',
            'detail': f'本周内最大回撤 {obj_max_drawdown:.2f}U (> 30U 警戒线)',
            'suggestion': '缩窄 SL + 严控保本被打回（保住本金）',
            'objective_impact': '边缘分回撤维度↓',
        })

    # ★ 问题6b: guard 主动防御路径（2026-11-22 新增）
    #   guard 触发时价格已在成本下方，代码却把止损推到成本价 → 下一 tick 必被打掉，
    #   实测 18 笔 0 胜 -365.29U（见 btc-position-ops/references/2026-11-16-guard-path-always-loses.md）
    _guard = [t for t in trades if t.get('guard_partial_done')]
    if _guard:
        _gn = len(_guard)
        _gwin = sum(1 for t in _guard if (t.get('net_usd_fill_basis') if t.get('net_usd_fill_basis') is not None else t.get('net_usd') or 0) > 0)
        _gnet = sum((t.get('net_usd_fill_basis') if t.get('net_usd_fill_basis') is not None else t.get('net_usd') or 0) for t in _guard)
        # ★ 2026-12-13 修：删掉写死的「（当前占本周亏损大头）」。
        #   那句话是**硬编码断言**，跟本周数据无关 —— 12-13 实测 guard 只占本周亏损
        #   14.8%（-23.04U），真正的亏损大头是 SL_STOPPED（-113.54U，占 72.7%）。
        #   报告把 guard 说成大头 = 方向指错，会误导 liusir 往错的方向改。
        #   ★ display-integrity 硬规则：影响面必须**当场从本周数据算**，不能写死。
        #     （同一条规则：TG 卡上的每个数字要么当场算出来，要么就别印。）
        _loss_trades = [t for t in trades if (t.get('net_usd_fill_basis')
                                              if t.get('net_usd_fill_basis') is not None
                                              else t.get('net_usd') or 0) < 0]
        _loss_total = sum((t.get('net_usd_fill_basis')
                           if t.get('net_usd_fill_basis') is not None
                           else t.get('net_usd') or 0) for t in _loss_trades)
        if _loss_total < 0:
            _gshare = abs(_gnet / _loss_total * 100)
            _impact = f'净盈亏↑ + 胜率↑（本周占亏损 {_gshare:.0f}%）'
        else:
            _impact = '净盈亏↑ + 胜率↑（本周无亏损单，无占比）'
        issues.append({
            'type': 'guard 路径必亏',
            'detail': f'guard 主动防御 { _gn } 笔，胜 {_gwin } 笔，合计 {_gnet:+.2f}U'
                      f'（guard 触发时价格已在成本下方，代码却推保本 → 下一 tick 被打掉）',
            # ★ 2026-12-13 修：原写「guard 分流：触发时不推保本，剩余仓位按原 SL 兜底」，
            #   这条方向**已被 standing reference 判定为方向相反、不可信**
            #   （btc-position-ops/references/2026-11-16-guard-path-always-loses.md：
            #    生产 Δ+336U / 训练 Δ-48U，两环境方向相反 → 按矛盾纪律标「等真实数据」）。
            #   12-13 用 1m K 重放 3 笔可判定样本复核「保留原 SL」修法：Δ -0.40 / -15.88 / -10.78U，
            #   **三笔全更差**（原 SL 稍后照样被打，且价格更低）。
            #   → 报告不能把「不推保本」写成待采纳建议，只能报机制事实 + 等拍板。
            'suggestion': ('guard 触发单已进负面清单（进场质量信号）；'
                           '修法方向未定 —— 「不推保本」的两环境反事实方向相反，按纪律标「等真实数据」'
                           '（详见 btc-position-ops/references/2026-11-16-guard-path-always-loses.md），'
                           '等 liusir 拍板再动'),
            'objective_impact': _impact,
        })

    # 问题7: 样本量 < 5（Edge Score 不出分）
    if obj_trade_count < 5:
        issues.append({
            'type': '样本量不足',
            'detail': f'交易笔数 = {obj_trade_count} (< 5 边缘分不出分)',
            'suggestion': '本周先观察不调参，等样本量 > 5 再决策',
            'objective_impact': '边缘分无法计算',
        })

    # 问题8: 本周净盈亏为负
    if obj_net_profit < -10 and obj_trade_count >= 5:
        issues.append({
            'type': '持续亏损',
            'detail': f'本周净亏损 {obj_net_profit:.2f}U（{obj_trade_count} 笔）',
            'suggestion': '回测 + 检查是否有系统性错误（如 SL 错位、R:R<1）',
            'objective_impact': '净盈亏↓ + 全部维度↓',
        })

    print(f"\n发现问题 ({len(issues)} 个):")
    for i, issue in enumerate(issues, 1):
        print(f"\n  {i}. {issue['type']}")
        print(f"     {issue['detail']}")
        print(f"     建议: {issue['suggestion']}")
        if 'objective_impact' in issue:
            print(f"     影响: {issue['objective_impact']}")

    return {
        'total_trades': len(trades),
        'settled_trades': obj_trade_count,
        'outcomes': outcomes,
        'win_rate': win_rate,
        'total_net': total_net,
        # HyperView 5 objective（★ 本周口径）
        'obj_net_profit': obj_net_profit,
        'obj_profit_factor': obj_profit_factor,
        'obj_max_drawdown_usd': obj_max_drawdown,
        # 兼容旧 key（值改成 U；旧消费方 weekly_sync 会改用新 key）
        'obj_max_drawdown_pct': obj_max_drawdown,
        # 周窗口信息
        'week_label': week_label,
        'window_start': lo,
        'window_end': hi,
        'cum_net_profit': cs['net_usd'],
        'cum_trade_count': cs['n'],
        'cum_win_rate': cs['win_rate_pct'],
        'hist_net_profit': hs['net_usd'],
        'hist_trade_count': hs['n'],
        'hist_win_rate': hs['win_rate_pct'],
        'issues': issues
    }


def optimize_training(analysis_result):
    """在训练环境优化策略参数

    2026-10-17 借鉴 HyperView 5 objective 框架：
      每条建议显式标注"目标影响"，让你评估 trade-off
      而不是只列"建议参数"
    """
    print("\n" + "=" * 60)
    print("2. 训练环境优化（HyperView 5 objective 框架）")
    print("=" * 60)

    if not analysis_result:
        print("✗ 无分析结果，跳过优化")
        return

    issues = analysis_result.get('issues', [])
    if not issues:
        print("✓ 未发现问题，无需优化")
        return

    # 加载当前训练配置
    if TRAINING_CONFIG.exists():
        print(f"\n当前训练配置: {TRAINING_CONFIG}")
        with open(TRAINING_CONFIG, 'r', encoding='utf-8') as f:
            print(f.read())
    else:
        print("⚠ 训练配置文件不存在")

    # ★ 2026-11-22：删除原来的**硬编码模板建议**（issue type → 参数值映射）。
    #   那些建议（sl_pct 0.4%→0.1% 保本 / tp2_pct 2.9%→2.5% / PAPER MODE…）
    #   与本周账本事实无关，也没有回测数字支撑 —— 按 liusir 2026-10-13 拍板
    #   「策略改动落地前要回测数据，没数字不下结论」，它们**不该**出现在周报里。
    #   实测教训：把 SL 从 0.4% 收窄到 0.1% 在一个「每笔毛收益 -0.21U、
    #   手续费 4.85U/笔」的策略上只会加速亏损，与真实病因（手续费拖累 +
    #   出场过早）完全相反。
    #   现在的建议一律由 data_backed_recommendations() 从**本周账本**推出。

    # 5 objective 摘要
    print(f"\n=== 本周 5 Objective 现状 ===")
    print(f"  #1 net_profit:    {analysis_result.get('obj_net_profit', 0):+.2f}U")
    print(f"  #2 profit_factor: {analysis_result.get('obj_profit_factor', 0):.2f}")
    print(f"  #3 win_rate:      {analysis_result.get('win_rate', 0):.1f}%")
    print(f"  #4 max_drawdown:  {analysis_result.get('obj_max_drawdown_usd', 0):.2f}U (周内回撤)")
    print(f"  #5 trade_count:   {analysis_result.get('settled_trades', 0)} 笔")

    # === 数据驱动的建议（2026-11-22 加）=============================
    # 纪律：liusir 2026-10-13 拍板「策略改动落地前要回测数据，没数字不下结论」。
    # 原来的建议是**硬编码模板**（sl_pct 0.4%→0.1% / tp2_pct 2.9%→2.5%），
    # 与本周数据无关 → 一律改成「带账本数字 + 明确回测缺口」的形式。
    recs = data_backed_recommendations(analysis_result)
    if recs:
        print(f"\n=== 数据驱动的建议（{len(recs)} 项）===")
        for i, r in enumerate(recs, 1):
            print(f"\n  {i}. {r['title']}")
            print(f"     证据: {r['evidence']}")
            print(f"     建议: {r['action']}")
            print(f"     前置: {r['precondition']}")

    return recs


# ------------------------------------------------------------------ 数据驱动建议
def data_backed_recommendations(analysis_result: dict) -> list:
    """从**本周账本**推出建议，每条都带可复算的数字。

    口径全部走 weekly_scope / weekly_diagnostics（与看板、tracker 同源），
    不自建统计。**不给没有回测支撑的参数值** —— 只给「该改哪一处 + 为什么 +
    需要先跑什么验证」。

    ★ 2026-11-29 加**双样本一致性检查**（skill「★ 双样本一致性检查」节）：
      每条建议同时在生产 + 训练两个环境跑同一套诊断，方向相反 → 标冲突、
      不可上线；方向一致 → 在证据里显式写出训练侧数字。
      「训练环境生成优化建议」不能只读生产账本 —— 训练账本才是同源可回放样本。
    """
    recs: list = []
    try:
        from weekly_scope import (iso_week_window, trusted_records,
                                  PROD_JOURNAL, TRAIN_JOURNAL)
        from weekly_diagnostics import diagnose
    except Exception as e:      # pragma: no cover
        print(f"⚠ 数据驱动建议不可用: {e}")
        return recs

    lo, hi, _ = iso_week_window()
    week = trusted_records(PROD_JOURNAL, window=(lo, hi))
    d = diagnose(week)
    fd = d["fee_drag"]
    paths = d["paths"]
    ep = d["ema_precondition"]
    el = d["ema_latency"]
    tp1 = d["tp1"]

    # ── 训练环境同源样本（双样本一致性检查用）──────────────────────────
    try:
        tw = trusted_records(TRAIN_JOURNAL, window=(lo, hi))
        td = diagnose(tw) if tw else None
    except Exception as e:      # pragma: no cover
        print(f"⚠ 训练侧诊断不可用: {e}")
        td = None

    def _net_of(t: dict) -> float:
        """单笔净值（真实成交价口径优先）—— 与 issues 路径同一口径。"""
        v = t.get("net_usd_fill_basis")
        if v is None:
            v = t.get("net_usd") or 0
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def _cross(path_name: str) -> tuple[str, bool | None]:
        """返回（训练侧证据文字, 方向是否一致）。

        方向一致 = 生产与训练在同一出场路径上的「每笔毛收益」符号相同。
        返回 None 表示训练侧无该路径样本 → 无法做一致性判断（不判冲突）。
        """
        if not td:
            return "", None
        tp = td["paths"].get(path_name)
        if not tp or tp["n"] < 3:
            return "", None
        pp = paths.get(path_name)
        if not pp or pp["n"] < 3:
            return "", None
        same = (pp["avg_gross_usd"] >= 0) == (tp["avg_gross_usd"] >= 0)
        txt = (f"训练环境同路径 {tp['n']} 笔、每笔毛 {tp['avg_gross_usd']:+.2f}U"
               f"（生产 {pp['avg_gross_usd']:+.2f}U）→ "
               + ("两环境同向" if same else "★ 两环境方向相反"))
        return txt, same

    # ── 建议 1：出场机制（本周最大的可优化项）─────────────────────────
    ema = paths.get("EMA 预警")
    if ema and ema["n"] >= 3:
        gross_all = fd["gross_usd"]
        # ★ TP1 命中样本为 0 时**不能**显示「每笔毛 +0.00U / 持仓中位 Noneh」——
        #   那是「无样本 ≠ 0 结果」的经典误读（skill 明令：0 笔显「—」不显 0）。
        t1 = tp1["tp1_hit"]
        if t1["n"] >= 1:
            tp1_cmp = (f"而 TP1 命中路径 {t1['n']} 笔、每笔毛 {t1['avg_gross_usd']:+.2f}U、"
                       f"持仓中位 {t1['hold_median_h']}h")
        else:
            tp1_cmp = "而本周 TP1 命中路径 **0 笔**（无样本，不能引用其历史均值）"
        ema_x, ema_same = _cross("EMA 预警")
        ema_conflict = (ema_same is False)
        # ★ 2026-12-20 修：原来写死「每笔毛 {X}U **覆盖不了**手续费」。
        #   那是硬编码断言 —— 12-20 实测本周每笔毛 +6.33U > 手续费 4.85U
        #   （fee_drag.gross_above_fee=True，全样本净 +41.41U 为正），
        #   报告却说「覆盖不了」= 与同屏的净盈亏自相矛盾，方向指错。
        #   ★ display-integrity 通则：影响面/结论必须**当场从数据算**。
        #   改成按 gross_above_fee 分支出两种说法；并把「真正的问题」点明：
        #   全样本越过手续费线，但**分组后**EMA 预警路径每笔毛低于手续费线。
        _fee_cover = (
            f"每笔毛 {fd['avg_gross_usd']:+.2f}U 已越过 {fd['fee_per_trade']}U 手续费线"
            if fd.get("gross_above_fee") else
            f"每笔毛 {fd['avg_gross_usd']:+.2f}U 覆盖不了 {fd['fee_per_trade']}U 手续费"
        )
        _ema_fee = (
            f"，但**分组后** EMA 预警路径每笔毛 {ema['avg_gross_usd']:+.2f}U "
            f"仍低于 {fd['fee_per_trade']}U 手续费线"
            if ema["avg_gross_usd"] < fd["fee_per_trade"] else
            f"，且 EMA 预警路径每笔毛 {ema['avg_gross_usd']:+.2f}U 也越过手续费线"
        )
        recs.append({
            "title": "出场机制：EMA 预警退化成「首个盈利 tick 就减 70%」",
            "evidence": (
                f"本周 EMA 预警路径 {ema['n']} 笔，毛 {ema['gross_usd']:+.2f}U、"
                f"每笔毛 {ema['avg_gross_usd']:+.2f}U，持仓中位 {ema['hold_median_h']}h；"
                f"{tp1_cmp}。"
                f"全样本毛 {gross_all:+.2f}U vs 手续费 {fd['fees_usd']:.2f}U"
                f"（{fd['n']} 笔 × {fd['fee_per_trade']}U）→ "
                f"{_fee_cover}{_ema_fee}。"
                f"预警延迟中位 {el['latency_median_s']}s、触发时浮盈中位 {el['profit_pts_median']} 点。"
                + (f"{ema_x}。" if ema_x else "")
            ),
            "action": (("★ 两环境方向相反 → 本条不可上线，标「等真实数据」，生产与训练配置都不动。"
                       if ema_conflict else
                       "先验证「预警减仓比例/触发门槛」这一个变量，别同时动 SL/TP："
                       "跑 EMA 预警参数回测（70% → 不减 / 30% / 50%）看每笔毛收益是否越过 4.85U 手续费线")),
            "precondition": ("必须先跑回测 + 保真度自检（回放 A 档与账本一致率 ≥70%、中位误差 ≤2U）"
                             + ("；且两环境方向必须一致" if ema_same else "")),
            "objective_impact": "净盈亏↑ + 盈亏比↑（每笔毛越过手续费线才谈得上正收益）",
            "risk": "减仓比例放宽 → 回撤↑；不设门槛 → 仍会被手续费吃掉",
        })

    # ── 建议 2：guard 主动防御 ───────────────────────────────────────
    g = paths.get("guard 主动防御")
    if g and g["n"] >= 3:
        g_x, g_same = _cross("guard 主动防御")
        g_conflict = (g_same is False)
        # ★ 2026-12-20 修：标题写死「本周每笔必亏，占亏损大头」。
        #   12-13 那次只修了 **issues** 路径的 impact 文案，**建议标题**漏了
        #   —— 同一类硬编码断言在另一个出口还活着（12-20 实测本周 guard 2 笔
        #   占亏损 29%，并非「大头」；n<3 时这条建议不触发，属于潜伏缺陷）。
        #   ★ 通则：修硬编码断言要 grep **所有**出口（issue/detail/title/
        #   action/evidence），修一处不算修完。
        #   标题改为**当场算**：笔数 / 胜数 / 实际占本周亏损百分比。
        _g_loss_total = sum(v for v in (_net_of(t) for t in week) if v < 0)
        _g_share = (abs(g["net_usd"] / _g_loss_total * 100)
                    if _g_loss_total < 0 else None)
        _g_win = sum(1 for t in week
                     if t.get("guard_partial_done") and _net_of(t) > 0)
        _g_title = (f"guard 主动防御：本周 {g['n']} 笔、胜 {_g_win} 笔"
                    + (f"，占本周亏损 {_g_share:.0f}%" if _g_share is not None
                       else "（本周无亏损单，无占比）"))
        recs.append({
            "title": _g_title,
            "evidence": (
                f"guard 路径 {g['n']} 笔，毛 {g['gross_usd']:+.2f}U、"
                f"每笔毛 {g['avg_gross_usd']:+.2f}U，持仓中位 {g['hold_median_h']}h。"
                f"已知机制（btc-position-ops/references/2026-11-16-guard-path-always-loses.md）："
                f"guard 触发时价格已在成本下方，代码却推保本 → 下一 tick 必被打掉。"
                + (f"{g_x}。" if g_x else "")
            ),
            "action": (("★ 两环境方向相反 → 本条不可上线，标「等真实数据」，生产与训练配置都不动。"
                       if g_conflict else
                       "不改参数，先跑「guard 只锁亏、不推 active_sl」的 1m 反事实，"
                       "同时对比生产/训练两个环境的方向是否一致")),
            "precondition": ("★ 反事实两环境方向相反时按矛盾纪律不下结论，标「等真实数据」；"
                             "生产与训练必须同向才推进"),
            "objective_impact": "净盈亏↑ + 回撤↓",
            "risk": "不推保本 → 剩余 2/3 继续浮亏，单笔亏损可能更大",
        })

    # ── 建议 3：TP1 未命中路径（直出 SL/TP）───────────────────────────
    other = paths.get("其他（直出 SL/TP）")
    if other and other["n"] >= 3:
        o_x, o_same = _cross("其他（直出 SL/TP）")
        o_conflict = (o_same is False)
        recs.append({
            "title": "直出 SL/TP 的单：负毛且耗时最长，是纯亏损来源",
            "evidence": (
                f"该路径 {other['n']} 笔，毛 {other['gross_usd']:+.2f}U、"
                f"每笔毛 {other['avg_gross_usd']:+.2f}U，持仓中位 {other['hold_median_h']}h"
                f"（唯一正毛路径 TP1 命中为 {tp1['tp1_hit']['avg_gross_usd']:+.2f}U/笔、"
                f"中位 {tp1['tp1_hit']['hold_median_h']}h）"
                + (f"{o_x}。" if o_x else "")
            ),
            "action": (("★ 两环境方向相反 → 本条不可上线，标「等真实数据」，生产与训练配置都不动。"
                       if o_conflict else
                       "查这些单的入场质量：是否在 EMA 跌破前提已成立时进场"
                       "（本周前提成立率 " + f"{(ep['pct'] if ep['pct'] is not None else 0):.0f}%"
                       "），考虑在准入侧加「进场时已跌破 EMA」的过滤")),
            "precondition": "需要按「入场时 EMA 状态」分档统计（进/不进的样本各多少、毛收益差多少）再定阈值",
            "objective_impact": "净盈亏↑ + 胜率↑（减少负毛单）",
            "risk": "过滤过紧 → 样本变少、错过区间反弹",
        })

    # ── 建议 4：手续费门槛（可立即做的检查）──────────────────────────
    if fd["n"] >= 5:
        # ★ 2026-12-20 修：标题写死「每笔毛收益**必须**越过 4.85U 才值得开仓」。
        #   12-20 实测本周全样本每笔毛 +6.33U **已越过** 4.85U 手续费线
        #   （净 +41.41U 为正）—— 标题却说「必须越过」，跟同屏证据自相矛盾，
        #   且把「全样本已过关」误报成「还没过关」。
        #   真正的问题是**分组后**：EMA 预警路径每笔毛 +3.67U 仍低于手续费线。
        #   标题改为按 gross_above_fee 分支，只陈述**成立的条件**不写死结论。
        _fee_title = (
            f"手续费门槛：全样本每笔毛 {fd['avg_gross_usd']:+.2f}U 已越过 "
            f"{fd['fee_per_trade']}U 线，但**分组后**仍有过不了的路径"
            if fd.get("gross_above_fee") else
            f"手续费门槛：每笔毛收益必须越过 {fd['fee_per_trade']}U 才值得开仓"
        )
        recs.append({
            "title": _fee_title,
            "evidence": (
                f"本周 {fd['n']} 笔，毛 {fd['gross_usd']:+.2f}U，手续费 {fd['fees_usd']:.2f}U，"
                f"净 {fd['net_usd']:+.2f}U；每笔毛 {fd['avg_gross_usd']:+.2f}U vs "
                f"手续费 {fd['fee_per_trade']}U/笔。"
                + (f"EMA 预警路径 {ema['n']} 笔、每笔毛 {ema['avg_gross_usd']:+.2f}U"
                   f"（{'低于' if ema['avg_gross_usd'] < fd['fee_per_trade'] else '越过'}"
                   f" {fd['fee_per_trade']}U 线）—— "
                   f"{'这条路径本身覆盖不了手续费' if ema['avg_gross_usd'] < fd['fee_per_trade'] else '这条路径已覆盖手续费'}；"
                   if ema and ema["n"] >= 3 else "")
                + (f"EMA 预警前提在进场时已成立 {ep['established']}/{ep['checkable']}"
                   f"（{ep['pct']}%）—— 预警前提先天成立，它拦不住接飞刀的单。"
                   if ep["pct"] is not None else "")
            ),
            "action": ("把「每笔毛收益 > 手续费」作为准入门槛的候选指标做统计："
                       "按入场时 EMA 状态 / 持仓时长分档，看哪一档的每笔毛收益稳定越过 4.85U"),
            "precondition": "分档样本 ≥30 笔才下结论（skill 硬性门 1）",
            "objective_impact": "净盈亏↑（直接对冲手续费拖累）",
            "risk": "门槛过严 → 交易频次骤降，样本不足以验证",
        })

    return recs


def sync_to_production():
    """将训练版本同步到生产环境"""
    print("\n" + "=" * 60)
    print("3. 同步训练版本到生产")
    print("=" * 60)

    # 备份当前生产版本
    backup_dir = Path(f'/root/.hermes/backups/btc-strategy-{datetime.now().strftime("%Y%m%d-%H%M%S")}')
    backup_dir.mkdir(parents=True, exist_ok=True)

    print(f"备份目录: {backup_dir}")

    # 备份关键文件
    files_to_backup = [
        'scripts/scan.py',
        'scripts/watch.py',
        'scripts/watch/jump.py',
        'scripts/watch/volume.py',
        'scripts/watch/rsi.py',
        'scripts/position_tracker.py',
    ]

    for f in files_to_backup:
        src = PRODUCTION_SKILL_DIR / f
        if src.exists():
            dst = backup_dir / f
            dst.parent.mkdir(parents=True, exist_ok=True)
            import shutil
            shutil.copy2(src, dst)
            print(f"  ✓ 备份 {f}")

    # ★ 2026-11-22 重写同步步骤：原来这里是纯 stub（打印「待实现：自动同步机制」，
    #   status 永远返回 pending_implementation）。
    #   关键架构事实（实测 systemd unit）：**生产与训练跑同一份代码** ——
    #     btc-watch.service          WorkingDirectory=/root/skills/btc-gate-intraday-strategy/scripts
    #     btc-watch-training.service WorkingDirectory=/root/skills/btc-gate-intraday-strategy/scripts
    #   两者只有环境变量不同（TRAINING_MODE=1 / TRAINING_DATA_DIR / TRAINING_JOURNAL /
    #   BTC_DATA_DIR）。
    #   ⇒「同步训练版本到生产」在当前架构下**不是拷文件**（拷了也是同一份），
    #     而是「把训练里验证过的某个行为开关打开到生产」。
    #   所以同步步骤 = 备份 + 列出真实候选 + **用账本数据评估每个候选**，
    #   数据不支持就明确标「不下结论」，绝不盲开。
    print(f"\n同步面评估（生产与训练共用同一份代码 → 同步面 = 行为开关，不是文件）:")
    detail_lines = []
    candidates = _eval_sync_candidates()
    for c in candidates:
        print(f"  · {c['name']}")
        print(f"      {c['verdict']}")
        detail_lines.append(f"· {c['name']}：{c['verdict']}")

    if not candidates:
        detail_lines.append("· 无待评估的同步候选")
        print("  · 无待评估的同步候选")

    status = 'evaluated_no_change' if candidates else 'no_candidates'
    detail = ("\n同步评估结果（未改动任何生产配置）:\n" + "\n".join(detail_lines)
              if detail_lines else "")

    return {
        'backup_dir': str(backup_dir),
        'status': status,
        'detail': detail,
        'candidates': candidates,
    }


def _eval_sync_candidates() -> list:
    """评估「训练 → 生产」的待同步候选（只读，不改任何配置）。

    当前唯一候选：同向冷却改按「最近一次同方向 fill（不论死活）」计
    （config._cooldown_counts_closed_fills，生产需设 BTC_COOLDOWN_INCLUDE_CLOSED=1）。
    评估器：`scripts/sync_candidate_eval.py`（用生产自己的 should_skip_new_signal 口径）。
    """
    try:
        from sync_candidate_eval import evaluate
        from weekly_scope import trusted_records, PROD_JOURNAL, TRAIN_JOURNAL
    except Exception as e:      # pragma: no cover
        print(f"  ⚠ 候选评估不可用: {e}")
        return []

    name = "同向冷却改按「最近一次同方向 fill」计（生产开 BTC_COOLDOWN_INCLUDE_CLOSED=1）"
    try:
        p = evaluate(trusted_records(PROD_JOURNAL), "生产")
        t = evaluate(trusted_records(TRAIN_JOURNAL), "训练")
    except Exception as e:      # pragma: no cover
        print(f"  ⚠ 候选评估异常: {e}")
        return []

    pn, tn = p["n_blocked"], t["n_blocked"]
    if pn < 5 or tn < 5:
        verdict = (f"不下结论（生产挡掉样本 {pn} 笔 / 训练 {tn} 笔，至少一边 <5）→ "
                   f"按样本量纪律标「等真实数据」，生产配置不动")
    elif (p["blocked_net_usd"] > 0) != (t["blocked_net_usd"] > 0):
        verdict = (f"不下结论（生产挡掉的单净 {p['blocked_net_usd']:+.2f}U、"
                   f"训练 {t['blocked_net_usd']:+.2f}U，两环境方向相反）→ "
                   f"按矛盾纪律标「等真实数据」，生产配置不动")
    elif p["blocked_net_usd"] > 0:
        verdict = (f"★ 反对同步：生产环境该冷却会挡掉 {pn} 笔，合计净 "
                   f"{p['blocked_net_usd']:+.2f}U（胜率 {p['blocked_win_rate_pct']}%）"
                   f"→ 开启会少赚，生产配置不动")
    else:
        verdict = (f"两环境方向一致（生产挡掉的单净 {p['blocked_net_usd']:+.2f}U），"
                   f"可提请 liusir 拍板后同步")

    return [{"name": name, "verdict": verdict,
             "prod_blocked": pn, "prod_net": p["blocked_net_usd"],
             "train_blocked": tn, "train_net": t["blocked_net_usd"]}]


def run_full_loop():
    """执行完整正反馈闭环"""
    print("🚀 BTC 策略正反馈闭环系统")
    print(f"执行时间: {datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')}")
    print()

    # 1. 分析生产问题
    analysis = analyze_production()

    # 2. 训练环境优化
    recommendations = optimize_training(analysis)

    # 3. 同步到生产
    sync_result = sync_to_production()

    # 总结
    print("\n" + "=" * 60)
    print("闭环执行总结")
    print("=" * 60)
    print(f"\n生产分析: 发现 {len(analysis.get('issues', []))} 个问题")
    print(f"训练优化: 生成 {len(recommendations or [])} 条建议")
    print(f"生产同步: {sync_result.get('status', 'unknown')}")

    print("\n下一步:")
    print("  1. 审核优化建议，决定是否采纳")
    print("  2. 执行回测验证（待实现自动化）")
    print("  3. 等待周日 cron 自动同步到生产")
    print("  4. 监控生产表现，收集数据")
    print("  5. 下周重复闭环")


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print("用法: python3 feedback_loop.py [analyze|optimize|sync|full]")
        sys.exit(1)

    cmd = sys.argv[1]
    if cmd == 'analyze':
        analyze_production()
    elif cmd == 'optimize':
        result = analyze_production()
        optimize_training(result)
    elif cmd == 'sync':
        sync_to_production()
    elif cmd == 'full':
        run_full_loop()
    else:
        print(f"未知命令: {cmd}")
        sys.exit(1)

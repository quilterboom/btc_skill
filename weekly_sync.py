#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
周日 22:00 自动执行 BTC 策略正反馈闭环

功能：
  1. 分析本周生产 journal
  2. 生成优化建议
  3. 同步训练版本到生产
  4. 发送 Telegram 通知给 liusir

由 cron job 每周日 22:00 调用
"""

import sys
import os
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 添加路径
sys.path.insert(0, '/root/skills/btc-gate-intraday-strategy/scripts')
sys.path.insert(0, '/root/skills/btc-gate-intraday-strategy')

# 导入主模块
from feedback_loop import (
    analyze_production,
    optimize_training,
    sync_to_production,
    JOURNAL_FILE,
    TZ
)

# 5 objective + Edge Score 趋势追踪（2026-10-17 借鉴 HyperView）
try:
    from weekly_metrics_tracker import record_weekly_metrics, load_history, format_trend_report
    METRICS_TRACKER_AVAILABLE = True
except ImportError:
    METRICS_TRACKER_AVAILABLE = False

# Telegram Bot API
# ★ 2026-11-22 修：原来只读环境变量 TELEGRAM_BOT_TOKEN，而这个变量**从来没设置过**
#   → 每周日 cron 都走「⚠ TELEGRAM_BOT_TOKEN 未设置，跳过通知」分支，
#   周报**一次都没发出去过**（/root/data/tg_audit.log 里 0 条「周报」记录）。
#   真正的 token 在 telegram.py 的 canonical 读取路径里：
#     /root/.hermes/secrets/btc_tg.json  →  {token, chat_id}
#   改用 telegram.load_token()/load_chat()（单一来源 + 自带 dry-run 闸门 + 审计留痕）。
try:
    sys.path.insert(0, '/root/skills/btc-gate-intraday-strategy/scripts')
    from telegram import load_token as _tg_load_token, load_chat as _tg_load_chat
    TELEGRAM_BOT_TOKEN = _tg_load_token() or ''
    TELEGRAM_CHAT_ID = _tg_load_chat() or '7097652385'
    _TG_CANONICAL = True
except Exception as _e:      # pragma: no cover
    TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
    TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', '7097652385')
    _TG_CANONICAL = False
    print(f"⚠ telegram.py 不可用（{_e}），退回环境变量")


def _sent_marker_path() -> Path:
    """周报发送标记文件（跨进程持久化）。"""
    return Path('/root/data/weekly_report_sent.json')


def _already_sent(week_label: str) -> bool:
    """本 ISO 周是否已经发过周报（**跨进程**判重）。

    ★ 为什么需要这层（2026-11-29 修）：
      `telegram.push_once` 的幂等表 `_IDEMPOTENT_SEEN` 是**模块级 dict**，
      只在**当前进程内**有效 —— 每次 `python3 weekly_sync.py` 都是新进程，
      幂等表是空的 → 同一天重跑 cron 会**重复推送**周报。
      「幂等 key = ISO 周标签 → 重跑不刷屏」这句注释当时是假的。
      修法：发送成功后把 week_label 写进标记文件，重跑时先查文件。
    """
    try:
        p = _sent_marker_path()
        if not p.exists():
            return False
        data = json.loads(p.read_text(encoding='utf-8'))
        return bool(data.get(week_label))
    except Exception:
        return False


def _mark_sent(week_label: str) -> None:
    """记录本周周报已发送（原子写）。"""
    try:
        p = _sent_marker_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding='utf-8'))
            except Exception:
                data = {}
        data[week_label] = datetime.now(TZ).isoformat()
        # 只保留最近 12 周，避免文件无限增长
        if len(data) > 12:
            keep = sorted(data.items())[-12:]
            data = dict(keep)
        tmp = p.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
        tmp.replace(p)
    except Exception as e:
        print(f"⚠ 写发送标记失败（不影响本次发送）: {e}")


def send_telegram(message: str, week_label: str = ''):
    """发送 Telegram 消息。

    ★ 2026-11-22：改用 canonical 发送路径（telegram.push）——
      · 自动读 secrets 里的 token/chat_id（不再依赖不存在的环境变量）
      · 自带 dry-run 闸门（BTCTG_DRYRUN=1 → 不真发，测试安全）
      · 自带审计留痕（/root/data/tg_audit.log）
      · 自带限流 + 幂等去重（push_once 用 week_label 做 key）
    ★ 2026-11-29：加**跨进程**判重（见 _already_sent）——
      push_once 的幂等表是进程内 dict，重跑 cron 会重复推送。
    """
    if not TELEGRAM_BOT_TOKEN:
        print(f"⚠ Telegram token 不可用，跳过通知")
        print(f"消息内容:\n{message}")
        return False

    # 跨进程判重：本周已发过就不再发（dry-run 不写标记）
    if _already_sent(week_label):
        print(f"✗ 本周（{week_label}）周报已发送过，跳过重复推送")
        return False

    import urllib.request
    import urllib.parse

    # 幂等 key = ISO 周标签 → 同一天重跑 weekly_sync 不会重复推送
    key = f"weekly_report:{week_label or 'unknown'}"
    if _TG_CANONICAL:
        try:
            from telegram import push_once
            ok = push_once(key, _markdown_to_html(message))
            print(f"{'✓' if ok else '✗'} Telegram 通知{'已发送' if ok else '未发送（去重/限流/dry-run）'}")
            if ok:
                _mark_sent(week_label)
            return bool(ok)
        except Exception as e:
            print(f"⚠ canonical 发送失败（{e}），退回直连")

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = {
        'chat_id': TELEGRAM_CHAT_ID,
        'text': message,
        'parse_mode': 'Markdown'
    }

    try:
        req = urllib.request.Request(
            url,
            data=urllib.parse.urlencode(data).encode(),
            headers={'Content-Type': 'application/x-www-form-urlencoded'}
        )
        resp = urllib.request.urlopen(req, timeout=10)
        result = json.loads(resp.read())
        if result.get('ok'):
            print(f"✓ Telegram 通知已发送")
            _mark_sent(week_label)
            return True
        print(f"✗ Telegram 发送失败: {result}")
    except Exception as e:
        print(f"✗ Telegram 发送异常: {e}")
    return False


def _markdown_to_html(md: str) -> str:
    """把周报的 Markdown 转成 Telegram 合法 HTML。

    ★ 为什么需要：telegram.push() 用 parse_mode=HTML，且**保留** <b>/<code>/<pre>
      等合法标签。直接把带 `*粗体*` 和 ```代码块``` 的 Markdown 发过去会：
      ① `*` 被当裸文本显示 ② 反引号不渲染 ③ 未转义的 `<`/`&` 让 TG 报 400。
    这里只做周报实际用到的子集：*粗体* / `行内码` / ```代码块``` / 标题。
    """
    import re
    out = []
    in_block = False
    for line in md.split('\n'):
        if line.strip().startswith('```'):
            out.append('</pre>' if in_block else '<pre>')
            in_block = not in_block
            continue
        if in_block:
            out.append(line)
            continue
        # 行内代码 → <code>
        line = re.sub(r'`([^`]+)`', r'<code>\1</code>', line)
        # *粗体* → <b>（非贪心，避免跨行）
        line = re.sub(r'\*([^*\n]+)\*', r'<b>\1</b>', line)
        out.append(line)
    if in_block:
        out.append('</pre>')
    html = '\n'.join(out)
    # 裸 < > & 转义（telegram._escape_html 会保留合法标签，这里先转义非标签的）
    html = re.sub(r'&(?!(?:amp|lt|gt|quot);)', '&amp;', html)
    html = re.sub(r'<(?![/a-zA-Z])', '&lt;', html)
    return html


def generate_weekly_report(analysis, recommendations, sync_result):
    """生成周报

    ★ 2026-11-22 口径收敛：报告标题与正文都明确「本周」= ISO 周窗口
      （分析层已改成读周窗口，见 feedback_loop.analyze_production）。
      累计值单列一行，不与周值混。
    """
    now = datetime.now(TZ)

    # 统计本周数据
    total_trades = analysis.get('total_trades', 0)
    win_rate = analysis.get('win_rate', 0)
    total_net = analysis.get('total_net', 0)
    issues = analysis.get('issues', [])
    week_label = analysis.get('week_label', '')

    # 生成 Markdown 格式
    # 2026-10-17 借鉴 HyperView 5 objective + Edge Score
    report = f"""📊 *BTC 策略周报* ({now.strftime('%Y-%m-%d')}) · 周 {week_label}

*本周表现（{week_label}：周一 00:00 CST 起，按真实出场日归属）:*
• 已结算可信笔数: {analysis.get('settled_trades', 0)}
• 胜率: {win_rate:.1f}%
• 净盈亏: {total_net:+.2f}U
• 备查（当前代累计）: {analysis.get('cum_net_profit', 0):+.2f}U / {analysis.get('cum_trade_count', 0)} 笔 / 胜率 {analysis.get('cum_win_rate', 0)}%
• 备查（全部历史累计，同看板总计卡）: {analysis.get('hist_net_profit', 0):+.2f}U / {analysis.get('hist_trade_count', 0)} 笔 / 胜率 {analysis.get('hist_win_rate', 0)}%

*五维指标（本周）:*
• 净盈亏:     {analysis.get('obj_net_profit', 0):+.2f}U
• 盈亏比:     {analysis.get('obj_profit_factor', 0):.2f}  (盈亏比 3.0 满分)
• 胜率:       {win_rate:.1f}%  (胜率 60% 满分)
• 最大回撤:   {analysis.get('obj_max_drawdown_usd', 0):.2f}U  (周内回撤)
• 交易笔数:   {analysis.get('settled_trades', 0)} 笔
"""

    # 边缘分（★ 与五维指标用同一批本周记录 → 不再出现两个胜率并存）
    try:
        from edge_score import compute_edge_score
        from weekly_scope import iso_week_window, trusted_records, PROD_JOURNAL
        lo, hi, _ = iso_week_window()
        _trades = trusted_records(PROD_JOURNAL, window=(lo, hi))
        _es = compute_edge_score(_trades)
        if _es:
            # ★ 2026-12-13 修：回撤印 U 而不是百分比。
            #   原印 `_es.raw['max_drawdown_pct']*100` = 100.0% —— 那是**打分用的**
            #   百分比（分母=max(peak, max_dd)，封顶 100%），不是「账户亏了 100%」。
            #   12-13 实测：peak=34.52U / max_dd=75.38U → pct=min(75.38/75.38,1)=100%。
            #   于是同一张周报里出现两个回撤：五维区写「75.38U」，边缘分区写「100.0%」——
            #   违反「同屏两个数先查口径」纪律，且「100%」会被读成「亏光了」。
            #   edge_score.py 自己的注释就写了：「人类可读的回撤绝对值看 max_drawdown_usd（U），
            #   百分比只用于打分」。这里跟它对齐。
            report += f"""
*边缘分 v2（本周）:*
• 总分: *{_es.total:.2f}* / 100 (样本 {_es.n_trades})
• 胜率: {_es.raw['win_rate']*100:.1f}%  盈亏比: {_es.raw['profit_factor']:.2f}  赢/亏: {_es.raw['avg_win_loss']:.2f}:1
• 回撤: {_es.raw['max_drawdown_usd']:.2f}U（周内）  修复: {_es.raw['recovery_factor']:.2f}  一致性: {_es.raw['consistency_pct']*100:.1f}%
"""
    except Exception:
        pass

    report += "\n*发现的问题:*\n"

    if issues:
        for i, issue in enumerate(issues, 1):
            impact = issue.get('objective_impact', '')
            report += f"{i}. *{issue['type']}*\n   {issue['detail']}"
            if impact:
                report += f"\n   影响: {impact}"
            report += "\n"
    else:
        report += "无重大问题 ✓\n"

    report += f"""
*优化建议（数据驱动 · 来自本周账本）:*
"""

    if recommendations:
        for i, rec in enumerate(recommendations[:3], 1):  # 只显示前 3 条
            report += f"{i}. *{rec.get('title', '')}*\n"
            if rec.get('evidence'):
                report += f"   证据: {rec['evidence']}\n"
            if rec.get('action'):
                report += f"   建议: {rec['action']}\n"
            if rec.get('precondition'):
                report += f"   前置: {rec['precondition']}\n"
            if rec.get('objective_impact'):
                report += f"   目标影响: {rec['objective_impact']}\n"
            if rec.get('risk'):
                report += f"   风险: {rec['risk']}\n"
    else:
        report += "本周无调整建议\n"

    report += f"""
*同步状态:*
备份位置: `{Path(sync_result.get('backup_dir', '')).name}`
状态: {sync_result.get('status', 'unknown')}
{sync_result.get('detail', '')}

*下一步:*
• 周一开盘后监控新参数表现
• 收集下周数据
"""

    return report


def run_weekly_sync():
    """执行每周同步"""
    print("=" * 60)
    print(f"BTC 策略周度同步 - {datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    # 1. 分析生产问题
    print("\n[1/3] 分析生产环境...")
    analysis = analyze_production()

    # 2. 生成优化建议
    print("\n[2/3] 生成优化建议...")
    recommendations = optimize_training(analysis)

    # 3. 同步到生产
    print("\n[3/3] 同步训练版本到生产...")
    sync_result = sync_to_production()

    # 4. 生成周报
    report = generate_weekly_report(analysis, recommendations or [], sync_result)

    # 5. 记录本周 5 objective + Edge Score 到历史文件（2026-10-17 新增）
    if METRICS_TRACKER_AVAILABLE:
        try:
            metrics = record_weekly_metrics()
            history = load_history()
            report += f"\n\n*本周记录:*\n• 五维指标 + 边缘分已存到历史 (week {metrics['week_label']})\n• 当前累计 {len(history)} 周历史"
            if len(history) >= 2:
                report += f"\n\n*趋势 (周环比):*\n```\n{format_trend_report(history)}\n```"
        except Exception as e:
            print(f"⚠ metrics tracker 失败: {e}")

    # 6. 发送通知
    print("\n" + "=" * 60)
    print("执行完成，发送通知...")
    print("=" * 60)
    print(report)

    send_telegram(report, week_label=analysis.get('week_label', ''))

    print("\n✓ 周度同步完成")


if __name__ == '__main__':
    run_weekly_sync()

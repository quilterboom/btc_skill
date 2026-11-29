#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
btc_period_review.py — 这段时间交易的复盘 + 策略优化诊断（2026-11-21）

用法：
    cd /root/skills/btc-gate-intraday-strategy/scripts
    /root/.hermes/hermes-agent/venv/bin/python3 btc_period_review.py [--json OUT.json]

口径（全部走现成权威模块，不自建）：
    可信记录 = strategy_truth.truth_records()（剔测试id/幽灵成交/出场重写/双胞胎）
    净值     = cost_basis_view.effective_net()（fill_basis 优先，账面兜底）
    跨环境事件去重键 = (fill_ts, side)

只读：不写 /root/data 下任何文件，不重启服务。
"""
from __future__ import annotations
import argparse, bisect, collections, json, statistics as S, sys
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
sys.path.insert(0, str(ROOT / "web"))
sys.path.insert(0, str(ROOT / "scripts"))

import strategy_truth as st            # noqa: E402
from cost_basis_view import effective_net  # noqa: E402

PROD = Path("/root/data/journal.jsonl")
TRAIN = Path("/root/data/training/journal.jsonl")
KLINES = Path("/root/data/BTC_USDT_klines.json")
FEE = 4.85


# ---------------------------------------------------------------- 数据加载
def load_klines():
    K = json.loads(KLINES.read_text())
    out = {}
    for tf in ("1m", "5m", "15m", "1h", "4h", "1d"):
        node = K["BTC_USDT"].get(tf)
        if not node:
            continue
        bars = node["bars"]
        out[tf] = (bars, [b[0] for b in bars])
    return out


def ema(vals, period):
    """★ 索引安全的 EMA。历史坑：原来用 out.append 导致索引错位（长度 len+1），
    EMA144 在 index 143 之后全是 None → 所有 EMA 特征恒为 None（2026-11-21 修）。"""
    k = 2.0 / (period + 1)
    out = [None] * len(vals)
    if len(vals) < period:
        return out
    v = sum(vals[:period]) / period
    out[period - 1] = v
    for i in range(period, len(vals)):
        v = vals[i] * k + v * (1 - k)
        out[i] = v
    return out


def win(K, tf, ft, hours):
    """取 fill_ts 起 hours 小时的 K 线（优先 1m，不足用 5m）。"""
    et = ft + hours * 3600
    for t in ("1m", "5m"):
        if t not in K:
            continue
        bars, T = K[t]
        i = bisect.bisect_right(T, ft)
        j = bisect.bisect_right(T, et)
        need = 5 if t == "1m" else 3
        if j - i >= need:
            return bars[i:j], t
    return None, None


def collect():
    recs = []
    for path, env in ((PROD, "prod"), (TRAIN, "train")):
        rows, pending, excl = st.truth_records(path)
        for r in rows:
            r["_env"] = env
            r["_net"] = float(effective_net(r) or 0)
            recs.append(r)
    # 跨环境事件去重：同一市场事件只算一次
    seen, uniq = {}, []
    for r in sorted(recs, key=lambda z: (z.get("fill_ts") or 0)):
        k = (r.get("fill_ts"), r.get("side"))
        if k in seen:
            continue
        seen[k] = r
        uniq.append(r)
    return recs, uniq, len(seen)


# ---------------------------------------------------------------- 指标
def stat(recs):
    nets = [r["_net"] for r in recs]
    if not nets:
        return {}
    w = [x for x in nets if x > 0]
    l = [x for x in nets if x < 0]
    aw = sum(w) / len(w) if w else 0
    al = abs(sum(l) / len(l)) if l else 0
    return {
        "n": len(recs),
        "net_usd": round(sum(nets), 2),
        "win_rate_pct": round(len(w) / len(nets) * 100, 1),
        "avg_win": round(aw, 2),
        "avg_loss": round(al, 2),
        "amount_ratio": round(aw / al, 2) if al else 0,
        "breakeven_win_rate_pct": round(al / (aw + al) * 100, 1) if (aw + al) else 0,
        "max_loss": round(min(nets), 2),
    }


def hold_bucket(r):
    ft, et = r.get("fill_ts"), r.get("exit_ts")
    if not (ft and et):
        return None
    h = (et - ft) / 3600
    return "<1h" if h < 1 else ("1-6h" if h < 6 else ("6-24h" if h < 24 else ">24h"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    K = load_klines()
    allrecs, uniq, nevents = collect()
    report = {"events": nevents}

    print("=" * 72)
    print("### 一、可信口径总览")
    for env, label in (("prod", "生产"), ("train", "训练")):
        g = [r for r in allrecs if r["_env"] == env]
        s = stat(g)
        print(f"  {label}: n={s['n']} 净={s['net_usd']:+.2f}U 胜率={s['win_rate_pct']}%"
              f" 金额比={s['amount_ratio']} 保本需胜率={s['breakeven_win_rate_pct']}%")
    report["overview"] = {e: stat([r for r in allrecs if r["_env"] == e])
                          for e in ("prod", "train")}

    print("\n### 二、按出场类型")
    byout = collections.defaultdict(list)
    for r in allrecs:
        byout[r.get("outcome")].append(r)
    for o, g in sorted(byout.items(), key=lambda x: -len(x[1])):
        s = stat(g)
        print(f"  {o or '(无)':14s} n={s['n']:3d} 净={s['net_usd']:+9.2f}U "
              f"胜率={s['win_rate_pct']:5.1f}% 均赢={s['avg_win']:+6.2f} 均亏={s['avg_loss']:6.2f}")
    report["by_outcome"] = {o: stat(g) for o, g in byout.items()}

    print("\n### 三、按保本来源拆 BE 单")
    def be_src(r):
        if r.get("guard_partial_done"):
            return "guard 主动防御"
        if r.get("ema_warning_done"):
            return "EMA 预警"
        if r.get("tp1_hit"):
            return "TP1 推保本"
        return "未知"
    be = collections.defaultdict(list)
    for r in allrecs:
        if r.get("outcome") == "BE_STOPPED":
            be[be_src(r)].append(r)
    for k, g in sorted(be.items(), key=lambda x: -len(x[1])):
        s = stat(g)
        print(f"  {k:14s} n={s['n']:3d} 净={s['net_usd']:+9.2f}U 胜率={s['win_rate_pct']:5.1f}%")
    report["be_sources"] = {k: stat(g) for k, g in be.items()}

    print("\n### 四、按持仓时长")
    hb = collections.defaultdict(list)
    for r in allrecs:
        b = hold_bucket(r)
        if b:
            hb[b].append(r)
    for b in ("<1h", "1-6h", "6-24h", ">24h"):
        if b in hb:
            s = stat(hb[b])
            print(f"  {b:6s} n={s['n']:3d} 净={s['net_usd']:+9.2f}U 胜率={s['win_rate_pct']:5.1f}%")
    report["by_hold"] = {b: stat(hb[b]) for b in hb}

    print("\n### 五、guard 路径专项（推保本自杀）")
    g_all = [r for r in allrecs if r.get("guard_partial_done")]
    g_no = [r for r in allrecs if not r.get("guard_partial_done")]
    s1, s2 = stat(g_all), stat(g_no)
    print(f"  触发 guard: n={s1['n']} 净={s1['net_usd']:+.2f}U 胜率={s1['win_rate_pct']}%"
          f" 均净={s1['net_usd']/max(1,s1['n']):+.2f}U/笔")
    print(f"  未触发    : n={s2['n']} 净={s2['net_usd']:+.2f}U 胜率={s2['win_rate_pct']}%"
          f" 均净={s2['net_usd']/max(1,s2['n']):+.2f}U/笔")
    print("  → guard 触发是强「入场错」信号；但实现把它变成每笔必亏")
    # guard 阈值 vs 实际 SL 宽度
    widths = []
    for r in g_all:
        cost = r.get("fill_px") or r.get("entry")
        sl = r.get("sl")
        if cost and sl:
            s = 1 if r.get("side") == "long" else -1
            widths.append((cost - sl) * s / cost * 100)
    if widths:
        print(f"  guard 阈值 0.300% vs 这 18 笔实际 SL 宽度 中位={S.median(widths):.3f}%"
              f" → 全部比 guard 阈值宽（{sum(1 for x in widths if x>0.3)}/{len(widths)}）")
    report["guard"] = {"triggered": s1, "not_triggered": s2,
                        "sl_width_median_pct": round(S.median(widths), 3) if widths else None}

    print("\n### 六、EMA 预警：进场时条件是否已成立（入场缺陷即时兑现）")
    E15_144 = ema([b[4] for b in K["15m"][0]], 144)
    E15_169 = ema([b[4] for b in K["15m"][0]], 169)
    T15 = K["15m"][1]
    def breach(ts, side):
        i = bisect.bisect_right(T15, ts) - 1
        if i < 0 or E15_144[i] is None:
            return None
        c = K["15m"][0][i][4]
        return (c < E15_144[i] and c < E15_169[i]) if side == "long" else (c > E15_144[i] and c > E15_169[i])
    res = {}
    for env in ("prod", "train"):
        for lbl, cond in (("EMA 预警单", lambda r: bool(r.get("ema_warning_done"))),
                          ("非 EMA 单", lambda r: not r.get("ema_warning_done"))):
            g = [r for r in allrecs if r["_env"] == env and cond(r)]
            ok = chk = 0
            for r in g:
                ft, side = r.get("fill_ts"), r.get("side")
                if not (ft and side):
                    continue
                b = breach(ft, side)
                if b is None:
                    continue
                chk += 1
                ok += 1 if b else 0
            if chk:
                print(f"  {env} {lbl:12s} 可判定 {chk:3d} → 进场时 15m EMA 条件已成立 {ok:3d} ({ok/chk*100:.0f}%)")
                res[f"{env}_{lbl}"] = {"checkable": chk, "established": ok}
    report["ema_established"] = res

    print("\n### 七、BE 出场后价格走势（是否出场太早）")
    for env in ("prod", "train"):
        g = [r for r in allrecs if r["_env"] == env and r.get("outcome") == "BE_STOPPED"]
        fwd = []
        for r in g:
            et, ex, side = r.get("exit_ts"), r.get("exit_px"), r.get("side")
            if not (et and ex and side):
                continue
            Bs, _ = win(K, "1m", et, 48)
            if Bs is None:
                continue
            s = 1 if side == "long" else -1
            best = 0.0
            for b in Bs:
                fav = ((b[2] - ex) * s / ex * 100) if s > 0 else ((ex - b[3]) * s / ex * 100)
                best = max(best, fav)
            fwd.append(best)
        if fwd:
            pos = sum(1 for x in fwd if x > 0)
            print(f"  {env}: n={len(fwd)} 出场后 48h 最大有利偏移 中位={S.median(fwd):+.2f}%"
                  f" 为正 {pos}/{len(fwd)} ({pos/len(fwd)*100:.0f}%)")
            report[f"post_exit_{env}"] = {"n": len(fwd), "median_pct": round(S.median(fwd), 2),
                                          "positive_pct": round(pos / len(fwd) * 100, 1)}

    print("\n### 八、止损真伪：先到 SL vs 先到 TP1（入场质量 vs 出场时机）")
    tab = collections.defaultdict(list)
    for r in uniq:
        ft, cost, side, sl = r.get("fill_ts"), (r.get("fill_px") or r.get("entry")), r.get("side"), r.get("sl")
        tp1 = r.get("tp1")
        if not (ft and cost and side and sl and tp1):
            continue
        Bs, _ = win(K, "1m", ft, 6)
        if Bs is None:
            continue
        s = 1 if side == "long" else -1
        sl_d = (cost - sl) * s / cost * 100
        mfe = mae = 0.0
        for b in Bs:
            fav = ((b[2] - cost) * s / cost * 100) if s > 0 else ((cost - b[3]) * s / cost * 100)
            adv = ((cost - b[3]) * s / cost * 100) if s > 0 else ((b[2] - cost) * s / cost * 100)
            mfe, mae = max(mfe, fav), max(mae, adv)
        key = ("先到TP1" if mfe >= 0.5 and mae < sl_d else
               "先到SL" if mae >= sl_d and mfe < 0.5 else
               "都到" if mfe >= 0.5 and mae >= sl_d else "都没到")
        tab[key].append(r)
    for k in ("都到", "先到TP1", "先到SL", "都没到"):
        g = tab.get(k, [])
        if g:
            s = stat(g)
            print(f"  {k:8s} n={s['n']:3d} 净={s['net_usd']:+9.2f}U 胜率={s['win_rate_pct']:5.1f}%")
    report["sl_vs_tp1"] = {k: stat(v) for k, v in tab.items()}

    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=1))
        print(f"\n已写 {args.json}")


if __name__ == "__main__":
    main()

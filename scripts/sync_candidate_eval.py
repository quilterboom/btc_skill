#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sync_candidate_eval.py —— 「训练 → 生产」同步候选的量化评估

## 为什么需要

生产与训练**跑同一份代码**（同一 WorkingDirectory `/root/skills/btc-gate-intraday-strategy/scripts`），
只有环境变量不同（`TRAINING_MODE=1` / `TRAINING_DATA_DIR` / …）。
⇒ 「同步训练版本到生产」在当前架构下**不是拷文件**，而是「把训练里验证过的某个
行为开关打开到生产」。

目前**唯一**待同步的候选（btc-position-ops SKILL.md「★ 同向冷却」节，
liusir 2026-11-04 拍板 1→2→3 落地顺序）：
    生产开 `BTC_COOLDOWN_INCLUDE_CLOSED=1`
    = 同向冷却改按「最近一次同方向 fill（不论死活）」计

## 纪律

- **不改任何代码/配置**，只读账本做评估
- 样本 < 30 笔 → 只报数字不下结论（skill 硬性门 1）
- 用**生产自己的** `config.should_skip_new_signal` 判定口径，不另写一套

## 用法

    cd /root/skills/btc-gate-intraday-strategy/scripts
    python3 sync_candidate_eval.py [--env prod|train|both]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path("/root/skills/btc-gate-intraday-strategy")
for _p in (ROOT / "scripts", ROOT / "web"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from cost_basis_view import effective_net  # noqa: E402
from weekly_scope import trusted_records, PROD_JOURNAL, TRAIN_JOURNAL  # noqa: E402

BLOCK_SEC = 1800     # config.SAME_SIDE_BLOCK_SEC = 30 分钟


def _net(r: dict) -> float:
    try:
        return float(effective_net(r) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def evaluate(records: list, label: str) -> dict:
    """回放：若生产开 closed-fill 冷却，哪些单会被挡掉？挡掉的单表现如何？

    判定口径与 `config.should_skip_new_signal` 的新分支一致：
      对每一笔，找**同向**的「最近一次 fill_ts」（不论死活），若 0 <= now-fill <= 1800 → 挡掉。
    """
    ordered = sorted(records, key=lambda r: int(r.get("fill_ts") or r.get("ts") or 0))
    last_fill: dict = {}       # side → (fill_ts, id)
    blocked = []
    for r in ordered:
        side = r.get("side")
        fts = r.get("fill_ts")
        if not (side and fts):
            continue
        fti = int(fts)
        prev = last_fill.get(side)
        if prev and 0 <= fti - prev[0] <= BLOCK_SEC:
            blocked.append((prev[1], r, fti - prev[0]))
        last_fill[side] = (fti, r.get("id") or "?")

    nets = [_net(r) for _, r, _ in blocked]
    wins = sum(1 for x in nets if x > 0)
    return {
        "label": label,
        "n_records": len(records),
        "n_blocked": len(blocked),
        "blocked_net_usd": round(sum(nets), 2) if nets else 0.0,
        "blocked_win_rate_pct": round(wins / len(nets) * 100, 1) if nets else None,
        "blocked_avg_net": round(sum(nets) / len(nets), 2) if nets else 0.0,
        "sample_sufficient": len(blocked) >= 30,
        "detail": [
            {"prev_id": p, "blocked_id": b.get("id"), "gap_min": g // 60,
             "net": round(_net(b), 2), "outcome": b.get("outcome")}
            for p, b, g in blocked
        ],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", choices=["prod", "train", "both"], default="both")
    args = ap.parse_args()

    envs = []
    if args.env in ("prod", "both"):
        envs.append(("生产", PROD_JOURNAL))
    if args.env in ("train", "both"):
        envs.append(("训练", TRAIN_JOURNAL))

    results = {}
    for label, path in envs:
        res = evaluate(trusted_records(path), label)
        results[label] = res
        print(f"\n{'=' * 68}\n### {label} —— 候选：同向冷却改按「最近一次同方向 fill」计\n{'=' * 68}")
        print(f"  可信记录 {res['n_records']} 笔 → 会被新冷却挡掉 {res['n_blocked']} 笔")
        if res["n_blocked"]:
            print(f"  被挡掉的单：净 {res['blocked_net_usd']:+.2f}U  "
                  f"胜率 {res['blocked_win_rate_pct']}%  每笔 {res['blocked_avg_net']:+.2f}U")
            print(f"  样本充分（≥30 笔）: {'是' if res['sample_sufficient'] else '否 ← 不足以定论'}")
            for d in res["detail"]:
                print(f"    {str(d['blocked_id'])[-22:]:<24} 间隔 {d['gap_min']:>2}min  "
                      f"净 {d['net']:>+8.2f}  {d['outcome']}")
            sign = "正" if res["blocked_net_usd"] > 0 else "负"
            print(f"  ⇒ 挡掉的单合计**{sign}** → 开启该冷却在 {label} 环境"
                  f"{'会**少赚**' if res['blocked_net_usd'] > 0 else '会**少亏**'}")
        else:
            print("  本环境无样本可判定（冷却已在生效 / 无同向连开）")

    # 跨环境一致性判定
    if len(results) == 2:
        p, t = results["生产"], results["训练"]
        print(f"\n{'=' * 68}\n### 跨环境一致性判定（矛盾纪律）\n{'=' * 68}")
        print(f"  生产：挡掉 {p['n_blocked']} 笔，净 {p['blocked_net_usd']:+.2f}U")
        print(f"  训练：挡掉 {t['n_blocked']} 笔，净 {t['blocked_net_usd']:+.2f}U")
        both = p["n_blocked"] >= 5 and t["n_blocked"] >= 5
        if not both:
            print("  ⇒ 至少一边样本 <5 笔 → **不下结论**，标「等真实数据」")
        elif (p["blocked_net_usd"] > 0) != (t["blocked_net_usd"] > 0):
            print("  ⇒ ★ 两环境方向相反 → 按矛盾纪律**不下结论**，标「等真实数据」")
        else:
            print("  ⇒ 两环境方向一致，可推进（仍需 liusir 拍板）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

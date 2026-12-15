"""投注决策只读审计（docs/投注决策分层改造计划.md P0-01 / 12）。

    python -B -m scripts.audit_decisions baseline --root report/2026/12
    python -B -m scripts.audit_decisions baseline --root report/2026/12 --out audit.md
    python -B -m scripts.audit_decisions evaluate --root report/2026/12 \
        --scores scripts/output/hypotheses/scores_by_date \
        --db data/odds_export/odds_slim_sep09.db.gz --table odds_node_last

只读 `*_report.md` 与指定的只读库，不改报告、不调外部服务、不读写当日探索额度。
baseline：读第 8 节候选表与最后一条有效 decision_final/1，用现有定稿代码关闭 Jev 复算，
逐场比较 ID / 档位 / 注额，并统计计划 1.1 的各分母。
evaluate：三类证据分开——旧报告只验文本决定与金额；历史盘口 + 常规时间比分验市场定价与选择规则；
只有完整赛前基本面快照才进模型增量检验；真实成交另需成交记录。缺什么就列什么，不自动请求当下数据。
默认写标准输出，给 --out 才写文件（不覆盖 scripts/output 的历史结果）。
"""
from __future__ import annotations

import argparse
import hashlib
import re
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "scripts"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from bot import config, typesafe_decisions as td  # noqa: E402
from scripts.backtest_reports import classify_play, decision_final  # noqa: E402

# 计划 1.2 锁定的旧样本（目录日期/文件名）。目录里多出来的文件另列为新增样本，不混入基线。
BASELINE_SAMPLE = (
    "2026-12-01/Lecce_vs_Atalanta_report.md",
    "2026-12-04/Al-Ahli_Jeddah_vs_Al-Faisaly_FC_report.md",
    "2026-12-05/Chelsea_vs_Liverpool_report.md",
    "2026-12-06/Ajax_vs_Utrecht_report.md",
    "2026-12-06/GO_Ahead_Eagles_vs_Twente_report.md",
    "2026-12-07/Tottenham_vs_Arsenal_report.md",
    "2026-12-13/Como_vs_Bologna_report.md",
    "2026-12-13/FSV_Mainz_05_vs_SC_Freiburg_report.md",
    "2026-12-13/Manchester_City_vs_Chelsea_report.md",
    "2026-12-14/Coventry_vs_Aston_Villa_report.md",
)
MARKET_GROUPS = {"1x2": "胜平负", "ah": "让球", "ou": "全场大小", "btts": "双进",
                 "tt_home": "单队大小", "tt_away": "单队大小"}
MARKET_ORDER = ("胜平负", "让球", "全场大小", "双进", "单队大小", "未识别")
_HEAD_RE = re.compile(r"(?m)^##\s*比赛\s*[：:]\s*(.+?)\s+vs\.?\s+(.+?)\s*$")


def collect(root: Path) -> list[Path]:
    """按相对路径排序的全部报告。"""
    return sorted(root.rglob("*_report.md"), key=lambda p: p.relative_to(root).as_posix())


def sample_key(path: Path) -> str:
    return f"{path.parent.name}/{path.name}"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def runtime_constants() -> dict:
    """复算用到的非敏感常量（来自当前配置；不改 .env）。"""
    return {
        "bankroll": config.PARLAY_STAKE_BANKROLL, "stake_cap": config.PARLAY_STAKE_CAP,
        "signal_base_k": dict(config.SIGNAL_BASE_K),
        "quality_k_factors": [list(x) for x in config.QUALITY_K_FACTORS],
        "quality_min_to_bet": config.QUALITY_MIN_TO_BET, "quality_default": config.QUALITY_DEFAULT,
        "explore_mode": config.EXPLORE_MODE, "explore_min_edge": config.EXPLORE_MIN_EDGE,
        "explore_stake": config.EXPLORE_STAKE,
    }


def _teams(text: str, path: Path) -> tuple[str, str]:
    head = _HEAD_RE.search(text)
    if head:
        return head.group(1).strip(" *"), head.group(2).strip(" *")
    stem = path.name.replace("_report.md", "")
    home, _, away = stem.partition("_vs_")
    return home.replace("_", " "), away.replace("_", " ")


def audit_report(path: Path, text: str) -> dict:
    """单份报告 → 审计行。status 为 ok / missing_final / parse_failed。"""
    home, away = _teams(text, path)
    row = {"key": sample_key(path), "date": path.parent.name, "home": home, "away": away}
    final = decision_final(text)
    if final is None:
        return {**row, "status": "missing_final"}
    pool = td._selection_pool(text)
    if pool is None:
        return {**row, "status": "parse_failed"}
    candidates, _evidence = pool
    eligible = [c for c in candidates if c.eligibility == "eligible"]
    positives = td._positive_candidates(candidates)
    replay = td.select_decision(text, home="", away="", league="", min_confidence=None,
                                use_jev=False, explore_allowed=True)
    if replay is None:
        return {**row, "status": "parse_failed"}
    markets: dict[str, list[int]] = {}
    for c in eligible:
        cls = classify_play(c.play, home, away)
        group = MARKET_GROUPS.get((cls or {}).get("market"), "未识别")
        tally = markets.setdefault(group, [0, 0])
        tally[1] += 1
        tally[0] += int(c.edge is not None and c.edge > 0)
    archived = {"id": final.get("selected_id"), "tier": final.get("tier"),
                "stake": final.get("stake"), "source": final.get("source"),
                "k": final.get("k")}
    replayed = {"id": replay.selected_id, "tier": replay.tier, "stake": replay.stake,
                "source": replay.source, "k": replay.k}
    diffs = [f for f in ("id", "tier", "stake") if archived[f] != replayed[f]]
    return {
        **row, "status": "ok",
        "basis": "pricing_v2" if isinstance(final.get("pricing_v2"), dict) else "report_only",
        "rows": len(candidates), "eligible": len(eligible),
        "excluded": sum(c.eligibility == "excluded" for c in candidates),
        "edges": [c.edge for c in eligible if c.edge is not None],
        "positive": [(c.candidate_id, c.edge) for c in positives],
        "highest_edge": max((c.edge for c in eligible if c.edge is not None), default=None),
        "signal": final.get("signal"), "quality": final.get("quality"),
        "archived": archived, "replay": replayed, "diffs": diffs, "markets": markets,
    }


def _rate(num: int, den: int) -> str:
    return f"{num}/{den} = {num / den:.2%}" if den else f"{num}/0（无样本）"


def summarize(rows: list[dict]) -> dict:
    """计划 1.1 的统一入池率口径；只计 status=ok 的行。"""
    ok = [r for r in rows if r["status"] == "ok"]
    edges = [e for r in ok for e in r["edges"]]
    n = len(ok)
    markets: dict[str, list[int]] = {}
    for r in ok:
        for group, (pos, den) in r["markets"].items():
            tally = markets.setdefault(group, [0, 0])
            tally[0] += pos
            tally[1] += den
    tier = lambda r: r["archived"]["tier"]  # noqa: E731
    return {
        "matches": n, "rows": sum(r["rows"] for r in ok),
        "excluded": sum(r["excluded"] for r in ok), "eligible": len(edges),
        "negative": sum(e < 0 for e in edges), "zero": sum(e == 0 for e in edges),
        "positive": sum(e > 0 for e in edges),
        "median_edge": statistics.median(edges) if edges else None,
        "candidate_positive_rate": _rate(sum(e > 0 for e in edges), len(edges)),
        "match_positive_rate": _rate(sum(bool(r["positive"]) for r in ok), n),
        "match_value_rate": _rate(sum(tier(r) == "value" for r in ok), n),
        "match_staked_rate": _rate(sum((r["archived"]["stake"] or 0) > 0 for r in ok), n),
        "direction_signal_rate": _rate(sum(r["signal"] not in (None, "none") for r in ok), n),
        "parlay_ok_rate": _rate(sum(tier(r) == "value" and r["signal"] in ("medium", "strong")
                                    for r in ok), n),
        "quality": {q: sum(r["quality"] == q for r in ok)
                    for q in sorted({r["quality"] for r in ok}, key=lambda x: (x is None, x))},
        "markets": markets,
        "value_stake_total": round(sum(r["archived"]["stake"] or 0 for r in ok
                                       if tier(r) == "value"), 6),
        "explore_stake_total": round(sum(r["archived"]["stake"] or 0 for r in ok
                                         if tier(r) == "explore"), 6),
        "zero_stake": sum(r["archived"]["source"] == "zero_stake" for r in ok),
        "diffs": [r["key"] for r in ok if r["diffs"]],
    }


def config_differences(rows: list[dict]) -> list[str]:
    """归档定稿与当前常量能对上的部分：探索平注、价值注 k。对不上只报告，不改配置。"""
    out = []
    for r in rows:
        if r["status"] != "ok":
            continue
        a, b = r["archived"], r["replay"]
        if a["tier"] == "explore" and a["stake"] != round(config.EXPLORE_STAKE, 1):
            out.append(f"{r['key']}：归档探索注 ${a['stake']}，当前 EXPLORE_STAKE={config.EXPLORE_STAKE}")
        if a["tier"] == "value" and a["k"] is not None and abs(a["k"] - b["k"]) > 1e-12:
            out.append(f"{r['key']}：归档 k={a['k']}，当前复算 k={b['k']}")
    return out


def _pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:+.1f}%".replace("-", "−")


def _row_table(rows: list[dict]) -> list[str]:
    out = ["| 日期 | 主队 | 依据 | 合格 | 正 edge 的 ID 及数值 | 最高合格 edge | 归档决定 | 复算决定 | 金额（归档/复算） | 差异 |",
           "|---|---|---|---:|---|---:|---|---|---|---|"]
    for r in rows:
        if r["status"] != "ok":
            out.append(f"| {r['date']} | {r['home']} | — | — | {r['status']} | — | — | — | — | — |")
            continue
        pos = "，".join(f"{cid} {_pct(e)}" for cid, e in r["positive"]) or "无"
        a, b = r["archived"], r["replay"]
        out.append(
            f"| {r['date']} | {r['home']} | {r['basis']} | {r['eligible']} | {pos} | {_pct(r['highest_edge'])} "
            f"| {a['tier']} {a['id']} / {a['source']} | {b['tier']} {b['id']} / {b['source']} "
            f"| {a['stake']} / {b['stake']} | {'、'.join(r['diffs']) or '一致'} |")
    return out


def render_baseline(root: Path, entries: list[tuple[Path, str]], rows: list[dict]) -> str:
    keys = {sample_key(p) for p, _ in entries}
    base = [r for r in rows if r["key"] in BASELINE_SAMPLE]
    extra = [r for r in rows if r["key"] not in BASELINE_SAMPLE]
    missing = [k for k in BASELINE_SAMPLE if k not in keys]
    s = summarize(base)
    md = [f"# 投注决策基线（只读复算，{root.as_posix()}）", "",
          f"- 纳入 {len(entries)} 份；锁定基线 {len(base)} 份；新增样本 {len(extra)} 份；"
          f"锁定样本缺文件 {len(missing)} 份" + (f"：{'、'.join(missing)}" if missing else ""),
          "- 复算：`select_decision(use_jev=False, explore_allowed=True)`，不调 Jev、不计探索额度",
          "- 当前常量：" + "；".join(f"{k}={v}" for k, v in runtime_constants().items()), "",
          "## 文件", "", "| 文件 | SHA-256 |", "|---|---|"]
    md += [f"| {p.relative_to(root).as_posix()} | {digest} |" for p, digest in entries]
    md += ["", "## 逐场（锁定基线）", ""] + _row_table(base)
    failed = [r for r in rows if r["status"] != "ok"]
    md += ["", "## 解析缺失（不计入任何分母）", ""]
    md += [f"- {r['key']}：{r['status']}" for r in failed] or ["- 无"]
    md += ["", "## 1.1 入池率口径（锁定基线）", "",
           f"- 比赛 {s['matches']}；候选行 {s['rows']}；excluded {s['excluded']}；eligible {s['eligible']}"
           f"（负 {s['negative']}、零 {s['zero']}、正 {s['positive']}）；合格 edge 中位数 {_pct(s['median_edge'])}",
           f"- 候选正值率 {s['candidate_positive_rate']}；比赛有正值率 {s['match_positive_rate']}",
           f"- 比赛价值注率 {s['match_value_rate']}；含探索的有金额率 {s['match_staked_rate']}",
           f"- 方向信号率 {s['direction_signal_rate']}；串关合格率 {s['parlay_ok_rate']}",
           "- 数据质量分布：" + "，".join(f"{q} 分 {n} 场" for q, n in s["quality"].items()),
           "- 各玩法正值：" + "、".join(f"{g} {s['markets'][g][0]}/{s['markets'][g][1]}"
                                    for g in MARKET_ORDER if g in s["markets"]),
           f"- 价值注合计 ${s['value_stake_total']:g}；探索注合计 ${s['explore_stake_total']:g}；"
           f"有正值但金额舍入为零 {s['zero_stake']} 场",
           f"- 复算差异：{'、'.join(s['diffs']) or '无（ID、档位、金额全部一致）'}"]
    diffs = config_differences(base + extra)
    md += ["", "## 配置差异", ""] + ([f"- {d}" for d in diffs] or ["- 无"])
    if extra:
        md += ["", "## 新增样本（不进基线）", ""] + _row_table(extra)
    return "\n".join(md) + "\n"


def cmd_baseline(args) -> int:
    root = Path(args.root)
    entries, rows = [], []
    for path in collect(root):
        text = path.read_text(encoding="utf-8-sig")
        entries.append((path, sha256(path)))
        rows.append(audit_report(path, text))
    md = render_baseline(root, entries, rows)
    if args.out:
        Path(args.out).write_text(md, encoding="utf-8")
    print(md)
    base = [r for r in rows if r["key"] in BASELINE_SAMPLE]
    bad = any(r["status"] != "ok" or r.get("diffs") for r in base)
    return 1 if bad or len(base) != len(BASELINE_SAMPLE) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="投注决策只读审计")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("baseline", help="只读复算归档报告的定稿")
    b.add_argument("--root", default="report/2026/12")
    b.add_argument("--out", help="写入的 Markdown 文件（默认只打印）")
    b.set_defaults(func=cmd_baseline)
    ev = sub.add_parser("evaluate", help="市场定价、选择规则与注额的只读评估")
    ev.add_argument("--root", help="含 pricing_v2 的赛前报告目录（旧报告只列为 report_only）")
    ev.add_argument("--db", action="append", help="只读历史库（可多次，按顺序作为去重优先级）")
    ev.add_argument("--table", default="odds_node_last", choices=["odds_node_last", "odds_archive", "odds_history"])
    ev.add_argument("--scores", help="比分缓存目录（默认 scripts/output/hypotheses/scores_by_date）")
    ev.add_argument("--prices", help="离线实价复核 JSON：[{fixture_id, market, side, line, quoted_at_utc, "
                                     "odds_exec, min_stake, stake_step}]")
    ev.add_argument("--out", help="写入的文件（.md 为报告，.json 为数据；默认只打印）")
    ev.add_argument("--since", help="开球 UTC 日期下限 YYYY-MM-DD")
    ev.add_argument("--until", help="开球 UTC 日期上限 YYYY-MM-DD")
    ev.add_argument("--limit", type=int, help="最多评估多少场（按开球排序取前 N）")
    ev.add_argument("--r2-limit", type=int, default=300, help="R2 泊松口径对照的场数上限")
    ev.set_defaults(func=cmd_evaluate)
    args = ap.parse_args(argv)
    return args.func(args)



# ─── evaluate（计划 12.1~12.4）───────────────────────────────────────────────
import json  # noqa: E402
import math  # noqa: E402
import random  # noqa: E402
import time  # noqa: E402
from types import SimpleNamespace  # noqa: E402

SEED = 20261214
BOOT_REPS = 2000
PROB_BUCKETS = [i / 10 for i in range(11)]
ODDS_BUCKETS = ((0, 1.5, "<1.5"), (1.5, 2, "[1.5,2)"), (2, 3, "[2,3)"), (3, 5, "[3,5)"), (5, 1e9, "≥5"))
EDGE_BUCKETS = ((-1e9, 0, "≤0"), (0, 0.01, "(0,1%]"), (0.01, 0.03, "(1%,3%]"), (0.03, 0.05, "(3%,5%]"),
                (0.05, 1e9, ">5%"))
_SETTLE_MARKET = {"h2h": "1x2", "ou_home": "tt_home", "ou_away": "tt_away"}
_STATE_OF = {1.0: "win", 0.5: "half_win", 0.0: "push", -0.5: "half_lose", -1.0: "lose"}
_REF_SIDE = {"ah": "home", "ou": "over", "ou_home": "over", "ou_away": "over", "btts": "yes"}
_GROUP_OF = {"h2h": "胜平负", "ah": "让球", "ou": "全场大小", "btts": "双进", "ou_home": "单队大小",
             "ou_away": "单队大小"}


def settle_key(key, score) -> float | None:
    """候选 key + 常规时间比分 → 单位结果（ah 已是选中方视角盘口，不再翻转）。"""
    from scripts.backtest_reports import settle_cls
    market, side, line = key
    return settle_cls({"market": _SETTLE_MARKET.get(market, market), "side": side, "line": line}, *score)


def split_days(days: list[str]) -> dict[str, str]:
    """按比赛日切成较早 60% / 中间 20% / 最后 20%，切点落在完整比赛日之间。"""
    ordered = sorted(set(days))
    n = len(ordered)
    cut1, cut2 = int(n * 0.6), int(n * 0.8)
    return {d: ("early" if i < cut1 else "middle" if i < cut2 else "late") for i, d in enumerate(ordered)}


def score_1x2(probs: dict[str, float], score) -> tuple[float, float]:
    gh, ga = score
    actual = "home" if gh > ga else ("away" if ga > gh else "draw")
    brier = sum((probs[s] - (s == actual)) ** 2 for s in ("home", "draw", "away"))
    return brier, -math.log(max(probs[actual], 1e-15))


def score_states(states: dict[str, float], state: str) -> tuple[float, float]:
    """五态多分类：Brier 与 log loss（真实结算态的概率下限 1e−15）。"""
    brier = sum((states.get(k, 0.0) - (k == state)) ** 2 for k in _STATE_OF.values())
    return brier, -math.log(max(states.get(state, 0.0), 1e-15))


def _bucket(value: float, buckets) -> str:
    """赔率分桶左闭右开 [lo, hi)；edge 分桶左开右闭 (lo, hi]（≤0 单列）。"""
    for lo, hi, name in buckets:
        if (buckets is ODDS_BUCKETS and lo <= value < hi) or (buckets is EDGE_BUCKETS and lo < value <= hi):
            return name
    return buckets[-1][2]


def roi_summary(picks: list[dict]) -> dict:
    """价值注单位 ROI、金额加权 ROI、最大回撤（按时间累计）、剔最大盈利一笔、前后半期。"""
    if not picks:
        return {"n": 0}
    ordered = sorted(picks, key=lambda p: (p["kickoff"], p["fixture_id"]))
    pnl = [p["pnl"] for p in ordered]
    staked = [p for p in ordered if p.get("stake", 0) > 0]
    peak = run = dd = 0.0
    for x in pnl:
        run += x
        peak = max(peak, run)
        dd = max(dd, peak - run)
    rest = list(pnl)
    rest.remove(max(rest))
    mid = len(pnl) // 2
    return {"n": len(pnl), "units": sum(pnl), "roi": sum(pnl) / len(pnl),
            "roi_amount": (sum(p["stake"] * p["pnl"] for p in staked) / sum(p["stake"] for p in staked)
                           if staked else None),
            "max_drawdown": dd, "roi_drop_best": (sum(rest) / len(rest)) if rest else None,
            "roi_first_half": (sum(pnl[:mid]) / mid) if mid else None,
            "roi_second_half": sum(pnl[mid:]) / (len(pnl) - mid)}


def bootstrap(by_day: dict[str, list[float]], reps: int = BOOT_REPS, seed: int = SEED,
              paired: dict[str, list[float]] | None = None) -> dict:
    """按比赛日成组有放回抽取同样天数；统计量 = 总单位盈亏 / 笔数。空组不记 0，只计有效重复数。
    paired 给出时同一批抽中的日期算两策略的差（本策略 − paired）。"""
    days = sorted(set(by_day) | set(paired or {}))
    if not days:
        return {"valid": 0}
    rng = random.Random(seed)
    stats = []
    for _ in range(reps):
        sample = [rng.choice(days) for _ in days]
        a = [x for d in sample for x in by_day.get(d, [])]
        if not a:
            continue
        value = sum(a) / len(a)
        if paired is not None:
            b = [x for d in sample for x in paired.get(d, [])]
            if not b:
                continue
            value -= sum(b) / len(b)
        stats.append(value)
    if not stats:
        return {"valid": 0}
    stats.sort()
    return {"valid": len(stats), "p2_5": stats[int(0.025 * (len(stats) - 1))],
            "p97_5": stats[int(0.975 * (len(stats) - 1))]}


def _row_ns(d: dict):
    return SimpleNamespace(**d, key=(d["market"], d["side"], d["line"]))


def _db_samples(sources, records, since, until, limit):
    """历史只读库 → 有常规时间比分的比赛样本（fixture_id 去重，取开球前最新完整快照）。"""
    from bot import candidates, market_facts
    import backtest_hypotheses as bt
    from build_hypothesis_stats import SOURCE_TABLES
    best, gaps, seen = {}, {"missing_score": 0, "no_quotes": 0, "no_table": 0}, set()
    for order, (path, table) in enumerate(sources):
        conn = bt.open_db(Path(path))
        try:
            fx_table = SOURCE_TABLES[table]
            for fid, league, home, away, commence in conn.execute(
                    f"SELECT fixture_id, league_name, home_team, away_team, commence_utc FROM {fx_table}"):
                day = (market_facts.utc_stamp(commence) or "")[:10]
                if (since and day < since) or (until and day > until):
                    continue
                fid = int(fid)
                score, reason = bt.regular_score(records.get(fid))
                if score is None:
                    if fid not in seen:
                        gaps["missing_score"] += 1
                    seen.add(fid)
                    continue
                seen.add(fid)
                quotes = market_facts.rows_from_db(conn, fid, table, before=commence)
                if not quotes:
                    continue
                latest = max(market_facts.utc_stamp(q.snapshot) or "" for q in quotes)
                if fid in best and latest <= best[fid]["latest"]:
                    continue
                best[fid] = {"latest": latest, "quotes": quotes, "league": league or "", "home": home,
                             "away": away, "kickoff": market_facts.utc_stamp(commence), "day": day,
                             "score": score, "source": f"{Path(path).name}:{table}"}
        finally:
            conn.close()
    items = sorted(best.items(), key=lambda kv: (kv[1]["kickoff"], kv[0]))
    if limit:
        items = items[:limit]
    samples = []
    for fid, s in items:
        pin = candidates.PricingInput(fixture_id=fid, kickoff_utc=s["kickoff"], run_kind="offline",
                                      form_status="missing_snapshot")
        table = candidates.build_table_from_quotes(s["quotes"], s["league"], s["home"], s["away"],
                                                   pricing_input=pin)
        if table is None:
            gaps["no_table"] += 1
            continue
        legacy = candidates.build_table_from_quotes(s["quotes"], s["league"], s["home"], s["away"])
        samples.append({"kind": "db", "fixture_id": fid, "source": s["source"], "day": s["day"],
                        "kickoff": s["kickoff"], "asof": s["latest"], "score": s["score"],
                        "rows": list(table.priced), "meta": table.meta, "legacy": legacy,
                        "quotes": s["quotes"], "league": s["league"], "home": s["home"], "away": s["away"]})
    return samples, gaps


def _report_samples(root: Path | None, records, since=None, until=None):
    """含 pricing_v2 的赛前报告 → 样本；旧报告只列为 report_only（只验文本决定与金额）。"""
    from bot import typesafe_decisions as td
    from bot.market_facts import utc_stamp
    import backtest_hypotheses as bt
    out, only = [], []
    if root is None or not root.exists():
        return out, only
    latest: dict[int, dict] = {}
    for path in collect(root):
        text = path.read_text(encoding="utf-8-sig")
        pricing = td.read_pricing_v2(text)
        fid = (pricing or {}).get("input", {}).get("fixture_id")
        if not pricing or not fid:
            only.append(sample_key(path))
            continue
        meta = pricing["input"]
        asof, kickoff = utc_stamp(meta.get("asof_utc")), utc_stamp(meta.get("kickoff_utc"))
        if meta.get("run_kind") != "prematch" or not asof or not kickoff or asof >= kickoff:
            continue
        day = kickoff[:10]
        if (since and day < since) or (until and day > until):
            continue
        fid = int(fid)
        if fid not in latest or asof > latest[fid]["asof"]:
            score, reason = bt.regular_score(records.get(fid))
            rows = [_row_ns(r) for r in pricing["rows"]]
            authority = (pricing.get("observation") or {}).get("authority", {})
            latest[fid] = {"kind": "report_v2", "fixture_id": fid, "source": sample_key(path),
                           "day": day, "kickoff": kickoff, "asof": asof,
                           "score": score, "missing": None if score else reason,
                           "verified": {r.key for r in rows if authority.get(r.id, {}).get("matched")},
                           "rows": rows, "meta": meta}
    out = list(latest.values())
    return out, only


def _h2h_probs(rows, attr="p_market") -> dict | None:
    probs = {r.side: getattr(r, attr) for r in rows if r.market == "h2h" and getattr(r, attr) is not None}
    return probs if len(probs) == 3 else None


def _picks(samples, policy):
    from bot import typesafe_decisions as td
    picks = []
    for s in samples:
        res = td.classify_candidates(s["rows"], policy, weight_effective=s["meta"].get("weight_effective", 0),
                                     verified=s.get("verified", ()))
        if not res.passed_ids:
            continue
        by_id = {f"C{i:02d}": r for i, r in enumerate(s["rows"], start=1)}
        cid = sorted(res.passed_ids, key=lambda c: (-by_id[c].edge_final, int(c[1:])))[0]
        row = by_id[cid]
        result = settle_key(row.key, s["score"]) if s["score"] else None
        if result is None:
            continue
        from scripts.backtest_reports import pnl
        plan = td.stake_plan(row.s_final, row.odds_ref, td.candidate_k("none", 100))
        picks.append({"fixture_id": s["fixture_id"], "day": s["day"], "kickoff": s["kickoff"],
                      "segment": s.get("segment"), "key": row.key, "odds": row.odds_ref,
                      "edge": row.edge_final, "result": result, "pnl": pnl(result, row.odds_ref),
                      "stake": plan.stake_capped, "stake_display": plan.stake_display,
                      "old_stake": round(max(0.0, min(100 * td.candidate_k("none", 100) * row.edge_final
                                                      / (row.odds_ref - 1), 12.0)), 1),
                      "binary_stake": 100 * td.candidate_k("none", 100) * row.edge_final / (row.odds_ref - 1),
                      "row": row})
    return picks


def _market_scores(samples):
    """1X2 每场一次；其他市场每条线按参考侧打一次分（不重复计另一侧）。"""
    out: dict[str, dict[str, list]] = {}
    calib: list[tuple[float, int, str]] = []
    for s in samples:
        if not s["score"]:
            continue
        seg = s.get("segment", "all")
        probs = _h2h_probs(s["rows"])
        if probs:
            b, ll = score_1x2(probs, s["score"])
            out.setdefault("胜平负", {}).setdefault(seg, []).append((b, ll))
            gh, ga = s["score"]
            actual = "home" if gh > ga else ("away" if ga > gh else "draw")
            ranked = sorted(probs, key=lambda k: -probs[k])
            for rank, side in enumerate(ranked):
                calib.append((probs[side], int(side == actual), ("最热", "次热", "最低")[rank]))
        per_market = {}
        for r in s["rows"]:
            if r.market == "h2h" or r.side != _REF_SIDE.get(r.market) or r.s_base is None:
                continue
            res = settle_key(r.key, s["score"])
            if res is None:
                continue
            per_market.setdefault(_GROUP_OF[r.market], []).append(score_states(r.s_base, _STATE_OF[res]))
        for group, values in per_market.items():
            means = tuple(statistics.fmean(metric) for metric in zip(*values))
            out.setdefault(group, {}).setdefault(seg, []).append(means)
    return out, calib


def _calibration_lines(calib) -> list[str]:
    lines = ["| 预测区间 | 样本 | 平均预测 | 实际频率 |", "|---|---:|---:|---:|"]
    for lo, hi in zip(PROB_BUCKETS, PROB_BUCKETS[1:]):
        group = [(p, y) for p, y, _ in calib if lo <= p < hi or (hi == 1.0 and p == 1.0)]
        if group:
            lines.append(f"| [{lo:.0%},{hi:.0%}{']' if hi == 1.0 else ')'} | {len(group)} "
                         f"| {sum(p for p, _ in group) / len(group):.1%} | {sum(y for _, y in group) / len(group):.1%} |")
    for name in ("最热", "次热", "最低"):
        group = [(p, y) for p, y, n in calib if n == name]
        if group:
            lines.append(f"| 1X2 {name} | {len(group)} | {sum(p for p, _ in group) / len(group):.1%} "
                         f"| {sum(y for _, y in group) / len(group):.1%} |")
    return lines


def _fmt(x, pct=True, signed=True) -> str:
    if x is None:
        return "无样本"
    return (f"{x * 100:+.2f}%" if signed else f"{x * 100:.2f}%") if pct else f"{x:.4f}"


def _r_groups(samples, r2_limit: int) -> list[str]:
    """R1 原始精度、R2 泊松口径、R3 真实参考庄与单队行（每次只改一个变量）。"""
    from bot import candidates, goals_model
    zero_display = flips = 0
    mislabel = book_diff = price_diff = tt_added = legacy_rows = 0
    for s in samples:
        for r in s["rows"]:
            if r.edge_final is not None and r.edge_final > 0 and round(r.edge_final * 100, 1) == 0:
                zero_display += 1
        legacy = s.get("legacy")
        if legacy is None:
            continue
        legacy_rows += len(legacy.priced)
        mislabel += sum(r.book.lower() != legacy.bookmaker.lower() for r in legacy.priced)
        new = {r.play: r for r in s["rows"]}
        for r in legacy.priced:
            n = new.get(r.play)
            if n is not None:
                book_diff += n.book != r.book
                price_diff += abs(n.odds_ref - r.odds_ref) > 1e-9
        tt_added += sum(r.market in ("ou_home", "ou_away") for r in s["rows"])
    r2 = {"n": 0, "lam_shift": [], "flips": 0, "deep_rows": 0, "t_legacy": 0.0, "t_v2": 0.0}
    for s in [x for x in samples if x.get("quotes")][:r2_limit]:
        t0 = time.perf_counter()
        a = candidates.build_table_from_quotes(s["quotes"], s["league"], s["home"], s["away"],
                                               pricing_input=candidates.PricingInput(fit=goals_model.LEGACY_FIT))
        t1 = time.perf_counter()
        b = candidates.build_table_from_quotes(s["quotes"], s["league"], s["home"], s["away"],
                                               pricing_input=candidates.PricingInput(fit=goals_model.V2_FIT))
        t2 = time.perf_counter()
        if a is None or b is None:
            continue
        r2["n"] += 1
        r2["t_legacy"] += t1 - t0
        r2["t_v2"] += t2 - t1
        if a.lam_total and b.lam_total:
            r2["lam_shift"].append(b.lam_total - a.lam_total)
        bb = {r.key: r for r in b.priced}
        for r in a.priced:
            other = bb.get(r.key)
            if other is None or r.edge_final is None or other.edge_final is None:
                continue
            if r.base_source == "market_matrix" or other.base_source == "market_matrix":
                r2["deep_rows"] += 1
                r2["flips"] += (r.edge_final > 0) != (other.edge_final > 0)
    shift = r2["lam_shift"]
    return [
        f"- R1 原始精度：正 edge 但展示为 +0.0% 的行 {zero_display}；旧一位小数注额舍入为零见 K 组",
        f"- R2 泊松口径（{r2['n']} 场，固定同场同线）：λ_total 平均变化 "
        f"{(sum(shift) / len(shift)) if shift else 0:+.4f}，最大 {max(map(abs, shift)) if shift else 0:.4f}；"
        f"矩阵定价行 {r2['deep_rows']}，正负翻转 {r2['flips']}；单场耗时 旧 {r2['t_legacy'] / max(r2['n'], 1):.3f}s"
        f" / 新 {r2['t_v2'] / max(r2['n'], 1):.3f}s",
        f"- R3 参考庄：旧表 {legacy_rows} 行中取价公司与表头基准庄不同（错标）{mislabel} 行；同玩法换为联赛顺序后"
        f"公司不同 {book_diff} 行、价格不同 {price_diff} 行；新增单队进球行 {tt_added}",
    ]


def evaluate(args) -> tuple[str, dict]:
    import backtest_hypotheses as bt
    records = bt.load_score_records(Path(args.scores) if args.scores else None)
    sources = [(Path(p), args.table) for p in (args.db or [])]
    db_samples, gaps = _db_samples(sources, records, args.since, args.until, args.limit) if sources else ([], {})
    rep_samples, report_only = _report_samples(Path(args.root) if args.root else None, records,
                                              args.since, args.until)
    by_fixture = {s["fixture_id"]: s for s in db_samples}
    by_fixture.update({s["fixture_id"]: s for s in rep_samples if s["score"]})
    samples = sorted(by_fixture.values(), key=lambda s: (s["kickoff"], s["fixture_id"]))[:args.limit or None]
    segments = split_days([s["day"] for s in samples])
    for s in samples:
        s["segment"] = segments.get(s["day"], "all")
    data: dict = {"inputs": {"db_samples": len(db_samples), "report_v2": len(rep_samples),
                             "report_only": report_only, "gaps": gaps,
                             "report_v2_missing_score": [s["source"] for s in rep_samples if not s["score"]]}}
    md = ["# 投注决策评估（只读）", "",
          "## 输入与覆盖", "",
          f"- 历史盘口 + 常规时间比分样本：{len(db_samples)} 场（来源 {', '.join(p.name for p, _ in sources) or '未指定 --db'}）；"
          f"缺常规时间比分 {gaps.get('missing_score', 0)} 场，无法建表 {gaps.get('no_table', 0)} 场",
          f"- 含 pricing_v2 的赛前报告：{len(rep_samples)} 份（其中缺比分 {len(data['inputs']['report_v2_missing_score'])}）；"
          f"只有文本决定的旧报告 {len(report_only)} 份（report_only：只验文本决定与金额，见 baseline）",
          f"- 同场优先保留赛前报告，去重并应用场数限制后实际评估 {len(samples)} 场。",
          "- 真实成交记录：未提供（真实成交 ROI 无样本，参考价收益不能代替）"]
    fund = [s for s in samples if any(getattr(r, "s_fund", None) for r in s["rows"])]
    md.append(f"- 完整赛前基本面快照样本：{len(fund)} 场"
              + ("" if fund else "（F0 / F1 / 融合权重 M 组无法检验，按 12.2 固定方法使用 w=0）"))
    if segments:
        days = sorted(segments)
        md.append(f"- 时间切分：{days[0]} ~ {days[-1]}，共 {len(days)} 个比赛日；较早 60% / 中间 20% / 最后 20% "
                  f"= {sum(v == 'early' for v in segments.values())} / {sum(v == 'middle' for v in segments.values())}"
                  f" / {sum(v == 'late' for v in segments.values())} 天")
    scores, calib = _market_scores(samples)
    md += ["", "## 市场基线评分（每场每市场一次）", "",
           "| 市场 | 段 | 样本 | Brier | Log loss |", "|---|---|---:|---:|---:|"]
    for group in ("胜平负", "让球", "全场大小", "双进", "单队大小"):
        for seg in ("early", "middle", "late"):
            vals = scores.get(group, {}).get(seg, [])
            if vals:
                md.append(f"| {group} | {seg} | {len(vals)} | {sum(b for b, _ in vals) / len(vals):.4f} "
                          f"| {sum(l for _, l in vals) / len(vals):.4f} |")
    md += ["", "### 胜平负校准（市场基线）", ""] + _calibration_lines(calib)
    md += ["", "## 选择规则 S 组（每场最多一笔，参考价，按常规时间比分结算）", "",
           "| 规则 | 段 | 笔数 | 单位 ROI | 金额加权 ROI | 最大回撤(单位) | 剔最大盈利 | 前半 | 后半 |",
           "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    picks = {p: _picks(samples, p) for p in ("A", "B", "C")}
    data["selection"] = {}
    for policy, rows in picks.items():
        for seg in ("all", "late"):
            chosen = rows if seg == "all" else [p for p in rows if p["segment"] == "late"]
            r = roi_summary(chosen)
            data["selection"][f"{policy}:{seg}"] = r
            md.append(f"| {policy} | {seg} | {r['n']} | {_fmt(r.get('roi'))} | {_fmt(r.get('roi_amount'))} "
                      f"| {r.get('max_drawdown', 0):.2f} | {_fmt(r.get('roi_drop_best'))} "
                      f"| {_fmt(r.get('roi_first_half'))} | {_fmt(r.get('roi_second_half'))} |")
    by_day = {p: {} for p in picks}
    for policy, rows in picks.items():
        for p in rows:
            by_day[policy].setdefault(p["day"], []).append(p["pnl"])
    boot_b = bootstrap(by_day["B"])
    boot_diff = bootstrap(by_day["B"], paired=by_day["A"])
    md += ["", f"- B 规则单位 ROI 按比赛日自助法（种子 {SEED}，{BOOT_REPS} 次）：有效 {boot_b['valid']} 次，"
               f"2.5%~97.5% = {_fmt(boot_b.get('p2_5'))} ~ {_fmt(boot_b.get('p97_5'))}",
           f"- B − A 配对差：有效 {boot_diff['valid']} 次，{_fmt(boot_diff.get('p2_5'))} ~ {_fmt(boot_diff.get('p97_5'))}"]
    md += ["", "### B 规则分桶", "", "| 分桶 | 名称 | 笔数 | 单位 ROI |", "|---|---|---:|---:|"]
    for title, buckets, field in (("赔率", ODDS_BUCKETS, "odds"), ("edge", EDGE_BUCKETS, "edge")):
        for _lo, _hi, name in buckets:
            chosen = [p for p in picks["B"] if _bucket(p[field], buckets) == name]
            if chosen:
                md.append(f"| {title} | {name} | {len(chosen)} | {_fmt(sum(p['pnl'] for p in chosen) / len(chosen))} |")
    b = picks["B"]
    md += ["", "## 注额 K 组（固定 B 的选中项）", "",
           f"- 二元近似理论额合计 ${sum(p['binary_stake'] for p in b):.2f}；五态凯利理论额合计 ${sum(p['stake'] for p in b):.2f}",
           f"- 旧一位小数舍入为零 {sum(p['old_stake'] <= 0 for p in b)} 笔；新口径按分向下取整后为零 "
           f"{sum(p['stake_display'] <= 0 for p in b)} 笔；探索样本只记录，不计现金",
           "", "## 计算口径 R 组", ""] + _r_groups(samples, args.r2_limit)
    md += ["", "## 结论边界", "",
           "- 以上只覆盖本机只读缓存；参考价收益不是成交收益，未提供 --prices 时不输出可执行收益。",
           "- 本次评估使用已归档的权重和方向证据，未做独立模型与融合权重的时间外择优检验。"]
    if args.prices:
        md += ["", "## 实价复核", ""] + _price_review(Path(args.prices), picks["B"], samples)
    return "\n".join(md) + "\n", data


def _price_review(path: Path, picks: list[dict], samples: list[dict]) -> list[str]:
    from bot import typesafe_decisions as td
    quotes = json.loads(path.read_text(encoding="utf-8"))
    by_fid = {s["fixture_id"]: s for s in samples}
    lines = []
    for q in quotes:
        pick = next((p for p in picks if p["fixture_id"] == q.get("fixture_id")), None)
        if pick is None:
            lines.append(f"- {q.get('fixture_id')}：B 规则本场无选中项，不复核")
            continue
        row = pick["row"]
        payload = {"market": row.market, "side": row.side, "line": row.line, "s_final": row.s_final}
        res = td.review_exec(payload, q, td.candidate_k("none", 100),
                             predicted_utc=by_fid[pick["fixture_id"]]["asof"], kickoff_utc=pick["kickoff"])
        lines.append(f"- {q.get('fixture_id')} {list(row.key)}：{res['status']}，edge_exec "
                     f"{_fmt(res.get('edge_exec'))}，可执行额 {res.get('stake_exec')}（{res.get('reason', '')}）")
    return lines or ["- 文件为空"]


def cmd_evaluate(args) -> int:
    started = time.perf_counter()
    md, data = evaluate(args)
    md += f"\n> 运行 {time.perf_counter() - started:.0f} 秒\n"
    if args.out:
        out = Path(args.out)
        if out.suffix == ".json":
            out.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        else:
            out.write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())

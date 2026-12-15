"""投注决策只读审计（docs/投注决策分层改造计划.md P0-01）。

    python -B -m scripts.audit_decisions baseline --root report/2026/12
    python -B -m scripts.audit_decisions baseline --root report/2026/12 --out audit.md

只读 `*_report.md`，不改报告、不调外部服务、不读写当日探索额度。
baseline：读第 8 节候选表与最后一条有效 decision_final/1，用现有定稿代码关闭 Jev 复算，
逐场比较 ID / 档位 / 注额，并统计计划 1.1 的各分母。默认写标准输出，给 --out 才写文件。
"""
from __future__ import annotations

import argparse
import hashlib
import re
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

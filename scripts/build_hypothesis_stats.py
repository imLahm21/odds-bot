"""
假设登记表「后」样本统计（阶段 4，每周或每新增 30 场跑一次）

  python scripts/build_hypothesis_stats.py --db data/odds_export/x.db.gz --table odds_node_last
  python scripts/build_hypothesis_stats.py --db live_copy.db --out scripts/output/hypotheses/hypothesis_stats.md
  python scripts/build_hypothesis_stats.py --db live_copy.db --write   # 另把「后」列写回登记表

· 样本 = 登记日期（登记表表头「部署时在此填写」）之后开球、已有常规时间比分的比赛；
  比分取 scripts/backtest_hypotheses.py scores 的缓存（本脚本不联网、不补缓存）。
· 只统计可机械判定的假设（bot/hypotheses.py 已实现的那部分）；已否决 / 已停用的不统计，
  触发摘要里注明「（YYYY-MM-DD 起计）」的编号从该日起计。
· **状态不自动变更**：脚本只给出建议（待补数据 / 未达标 / 达到建议门槛 / 已人工登记），
  由人工确认后改表并提交；--write 只写「后」列。
· 必须显式给 --db：旧根目录 odds.db 不代表线上现状。默认只打印，给 --out 才写文件。
· 多个库重叠时按 fixture_id 去重，取开球前最新完整快照的那条，时间相同按命令行顺序。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pickle
import re
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import backtest_hypotheses as bt  # noqa: E402
from bot import config, db, hypotheses, market_facts  # noqa: E402

REGISTRY = ROOT / config.HYPOTHESIS_REGISTRY
# 表 → 赛程表（计划 4.1：精简库 / 归档库 / 线上历史）
SOURCE_TABLES = {"odds_node_last": "fixtures", "odds_archive": "fixtures_archive",
                 "odds_history": "fixtures"}
# 线上逐场重读全部盘口要几分钟、近 1GB 内存；已开球比赛的赛前盘口不再变化，市场事实算一次存下来
FACTS_CACHE = bt.OUT / "facts_cache.pkl"
FACTS_SETTLED = timedelta(hours=1)      # 开球满 1 小时才写缓存，避开临场最后一批入库
PRICED_THRESHOLD = 100          # 升级建议：≥100 场有结算且有报价的登记后比赛
COUNTERS = ("triggered", "settled", "priced", "missing_score", "missing_price",
            "non_directional", "direction_only")


def registration_date(text: str) -> str | None:
    m = re.search(r"部署时在此填写：\s*(\d{4}-\d{2}-\d{2})", text)
    return m.group(1) if m else None


def code_start_dates(text: str) -> dict[str, str]:
    """触发摘要里单独注明「（YYYY-MM-DD 起计）」或「（YYYY-MM-DD 登记）」的编号 → 起计日。"""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if not line.startswith("| H-"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        m = re.search(r"（(\d{4}-\d{2}-\d{2}) (?:起计|登记)）", cells[1]) if len(cells) >= 8 else None
        if m:
            out.update(dict.fromkeys(hypotheses._expand_codes(cells[0]), m.group(1)))
    return out


def _post_cell(t: "bt.Tally") -> str:
    hit = "—" if t.hit_rate is None else f"{t.hit_rate * 100:.1f}%"
    return f"{t.n} / {hit}"


def write_back(text: str, tallies: dict) -> str:
    """单编号行写「N / X%」；合并行（「H-R3a / H-R3b」「H-S1~S4」）按编号分段写
    「H-R3a N / X%；H-R3b N / X%」，只列有后样本的编号，全无则不动该格。状态列永不改动。"""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if not line.startswith("| H-"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 8:
            continue
        codes = hypotheses._expand_codes(cells[0])
        hits = [c for c in codes if c in tallies]
        if not hits:
            continue
        if len(codes) == 1:
            cells[6] = _post_cell(tallies[codes[0]])
        else:
            cells[6] = "；".join(f"{c} {_post_cell(tallies[c])}" for c in hits)
        lines[i] = "| " + " | ".join(cells) + " |"
    return "\n".join(lines)


NO_REGISTRATION_DATE = ("登记表表头尚未填写登记日期（「部署时在此填写：YYYY-MM-DD」），"
                        "无法区分登记前后样本。")


# ─── 数据覆盖 ────────────────────────────────────────────────────────────────

def _after(commence: str | None, since: str) -> bool:
    """按开球 UTC 日期与登记日比较（不按 CST 文件夹日期）。"""
    dt = market_facts.to_utc(commence)
    return dt is not None and dt.strftime("%Y-%m-%d") >= since


def inventory(conn, table: str, since: str, records: dict[int, dict]) -> dict:
    """只读库概况：表名、最早/最晚开球、登记后比赛数、有赔率数、已匹配常规时间赛果数。"""
    fx_table = SOURCE_TABLES[table]
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    first, last = conn.execute(f"SELECT MIN(commence_utc), MAX(commence_utc) FROM {fx_table}").fetchone()
    post = [fid for fid, commence in conn.execute(f"SELECT fixture_id, commence_utc FROM {fx_table}")
            if _after(commence, since)]
    with_odds = {fid for (fid,) in conn.execute(f"SELECT DISTINCT fixture_id FROM {table}")}
    return {"tables": names, "first_kickoff": first, "last_kickoff": last, "post": len(post),
            "post_with_odds": sum(fid in with_odds for fid in post),
            "post_scored": sum(bt.regular_score(records.get(int(fid)))[0] is not None for fid in post)}


def collect_fixtures(sources: list[tuple[Path, str]], since: str):
    """登记后比赛（fixture_id 去重）→ [(fid, league, commence, quotes, source)]，按开球、ID 排序。
    报价只取严格早于开球的抓取；重叠时取开球前最新快照更晚的那条，相同按来源顺序。"""
    best: dict[int, tuple] = {}
    for order, (path, table) in enumerate(sources):
        conn = bt.open_db(path)
        try:
            fx_table = SOURCE_TABLES[table]
            for fid, league, commence in conn.execute(
                    f"SELECT fixture_id, league_name, commence_utc FROM {fx_table}").fetchall():
                if not _after(commence, since):
                    continue
                quotes = market_facts.rows_from_db(conn, fid, table, before=commence)
                if not quotes:
                    continue
                latest = max(market_facts.utc_stamp(q.snapshot) or "" for q in quotes)
                prev = best.get(int(fid))
                if prev is None or latest > prev[0]:
                    best[int(fid)] = (latest, order, league or "", commence, quotes, f"{path.name}:{table}")
        finally:
            conn.close()
    rows = [(fid, v[2], v[3], v[4], v[5]) for fid, v in best.items()]
    return sorted(rows, key=lambda r: (market_facts.utc_stamp(r[2]) or "", r[0]))


def _facts_version() -> str:
    """市场事实的算法指纹：读库与计算代码、让球符号修复点、节点划分任一变化就整份重算。"""
    parts = (Path(market_facts.__file__).read_bytes(), db.ah_handicap_sql().encode(),
             repr(config.NODE_THRESHOLDS).encode())
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


def _load_facts(path: Path, source: str) -> dict[int, tuple]:
    """缓存 {fixture_id: (开球时间, MarketFacts)}；不存在、读不了、算法或来源不同都当作空。"""
    try:
        with open(path, "rb") as f:
            body = pickle.load(f)                      # 只读本脚本自己写的本地文件
        return dict(body["items"]) if (body["version"], body["source"]) == (_facts_version(), source) else {}
    except Exception:  # noqa: BLE001 — 缓存坏了就重算
        return {}


def _save_facts(path: Path, source: str, items: dict[int, tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".facts-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            pickle.dump({"version": _facts_version(), "source": source, "items": items}, f)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def collect_facts(source: tuple[Path, str], since: str, cache: Path, *, started_only: bool = False,
                  now: datetime | None = None):
    """单一来源的登记后比赛，第 4 项直接给市场事实（读完一场就丢掉原始盘口，不占内存）。
    口径与 collect_fixtures 相同；开球满 1 小时的比赛写进缓存，改期（开球时间变了）重算。"""
    now = now or datetime.now(timezone.utc)
    path, table = source
    name = f"{path.name}:{table}"
    known = _load_facts(cache, name)
    kept: dict[int, tuple] = {}
    rows = []
    conn = bt.open_db(path)
    try:
        for fid, league, commence in conn.execute(
                f"SELECT fixture_id, league_name, commence_utc FROM {SOURCE_TABLES[table]}").fetchall():
            if not _after(commence, since):
                continue
            kick = market_facts.to_utc(commence)
            if started_only and kick > now:
                continue
            hit = known.get(int(fid))
            if hit and hit[0] == commence:
                facts = hit[1]
            else:
                quotes = market_facts.rows_from_db(conn, fid, table, before=commence)
                if not quotes:
                    continue
                facts = market_facts.build_facts(quotes, league or "")
            if kick + FACTS_SETTLED <= now:
                kept[int(fid)] = (commence, facts)
            rows.append((int(fid), league or "", commence, facts, name))
    finally:
        conn.close()
    if {fid: v[0] for fid, v in kept.items()} != {fid: v[0] for fid, v in known.items()}:
        _save_facts(cache, name, kept)
    return sorted(rows, key=lambda r: (market_facts.utc_stamp(r[2]) or "", r[0]))


def evaluate_post(fixtures, records: dict[int, dict], registry: dict | None = None,
                  starts: dict[str, str] | None = None):
    """逐编号计数（同一编号每场最多 1 次）并结算可判定方向的触发。
    registry 里已否决 / 已停用的编号不统计；starts 有单独起计日的编号只计该日及以后开球的比赛。
    fixtures 第 4 项可以是报价（collect_fixtures）或算好的市场事实（collect_facts）。"""
    registry, starts = registry or {}, starts or {}
    tallies: dict[str, bt.Tally] = defaultdict(bt.Tally)
    counts: dict[str, Counter] = defaultdict(Counter)
    gaps: dict[str, Counter] = defaultdict(Counter)
    n_fix = n_scored = 0
    for fid, league, commence, quotes, _source in fixtures:
        facts = quotes if isinstance(quotes, market_facts.MarketFacts) else market_facts.build_facts(quotes, league)
        if not facts.lines:
            continue
        n_fix += 1
        score, reason = bt.regular_score(records.get(int(fid)))
        if score is None:
            day = (market_facts.utc_stamp(commence) or "")[:10]
            gaps[day][reason] += 1
        else:
            n_scored += 1
        for t in {t.code: t for t in hypotheses.active(hypotheses.evaluate(facts), registry)}.values():
            if t.code in starts and not _after(commence, starts[t.code]):
                continue
            c = counts[t.code]
            c["triggered"] += 1
            if t.market not in ("ah", "1x2", "ou") or not t.side:
                c["non_directional"] += 1
                continue
            if score is None:
                c["missing_score"] += 1
                continue
            settled = bt.settle_trigger(t, facts, score)
            if settled is None:
                c["non_directional"] += 1
                continue
            result, odds = settled
            c["settled"] += 1
            if t.side.startswith("not_"):
                c["direction_only"] += 1            # 「X 不出」没有直接成交赔率，只统计方向
            elif odds:
                c["priced"] += 1
            else:
                c["missing_price"] += 1
            tallies[t.code].add(result, odds if not t.side.startswith("not_") else None,
                                market_facts.utc_stamp(commence) or "")
    return tallies, counts, gaps, n_fix, n_scored


# ─── 建议 ────────────────────────────────────────────────────────────────────

def _halves_positive(t: "bt.Tally") -> bool:
    rows = sorted(t.dated)
    mid = len(rows) // 2
    return (len(rows) >= 2 and sum(p for _, p in rows[:mid]) > 0
            and sum(p for _, p in rows[mid:]) > 0)


def _robust_positive(t: "bt.Tally") -> bool:
    if len(t.pnls) < 2:
        return False
    rest = list(t.pnls)
    rest.remove(max(rest, key=abs))
    return sum(rest) > 0


def recommend(t: "bt.Tally", c: Counter, status: str) -> str:
    """四类建议；永不改登记表状态。升级要求可定价样本 ≥100、ROI 正、前后半均正、去掉绝对盈亏
    最大一笔后仍正（旧门槛不降低，另加「带价样本」条件，采纳时须同步登记表）。"""
    if status.startswith(("已验证", "已否决")):
        return "已人工登记"
    ci = t.ci95()
    if t.n >= 60 and ci and ci[1] < 0.5:
        return "达到建议门槛（命中率否决提示，须对照赔率与收益）"
    if (t.stake >= PRICED_THRESHOLD and t.roi is not None and t.roi > 0
            and _halves_positive(t) and _robust_positive(t)):
        return "达到建议门槛（已验证）"
    if t.stake < PRICED_THRESHOLD and (c["missing_score"] or c["missing_price"]):
        return "待补数据"
    return "未达标"


class PostStats(NamedTuple):
    text: str                    # 登记表原文
    since: str                   # 登记日期
    records: dict[int, dict]     # 比分缓存
    fixtures: list
    registry: dict               # 编号 → (状态, 前样本)
    tallies: dict
    counts: dict
    gaps: dict
    n_fix: int
    n_scored: int


def collect_post(sources: list[tuple[Path, str]], scores_dir: Path | None = None,
                 cache: Path | None = None, *, started_only: bool = False) -> PostStats:
    """统计登记后样本；登记日期未填写时抛 ValueError(NO_REGISTRATION_DATE)。
    给 cache（只支持单一来源）时用市场事实缓存，除它以外不写任何文件。started_only 不看未开球的比赛。"""
    text = REGISTRY.read_text(encoding="utf-8")
    since = registration_date(text)
    if not since:
        raise ValueError(NO_REGISTRATION_DATE)
    records = bt.load_score_records(scores_dir)
    if cache is not None and len(sources) == 1:
        fixtures = collect_facts(sources[0], since, cache, started_only=started_only)
    else:
        fixtures = collect_fixtures(sources, since)
    registry = hypotheses.registry_status()
    return PostStats(text, since, records, fixtures, registry,
                     *evaluate_post(fixtures, records, registry, code_start_dates(text)))


def build_report(sources: list[tuple[Path, str]], scores_dir: Path | None = None,
                 cache: Path | None = None) -> tuple[str, dict]:
    """统计登记后样本并生成报告 md（含覆盖、缺口与建议）；返回 (md, {假设编号: Tally})。
    登记日期未填写时抛 ValueError(NO_REGISTRATION_DATE)。除 cache 外不写任何文件。"""
    text, since, records, fixtures, registry, tallies, counts, gaps, n_fix, n_scored = \
        collect_post(sources, scores_dir, cache)
    md = [f"# 假设登记后样本（{since} 起，按开球 UTC 日期）", "", "## 数据覆盖", "",
          "| 来源 | 表 | 最早开球 | 最晚开球 | 登记后比赛 | 有赔率 | 有常规时间比分 |",
          "|------|----|---------|---------|-----------|-------|--------------|"]
    for path, table in sources:
        conn = bt.open_db(path)
        try:
            inv = inventory(conn, table, since, records)
        finally:
            conn.close()
        md.append(f"| {path.name} | {table}（{'、'.join(inv['tables'])}） | {inv['first_kickoff']} "
                  f"| {inv['last_kickoff']} | {inv['post']} | {inv['post_with_odds']} | {inv['post_scored']} |")
    md += ["", f"- 去重后登记后比赛 {len(fixtures)} 场；有亚盘主线 {n_fix} 场；有常规时间比分 {n_scored} 场",
           "", "## 比分缺口（按开球日）", ""]
    md += [f"- {day}：" + "、".join(f"{k} {v}" for k, v in sorted(c.items()))
           for day, c in sorted(gaps.items())] or ["- 无"]
    body, _ = bt.render(tallies, {k: v["triggered"] for k, v in counts.items()}, n_fix, n_scored,
                        "登记后结算（常规时间比分）")
    md += ["", body.replace("# 登记后结算", "## 登记后结算", 1)]
    status = {code: s for code, (s, _p) in registry.items()}
    md += ["## 计数与建议（须人工确认后改表；脚本不改状态）", "",
           "| 假设 | 现状态 | " + " | ".join(COUNTERS) + " | 命中率 | 均赔 | ROI | 距带价门槛 | 建议 |",
           "|------|--------|" + "|".join("---" for _ in COUNTERS) + "|-----|-----|-----|-----------|------|"]
    advice = {}
    for code in sorted(counts):
        t, c = tallies.get(code, bt.Tally()), counts[code]
        advice[code] = recommend(t, c, status.get(code, "—"))
        roi = "—" if t.roi is None else f"{t.roi * 100:+.1f}%"
        hit = "—" if t.hit_rate is None else f"{t.hit_rate * 100:.1f}%"
        odds = "—" if t.avg_odds is None else f"{t.avg_odds:.2f}"
        md.append(f"| {code} | {status.get(code, '—')} | " + " | ".join(str(c[k]) for k in COUNTERS)
                  + f" | {hit} | {odds} | {roi} | {max(0, PRICED_THRESHOLD - t.stake):g} | {advice[code]} |")
    split = _merged_rows_to_split(text, advice)
    md += ["", "## 合并行", ""] + ([f"- {s}" for s in split] or ["- 无需拆行"])
    return "\n".join(md) + "\n", dict(tallies)


def _merged_rows_to_split(text: str, advice: dict[str, str]) -> list[str]:
    """合并编号行里只有部分编号达到门槛时，先拆成不同编号行再确认状态，避免连带授权。"""
    out = []
    for line in text.splitlines():
        if not line.startswith("| H-"):
            continue
        codes = hypotheses._expand_codes(line.strip().strip("|").split("|")[0].strip())
        reached = [c for c in codes if advice.get(c, "").startswith("达到建议门槛（已验证）")]
        if len(codes) > 1 and reached and len(reached) < len(codes):
            out.append(f"{' / '.join(codes)}：仅 {'、'.join(reached)} 达到门槛，先拆行再确认状态")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--db", action="append", required=True,
                    help="只读库路径（可多次，按顺序作为去重优先级）；旧根目录 odds.db 不代表线上")
    ap.add_argument("--table", default="odds_history", choices=sorted(SOURCE_TABLES))
    ap.add_argument("--scores", type=Path, help="比分缓存目录（默认 scripts/output/hypotheses/scores_by_date）")
    ap.add_argument("--out", type=Path, help="写入的 Markdown 文件（默认只打印）")
    ap.add_argument("--write", action="store_true", help="把「后」列写回登记表（不改状态列）")
    args = ap.parse_args()
    sources = [(Path(p), args.table) for p in args.db]
    try:
        md, tallies = build_report(sources, args.scores)
    except ValueError as exc:
        sys.exit(str(exc))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(md, encoding="utf-8")
    print(md)
    if args.write:
        text = REGISTRY.read_text(encoding="utf-8")
        REGISTRY.write_text(write_back(text, tallies), encoding="utf-8", newline="\n")
        print(f"已写回「后」列：{REGISTRY}")


if __name__ == "__main__":
    main()

"""置信度研究离线工具（docs/置信度评分与决策可靠性改造计划.md）。

    python -B -m scripts.confidence_audit freeze --root report --store data/confidence-local
    python -B -m scripts.confidence_audit inventory --store data/confidence-local --run local01 \
        [--db odds.db] [--fixtures-cache scripts/output/backtest/fixtures_by_date] \
        [--scores-cache scripts/output/hypotheses/scores_by_date]
    python -B -m scripts.confidence_audit scores --store data/confidence-local --run local01 [--fetch --limit N]

- freeze：只读报告根目录，把有合法 decision_final/1 的原稿封存为不可变记录（重跑不重复）。
- inventory：只读 records 与指定的只读库 / 旧缓存，生成 runs/<run>/ 下的清单；
  输出不含比分、输赢、命中率、盈亏或 ROI。
- scores：按某次盘点补常规时间赛果到 results/；默认离线，--fetch --limit N 是整套工具唯一的联网入口。

成功返回 0；参数非法、目录已存在、尝试覆盖时返回非零并说明原因。缺样本属于可报告状态。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot import confidence  # noqa: E402
from scripts import backtest_reports as bt  # noqa: E402

CST = timezone(timedelta(hours=8))
_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SNAPSHOT_REF_RE = re.compile(
    r"(?m)^[ \t]*<!--[ \t]*fundamental_snapshot[ \t]+(\{.*?\})[ \t]*-->[ \t]*$")
_FINAL_LINE_RE = re.compile(r"(?m)^[ \t]*<!--[ \t]*decision_final[ \t]+(\{.*\})[ \t]*-->")
_LEGACY_CONF_RE = re.compile(r"(?m)^\s*[-*]?\s*置信度\s*[：:]\s*\d{1,3}")
FINAL_FIELDS = ("selected_id", "tier", "pass", "play", "odds", "stake", "source", "signal",
                "quality", "edge")
A_GROUP_FIELDS = ("kind", "audience", "is_custom", "writer_model", "input_version", "rules_sha",
                  "staking_sha", "decision_mode", "pricing_version", "lean_version")
# 赛果原因码：只说明能否结算，不含比分
FETCH_REASONS = {"no_source", "no_score", "not_final", "extra_time_without_fulltime"}


def _fail(message: str, code: int = 2) -> int:
    print(f"错误：{message}", file=sys.stderr)
    return code


def _strip_bom(text: str) -> str:
    return text[1:] if text.startswith("\ufeff") else text


def _utc(stamp) -> datetime | None:
    """ISO / CSV 时间 → 带时区 UTC（保留微秒）；无法解析为 None。"""
    if not stamp or not isinstance(stamp, str):
        return None
    from bot import market_facts
    return market_facts.to_utc(stamp)


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# ─── freeze ──────────────────────────────────────────────────────────────────
_EXCLUDE = (("_review_consult.md", "review_consult"), ("_review_blind.md", "review_blind"),
            ("_review.md", "review"), ("_parlay.md", "parlay"))
_INCLUDE = (("_consult.md", "consult"), ("_report.md", "legacy_report"))


def classify_path(parts: tuple[str, ...]) -> tuple[str | None, str]:
    """(kind, 排除原因)。先排除复盘 / 盲推 / 全模型复盘 / 串关汇总 / wechat_ready，再收普通与全模型精算。"""
    if "wechat_ready" in parts[:-1]:
        return None, "wechat_ready"
    name = parts[-1]
    for suffix, reason in _EXCLUDE:
        if name.endswith(suffix):
            return None, reason
    for suffix, kind in _INCLUDE:
        if name.endswith(suffix):
            return kind, ""
    return None, "other_file"


def final_status(text: str) -> tuple[str, dict | None]:
    """只看最后一条 decision_final：ok / missing / corrupt。末条损坏不回退到更早的定稿。"""
    matches = list(_FINAL_LINE_RE.finditer(text or ""))
    if not matches:
        return "missing", None
    try:
        data = json.loads(matches[-1].group(1))
    except json.JSONDecodeError:
        return "corrupt", None
    if not isinstance(data, dict) or data.get("schema") != "decision_final/1":
        return "corrupt", None
    return "ok", data


def legacy_context(parts: tuple[str, ...], kind: str) -> dict:
    """旧报告的上下文：不含导入时刻、盘符、完整路径或访客标识，保证重跑幂等。"""
    audience = "visitor" if "visitors" in parts[:-1] else "admin"
    name = parts[-1]
    if audience == "visitor":
        i = parts.index("visitors")
        if i + 1 < len(parts) - 1 and parts[i + 1]:
            name = name.replace(parts[i + 1], "visitor")
    date_dir = next((p for p in reversed(parts[:-1]) if _DATE_RE.fullmatch(p)), None)
    return {"origin": "legacy_import", "kind": kind, "audience": audience, "predicted_utc": None,
            "date_dir": date_dir, "file_name": name}


def _existing_index(store: Path) -> dict[str, set[str]]:
    """已有记录：report_sha256 → 来源集合（live / legacy_import）。"""
    out: dict[str, set[str]] = defaultdict(set)
    for _rid, env, status in confidence.iter_records(store):
        if status == "ok":
            out[env["report_sha256"]].add(str(env["context"].get("origin") or ""))
    return out


def cmd_freeze(args) -> int:
    store = Path(args.store)
    roots = [Path(r) for r in args.root]
    for root in roots:
        if not root.is_dir():
            return _fail(f"报告根目录不存在：{root}")
    known = _existing_index(store)
    c: Counter = Counter()
    excluded: Counter = Counter()
    for root in roots:
        for path in sorted(p for p in root.rglob("*") if p.is_file()):
            parts = path.relative_to(root).parts
            c["scanned"] += 1
            kind, reason = classify_path(parts)
            if kind is None:
                excluded[reason] += 1
                continue
            raw = path.read_bytes()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                excluded["decode_error"] += 1
                continue
            body = _strip_bom(text)
            status, final = final_status(body)
            if status != "ok":
                c[f"final_{status}"] += 1
                if status == "missing":
                    plain7 = bt._plain(bt._section(body, "7"))
                    if bt._lean_line_kind(plain7) == "pick":
                        c["body_lean_only"] += 1
                    elif _LEGACY_CONF_RE.search(plain7):
                        c["legacy_confidence"] += 1
                continue
            c["valid_final"] += 1
            if bt._lean_from_final(final):
                c["with_a"] += 1
            sha = confidence.report_sha256(text)
            if "live" in known.get(sha, ()):
                c["already_live"] += 1            # 在线版本已存档：保留在线元数据，只计一次
                continue
            try:
                _rid, saved = confidence.save_record(store, report=text, context=legacy_context(parts, kind))
            except confidence.StoreError as exc:
                c["conflict"] += 1
                print(f"冲突：{exc}", file=sys.stderr)
                continue
            known[sha].add("legacy_import")
            c[saved] += 1
    print(f"扫描文件 {c['scanned']} 个；根目录 {len(roots)} 个（只读）")
    print("排除：" + ("；".join(f"{k} {v}" for k, v in sorted(excluded.items())) or "无"))
    print(f"有效定稿 {c['valid_final']} 份（含有效影子倾向 A {c['with_a']} 份）；"
          f"新增 {c['new']}，完全重复 {c['duplicate']}，已有在线版本 {c['already_live']}")
    print(f"未封存：缺定稿 {c['final_missing']}（其中仅正文影子倾向 {c['body_lean_only']}、"
          f"旧置信度 {c['legacy_confidence']}），末条定稿损坏 {c['final_corrupt']}")
    if c["conflict"]:
        print(f"⚠️ 同名不同内容 {c['conflict']} 个，未覆盖", file=sys.stderr)
        return 1
    return 0


# ─── 赛程与比分来源（只读）───────────────────────────────────────────────────
def _names(name: str | None, team_id=None) -> set[str]:
    out = {str(name)} if name else set()
    if team_id is not None and name:
        from bot import config
        out.add(config.team_label(team_id, name))
    return {n for n in out if n}


def _fixture_row(fid, home, away, commence, home_id=None, away_id=None, source="") -> dict | None:
    kick = _utc(commence)
    if fid is None or kick is None:
        return None
    return {"id": int(fid), "home": _names(home, home_id), "away": _names(away, away_id),
            "kickoff": kick, "source": source}


def load_db_fixtures(db: Path) -> list[dict]:
    """只读打开数据库，读 fixtures / fixtures_archive 中存在的表。"""
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        out = []
        for table in ("fixtures", "fixtures_archive"):
            if table not in tables:
                continue
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            ids = ", home_team_id, away_team_id" if {"home_team_id", "away_team_id"} <= cols else ""
            for r in conn.execute(f"SELECT fixture_id, home_team, away_team, commence_utc{ids} FROM {table}"):
                row = _fixture_row(r[0], r[1], r[2], r[3], *(r[4:6] if ids else ()), source=table)
                if row:
                    out.append(row)
        return out
    finally:
        conn.close()


def _cache_files(folder: Path | None) -> list[Path]:
    return sorted(Path(folder).glob("*.json")) if folder else []


def load_fixture_cache(folder: Path | None) -> tuple[list[dict], dict[int, list[dict]]]:
    """旧 fixtures_by_date：home/away 是队名，gh/ga 为最终进球，ft 为常规时间。"""
    rows: list[dict] = []
    by_id: dict[int, list[dict]] = {}
    for f in _cache_files(folder):
        for x in json.loads(f.read_text(encoding="utf-8")):
            if not isinstance(x, dict) or x.get("id") is None:
                continue
            row = _fixture_row(x["id"], x.get("home"), x.get("away"), x.get("date"), source="fixtures_cache")
            if row:
                rows.append(row)
            by_id.setdefault(int(x["id"]), []).append(x)
    return rows, by_id


def load_scores_cache(folder: Path | None) -> dict[int, list[dict]]:
    """旧 scores_by_date：home/away 是进球数。只按 ID 关联。"""
    out: dict[int, list[dict]] = {}
    for f in _cache_files(folder):
        for x in json.loads(f.read_text(encoding="utf-8")):
            if isinstance(x, dict) and x.get("id") is not None:
                out.setdefault(int(x["id"]), []).append(x)
    return out


def _goal(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def norm_fixture_cache(x: dict) -> dict:
    ft = x.get("ft") if isinstance(x.get("ft"), dict) else {}
    return {"id": int(x["id"]), "status": x.get("status"), "home": _goal(x.get("gh")),
            "away": _goal(x.get("ga")), "ft_home": _goal(ft.get("home")),
            "ft_away": _goal(ft.get("away")), "source": "fixtures_by_date"}


def norm_scores_cache(x: dict) -> dict:
    return {"id": int(x["id"]), "status": x.get("status"), "home": _goal(x.get("home")),
            "away": _goal(x.get("away")), "ft_home": _goal(x.get("ft_home")),
            "ft_away": _goal(x.get("ft_away")), "source": "scores_by_date"}


def norm_api(entry: dict | None, fid: int) -> dict | None:
    """fetch_fixture_result 的 response[0]：返回的 fixture.id 必须等于请求的 ID。"""
    if not isinstance(entry, dict):
        return None
    fixture = entry.get("fixture") or {}
    if fixture.get("id") != fid:
        return None
    goals = entry.get("goals") or {}
    ft = (entry.get("score") or {}).get("fulltime") or {}
    return {"id": fid, "status": (fixture.get("status") or {}).get("short"),
            "home": _goal(goals.get("home")), "away": _goal(goals.get("away")),
            "ft_home": _goal(ft.get("home")), "ft_away": _goal(ft.get("away")), "source": "api"}


def settle_status(recs: list[dict]) -> tuple[tuple[int, int] | None, str, dict | None]:
    """多来源 → (常规时间比分, 原因, 采用的记录)。多个已结算来源不一致为 score_conflict，不按优先级覆盖。"""
    from scripts.backtest_hypotheses import regular_score
    if not recs:
        return None, "no_source", None
    settled: dict[tuple[int, int], dict] = {}
    reasons = []
    for rec in recs:
        score, reason = regular_score(rec)
        if score is None:
            reasons.append(reason)
        else:
            settled.setdefault(score, rec)
    if len(settled) > 1:
        return None, "score_conflict", None
    if settled:
        score, rec = next(iter(settled.items()))
        return score, "ok", rec
    for reason in ("void", "extra_time_without_fulltime", "not_final", "no_score"):
        if reason in reasons:
            return None, reason, None
    return None, reasons[0], None


class Sources:
    """inventory / scores 共用的只读来源。"""

    def __init__(self, store: Path, db: Path | None, fixtures_cache: Path | None,
                 scores_cache: Path | None) -> None:
        self.store = store
        self.db_rows = load_db_fixtures(db) if db else []
        self.cache_rows, self.cache_by_id = load_fixture_cache(fixtures_cache)
        self.scores_by_id = load_scores_cache(scores_cache)
        self.has_db = db is not None
        self.by_id: dict[int, list[dict]] = defaultdict(list)
        for row in self.db_rows + self.cache_rows:
            self.by_id[row["id"]].append(row)

    def match_pool(self) -> list[dict]:
        """无比赛 ID 时的匹配池：只读库与旧 fixtures_by_date 一起找，不同来源的相同 ID 合并，
        不同 ID 视为歧义（不挑一个）。"""
        return self.db_rows + self.cache_rows

    def result_records(self, fid: int) -> list[dict]:
        recs = []
        stored = confidence.load_result(self.store, fid)
        if stored:
            recs.append(stored)
        recs += [norm_scores_cache(x) for x in self.scores_by_id.get(fid, [])]
        recs += [norm_fixture_cache(x) for x in self.cache_by_id.get(fid, [])]
        return recs


def match_fixture(pool: list[dict], date_cst: str | None, minute: str, home: str,
                  away: str) -> tuple[int | None, str, str]:
    """东八区开球日期 + 主队 + 客队精确匹配（先原名，再规范名），唯一且非空才关联。
    有开球分钟就核对分钟。重名、冲突、主客互换、无匹配都只记缺口，不用相似度兜底。
    返回 (fixture_id, 原因, 来源)。"""
    if not date_cst or not home or not away:
        return None, "fixture_unmatched", ""
    day = [r for r in pool if r["kickoff"].astimezone(CST).strftime("%Y-%m-%d") == date_cst]

    def hit(names: set[str], want: str, norm: bool) -> bool:
        if not norm:
            return want in names
        key = bt._norm_team(want)
        return bool(key) and any(bt._norm_team(n) == key for n in names)

    for norm in (False, True):
        found = [r for r in day if hit(r["home"], home, norm) and hit(r["away"], away, norm)]
        ids = {r["id"] for r in found}
        if len(ids) > 1:
            return None, "fixture_ambiguous", ""
        if found:
            kicks = {r["kickoff"] for r in found}
            if len(kicks) > 1:
                return None, "kickoff_conflict", ""
            kick = next(iter(kicks)).astimezone(CST).strftime("%H:%M")
            if minute and kick != minute.zfill(5):
                return None, "kickoff_minute_mismatch", ""
            return found[0]["id"], "ok", "+".join(sorted({r["source"] for r in found}))
    if any(hit(r["home"], away, n) and hit(r["away"], home, n) for r in day for n in (False, True)):
        return None, "home_away_swapped", ""
    return None, "fixture_unmatched", ""


# ─── 影子倾向原表核对 ────────────────────────────────────────────────────────
def _play_key(text: str) -> str:
    return re.sub(r"\s+", " ", bt._plain(text)).strip()


def verify_lean(text: str, lean: dict, home: str, away: str) -> tuple[str, list[str], dict | None]:
    """影子倾向必须能在第 8 节原表里按原始 ID 找到唯一一行，玩法与展示精度赔率一致，
    且是表首一对互为镜像的让球主线。返回 (verified|main_line_unverified, 原因, 原表那一行)。"""
    tables = bt.section8_tables(bt._section(text, "8"), home, away)
    if not tables:
        return "main_line_unverified", ["no_table"], None
    with_ids = [rows for rows in tables if any(r["candidate_id"] for r in rows)]
    if not with_ids:
        return "main_line_unverified", ["no_candidate_ids"], None
    hits = [(rows, r) for rows in with_ids for r in rows if r["candidate_id"] == lean["id"]]
    if not hits:
        return "main_line_unverified", ["id_not_found"], None
    checked = [(rows, row, _row_reasons(rows, row, lean, home, away)) for rows, row in hits]
    full = [(rows, row) for rows, row, reasons in checked if not reasons]
    if len({(r["play"], r["odds"]) for _rows, r in full}) == 1:
        return "verified", [], full[0][1]                  # 唯一可证明匹配（多张相同表视为同一行）
    if full:
        return "main_line_unverified", ["id_ambiguous"], None
    if len(checked) > 1:
        return "main_line_unverified", ["id_ambiguous"], None
    return "main_line_unverified", checked[0][2], checked[0][1]


def _row_reasons(rows: list[dict], row: dict, lean: dict, home: str, away: str) -> list[str]:
    reasons = []
    if _play_key(row["play"]) != _play_key(lean["play"]):
        reasons.append("play_mismatch")
    if round(lean["odds"], row["odds_dp"]) != round(row["odds"], row["odds_dp"]):
        reasons.append("odds_mismatch")
    lean_cls = bt.classify_play(lean["play"], home, away)
    if not lean_cls or lean_cls != row["cls"]:
        reasons.append("cls_mismatch")
    pair = rows[:2]
    mirrored = (len(pair) == 2 and all(r["cls"] and r["cls"]["market"] == "ah" for r in pair)
                and {pair[0]["cls"]["side"], pair[1]["cls"]["side"]} == {"home", "away"}
                and abs(pair[0]["cls"]["line"] + pair[1]["cls"]["line"]) < 1e-9)
    if not mirrored or not any(r is row for r in pair):
        reasons.append("not_main_pair")
    return reasons


# ─── A 与 V2 对齐、两者关系（计划第 5 节）─────────────────────────────────────
_CLS_TO_V2 = {"ah": "ah", "1x2": "h2h", "ou": "ou", "tt_home": "ou_home", "tt_away": "ou_away", "btts": "btts"}
_LINED = ("ah", "ou", "ou_home", "ou_away")


def cls_key(cls: dict | None) -> list | None:
    """classify_play 的结构化结果 → V2 主键 [market, side, line]（选中方有符号盘口）。"""
    if not cls or cls.get("market") not in _CLS_TO_V2:
        return None
    market = _CLS_TO_V2[cls["market"]]
    return [market, cls.get("side"), float(cls["line"]) if market in _LINED else None]


def _same_key(a: list | None, b: list | None) -> bool:
    if not a or not b or a[0] != b[0] or a[1] != b[1]:
        return False
    return (a[2] is None and b[2] is None) or (
        a[2] is not None and b[2] is not None and abs(float(a[2]) - float(b[2])) < 1e-9)


def align_a(a: dict, pricing: dict | None) -> dict:
    """在 pricing_v2.rows 里按保留正负号的玩法文本找唯一一行，并与 classify_play 的结构化结果核对。
    冲突或多行 ambiguous_key，无对应行 unmatched_line，不就近替换盘口。只记录，不改 A 原始分数。"""
    from bot.typesafe_decisions import play_match_key
    out = {"status": "no_pricing_v2", "reasons": [], "key": None, "v2_main_changed": False}
    if a.get("status") != "verified":
        out["reasons"].append("main_line_unverified")
    if not isinstance(pricing, dict):
        out["reasons"].append("no_pricing_v2")
        return out
    rows = [r for r in (pricing.get("rows") or []) if isinstance(r, dict)]
    want = play_match_key(a["play"])
    hits = [r for r in rows if play_match_key(str(r.get("play") or "")) == want]
    key = cls_key(a.get("cls"))
    if len(hits) != 1:
        out["status"] = "ambiguous_key" if hits else "unmatched_line"
        out["reasons"].append(out["status"])
        return out
    row = hits[0]
    v2_key = [row.get("market"), row.get("side"), row.get("line")]
    if not _same_key(key, v2_key):
        out["status"] = "ambiguous_key"
        out["reasons"].append("ambiguous_key")
        return out
    s_base = confidence.clean_states(row.get("s_base"))
    s_fund = confidence.clean_states(row.get("s_fund"))
    s_final = confidence.clean_states(row.get("s_final"))
    m = confidence.direction_value(s_base)
    fund_m = confidence.direction_value(s_fund)
    if m is None or fund_m is None:
        support = "unknown"
    else:
        diff = fund_m - m
        support = "fund_more_positive" if diff > 1e-9 else "fund_less_positive" if diff < -1e-9 else "equal"
    pinput = pricing.get("input") if isinstance(pricing.get("input"), dict) else {}
    out.update({
        "status": "matched", "key": v2_key, "id": row.get("id"),
        "v2_main_changed": not any(r is row for r in rows[:2]),
        "odds_ref": row.get("odds_ref"), "book": row.get("book"), "p_market": row.get("p_market"),
        "s_base": s_base, "s_fund": s_fund, "s_final": s_final, "base_source": row.get("base_source"),
        "pool_status": row.get("pool_status"), "weight_effective": pinput.get("weight_effective"),
        "m": m, "support": support})
    if row.get("s_base") is not None and s_base is None:
        out["reasons"].append("bad_states")
    if out["v2_main_changed"]:
        out["reasons"].append("v2_main_changed")
    return out


def relation(a: dict | None, final: dict | None, b: dict, home: str, away: str) -> str:
    """A 与正式选项的关系，按 no_a / pass / unaligned / same / opposite / other 顺序取第一个。
    只按玩法主键比较，不按跨表的 C 编号。opposite 仅指同场同亚盘、主客相反且有符号盘口互为相反数。"""
    if a is None:
        return "no_a"
    if final and final.get("pass") is True:
        return "pass"
    if not final:
        return "unaligned"
    a_key = a.get("v2", {}).get("key") if a.get("v2", {}).get("status") == "matched" else (
        cls_key(a.get("cls")) if a.get("status") == "verified" else None)
    f_key = b.get("key") or cls_key(bt.classify_play(str(final.get("play") or ""), home, away))
    if not a_key or not f_key:
        return "unaligned"
    if _same_key(a_key, f_key):
        return "same"
    if (a_key[0] == f_key[0] == "ah" and a_key[1] != f_key[1] and a_key[2] is not None
            and f_key[2] is not None and abs(float(a_key[2]) + float(f_key[2])) < 1e-9):
        return "opposite"
    return "other"


# ─── inventory ───────────────────────────────────────────────────────────────
def _snapshot_refs(text: str) -> list[dict]:
    out = []
    for m in _SNAPSHOT_REF_RE.finditer(text or ""):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def _decision_mode(ctx: dict, pricing: dict | None) -> str:
    if ctx.get("origin") == "live":
        return str(ctx.get("decision_mode") or "not_recorded")
    strategy = ((pricing or {}).get("observation") or {}).get("strategy")
    return {"v2_observe": "observe", "v2_active": "active"}.get(strategy, "not_recorded")


def _check_snapshot(db: Path | None, sid: int, fid: int, kickoff: datetime | None,
                    asof: datetime | None) -> str:
    """按报告绑定的 id + fixture_id 查快照，核对开球时间与 captured_utc ≤ asof。无库为 unverified。"""
    if db is None:
        return "unverified"
    conn = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "fundamental_snapshots" not in tables:
            return "missing_in_db"
        row = conn.execute("SELECT kickoff_utc, captured_utc FROM fundamental_snapshots "
                           "WHERE id=? AND fixture_id=?", (sid, fid)).fetchone()
    finally:
        conn.close()
    if row is None:
        return "missing_in_db"
    if kickoff is not None and _utc(row[0]) != kickoff:
        return "kickoff_mismatch"
    if asof is None:
        return "asof_unknown"
    captured = _utc(row[1])
    return "verified" if captured is not None and captured <= asof else "captured_after_asof"


def derive(record_id: str, env: dict, sources: Sources, db: Path | None) -> tuple[dict, list[dict]]:
    """一条存档 → 清单行与缺口。只读，不写任何来源。"""
    gaps: list[dict] = []
    ctx = env["context"]
    text = _strip_bom(env["report"])
    status, final = final_status(text)
    final = final or {}
    pricing = final.get("pricing_v2") if isinstance(final.get("pricing_v2"), dict) else None
    pinput = (pricing or {}).get("input") or {}
    obs = (pricing or {}).get("observation") or {}
    pseudo = f"{ctx.get('date_dir') or 'unknown'}/{ctx.get('file_name') or 'unknown_vs_unknown_report.md'}"
    parsed = bt.extract_one(pseudo, text) or {}
    home, away = parsed.get("home", ""), parsed.get("away", "")

    def gap(stage: str, reason: str, fid=None) -> None:
        gaps.append({"record_id": record_id, "fixture_id": fid, "stage": stage, "reason": reason})

    if status != "ok":
        gap("final", f"final_{status}")

    # 比赛身份：在线 context、定价输入、快照引用逐个核对；冲突不回退模糊匹配
    claims = {}
    if isinstance(ctx.get("fixture_id"), int):
        claims["context"] = ctx["fixture_id"]
    if isinstance(pinput.get("fixture_id"), int):
        claims["pricing_input"] = pinput["fixture_id"]
    refs = _snapshot_refs(text)
    ref_fids = {r.get("fixture_id") for r in refs if isinstance(r.get("fixture_id"), int)}
    if len(ref_fids) == 1:
        claims["snapshot_ref"] = next(iter(ref_fids))
    fixture_id, fixture_source = None, ""
    if len(ref_fids) > 1 or len(set(claims.values())) > 1:
        gap("fixture", "fixture_conflict")
    elif claims:
        fixture_id = next(iter(claims.values()))
        fixture_source = "+".join(sorted(claims))
    else:
        fid, reason, source = match_fixture(sources.match_pool(), parsed.get("kickoff_date"),
                                            parsed.get("kickoff_time", ""), home, away)
        if fid is None:
            gap("fixture", reason)
        else:
            fixture_id, fixture_source = fid, f"match:{source}"

    # 开球时间：机器来源互相核对，改期对不上列 kickoff_conflict
    kick_claims = [t for t in (_utc(ctx.get("kickoff_utc")), _utc(pinput.get("kickoff_utc"))) if t]
    if fixture_id is not None:
        kick_claims += [r["kickoff"] for r in sources.by_id.get(fixture_id, [])]
    kickoff = kick_claims[0] if kick_claims else None
    kickoff_conflict = len(set(kick_claims)) > 1
    if kickoff_conflict:
        gap("kickoff", "kickoff_conflict", fixture_id)
        kickoff = None

    # 定稿时间：旧记录没有真实定稿时刻 → legacy_unknown，不用文件时间或快照时间代替
    predicted = _utc(ctx.get("predicted_utc"))
    asof = _utc(pinput.get("asof_utc"))
    if ctx.get("origin") != "live" or predicted is None:
        time_status = "legacy_unknown"
    elif kickoff_conflict or kickoff is None:
        time_status = "conflict"
        gap("time", "kickoff_unknown" if not kickoff_conflict else "kickoff_conflict", fixture_id)
    elif predicted >= kickoff:
        time_status = "late"
        gap("time", "predicted_after_kickoff", fixture_id)
    else:
        time_status = "verified_prematch"
        if pricing is not None:
            quotes = [_utc(q.get("snapshot")) for q in (pricing.get("quotes") or []) if isinstance(q, dict)]
            if pinput.get("run_kind") != "prematch":
                time_status, why = "conflict", "run_kind_not_prematch"
            elif asof is None or asof > predicted:
                time_status, why = "conflict", "asof_after_predicted"
            elif any(q is None or q > asof for q in quotes):
                time_status, why = "conflict", "quote_after_asof"
            else:
                why = ""
            if why:
                gap("time", why, fixture_id)

    # 快照：已存引用 / 实际可回放性 / 独立模型输入状态分开记录
    snapshot_id = None
    if not refs:
        snapshot_status = "no_ref"
    elif fixture_id is None:
        snapshot_status = "ref_unchecked"
    else:
        from bot import fundamentals
        snapshot_id = fundamentals.parse_snapshot_ref(text, fixture_id)
        if snapshot_id is None:
            snapshot_status = "ref_conflict"
            gap("snapshot", "ref_conflict", fixture_id)
        else:
            snapshot_status = _check_snapshot(db, snapshot_id, fixture_id, kickoff, asof or predicted)

    # 版本：只认最终出稿模型与已核对指纹；缺证据记 unknown，不用当前默认值填补
    prints = bt.rule_fingerprints(text)
    input_version, lean_version = bt.rule_versions(prints["rules_sha"], prints["staking_sha"])
    if ctx.get("origin") == "live":
        input_version = str(ctx.get("input_version") or bt.UNKNOWN)
        lean_version = str(ctx.get("lean_version") or bt.UNKNOWN)
    writer_model = str(final.get("writer_model") or "") or bt.UNKNOWN
    if input_version == bt.UNKNOWN:
        gap("version", "input_version_unknown", fixture_id)

    # A：影子倾向原值 + 原表主线核对（不从正文补分）
    lean = bt._lean_from_final(final)
    a = None
    if lean is None and "lean" in final:
        gap("a", "lean_invalid", fixture_id)
    if lean is not None:
        a_status, reasons, table_row = verify_lean(text, lean, home, away)
        a = {"id": lean["id"], "play": lean["play"], "odds_a": lean["odds"],
             "odds_table": (table_row or {}).get("odds"),
             "p_market_display": (table_row or {}).get("p_market"),
             "conf": lean["conf"], "cls": bt.classify_play(lean["play"], home, away),
             "status": a_status, "reasons": reasons}
        for reason in reasons:
            gap("a", reason, fixture_id)

    row = {
        "record_id": record_id, "report_sha256": env["report_sha256"],
        "origin": ctx.get("origin"), "kind": ctx.get("kind"),
        "audience": ctx.get("audience") if ctx.get("audience") in ("admin", "visitor") else None,
        "is_custom": ctx.get("is_custom") if ctx.get("origin") == "live" else None,
        "fixture_id": fixture_id, "fixture_source": fixture_source,
        "kickoff_date_cst": parsed.get("kickoff_date"),
        "kickoff_utc": _iso(kickoff), "predicted_utc": _iso(predicted), "asof_utc": _iso(asof),
        "time_status": time_status,
        "writer_model": writer_model, "lean_version": lean_version, "input_version": input_version,
        "rules_sha": prints["rules_sha"], "staking_sha": prints["staking_sha"],
        "snapshot_id": snapshot_id, "snapshot_status": snapshot_status,
        "form_status": str(pinput.get("form_status") or "not_recorded"),
        "decision_mode": _decision_mode(ctx, pricing),
        "pricing_version": str((pricing or {}).get("version") or "not_recorded"),
        "policy": obs.get("policy"), "weight": pinput.get("weight"),
        "weight_effective": pinput.get("weight_effective"),
        "b_version": ctx.get("b_version"),
        "final_status": status, "final": {k: final.get(k) for k in FINAL_FIELDS} if status == "ok" else None,
        "a": a,
    }
    # P1：A 与 V2 对齐（第 5 节）、B 正式选项复核（第 6 节）、观察第一名与两者关系。A、B 互不读取对方。
    if a is not None:
        a["v2"] = align_a(a, pricing)
        for reason in a["v2"]["reasons"]:
            gap("a_v2", reason, fixture_id)
    row["b"] = confidence.describe_selection(final if status == "ok" else None)
    top = obs.get("top") if isinstance(obs.get("top"), dict) else None
    row["observation_top"] = ({"id": top.get("id"), "key": top.get("key"), "play": top.get("play")}
                              if top else None)
    row["relation"] = relation(a, row["final"], row["b"], home, away)
    row["analysis_group"] = {k: row[k] for k in A_GROUP_FIELDS}
    return row, gaps


def _rank(row: dict) -> tuple:
    """同组择一：在线优先、管理员优先、赛前完成时间升序（未知排最后）、record_id 升序。"""
    return (row["origin"] != "live", row["audience"] != "admin",
            row["predicted_utc"] is None, row["predicted_utc"] or "", row["record_id"])


def select_primary(rows: list[dict]) -> None:
    """先按相同原稿摘要识别镜像副本，再按 fixture_id + 模型 + 输入版本 + 评分版本 + kind 取一条历史代表。
    先保存全部记录再选主样本；未选中的只加原因，不删除。"""
    for row in rows:
        row["primary"], row["exclusion_reasons"], row["mirror_of"] = False, [], None
    by_sha: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_sha[row["report_sha256"]].append(row)
    for copies in by_sha.values():
        keep = min(copies, key=_rank)
        for row in copies:
            if row is not keep:
                row["mirror_of"] = keep["record_id"]
                row["exclusion_reasons"].append("mirror_copy")
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows:
        if row["mirror_of"]:
            continue
        if row["fixture_id"] is None:
            row["exclusion_reasons"].append("no_fixture_id")
            continue
        groups[(row["fixture_id"], row["writer_model"], row["input_version"], row["lean_version"],
                row["kind"])].append(row)
    for members in groups.values():
        keep = min(members, key=_rank)
        keep["primary"] = True
        for row in members:
            if row is not keep:
                row["exclusion_reasons"].append("duplicate_rerun")
    for row in rows:
        if row["a"] is None:
            row["exclusion_reasons"].append("no_a")
        elif row["a"]["status"] != "verified":
            row["exclusion_reasons"].append("main_line_unverified")
        if row["time_status"] == "legacy_unknown":
            row["exclusion_reasons"].append("legacy_time")


def _histogram(confs: list[int]) -> str:
    counts = Counter(confs)
    return "、".join(f"{k}×{counts[k]}" for k in sorted(counts)) or "—"


def _group_label(g: dict) -> str:
    return " ｜ ".join(f"{k}={g[k]}" for k in A_GROUP_FIELDS)


def inventory_md(rows: list[dict], gaps: list[dict], record_issues: Counter, run: str) -> list[str]:
    """清单正文：份数、唯一场数、重复、分组分数分布、缺口与已结算数量。不含任何比分或收益。"""
    fids = {r["fixture_id"] for r in rows if r["fixture_id"] is not None}
    lean_rows = [r for r in rows if r["a"]]
    md = [f"# 置信度研究盘点 {run}", "",
          "- 只读盘点：只列份数、身份、版本、原始分数分布与缺口，不含任何赛果信息",
          "", "## 1. 份数与身份", "",
          f"- 存档记录 {len(rows)} 份；记录校验异常 {sum(record_issues.values())} 份",
          f"- 已确认唯一比赛 {len(fids)} 场；无比赛 ID {sum(r['fixture_id'] is None for r in rows)} 份",
          f"- 镜像副本（相同原稿）{sum(bool(r['mirror_of']) for r in rows)} 份；"
          f"同场重跑 {sum('duplicate_rerun' in r['exclusion_reasons'] for r in rows)} 份；"
          f"历史代表 {sum(r['primary'] for r in rows)} 份",
          "- 来源：" + "；".join(f"{k} {v}" for k, v in sorted(Counter(
              f"{r['origin']}/{r['kind']}/{r['audience']}" for r in rows).items())),
          "- 定稿时间：" + "；".join(f"{k} {v}" for k, v in sorted(Counter(
              r["time_status"] for r in rows).items())),
          "- 快照：" + "；".join(f"{k} {v}" for k, v in sorted(Counter(
              r["snapshot_status"] for r in rows).items())),
          "", "## 2. 版本分布（出稿模型｜输入版本｜评分版本）", "",
          "| 出稿模型 | 输入版本 | 评分版本 | CLAUDE.md | 资金规则 | 份数 | 含 A |",
          "|---|---|---|---|---|---|---|"]
    versions = Counter((r["writer_model"], r["input_version"], r["lean_version"], r["rules_sha"] or "—",
                        r["staking_sha"] or "—") for r in rows)
    with_a = Counter((r["writer_model"], r["input_version"], r["lean_version"], r["rules_sha"] or "—",
                      r["staking_sha"] or "—") for r in lean_rows)
    for key, n in sorted(versions.items(), key=lambda kv: (-kv[1], kv[0])):
        md.append(f"| {' | '.join(key)} | {n} | {with_a[key]} |")
    md += ["", "## 3. A 原始分数分布（按分析组，不含结果）", ""]
    if not lean_rows:
        md += ["暂无样本", ""]
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in lean_rows:
        groups[_group_label(r["analysis_group"])].append(r)
    for label, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        confs = [r["a"]["conf"] for r in items]
        primary = [r["a"]["conf"] for r in items if r["primary"]]
        md += [f"- 组：{label}",
               f"  - 份数 {len(items)}（历史代表 {len(primary)}）；原表主线核对通过 "
               f"{sum(r['a']['status'] == 'verified' for r in items)}",
               f"  - 分数：{_histogram(confs)}；总分 {sum(confs)}，≥60 共 {sum(c >= 60 for c in confs)}",
               f"  - 六桶：" + "、".join(
                   f"{name} {sum(bt.lean_bucket(c) == name for c in confs)}"
                   for _lo, _hi, name in bt.LEAN_BUCKETS)]
    finals = [r for r in rows if r["final"]]
    md += ["", "## 4. 正式决定（原始字段，不评级）", "",
           f"- 有效定稿 {len(finals)} 份：PASS {sum(r['final']['pass'] is True for r in finals)}，"
           f"探索 {sum(r['final']['tier'] == 'explore' for r in finals)}，"
           f"价值 {sum(r['final']['tier'] == 'value' for r in finals)}",
           "- A 与正式选项关系（按玩法主键，不按跨表编号）：" + "；".join(
               f"{k} {v}" for k, v in sorted(Counter(r["relation"] for r in rows).items())), ""]
    md += ["## 4b. A 与 V2 对齐覆盖（分母 = 含 A 的记录）", "",
           f"- 含 A {len(lean_rows)} 份：" + ("；".join(f"{k} {v}" for k, v in sorted(Counter(
               r["a"]["v2"]["status"] for r in lean_rows).items())) or "无"),
           f"- V2 主线已变 {sum(r['a']['v2']['v2_main_changed'] for r in lean_rows)} 份；"
           "独立模型相对市场：" + ("；".join(f"{k} {v}" for k, v in sorted(Counter(
               r["a"]["v2"].get("support", "unknown") for r in lean_rows
               if r["a"]["v2"]["status"] == "matched").items())) or "无"),
           "", "## 4c. B 正式选项复核（分母 = 全部记录，b_version 见各行）", "",
           "- 状态：" + "；".join(f"{k} {v}" for k, v in sorted(Counter(
               r["b"]["status"] for r in rows).items())),
           "- 可评级玩法（有 V2 主键）：" + ("；".join(f"{k} {v}" for k, v in sorted(Counter(
               r["b"]["key"][0] for r in rows if r["b"].get("key")).items())) or "无"),
           f"- 观察第一名与正式选项不同 {sum(bool(r['observation_top']) and r['observation_top'].get('key') != r['b'].get('key') for r in rows)} 份"
           "（只作对照，不补选、不替代正式选项）",
           "", "## 5. 赛果可用性（只计数）", ""]
    for label, subset in (("全部记录", rows), ("历史代表", [r for r in rows if r["primary"]])):
        status = Counter(r.get("result_status") or "no_fixture_id" for r in subset)
        md.append(f"- {label} {len(subset)} 份：已可结算 {status.get('ok', 0)}；其余："
                  + ("；".join(f"{k} {v}" for k, v in sorted(status.items()) if k != "ok") or "无"))
    md.append("")
    md += ["## 6. 缺口", ""]
    by_reason = Counter(f"{g['stage']}/{g['reason']}" for g in gaps)
    md += [f"- {k}：{v}" for k, v in sorted(by_reason.items())] or ["- 无"]
    if record_issues:
        md += [f"- record/{k}：{v}" for k, v in sorted(record_issues.items())]
    return md + [""]


def _check_run_name(run: str) -> bool:
    return bool(_RUN_RE.fullmatch(run or "")) and run not in (".", "..")


def _optional_dir(value: str, label: str) -> tuple[Path | None, str]:
    if not value:
        return None, ""
    path = Path(value)
    return (path, "") if path.is_dir() else (None, f"{label} 不存在：{value}")


def cmd_inventory(args) -> int:
    store = Path(args.store)
    if not _check_run_name(args.run):
        return _fail("--run 只能是一个目录名（字母数字开头，可含 . _ -）")
    run_dir = store / "runs" / args.run
    if run_dir.exists():
        return _fail(f"盘点目录已存在：runs/{args.run}；请使用新的 --run 名称")
    db = Path(args.db) if args.db else None
    if db is not None and not db.is_file():
        return _fail(f"数据库不存在：{args.db}")
    fixtures_cache, err1 = _optional_dir(args.fixtures_cache, "--fixtures-cache")
    scores_cache, err2 = _optional_dir(args.scores_cache, "--scores-cache")
    if err1 or err2:
        return _fail(err1 or err2)
    sources = Sources(store, db, fixtures_cache, scores_cache)
    rows, gaps, issues = [], [], Counter()
    for record_id, env, status in confidence.iter_records(store):
        if status != "ok":
            issues[status] += 1
            gaps.append({"record_id": record_id, "fixture_id": None, "stage": "record", "reason": status})
            continue
        row, row_gaps = derive(record_id, env, sources, db)
        rows.append(row)
        gaps += row_gaps
    select_primary(rows)
    for row in rows:
        if row["fixture_id"] is None:
            row["result_status"] = "no_fixture_id"
            continue
        _score, reason, _rec = settle_status(sources.result_records(row["fixture_id"]))
        row["result_status"] = reason
    rows.sort(key=lambda r: (r["kickoff_utc"] or "~", r["fixture_id"] or 0, r["record_id"]))
    inputs = {"db": str(db.resolve()) if db else None,
              "fixtures_cache": str(fixtures_cache.resolve()) if fixtures_cache else None,
              "scores_cache": str(scores_cache.resolve()) if scores_cache else None,
              "created_utc": _iso(datetime.now(timezone.utc))}
    (store / "runs").mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{args.run}-", dir=store / "runs"))
    with open(tmp / "samples.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(confidence.canonical_json(row) + "\n")
    with open(tmp / "gaps.jsonl", "w", encoding="utf-8", newline="\n") as f:
        for g in gaps:
            f.write(confidence.canonical_json(g) + "\n")
    (tmp / "inputs.json").write_text(json.dumps(inputs, ensure_ascii=False, indent=1) + "\n",
                                     encoding="utf-8")
    (tmp / "inventory.md").write_text("\n".join(inventory_md(rows, gaps, issues, args.run)),
                                      encoding="utf-8")
    try:
        tmp.rename(run_dir)
    except OSError:
        return _fail(f"盘点目录已存在：runs/{args.run}；请使用新的 --run 名称")
    print(f"盘点完成：runs/{args.run}（记录 {len(rows)}，缺口 {len(gaps)}）")
    return 0


# ─── scores ──────────────────────────────────────────────────────────────────
def _load_run(store: Path, run: str) -> tuple[list[dict], dict] | None:
    run_dir = store / "runs" / run
    if not _check_run_name(run) or not (run_dir / "samples.jsonl").is_file() \
            or not (run_dir / "inputs.json").is_file():
        return None
    rows = [json.loads(line) for line in (run_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()]
    return rows, json.loads((run_dir / "inputs.json").read_text(encoding="utf-8"))


def cmd_scores(args) -> int:
    store = Path(args.store)
    if args.fetch and (args.limit is None or args.limit <= 0):
        return _fail("--fetch 必须同时给出正整数 --limit")
    if args.limit is not None and not args.fetch:
        return _fail("--limit 只能与 --fetch 一起使用")
    loaded = _load_run(store, args.run)
    if loaded is None:
        return _fail(f"找不到盘点 runs/{args.run}（先运行 inventory）")
    rows, inputs = loaded
    sources = Sources(store, None,
                      Path(inputs["fixtures_cache"]) if inputs.get("fixtures_cache") else None,
                      Path(inputs["scores_cache"]) if inputs.get("scores_cache") else None)
    now = datetime.now(timezone.utc)
    skipped: Counter = Counter()
    targets: dict[int, datetime] = {}
    for row in rows:
        if not (row.get("a") or row.get("final")):
            continue
        fid, kick = row.get("fixture_id"), _utc(row.get("kickoff_utc"))
        if fid is None:
            skipped["no_fixture_id"] += 1
        elif kick is None:
            skipped["kickoff_unknown"] += 1
        elif kick > now:
            skipped["not_started"] += 1
        else:
            targets[fid] = min(kick, targets.get(fid, kick))
    order = sorted(targets, key=lambda fid: (targets[fid], fid))
    c: Counter = Counter()
    missing: dict[int, str] = {}
    for fid in order:
        if confidence.load_result(store, fid):
            c["already"] += 1
            continue
        _score, reason, rec = settle_status(sources.result_records(fid))
        if reason == "ok":
            confidence.save_result(store, rec)
            c["copied"] += 1
        else:
            missing[fid] = reason
    requests = 0
    if args.fetch:
        from bot import api_client
        for fid in [f for f in order if missing.get(f) in FETCH_REASONS][: args.limit]:
            requests += 1
            try:
                entry = api_client.fetch_fixture_result(fid)
            except Exception as exc:  # noqa: BLE001 — 失败只计数，不写空文件
                missing[fid] = f"request_failed:{type(exc).__name__}"
                continue
            if entry is None:
                missing[fid] = "no_response"
                continue
            rec = norm_api(entry, fid)
            if rec is None:
                missing[fid] = "id_mismatch"
                continue
            _score, reason, used = settle_status(sources.result_records(fid) + [rec])
            if reason == "ok":
                confidence.save_result(store, used)
                c["fetched"] += 1
                del missing[fid]
            else:
                missing[fid] = reason
    reasons = Counter(missing.values())
    print(f"已开球待核对 {len(order)} 场：已有结果 {c['already']}，本次新增 {c['copied'] + c['fetched']}"
          f"（旧缓存 {c['copied']}，接口 {c['fetched']}），仍缺 {len(missing)}")
    if reasons:
        print("仍缺原因：" + "；".join(f"{k} {v}" for k, v in sorted(reasons.items())))
    if skipped:
        print("未纳入：" + "；".join(f"{k} {v}" for k, v in sorted(skipped.items())))
    print(f"本次接口请求 {requests} 次" + ("" if args.fetch else "（离线模式，未联网）"))
    if c["copied"] + c["fetched"]:
        print("补完后请用新的 --run 名称重新运行 inventory")
    return 0


# ─── CLI ─────────────────────────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("freeze", help="只读报告根目录，封存有合法定稿的原稿")
    p.add_argument("--root", action="append", required=True, help="报告根目录，可重复")
    p.add_argument("--store", required=True, help="研究目录（例如 data/confidence）")
    p.set_defaults(func=cmd_freeze)
    p = sub.add_parser("inventory", help="生成一次只读盘点")
    p.add_argument("--store", required=True)
    p.add_argument("--run", required=True, help="新的盘点目录名")
    p.add_argument("--db", default="", help="只读数据库（可选）")
    p.add_argument("--fixtures-cache", default="", help="旧 fixtures_by_date 目录（可选，只读）")
    p.add_argument("--scores-cache", default="", help="旧 scores_by_date 目录（可选，只读）")
    p.set_defaults(func=cmd_inventory)
    p = sub.add_parser("scores", help="按某次盘点补常规时间赛果（默认离线）")
    p.add_argument("--store", required=True)
    p.add_argument("--run", required=True)
    p.add_argument("--fetch", action="store_true", help="允许请求比分接口（须给 --limit）")
    p.add_argument("--limit", type=int, default=None, help="--fetch 时本次最多处理的比赛数")
    p.set_defaults(func=cmd_scores)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

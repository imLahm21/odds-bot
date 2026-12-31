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
_LEGACY_CONF_RE = re.compile(r"(?m)^\s*[-*]?\s*置信度\s*[：:]\s*\d{1,3}")
FINAL_FIELDS = ("selected_id", "tier", "pass", "play", "odds", "stake", "source", "signal",
                "quality", "edge")
A_GROUP_FIELDS = ("kind", "audience", "is_custom", "writer_model", "input_version", "rules_sha",
                  "staking_sha", "decision_mode", "pricing_version", "lean_version")
COMMON_GROUP_FIELDS = A_GROUP_FIELDS[:-1]
B_SCOPE_FIELDS = COMMON_GROUP_FIELDS + ("b_version", "policy", "weight")   # B 组 = 范围 + market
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
    return bt.decision_final_status(text)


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
    """多来源 → (常规时间比分, 原因, 采用的记录)，所有比分都经这里统一裁决。
    多个已结算来源不一致为 score_conflict，不按优先级覆盖，也不再请求第三个来源投票。
    已确认取消（CANC）返回 (None, "void", 取消记录) 供一次性固化；取消与有效比分同时出现也记冲突。
    延期（PST）等其他无效状态仍是 void，但不返回记录，不会被固化成取消。"""
    from scripts.backtest_hypotheses import regular_score
    if not recs:
        return None, "no_source", None
    settled: dict[tuple[int, int], dict] = {}
    reasons = []
    cancelled = None
    for rec in recs:
        score, reason = regular_score(rec)
        if score is None:
            reasons.append(reason)
            if reason == "void" and rec.get("status") == "CANC" and cancelled is None:
                cancelled = rec
        else:
            settled.setdefault(score, rec)
    if len(settled) > 1 or (settled and cancelled is not None):
        return None, "score_conflict", None
    if settled:
        score, rec = next(iter(settled.items()))
        return score, "ok", rec
    if cancelled is not None:
        return None, "void", cancelled
    for reason in ("void", "extra_time_without_fulltime", "not_final", "no_score"):
        if reason in reasons:
            return None, reason, None
    return None, reasons[0], None


def _research_result(recs: list[dict]):
    """补分和选窗共用。只有延期依据时继续等待，确认无效仍单列。"""
    from scripts.backtest_hypotheses import VOID_STATUSES

    result = settle_status(recs)
    if result[1] != "void":
        return result
    codes = {r.get("status") for r in recs if r.get("status") in VOID_STATUSES}
    return (None, "not_final", None) if codes == {"PST"} else result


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
        "eligible": row.get("eligible"),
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
             "table_excluded": (table_row or {}).get("excluded"),     # 身份核对与能否入主检验分开记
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
    if row["b"].get("key"):
        v2 = next((r for r in (pricing or {}).get("rows") or []
                   if isinstance(r, dict) and [r.get("market"), r.get("side"), r.get("line")] == row["b"]["key"]),
                  None)
        row["b"]["edge_base"] = (v2 or {}).get("edge_base")
    row["b_version"] = row["b_version"] or row["b"]["b_version"]
    row["analysis_group"] = {k: row[k] for k in A_GROUP_FIELDS}
    assign_groups(row)
    return row, gaps


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _instant(stamp) -> datetime:
    """排序用的实际 UTC 时刻；无法解析的排在最前（调用处另用 is None 标记把未知排到最后）。
    不按字符串比较：10:00:00Z 与 10:00:00.000001Z 的字典序和实际先后相反。"""
    return _utc(stamp) or _EPOCH


def _rank(row: dict) -> tuple:
    """同组择一：在线优先、管理员优先、赛前完成时刻升序（未知排最后）、record_id 升序。"""
    predicted = _utc(row.get("predicted_utc"))
    return (row["origin"] != "live", row["audience"] != "admin",
            predicted is None, predicted or _EPOCH, row["record_id"])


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


def collect_rows(store: Path, sources: Sources, db: Path | None) -> tuple[list[dict], list[dict], Counter]:
    """逐条读取存档并派生清单行：返回 (rows, gaps, 记录校验异常计数)。只读，不写任何文件。"""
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
    rows.sort(key=lambda r: (_utc(r["kickoff_utc"]) is None, _instant(r["kickoff_utc"]),
                             r["fixture_id"] or 0, r["record_id"]))
    return rows, gaps, issues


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
    rows, gaps, issues = collect_rows(store, Sources(store, db, fixtures_cache, scores_cache), db)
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
    (tmp / "groups.json").write_text(json.dumps(build_groups(rows, gaps), ensure_ascii=False, indent=1) + "\n",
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
def _cancelled(rec: dict) -> dict:
    """已确认取消：沿用 confidence_result/1，四个比分字段一律为 null，保留 id、status、source。"""
    return {"id": rec["id"], "status": "CANC", "home": None, "away": None, "ft_home": None,
            "ft_away": None, "source": rec.get("source")}


def _sources_from_inputs(store: Path, inputs: dict) -> tuple["Sources | None", str]:
    """按某次盘点记下的只读缓存构造来源；缓存后来不可读时提示重做盘点，不当作已核实。"""
    paths = []
    for key in ("fixtures_cache", "scores_cache"):
        value = inputs.get(key)
        if value and not Path(value).is_dir():
            return None, f"盘点时指定的 {key} 已不可读：{value}；请用新的 --run 重做 inventory"
        paths.append(Path(value) if value else None)
    return Sources(store, None, *paths), ""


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
    sources, err = _sources_from_inputs(store, inputs)
    if sources is None:
        return _fail(err)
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
        # 先多来源统一裁决，再决定已有 / 复制 / 待核对 / 待请求；已有本地结果也要与旧缓存核对
        stored = confidence.load_result(store, fid)
        _score, reason, rec = _research_result(sources.result_records(fid))
        if reason == "ok":
            if stored:
                c["already"] += 1
            else:
                confidence.save_result(store, rec)
                c["copied"] += 1
        elif reason == "void" and rec is not None:
            if stored:
                c["cancelled_known"] += 1
            else:
                confidence.save_result(store, _cancelled(rec))
                c["cancelled"] += 1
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
            _score, reason, used = _research_result(sources.result_records(fid) + [rec])
            if reason == "ok":
                confidence.save_result(store, used)
                c["fetched"] += 1
                del missing[fid]
            elif reason == "void" and used is not None:
                confidence.save_result(store, _cancelled(used))
                c["cancelled"] += 1
                del missing[fid]
            else:
                missing[fid] = reason
    reasons = Counter(missing.values())
    print(f"已开球待核对 {len(order)} 场：已有结果 {c['already']}，本次新增 {c['copied'] + c['fetched']}"
          f"（旧缓存 {c['copied']}，接口 {c['fetched']}），仍缺 {len(missing)}")
    if c["cancelled"] + c["cancelled_known"]:
        print(f"已确认取消 {c['cancelled'] + c['cancelled_known']} 场（已存 {c['cancelled_known']}，"
              f"本次新增 {c['cancelled']}），单列，不计有效比分")
    if reasons:
        print("仍缺原因：" + "；".join(f"{k} {v}" for k, v in sorted(reasons.items())))
    if skipped:
        print("未纳入：" + "；".join(f"{k} {v}" for k, v in sorted(skipped.items())))
    print(f"本次接口请求 {requests} 次" + ("" if args.fetch else "（离线模式，未联网）"))
    if c["copied"] + c["fetched"] + c["cancelled"]:
        print("补完后请用新的 --run 名称重新运行 inventory")
    return 0


# ─── P2：分组、预登记与检验（计划第 7~8 节）────────────────────────────────────
# 场数、天数与区间门槛是首版「建议研究门槛」，只在用户确认后由 register --commit-lock 写进锁文件；
# 冻结前的记录只用于分布与覆盖，不用历史收益选规则。检验全程只读本地文件，零网络请求。
RULE_VERSION = "confidence_study/1"
DEFAULTS = {"target_n": 100, "min_days": 20, "seed": 20261214, "reps": 2000}
MIN_PER_GROUP = {"A": 10, "B": 20}
METRIC = {"A": "A1_beta_rank_vs_market", "B": "B1_delta_robust_minus_sensitive"}
MIN_VALID_REPS = 1900
_STATE_OF = {1.0: "win", 0.5: "half_win", 0.0: "push", -0.5: "half_lose", -1.0: "lose"}


def group_id(fields: dict) -> str:
    """排序后组字段规范 JSON 的 SHA-256 前 16 位。"""
    return confidence.sha256_hex(confidence.canonical_json(fields).encode("utf-8"))[:16]


def assign_groups(row: dict) -> None:
    """A 组 = 公共字段 + 评分版本；B 范围 = 公共字段 + 分级版本 + 筛选政策 + 权重，B 组再加正式选项的玩法。
    每条记录都有 A 组与 B 范围（无 A、PASS 也在内，供「首份报告」择一与分母流向）。"""
    a_fields = {k: row[k] for k in A_GROUP_FIELDS}
    b_scope = {k: row[k] for k in B_SCOPE_FIELDS}
    market = (row["b"].get("key") or [None])[0]
    row["a_group_id"] = group_id(a_fields)
    row["b_scope_id"] = group_id(b_scope)
    row["b_market"] = market
    row["b_group_id"] = group_id({**b_scope, "market": market}) if market else None


def build_groups(rows: list[dict], gaps: list[dict]) -> list[dict]:
    """groups.json：A、B 分别列组 ID、组字段全文、唯一场数、缺口、最近开球时间与有效权重分布。"""
    gap_by_record = Counter(g["record_id"] for g in gaps)
    out = []
    for track, key in (("A", "a_group_id"), ("B", "b_group_id")):
        members: dict[str, list[dict]] = defaultdict(list)
        for row in rows:
            if row.get(key):
                members[row[key]].append(row)
        for gid, items in sorted(members.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            first = items[0]
            fields = {k: first[k] for k in (A_GROUP_FIELDS if track == "A" else B_SCOPE_FIELDS)}
            if track == "B":
                fields["market"] = first["b_market"]
            kicks = [r["kickoff_utc"] for r in items if _utc(r["kickoff_utc"])]
            entry = {"group_id": gid, "track": track, "fields": fields, "records": len(items),
                     "unique_fixtures": len({r["fixture_id"] for r in items if r["fixture_id"] is not None}),
                     "gaps": sum(gap_by_record[r["record_id"]] for r in items),
                     "latest_kickoff_utc": max(kicks, key=_instant) if kicks else None,
                     "weight_effective": dict(Counter(str(r["weight_effective"]) for r in items))}
            if track == "A":
                entry["with_a"] = sum(bool(r["a"]) for r in items)
                entry["with_fund"] = sum(bool(r["a"] and r["a"]["v2"].get("s_fund")) for r in items)
            else:
                entry["b_status"] = dict(Counter(r["b"]["status"] for r in items))
                entry["with_fund"] = sum(r["b"].get("fund_status") not in (None, "missing") for r in items)
            out.append(entry)
    return out


def _load_groups(store: Path, run: str) -> list[dict] | None:
    path = store / "runs" / run / "groups.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def lock_digest(body: dict) -> str:
    return confidence.sha256_hex(confidence.canonical_json(
        {k: v for k, v in body.items() if k != "lock_sha256"}).encode("utf-8"))


def cmd_register(args) -> int:
    store = Path(args.store)
    if not _check_run_name(args.study):
        return _fail("--study 只能是一个名称（字母数字开头，可含 . _ -）")
    groups = _load_groups(store, args.run) if _check_run_name(args.run) else None
    if groups is None:
        return _fail(f"找不到盘点 runs/{args.run}/groups.json（先运行 inventory）")
    group = next((g for g in groups if g["group_id"] == args.group and g["track"] == args.track), None)
    if group is None:
        return _fail(f"盘点 {args.run} 里没有 {args.track} 组 {args.group}；从 groups.json 选真实 group_id")
    draft = {"study_id": args.study, "track": args.track,
             "group": {"group_id": group["group_id"], "fields": group["fields"]},
             "rule_version": RULE_VERSION, "primary_metric": METRIC[args.track],
             "target_n": args.target_n, "min_days": args.min_days,
             "min_per_group": args.min_per_group if args.min_per_group is not None else MIN_PER_GROUP[args.track],
             "seed": args.seed, "reps": args.reps, "calibration_run": args.run}
    print(json.dumps(draft, ensure_ascii=False, indent=1))
    print(f"组现状：记录 {group['records']}，唯一比赛 {group['unique_fixtures']}，缺口 {group['gaps']}")
    if group["records"] == 0:
        print("该组尚无真实记录：先补采集缺口，不用虚构的组登记")
        return 1 if args.commit_lock else 0
    if not args.commit_lock:
        print("以上是草案，尚未登记。用户确认模型、输入版本、研究对象与样本门槛后，"
              "用同一命令末尾加 --commit-lock 创建本地锁文件（不做 git commit）。")
        return 0
    path = store / "locks" / f"{args.study}.json"
    if path.exists():
        return _fail(f"锁已存在：locks/{args.study}.json；拒绝覆盖，修改口径请另起 study_id")
    body = {**draft, "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    body["lock_sha256"] = lock_digest(body)
    try:
        confidence.write_once(path, (confidence.canonical_json(body) + "\n").encode("utf-8"))
    except confidence.StoreError as exc:
        return _fail(str(exc))
    print(f"已创建锁 locks/{args.study}.json（{body['lock_sha256'][:16]}）；只计入此后完成且开球更晚的报告")
    return 0


def load_lock(store: Path, study: str) -> tuple[dict | None, str]:
    path = store / "locks" / f"{study}.json"
    if not _check_run_name(study) or not path.is_file():
        return None, f"没有锁 locks/{study}.json（先 register --commit-lock）"
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None, "锁文件无法读取"
    if not isinstance(body, dict) or body.get("lock_sha256") != lock_digest(body):
        return None, "锁文件摘要不符（已被修改），拒绝检验"
    return body, ""


def _day(stamp: str | None) -> str | None:
    dt = _utc(stamp)
    return dt.strftime("%Y-%m-%d") if dt else None


def _scope(row: dict, lock: dict) -> bool:
    """首稿能否进入已锁组：全部组字段精确匹配（含定价版本、筛选政策、权重）。"""
    fields = lock["group"]["fields"]
    keys = A_GROUP_FIELDS if lock["track"] == "A" else B_SCOPE_FIELDS
    return all(row.get(k) == fields.get(k) for k in keys)


_STUDY_FIELDS = tuple(k for k in COMMON_GROUP_FIELDS if k != "pricing_version")
_PRICING_FIELDS = {"A": ("pricing_version",), "B": ("pricing_version", "policy", "weight")}
_UNRECORDED = (None, "not_recorded")


def _contends(row: dict, lock: dict) -> bool:
    """哪些报告可以竞争同场首稿：场景、模型、输入与规则指纹、决策模式一致，A 另要评分版本、B 另要分级版本一致。
    定价字段已知且属于别的版本 / 政策 / 权重的不混入；定价缺失（not_recorded 或 null）可以占首稿位置，
    但之后过不了 _scope，不能借用下一份报告的定价。权重 0 是已知值。"""
    fields = lock["group"]["fields"]
    keys = _STUDY_FIELDS + (("lean_version",) if lock["track"] == "A" else ("b_version",))
    if any(row.get(k) != fields.get(k) for k in keys):
        return False
    return all(row.get(k) in _UNRECORDED or row.get(k) == fields.get(k)
               for k in _PRICING_FIELDS[lock["track"]])


def _scope_reason(row: dict, lock: dict) -> str:
    if any(row.get(k) in _UNRECORDED for k in _PRICING_FIELDS[lock["track"]]):
        return "pricing_not_recorded"
    return "group_mismatch"


def _eligible(row: dict, lock: dict) -> str:
    """赛前就能确定的入组条件；返回空串为入组，否则为原因。不看赛果。
    A 只要求身份核对、同盘口对齐、原表与 V2 都未排除且定价不冲突、有市场基线；不看 edge、PASS 或分数。"""
    if lock["track"] == "A":
        a = row.get("a")
        if not a:
            return "no_a"
        if a["status"] != "verified":
            return "main_line_unverified"
        v2 = a["v2"]
        if v2["status"] != "matched":
            return f"a_{v2['status']}"
        if "table_excluded" not in a or "eligible" not in v2:
            return "a_eligibility_unknown"            # 旧派生清单缺资格字段：从原稿重跑 inventory
        if a["table_excluded"]:
            return "a_table_excluded"
        if v2["eligible"] is False:
            return "a_v2_excluded"
        if v2.get("pool_status") == "conflict":
            return "a_pricing_conflict"
        if v2["eligible"] is not True:
            return "a_eligibility_unknown"
        return "" if v2.get("m") is not None else "no_s_base"
    b = row["b"]
    if b["status"] not in ("robust", "sensitive"):
        return f"b_{b['status']}"
    return "" if row.get("b_market") == lock["group"]["fields"].get("market") else "other_market"


def _first_per_fixture(rows: list[dict], lock: dict, excluded: Counter,
                       before: datetime | None = None) -> dict:
    """锁定之后完成、开球更晚、已确认赛前的在线报告，每场取实际时刻最早完成的一份（同刻按 record_id）。
    先选记录，再看组资格、A、PASS、定价与比分；不因首份不合格改用第二次。"""
    created = _utc(lock["created_utc"])
    first: dict[int, tuple] = {}
    for row in rows:
        if not _contends(row, lock):
            continue
        predicted, kickoff = _utc(row.get("predicted_utc")), _utc(row.get("kickoff_utc"))
        if row.get("origin") != "live" or predicted is None or predicted <= created:
            excluded["before_lock_or_legacy"] += 1
            continue
        if kickoff is None or kickoff <= created:
            excluded["kickoff_before_lock"] += 1
            continue
        if before is not None and kickoff >= before:              # 排除式上界
            continue
        if row.get("time_status") != "verified_prematch":
            excluded[f"time_{row.get('time_status')}"] += 1
            continue
        if row.get("fixture_id") is None:
            excluded["no_fixture_id"] += 1
            continue
        key = (predicted, row["record_id"])
        prev = first.get(row["fixture_id"])
        if prev is not None:
            excluded["later_rerun"] += 1
        if prev is None or key < prev[0]:
            first[row["fixture_id"]] = (key, row)
    return {fid: row for fid, (_key, row) in first.items()}


def study_window(rows: list[dict], lock: dict, now: datetime | None = None) -> dict:
    """入组后按开球时刻、fixture_id 排序，截在首次同时满足场数、比赛日数与分组门槛的那个完整 UTC 日末。
    门槛只用赛前信息与赛程状态：已证实取消单列不计入；比分冲突照样占住原窗口位置，由揭晓前的核对阻断。"""
    now = now or datetime.now(timezone.utc)
    excluded: Counter = Counter()
    entrants, void = [], []
    for row in _first_per_fixture(rows, lock, excluded).values():
        if not _scope(row, lock):
            excluded[_scope_reason(row, lock)] += 1
            continue
        reason = _eligible(row, lock)
        if reason:
            excluded[reason] += 1
        elif row.get("result_status") == "void":
            void.append(row)
        else:
            entrants.append(row)
    entrants.sort(key=lambda r: (_utc(r["kickoff_utc"]), r["fixture_id"]))
    track, need = lock["track"], lock["min_per_group"]
    cutoff_day = None
    for i, row in enumerate(entrants):
        head = entrants[: i + 1]
        days = {_day(r["kickoff_utc"]) for r in head}
        if track == "A":
            per = Counter(r["a"]["conf"] for r in head)
            group_ok = sum(v >= need for v in per.values()) >= 2
        else:
            per = Counter(r["b"]["status"] for r in head)
            group_ok = per["robust"] >= need and per["sensitive"] >= need
        if len(head) >= lock["target_n"] and len(days) >= lock["min_days"] and group_ok:
            cutoff_day = _day(row["kickoff_utc"])
            break
    window = [r for r in entrants if cutoff_day and _day(r["kickoff_utc"]) <= cutoff_day]
    shown = window or entrants
    progress = {"entrants": len(shown), "target_n": lock["target_n"],
                "days": len({_day(r["kickoff_utc"]) for r in shown}), "min_days": lock["min_days"],
                "per_group": dict(Counter(r["a"]["conf"] if track == "A" else r["b"]["status"] for r in shown)),
                "min_per_group": need, "void": len(void), "excluded": dict(excluded),
                "cutoff_day": cutoff_day}
    complete = bool(cutoff_day) and now >= _utc(cutoff_day + "T00:00:00Z") + timedelta(days=1)
    return {"window": window, "progress": progress, "complete": complete}


def recheck_void(rows: list[dict], sources: "Sources") -> list[dict]:
    """选窗前复核两方向的状态变化，仅替换本次内存中的行。"""
    current = {}
    adjusted = []
    for row in rows:
        fid = row.get("fixture_id")
        old = row.get("result_status")
        if fid is None or old == "score_conflict":
            adjusted.append(row)
            continue
        if fid not in current:
            current[fid] = _research_result(sources.result_records(fid))[1]
        reason = current[fid]
        adjusted.append(row if old == reason else dict(row, result_status=reason))
    return adjusted


def _scores_for(store: Path, window: list[dict], sources: "Sources") -> tuple[dict[int, tuple[int, int]],
                                                                             list[int], list[int]]:
    """窗口内每场：盘点已标 score_conflict 或当前多来源复核仍冲突 → 冲突；
    否则必须有 results/ 里核对过的常规时间比分，缓存本身不能直接用于揭晓。"""
    from scripts.backtest_hypotheses import regular_score
    scores, pending, conflicts = {}, [], []
    for row in window:
        fid = row["fixture_id"]
        if row.get("result_status") == "score_conflict" or \
                settle_status(sources.result_records(fid))[1] == "score_conflict":
            conflicts.append(fid)
            continue
        score, _reason = regular_score(confidence.load_result(store, fid))
        if score is None:
            pending.append(fid)
        else:
            scores[fid] = score
    return scores, pending, conflicts


def slope(pairs: list[tuple[float, float]]) -> float | None:
    """beta = Σ(x−x̄)(y−ȳ) / Σ(x−x̄)²；分数没有变化时为 None。"""
    if len(pairs) < 2:
        return None
    mx = sum(x for x, _ in pairs) / len(pairs)
    my = sum(y for _, y in pairs) / len(pairs)
    sxx = sum((x - mx) ** 2 for x, _ in pairs)
    if sxx <= 1e-12:
        return None
    return sum((x - mx) * (y - my) for x, y in pairs) / sxx


def day_bootstrap(by_day: dict[str, list], stat, reps: int, seed: int) -> dict:
    """按比赛日成组有放回抽取同样天数，每次对完整 (x, y) 列表重算统计量；无效重复丢弃并计数。"""
    import random
    days = sorted(by_day)
    if not days:
        return {"valid": 0, "discarded": reps, "p2_5": None, "p97_5": None}
    rng = random.Random(seed)
    stats, discarded = [], 0
    for _ in range(reps):
        items = [it for d in [rng.choice(days) for _ in days] for it in by_day[d]]
        value = stat(items)
        if value is None:
            discarded += 1
        else:
            stats.append(value)
    if not stats:
        return {"valid": 0, "discarded": discarded, "p2_5": None, "p97_5": None}
    stats.sort()
    return {"valid": len(stats), "discarded": discarded,
            "p2_5": stats[int(0.025 * (len(stats) - 1))], "p97_5": stats[int(0.975 * (len(stats) - 1))]}


def halves(days: list[str]) -> tuple[set[str], set[str]]:
    """前 floor(日数/2) 个完整比赛日为前半，其余为后半，不拆开同一天。"""
    ordered = sorted(set(days))
    cut = len(ordered) // 2
    return set(ordered[:cut]), set(ordered[cut:])


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def evaluate_a(window: list[dict], scores: dict, lock: dict) -> dict:
    """A1：x = (conf−50)/5，m = W_base − L_base，y = r − m，beta 为 y 对 x 的斜率（单位：结算值）。"""
    from scripts.audit_decisions import score_states, settle_key
    items = []
    for row in window:
        v2 = row["a"]["v2"]
        r = settle_key(tuple(v2["key"]), scores[row["fixture_id"]])
        items.append({"day": _day(row["kickoff_utc"]), "conf": row["a"]["conf"], "x": (row["a"]["conf"] - 50) / 5,
                      "m": v2["m"], "r": r, "y": r - v2["m"], "u": bt.pnl(r, row["a"]["odds_a"]),
                      "v2": v2, "snapshot": row.get("snapshot_id") is not None})
    by_day: dict[str, list] = defaultdict(list)
    for it in items:
        by_day[it["day"]].append((it["x"], it["y"]))
    boot = day_bootstrap(by_day, slope, lock["reps"], lock["seed"])
    first, second = halves([it["day"] for it in items])
    beta_1 = slope([(it["x"], it["y"]) for it in items if it["day"] in first])
    beta_2 = slope([(it["x"], it["y"]) for it in items if it["day"] in second])
    if boot["valid"] < MIN_VALID_REPS:
        verdict = "区间不稳定（有效重复不足），证据不足，保持影子权限"
    elif boot["p2_5"] > 0 and (beta_1 or 0) > 0 and (beta_2 or 0) > 0:
        verdict = "有相对市场的排序证据，可申请下一次离线实验"
    elif boot["p97_5"] < 0:
        verdict = "该组高分方向相对更差，保留记录，不自动反向使用"
    else:
        verdict = "证据不足，保持影子权限"
    buckets = []
    for _lo, _hi, name in bt.LEAN_BUCKETS:
        group = [it for it in items if bt.lean_bucket(it["conf"]) == name]
        buckets.append({"bucket": name, "n": len(group), "mean_m": _mean([it["m"] for it in group]),
                        "mean_r": _mean([it["r"] for it in group]), "mean_y": _mean([it["y"] for it in group]),
                        "roi_ref": _mean([it["u"] for it in group])})
    hi = [it["y"] for it in items if it["conf"] >= 60]
    lo = [it["y"] for it in items if it["conf"] < 60]
    model = {"n_fund": 0, "n_pooled_nonzero": 0}
    diffs: dict[str, list[float]] = defaultdict(list)
    for it in items:
        v2 = it["v2"]
        if v2.get("pool_status") == "pooled" and (v2.get("weight_effective") or 0) > 0:
            model["n_pooled_nonzero"] += 1
        if not v2.get("s_fund"):
            continue
        model["n_fund"] += 1
        state = _STATE_OF[it["r"]]
        base = score_states(v2["s_base"], state)
        for name in ("s_fund", "s_final"):
            if v2.get(name):
                other = score_states(v2[name], state)
                diffs[f"{name}_brier"].append(other[0] - base[0])
                diffs[f"{name}_logloss"].append(other[1] - base[1])
    model.update({k: _mean(v) for k, v in diffs.items()})
    wins = sum(it["r"] > 0 for it in items)
    losses = sum(it["r"] < 0 for it in items)
    return {"n": len(items), "days": len(by_day), "beta": slope([(it["x"], it["y"]) for it in items]),
            "bootstrap": boot, "beta_first": beta_1, "beta_second": beta_2, "verdict": verdict,
            "buckets": buckets, "ge60_minus_lt60": _mean(hi) - _mean(lo) if hi and lo else None,
            "hit_rate_desc": wins / (wins + losses) if wins + losses else None,
            "coverage": {"base_source": dict(Counter(str(it["v2"].get("base_source")) for it in items)),
                         "support": dict(Counter(str(it["v2"].get("support")) for it in items)),
                         "snapshot": dict(Counter("有快照" if it["snapshot"] else "无快照" for it in items))},
            "model_scores": model, "roi_ref": _mean([it["u"] for it in items])}


def _roi_block(items: list[dict]) -> dict:
    us = [it["u"] for it in items]
    first, second = halves([it["day"] for it in items])
    return {"n": len(items), "mean_odds": _mean([it["odds"] for it in items]), "roi_ref": _mean(us),
            "roi_first": _mean([it["u"] for it in items if it["day"] in first]),
            "roi_second": _mean([it["u"] for it in items if it["day"] in second]),
            "roi_drop_best": _mean(sorted(us)[:-1]),
            "lines": dict(Counter(str(it["key"][2]) for it in items)),
            "fund_share": _mean([1.0 if it["fund"] else 0.0 for it in items]),
            "mean_edge_base": _mean([it["edge_base"] for it in items if it["edge_base"] is not None])}


def evaluate_b(window: list[dict], scores: dict, lock: dict) -> dict:
    """B1：delta = mean(u_robust) − mean(u_sensitive)，按两组比赛日的并集抽样，同一次抽取分别重算再相减。"""
    from scripts.audit_decisions import bootstrap, settle_key
    groups: dict[str, list[dict]] = {"robust": [], "sensitive": []}
    for row in window:
        b = row["b"]
        r = settle_key(tuple(b["key"]), scores[row["fixture_id"]])
        groups[b["status"]].append({"day": _day(row["kickoff_utc"]), "u": bt.pnl(r, b["odds_selected"]),
                                    "odds": b["odds_selected"], "key": b["key"],
                                    "fund": b.get("fund_status") not in (None, "missing"),
                                    "edge_base": b.get("edge_base")})
    stats = {name: _roi_block(items) for name, items in groups.items()}
    out = {"groups": stats, "delta": None, "bootstrap": {"valid": 0}, "verdict": "无法比较（缺任一组）",
           "both_losing": False}
    if not (groups["robust"] and groups["sensitive"]):
        return out
    by = {name: defaultdict(list) for name in groups}
    for name, items in groups.items():
        for it in items:
            by[name][it["day"]].append(it["u"])
    out["delta"] = stats["robust"]["roi_ref"] - stats["sensitive"]["roi_ref"]
    boot = bootstrap(dict(by["robust"]), reps=lock["reps"], seed=lock["seed"], paired=dict(by["sensitive"]))
    out["bootstrap"] = boot
    if boot.get("valid", 0) < MIN_VALID_REPS:
        out["verdict"] = "区间不稳定（有效重复不足），未观察到稳定差异"
    elif boot["p2_5"] > 0:
        out["verdict"] = "样本内稳健组相对表现较好"
    elif boot["p97_5"] < 0:
        out["verdict"] = "与预设方向相反"
    else:
        out["verdict"] = "未观察到稳定差异"
    out["both_losing"] = stats["robust"]["roi_ref"] < 0 and stats["sensitive"]["roi_ref"] < 0
    return out


def b_flow(rows: list[dict], lock: dict, window: list[dict]) -> dict:
    """同一 B 范围、锁定后、每场首份的全部正式报告分母流向，逐项计数，不按玩法凑数。
    与主检验用同一个截止日：统计到截止 UTC 日次日零点（不含），覆盖截止日最后一场入组之后的正式报告。
    空窗口返回空字典，不当作不限日期。"""
    if not window:
        return {}
    last = max(_utc(r["kickoff_utc"]) for r in window).astimezone(timezone.utc)
    end_exclusive = last.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    flow: Counter = Counter()
    for row in _first_per_fixture(rows, lock, Counter(), before=end_exclusive).values():
        b = row["b"]
        status = b["status"]
        if status == "insufficient":
            reasons = b.get("reasons") or []
            status = ("insufficient:no_pricing" if "no_pricing_v2" in reasons else
                      "insufficient:unaligned" if "unaligned" in reasons else
                      "insufficient:quote_mismatch" if "quote_mismatch" in reasons else "insufficient:data")
        elif status in ("robust", "sensitive") and row.get("b_market") != lock["group"]["fields"].get("market"):
            status = f"{status}:other_market"
        flow[status] += 1
    return dict(flow)


def c_checklist(track: str, result: dict) -> list[dict]:
    """第 8 节：是否值得另做 C 试验。只列实际值、标准、缺口与来源；首版永远不改生产选择。"""
    boot = result["bootstrap"]
    stable = boot.get("valid", 0) >= MIN_VALID_REPS
    if track == "A":
        ok = stable and boot["p2_5"] > 0 and (result["beta_first"] or 0) > 0 and (result["beta_second"] or 0) > 0
        rows = [{"item": "A1 排序证据", "actual": f"beta {_fmt(result['beta'])}；区间 "
                 f"[{_fmt(boot.get('p2_5'))}, {_fmt(boot.get('p97_5'))}]",
                 "standard": "区间下界 > 0 且前后半期斜率均 > 0", "gap": "" if ok else "未达标",
                 "source": "本次 evaluation.json"},
                {"item": "下一步（仅当上一行达标）", "actual": "离线校准研究：某模型、某输入版本、亚盘同盘口",
                 "standard": "在更晚、未参与定线或本次检验的新比赛上比较市场基线、现有融合与加入 A 的模型",
                 "gap": "需新窗口与新计划；不能把分数改写成概率或按登记命中率再平移", "source": "计划 8.1"}]
    else:
        ok = stable and result["delta"] is not None and boot["p2_5"] > 0
        rows = [{"item": "B1 稳健组与敏感组差异", "actual": f"delta {_fmt(result['delta'], True)}；{result['verdict']}",
                 "standard": "区间下界 > 0", "gap": "" if ok else "未达标", "source": "本次 evaluation.json"},
                {"item": "下一步（仅当上一行达标）", "actual": "离线筛选对照：保持相同价格与候选范围",
                 "standard": "先证明新增检查相对现有政策筛选有增量",
                 "gap": "同一组证据不能既改概率又上调 k", "source": "计划 8.2"}]
    return rows + [
        {"item": "独立融合准入", "actual": "未检验", "standard": "≥300 场时间外同场胜平负检验，其他玩法分市场 ≥100 场",
         "gap": "研究用样本不能抵扣", "source": "决策分层计划 12.4"},
        {"item": "价值策略准入", "actual": "无执行报价与成交凭证（本检验为参考价模拟）",
         "standard": "≥100 笔同盘口、赛前可复核价格的独立已结算候选，含收益稳定性、金额与步长检查",
         "gap": "缺执行价", "source": "决策分层计划 12.4"},
        {"item": "启用 C", "actual": "未接入",
         "standard": "首次正面结果先在新窗口复验；新计划列明唯一改变项、基线、范围、冻结样本、风险与撤回方法，"
                     "并经用户单独批准", "gap": "需用户单独批准", "source": "计划 8.4"}]


def _fmt(value, pct: bool = False) -> str:
    if value is None:
        return "—"
    return f"{value:+.1%}" if pct else f"{value:+.4f}"


def evaluation_md(lock: dict, cohort: dict, result: dict, revision: int) -> list[str]:
    track = lock["track"]
    md = [f"# 置信度研究检验 {lock['study_id']}（{track}，修订 {revision}）", "",
          f"- 锁：{lock['lock_sha256'][:16]}，创建 {lock['created_utc']}，规则 {lock['rule_version']}，"
          f"主指标 {lock['primary_metric']}",
          f"- 组：{lock['group']['group_id']}（" + "；".join(
              f"{k}={v}" for k, v in lock["group"]["fields"].items()) + "）",
          f"- 窗口：{cohort['date_range'][0]} ~ {cohort['date_range'][1]}（UTC 开球日），"
          f"{len(cohort['fixture_ids'])} 场；已证实无效 {cohort['void']} 场单列",
          "- 参考价模拟：没有执行报价与成交凭证；走盘计入分母，PASS 不当作投注", ""]
    if track == "A":
        boot = result["bootstrap"]
        hit = result["hit_rate_desc"]
        model = result["model_scores"]
        md += ["## A1 主检验：分数越高是否越能超过市场基线", "",
               f"- 场数 {result['n']}，比赛日 {result['days']}；beta（每 5 分的结算值变化）{_fmt(result['beta'])}",
               f"- 比赛日成组抽样：有效 {boot['valid']} 次（丢弃 {boot['discarded']}），"
               f"2.5% {_fmt(boot['p2_5'])}，97.5% {_fmt(boot['p97_5'])}",
               f"- 前半期 beta {_fmt(result['beta_first'])}，后半期 beta {_fmt(result['beta_second'])}",
               f"- 结论：**{result['verdict']}**", "",
               "## 次要描述（不能代替 A1）", "",
               "| 分数段 | 场数 | 平均市场期望 m | 平均实际结算 r | 平均差值 r−m | 参考 ROI |",
               "|---|---|---|---|---|---|"]
        md += [f"| {b['bucket']} | {b['n']} | {_fmt(b['mean_m'])} | {_fmt(b['mean_r'])} | {_fmt(b['mean_y'])} | "
               f"{_fmt(b['roi_ref'], True)} |" for b in result["buckets"]]
        md += ["", f"- ≥60 与 <60 的平均差值之差（描述性对照）：{_fmt(result['ge60_minus_lt60'])}",
               "- 方向命中率（半赢算中、半输算未中、走盘不计，仅描述）：" + ("—" if hit is None else f"{hit:.1%}"),
               f"- 样本量：base_source {result['coverage']['base_source']}；support {result['coverage']['support']}；"
               f"快照 {result['coverage']['snapshot']}",
               f"- 独立模型：有 s_fund {model['n_fund']} 场，实际非零融合 {model['n_pooled_nonzero']} 场；"
               f"Brier 差 s_fund−s_base {_fmt(model.get('s_fund_brier'))}、s_final−s_base "
               f"{_fmt(model.get('s_final_brier'))}；Log loss 差 {_fmt(model.get('s_fund_logloss'))} / "
               f"{_fmt(model.get('s_final_logloss'))}（负数表示改善）",
               "- A1 有排序力、模型预测改善、参考收益为正是三条不同结论，任何一条都不能推出另两条", ""]
    else:
        boot = result["bootstrap"]
        md += ["## B1 主检验：稳健组与敏感组的实际差异", "",
               "| 组 | 场数 | 平均赔率 | 参考 ROI | 前半 | 后半 | 剔最大盈利 | 有基本面比例 | 平均市场基准 edge |",
               "|---|---|---|---|---|---|---|---|---|"]
        md += [f"| {name} | {g['n']} | {_fmt(g['mean_odds'])} | {_fmt(g['roi_ref'], True)} | "
               f"{_fmt(g['roi_first'], True)} | {_fmt(g['roi_second'], True)} | {_fmt(g['roi_drop_best'], True)} | "
               f"{_fmt(g['fund_share'], True)} | {_fmt(g['mean_edge_base'], True)} |"
               for name, g in result["groups"].items()]
        md += ["", f"- delta = 稳健 − 敏感：{_fmt(result['delta'], True)}；比赛日并集抽样有效 {boot.get('valid', 0)} 次，"
               f"2.5% {_fmt(boot.get('p2_5'), True)}，97.5% {_fmt(boot.get('p97_5'), True)}",
               f"- 结论：**{result['verdict']}**" + ("；⚠️ 两组参考 ROI 都为负" if result["both_losing"] else ""),
               f"- 盘口分布：稳健 {result['groups']['robust']['lines']}；敏感 {result['groups']['sensitive']['lines']}",
               "- 不同赔率构成与筛选条件都可能造成差异，不能据此宣称因果或把标签当作概率",
               "- 分母流向：" + "；".join(f"{k} {v}" for k, v in sorted(cohort.get("flow", {}).items())), ""]
    md += ["## 是否值得另做 C 试验", "", "| 项目 | 实际值 | 标准 | 缺口 | 证据来源 |", "|---|---|---|---|---|"]
    md += [f"| {r['item']} | {r['actual']} | {r['standard']} | {r['gap'] or '—'} | {r['source']} |"
           for r in c_checklist(track, result)]
    return md + ["", "首版永远不修改生产选择、假设状态、推荐项或资金；本工具不接入 C。", ""]


def cmd_evaluate(args) -> int:
    store = Path(args.store)
    lock, err = load_lock(store, args.study)
    if lock is None:
        return _fail(err)
    loaded = _load_run(store, args.run)
    if loaded is None:
        return _fail(f"找不到盘点 runs/{args.run}（先运行 inventory）")
    rows, inputs = loaded
    sources, err = _sources_from_inputs(store, inputs)
    if sources is None:
        return _fail(err)
    eval_rows = recheck_void(rows, sources)
    study = study_window(eval_rows, lock)
    prog = study["progress"]
    print(f"研究 {lock['study_id']}（{lock['track']}）进度：入组 {prog['entrants']}/{prog['target_n']} 场，"
          f"比赛日 {prog['days']}/{prog['min_days']}，分组计数 {prog['per_group']}（每组至少 {prog['min_per_group']}）")
    print(f"排除：{prog['excluded'] or '无'}；已证实无效 {prog['void']}；截断日 {prog['cutoff_day'] or '未到'}")
    if prog["excluded"].get("a_eligibility_unknown"):
        print("提示：清单缺少 A 的资格字段（旧版盘点），这些记录未当作合格；请从原稿用新的 --run 重做 inventory")
    if not any(_scope(r, lock) for r in rows):
        print("当前盘点没有该组的记录（版本或配置不一致的记录不会混入）")
    window = study["window"]
    if not study["complete"]:
        print("检验窗未完整：只报告进度，不显示结果")
        return 0
    scores, pending, conflicts = _scores_for(store, window, sources)
    if conflicts:
        print(f"窗口内 {len(conflicts)} 场比分冲突（score_conflict），截断日 {prog['cutoff_day']}：仍留在原窗口，"
              "不跳过、不补下一场；核实来源后用新的 --run 重做 inventory。不显示结果")
        return 0
    if pending:
        print(f"窗口内 {len(pending)} 场缺核对后的常规时间比分（先运行 scores）；存在未判定的早期缺口，不显示结果")
        return 0
    if not args.reveal:
        print("检验窗已完整；确认揭晓后加 --reveal 计算一次")
        return 0
    digest = confidence.sha256_hex(confidence.canonical_json(
        {str(fid): list(scores[fid]) for fid in sorted(scores)}).encode("utf-8"))
    cohort = {"lock_sha256": lock["lock_sha256"], "track": lock["track"],
              "date_range": [_day(window[0]["kickoff_utc"]), _day(window[-1]["kickoff_utc"])],
              "record_ids": [r["record_id"] for r in window], "fixture_ids": [r["fixture_id"] for r in window],
              "excluded": prog["excluded"], "void": prog["void"], "results_sha256": digest, "run": args.run}
    if lock["track"] == "B":
        cohort["flow"] = b_flow(eval_rows, lock, window)
    folder = store / "evaluations" / lock["study_id"]
    saved_path = folder / "cohort.json"
    revision = 1
    if saved_path.is_file():
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        if (saved["lock_sha256"], saved["record_ids"]) != (cohort["lock_sha256"], cohort["record_ids"]):
            print("已揭晓的窗口与本次计算不同（新报告到达或版本变化）：保留原结论，不改写")
            return 0
        cohort = {**saved, "results_sha256": digest}
        revisions = sorted(folder.glob("evaluation.r*.json"), key=lambda p: int(p.stem.rsplit(".r", 1)[1]))
        last = json.loads((revisions[-1] if revisions else folder / "evaluation.json").read_text(encoding="utf-8"))
        if last["results_sha256"] == digest:
            print(f"已揭晓，比分未变：见 evaluations/{lock['study_id']}/")
            return 0
        revision = len(revisions) + 2                     # 比分订正：新修订号，保留初版
    result = evaluate_a(window, scores, lock) if lock["track"] == "A" else evaluate_b(window, scores, lock)
    body = {"revision": revision, "results_sha256": digest, "lock_sha256": lock["lock_sha256"],
            "result": result, "c_checklist": c_checklist(lock["track"], result)}
    suffix = "" if revision == 1 else f".r{revision}"
    if revision == 1:
        confidence.write_once(saved_path, (confidence.canonical_json(cohort) + "\n").encode("utf-8"))
    confidence.write_once(folder / f"evaluation{suffix}.json",
                          (json.dumps(body, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))
    confidence.write_once(folder / f"evaluation{suffix}.md",
                          "\n".join(evaluation_md(lock, cohort, result, revision)).encode("utf-8"))
    print(f"已揭晓：evaluations/{lock['study_id']}/evaluation{suffix}.md")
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
    p = sub.add_parser("register", help="打印研究方案草案；--commit-lock 才创建本地锁文件")
    p.add_argument("--store", required=True)
    p.add_argument("--run", required=True, help="提供 groups.json 的盘点名")
    p.add_argument("--study", required=True, help="研究 ID（锁文件名）")
    p.add_argument("--track", required=True, choices=["A", "B"])
    p.add_argument("--group", required=True, help="groups.json 里的真实 group_id")
    p.add_argument("--target-n", type=int, default=DEFAULTS["target_n"])
    p.add_argument("--min-days", type=int, default=DEFAULTS["min_days"])
    p.add_argument("--min-per-group", type=int, default=None, help="默认 A 10、B 20")
    p.add_argument("--seed", type=int, default=DEFAULTS["seed"])
    p.add_argument("--reps", type=int, default=DEFAULTS["reps"])
    p.add_argument("--commit-lock", action="store_true", help="用户确认后才加：创建锁文件（不做 git commit）")
    p.set_defaults(func=cmd_register)
    p = sub.add_parser("evaluate", help="按锁文件报告进度；窗口完整后 --reveal 计算一次")
    p.add_argument("--store", required=True)
    p.add_argument("--run", required=True, help="最新盘点名")
    p.add_argument("--study", required=True)
    p.add_argument("--reveal", action="store_true")
    p.set_defaults(func=cmd_evaluate)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

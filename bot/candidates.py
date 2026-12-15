"""
第 8 节候选表由代码生成（WP-3.3）—— 枚举、取价、去抽水、五态 edge 全部在代码里算

· 节点：即时，缺则按 临场④ → 临场③ … 前推（CLAUDE.md 步骤 7.5 第 1 条）。
· 赔率列：首要分析庄该节点报价（market_facts.pick_bookmaker，缺则备选庄顺序）。
· p_市场：该节点全部有报价的庄「隐含概率跨庄平均 → 归一去抽水」。
· p_最终 = p_市场（过渡期不做校准平移）。
· edge：|让球| ≤ 0.5 用去抽水胜平负直接拆五态；|让球| ≥ 0.75 用 goals_model 比分矩阵
  （λ 由大小球反推、按胜平负反标定拆分）；大小球优先用相邻线市场价拆状态；
  胜平负 / 双进为二元式。两侧 edge 同时 < −15% 的线标 excluded（疑似串市场/非可执行副线）。
· 候选：让球主线 + 相邻次线 × 主/客、胜平负三项、大小球主线 + 相邻次线 × 大/小、双进 Yes/No。
  主线 = 挂出庄家数最多的线（并列取绝对值最小 / 最接近 λ_total）。

LLM 只负责照抄此表、填信号强度与数据质量、对可疑报价补充排除理由。

结构化定价（docs/投注决策分层改造计划.md P0-02）：每个候选同时生成一条 PricedRow，
保存真实取价公司、节点、时间、市场分布与五态，供筛选、注额、审计和渲染共用同一份数字；
旧 Candidate 只是它的展示投影。build_table(csv) 与 build_table_from_quotes(quotes) 共用计算，
pricing_input=None 时行为与旧版完全一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from statistics import median
from typing import Any

from . import config, form_model, goals_model
from .market_facts import NODE_ORDER, Quote, consistent_lines, pick_bookmaker, rows_from_csv

_SUSPECT_EDGE = -0.15
_SUSPECT_NOTE = "疑似串市场/非可执行副线（两侧 edge 均 < −15%）"
_NO_LAMBDA_NOTE = "无法估 λ（缺大小球）"
PRICING_VERSION = "pricing/2"


@dataclass(frozen=True, slots=True)
class Candidate:
    play: str
    odds: float
    p_market: float
    edge: float | None
    eligible: bool
    note: str = ""


@dataclass(frozen=True, slots=True)
class PricingInput:
    """本场新版定价的输入（只属于当前调用，不放全局）。"""
    fixture_id: int | None = None
    kickoff_utc: str | None = None
    asof_utc: str | None = None
    league_id: int | None = None
    season: int | None = None
    run_kind: str = "prematch"            # prematch / replay / blind / offline
    form_snapshot: Any = None             # bot.form_model.FormSnapshot（P1-02）
    form_status: str = "missing_snapshot"
    weight: float = 0.0                   # 独立模型融合权重（试验值，0 = 只用市场）
    version: str = PRICING_VERSION
    fit: goals_model.FitOptions = goals_model.V2_FIT   # 泊松口径（5.1~5.3 可逐项对照）


@dataclass(frozen=True, slots=True)
class PricedRow:
    """候选表一行的完整定价（计划 3.1）。概率为小数、赔率为含本金十进制，百分号只在渲染时生成。
    盘口按选中方视角保存（主 −1 ↔ 客 +1）；无盘口为 None。"""
    market: str                           # h2h / ah / ou / ou_home / ou_away / btts
    side: str                             # home/draw/away、home/away、over/under、yes/no
    line: float | None
    play: str
    book: str                             # 该行真正取价的公司
    node: str
    snapshot: str                         # 抓取时间（报价行原文）
    source_updated: str | None            # 上游更新时间；缺失为 None
    n_books: int                          # 该线完整独立庄家数
    odds_ref: float
    odds_exec: float | None               # 同场同玩法同盘口的可执行价；未提供为 None（禁止与参考价互填）
    p_market: float | None                # 同盘口完整报价平均隐含概率再归一（整数盘是去走盘比例）
    s_base: dict | None                   # 市场基线五态
    s_fund: dict | None                   # 独立模型五态（缺失为 None）
    s_final: dict | None                  # 实际计算用五态
    base_source: str                      # h2h_devig / h2h_split / ou_market / market_matrix / btts_devig / team_market
    p_fund: float | None
    p_final: float | None                 # s_final 的有效定价概率 W/D
    edge_base: float | None
    edge_fund: float | None               # 独立模型分布按参考价的单位收益（缺独立模型为 None）
    edge_final: float | None
    edge_exec: float | None
    fair_odds: float | None
    price_room: float | None
    eligible: bool
    reason: str                           # "" / suspect_pair / unpriced …

    @property
    def key(self) -> tuple[str, str, float | None]:
        return self.market, self.side, self.line

    @property
    def win(self) -> float | None:
        return None if self.s_final is None else self.s_final["win"]


@dataclass
class CandidateTable:
    node: str
    bookmaker: str
    snapshot: str
    rows: list[Candidate]
    lam_total: float | None
    priced: list[PricedRow] = field(default_factory=list)
    meta: dict = field(default_factory=dict)       # 表级：λ、版本、时点等，只存一次
    quotes_used: list[dict] = field(default_factory=list)
    goals_state: dict | None = None                # 新口径：第 7 节「进球分布模型」直接用本表的 λ


def _avg_devig(pairs: list[tuple[float, ...]]) -> list[float] | None:
    pairs = [p for p in pairs if all(x and x > 1.0 for x in p)]
    if not pairs:
        return None
    n = len(pairs[0])
    inv = [sum(1 / p[i] for p in pairs) / len(pairs) for i in range(n)]
    total = sum(inv)
    return [x / total for x in inv]


def _pick_node(quotes: list[Quote]) -> str | None:
    present = {q.node for q in quotes}
    for node in reversed(NODE_ORDER):
        if node in present:
            return node
    return None


def _price(quotes: list[Quote], base_order: list[str]) -> Quote | None:
    by_book = {q.bookmaker.lower(): q for q in quotes}
    for book in base_order:
        if book.lower() in by_book:
            return by_book[book.lower()]
    return quotes[0] if quotes else None


def _lines_by_depth(groups: dict[float, list[Quote]], center: float | None) -> tuple[float, float | None] | None:
    """主线（庄家数最多；并列取最接近 center）+ 相邻次线（相差 0.25 或 0.5，庄家数最多）。"""
    if not groups:
        return None
    top = max(len(v) for v in groups.values())
    ref = center if center is not None else 0.0
    main = min((ln for ln, v in groups.items() if len(v) == top), key=lambda ln: (abs(ln - ref), abs(ln)))
    neighbours = [ln for ln in groups if abs(abs(ln - main) - 0.25) < 1e-9 or abs(abs(ln - main) - 0.5) < 1e-9]
    second = max(neighbours, key=lambda ln: (len(groups[ln]), -abs(ln - main), -abs(ln))) if neighbours else None
    return main, second


def _ah_states_1x2(line: float, ph: float, pd: float, pa: float) -> dict | None:
    """|让球| ≤ 0.5 的主队视角五态（line 为主队让球，负 = 主队让出）。"""
    table = {
        0.0: {"win": ph, "push": pd, "lose": pa},
        -0.25: {"win": ph, "half_lose": pd, "lose": pa},
        0.25: {"win": ph, "half_win": pd, "lose": pa},
        -0.5: {"win": ph, "lose": pd + pa},
        0.5: {"win": ph + pd, "lose": pa},
    }
    return table.get(round(line * 4) / 4)


def _mirror(states: dict) -> dict:
    return goals_model.mirror_states(states)


def _fmt_line(x: float) -> str:
    return f"{x:+g}" if x else "0"


def _quote_record(q: Quote) -> dict:
    """表级去重报价：公司、节点、时间、市场、盘口与同组各侧价格。"""
    rec = {"book": q.bookmaker, "node": q.node, "snapshot": q.snapshot,
           "source_updated": q.source_updated, "market": q.market, "line": q.handicap}
    if q.market == "h2h":
        rec["prices"] = [q.home_odds, q.draw_odds, q.away_odds]
    else:
        rec["prices"] = [q.home_water, q.away_water]
    return rec


class _Rows:
    """按旧行序收集候选；每组（同一盘口两侧 / 胜平负三项）一起判定资格。"""

    def __init__(self) -> None:
        self.priced: list[PricedRow] = []
        self.used: dict[tuple, dict] = {}

    def use(self, quotes: list[Quote]) -> None:
        for q in quotes:
            rec = _quote_record(q)
            key = (rec["book"], rec["node"], rec["market"], rec["line"])
            self.used.setdefault(key, rec)

    def add_group(self, specs: list[dict], *, suspect_check: bool) -> None:
        edges = [goals_model.edge_from_states(s["states"], s["odds"]) if s["states"] else None
                 for s in specs]
        suspect = suspect_check and all(e is not None and e < _SUSPECT_EDGE for e in edges)
        for spec, edge in zip(specs, edges):
            reason = "suspect_pair" if suspect else ("unpriced" if edge is None else "")
            self.priced.append(_make_row(spec, edge, eligible=not suspect and edge is not None,
                                         reason=reason))


def _make_row(spec: dict, edge: float | None, *, eligible: bool, reason: str) -> PricedRow:
    price: Quote = spec["price"]
    odds = spec["odds"]
    states = goals_model.complete_states(spec["states"]) if spec["states"] else None
    terms = goals_model.pricing_terms(states) if states else None
    return PricedRow(
        market=spec["market"], side=spec["side"], line=spec["line"], play=spec["play"],
        book=price.bookmaker, node=price.node, snapshot=price.snapshot,
        source_updated=price.source_updated, n_books=spec["n_books"],
        odds_ref=odds, odds_exec=None, p_market=spec["p_market"],
        s_base=states, s_fund=None, s_final=states, base_source=spec["base_source"],
        p_fund=None, p_final=terms.p_eff if terms else None,
        edge_base=edge, edge_fund=None, edge_final=edge, edge_exec=None,
        fair_odds=terms.fair_odds if terms else None,
        price_room=terms.price_room(odds) if terms else None,
        eligible=eligible, reason=reason)


def _legacy_note(row: PricedRow) -> str:
    if row.reason == "suspect_pair":
        return _SUSPECT_NOTE
    if row.reason == "unpriced" and row.market == "ah":
        return _NO_LAMBDA_NOTE
    return ""


def _candidate(row: PricedRow) -> Candidate:
    return Candidate(row.play, row.odds_ref, row.p_market or 0.0, row.edge_final,
                     eligible=row.eligible, note=_legacy_note(row))


def build_table(csv_text: str, league: str = "", home: str = "主", away: str = "客") -> CandidateTable | None:
    return build_table_from_quotes(rows_from_csv(csv_text), league, home, away)


def build_table_from_quotes(quotes: list[Quote], league: str = "", home: str = "主", away: str = "客",
                            *, pricing_input: PricingInput | None = None) -> CandidateTable | None:
    """读 CSV / 历史库之后的共同计算段。历史库直接传 Quote，不造 Markdown 再解析。"""
    node = _pick_node([q for q in quotes if q.market in ("ah", "h2h", "ou")])
    if node is None:
        return None
    cur = [q for q in quotes if q.node == node]
    books = {q.bookmaker for q in cur}
    base = pick_bookmaker(league, books)
    if base is None:
        return None
    order = [base] + sorted(b for b in books if b != base)
    out = _Rows()
    fit = pricing_input.fit if pricing_input is not None else goals_model.LEGACY_FIT
    model_notes: dict = {}

    # 胜平负（去抽水，供 ±0.5 内让球拆五态 + λ 拆分）
    h2h = [q for q in cur if q.market == "h2h"]
    p1x2 = _avg_devig([(q.home_odds, q.draw_odds, q.away_odds) for q in h2h])
    snap = ""
    # 大小球 → λ 与比分矩阵
    ou_groups: dict[float, list[Quote]] = {}
    for q in cur:
        if q.market == "ou" and q.handicap is not None and q.home_water and q.away_water:
            ou_groups.setdefault(q.handicap, []).append(q)
    ou_rows = [(ln, median(q.home_water for q in v), median(q.away_water for q in v))
               for ln, v in sorted(ou_groups.items())]
    lam = (goals_model.implied_total_goals(ou_rows, effective=fit.effective_fit, tail=fit.tail)
           if ou_rows else None)
    matrix = None
    lam_split = None
    if lam is not None and p1x2:
        lh, la, res = goals_model.split_lambdas_from_1x2(lam, *p1x2, tail=fit.tail)
        lam_split = (lh, la, res)
        try:
            matrix = goals_model.score_matrix(lh, la, tail=fit.tail)
        except ValueError as exc:                  # DC 修正因子非正：该输入模型不可用
            model_notes["matrix"] = str(exc)

    # 让球
    ah_groups: dict[float, list[Quote]] = {}
    per_book: dict[str, list[Quote]] = {}
    for q in cur:
        if q.market == "ah" and q.handicap is not None and q.home_water and q.away_water:
            per_book.setdefault(q.bookmaker, []).append(q)
    for book_quotes in per_book.values():          # 剔除各庄自相矛盾（疑似配对错位）的线
        for q in consistent_lines(book_quotes):
            ah_groups.setdefault(q.handicap, []).append(q)
    picked = _lines_by_depth(ah_groups, None)
    for ln in [x for x in (picked or ()) if x is not None]:
        group = ah_groups[ln]
        price = _price(group, order)
        snap = snap or price.snapshot
        out.use(group)
        pm = _avg_devig([(q.home_water, q.away_water) for q in group])
        if abs(ln) <= 0.5 + 1e-9 and p1x2:
            st_home, source = _ah_states_1x2(ln, *p1x2), "h2h_split"
        elif matrix is not None:
            st_home, source = goals_model.ah_states(matrix, ln), "market_matrix"
        else:
            st_home, source = None, "unpriced"
        out.add_group([
            {"market": "ah", "side": "home", "line": ln, "play": f"让球 {home} {_fmt_line(ln)}",
             "price": price, "odds": price.home_water, "p_market": pm[0] if pm else None,
             "states": st_home, "base_source": source, "n_books": len(group)},
            {"market": "ah", "side": "away", "line": -ln + 0.0, "play": f"让球 {away} {_fmt_line(-ln)}",
             "price": price, "odds": price.away_water, "p_market": pm[1] if pm else None,
             "states": _mirror(st_home) if st_home else None, "base_source": source,
             "n_books": len(group)},
        ], suspect_check=True)

    # 胜平负
    if h2h and p1x2:
        price = _price(h2h, order)
        snap = snap or price.snapshot
        out.use(h2h)
        group = []
        for side, label, odds, p in (("home", f"{home} 胜", price.home_odds, p1x2[0]),
                                     ("draw", "平局", price.draw_odds, p1x2[1]),
                                     ("away", f"{away} 胜", price.away_odds, p1x2[2])):
            if odds:
                group.append({"market": "h2h", "side": side, "line": None, "play": f"胜平负 {label}",
                              "price": price, "odds": odds, "p_market": p,
                              "states": goals_model.binary_states(p), "base_source": "h2h_devig",
                              "n_books": len(h2h)})
        out.add_group(group, suspect_check=False)

    # 全场大小球
    picked = _lines_by_depth(ou_groups, lam)
    for ln in [x for x in (picked or ()) if x is not None]:
        group = ou_groups[ln]
        price = _price(group, order)
        out.use(group)
        pm = _avg_devig([(q.home_water, q.away_water) for q in group])
        if fit.strict_ou:
            st_over, why = goals_model.ou_market_states(ou_rows, ln)
            if why != "ok":
                model_notes.setdefault("ou_fallback", {})[f"{ln:g}"] = why
        else:
            st_over = goals_model.ou_states_from_market(ou_rows, ln)
        source = "ou_market"
        if not st_over and matrix is not None:
            st_over, source = goals_model.ou_states(matrix, ln), "market_matrix"
        if not st_over:
            source = "unpriced"
        out.add_group([
            {"market": "ou", "side": "over", "line": ln, "play": f"大小球 大 {ln:g}", "price": price,
             "odds": price.home_water, "p_market": pm[0] if pm else None, "states": st_over,
             "base_source": source, "n_books": len(group)},
            {"market": "ou", "side": "under", "line": ln, "play": f"大小球 小 {ln:g}", "price": price,
             "odds": price.away_water, "p_market": pm[1] if pm else None,
             "states": _mirror(st_over) if st_over else None, "base_source": source,
             "n_books": len(group)},
        ], suspect_check=True)

    # 双进
    btts = [q for q in cur if q.market == "btts" and q.home_water and q.away_water]
    pm = _avg_devig([(q.home_water, q.away_water) for q in btts])
    if btts and pm:
        price = _price(btts, order)
        out.use(btts)
        out.add_group([
            {"market": "btts", "side": side, "line": None, "play": f"双进 {label}", "price": price,
             "odds": odds, "p_market": p, "states": goals_model.binary_states(p),
             "base_source": "btts_devig", "n_books": len(btts)}
            for side, label, odds, p in (("yes", "Yes", price.home_water, pm[0]),
                                         ("no", "No", price.away_water, pm[1]))
        ], suspect_check=False)

    meta = {"version": PRICING_VERSION, "node": node, "base_book": base,
            "lam_total": lam, "lam_home": lam_split[0] if lam_split else None,
            "lam_away": lam_split[1] if lam_split else None,
            "lam_residual": lam_split[2] if lam_split else None,
            "ou_fit_lines": [list(r) for r in ou_rows], "weight": 0.0, "model_status": "market_only",
            "fit": {"strict_ou": fit.strict_ou, "effective_fit": fit.effective_fit, "tail": fit.tail},
            **model_notes}
    goals_state = None
    priced = out.priced
    if pricing_input is not None:
        meta.update({"fixture_id": pricing_input.fixture_id, "kickoff_utc": pricing_input.kickoff_utc,
                     "asof_utc": pricing_input.asof_utc, "league_id": pricing_input.league_id,
                     "season": pricing_input.season, "run_kind": pricing_input.run_kind,
                     "form_status": pricing_input.form_status, "version": pricing_input.version})
        if matrix is not None:
            goals_state = _goals_state(lam_split, lam, p1x2, matrix, sorted(ah_groups), ou_rows, fit)
        priced = _attach_fund(priced, pricing_input, meta)
    return CandidateTable(node=node, bookmaker=base, snapshot=snap,
                          rows=[_candidate(r) for r in priced], lam_total=lam,
                          priced=priced, meta=meta, quotes_used=list(out.used.values()),
                          goals_state=goals_state)


def _attach_fund(rows: list[PricedRow], pricing_input: PricingInput, meta: dict) -> list[PricedRow]:
    """独立基本面分布（计划 6.2）：只读赛前快照，不读本场任何赔率；缺输入时写明原因，
    不填默认 λ，也不拿盘口 λ 冒充独立预测。"""
    snap = pricing_input.form_snapshot
    if snap is None or pricing_input.form_status != "ok":
        meta["fund_status"] = pricing_input.form_status
        return rows
    lam_h, lam_a = form_model.fundamental_lambdas(snap)
    matrix = form_model.fund_matrix(lam_h, lam_a)
    meta.update({"fund_status": "ok", "lam_home_fund": lam_h, "lam_away_fund": lam_a,
                 "lam_home_gap": None if meta.get("lam_home") is None else lam_h - meta["lam_home"],
                 "lam_away_gap": None if meta.get("lam_away") is None else lam_a - meta["lam_away"],
                 "fund_outcome": goals_model.outcome_probs(matrix)})
    out = []
    for row in rows:
        st = form_model.fund_states(matrix, row.market, row.side, row.line)
        if st is None:
            out.append(row)
            continue
        out.append(replace(row, s_fund=st, p_fund=goals_model.pricing_terms(st).p_eff,
                           edge_fund=goals_model.edge_from_states(st, row.odds_ref)))
    return out


def _goals_state(lam_split, lam, p1x2, matrix, ah_lines, ou_rows, fit) -> dict:
    """新口径「进球分布模型」段用的数据：直接取本表拟合出的 λ、残差与比分矩阵，
    不再另跑一套取数（计划 5.1）。字段与 goals_model.states_for_csv 一致，供 format_states_block 渲染。"""
    lh, la, res = lam_split
    st = {"lambda_total": round(lam, 3), "lambda_home": round(lh, 3), "lambda_away": round(la, 3),
          "fit": "按去抽水胜平负反标定（与候选表同一组市场输入）", "residual": round(res, 4),
          "market_1x2": {k: round(v, 4) for k, v in zip(("home", "draw", "away"), p1x2)},
          "outcome": {k: round(v, 4) for k, v in goals_model.outcome_probs(matrix).items()},
          "margin": {k: round(v, 4) for k, v in sorted(goals_model.margin_dist(matrix).items())
                     if v >= 0.001},
          "ah": {ln: {k: round(v, 4) for k, v in goals_model.ah_states(matrix, ln).items() if v > 0}
                 for ln in ah_lines},
          "ou": {}, "ou_source": {}}
    for line, _o, _u in ou_rows:
        s_mkt, why = (goals_model.ou_market_states(ou_rows, line) if fit.strict_ou
                      else (goals_model.ou_states_from_market(ou_rows, line), "ok"))
        s = s_mkt or goals_model.ou_states(matrix, line)
        st["ou"][line] = {k: round(v, 4) for k, v in s.items() if v > 0}
        st["ou_source"][line] = "市场" if s_mkt else ("模型（相邻线非单调）" if why == "non_monotone" else "模型")
    gaps = goals_model.ou_gaps(matrix, ou_rows)
    st["ou_gap"] = round(gaps["gap"], 4) if gaps else None
    st["ou_gap_detail"] = gaps
    return st


def _row_payload(index: int, row: PricedRow) -> dict:
    return {"id": f"C{index:02d}", "market": row.market, "side": row.side, "line": row.line,
            "play": row.play, "book": row.book, "node": row.node, "snapshot": row.snapshot,
            "source_updated": row.source_updated, "n_books": row.n_books,
            "odds_ref": row.odds_ref, "odds_exec": row.odds_exec, "p_market": row.p_market,
            "s_base": row.s_base, "s_fund": row.s_fund, "s_final": row.s_final,
            "base_source": row.base_source, "p_fund": row.p_fund, "p_final": row.p_final,
            "edge_base": row.edge_base, "edge_fund": row.edge_fund, "edge_final": row.edge_final,
            "edge_exec": row.edge_exec,
            "fair_odds": row.fair_odds, "price_room": row.price_room,
            "eligible": row.eligible, "reason": row.reason}


def pricing_payload(table: CandidateTable, observation: dict | None = None) -> dict:
    """decision_final 里可选的 pricing_v2 对象：版本、时点、输入汇总、逐行完整精度数据、
    参与原始池的去重报价与观察决定。不存提示词或 API 原始响应。"""
    return {"version": table.meta.get("version", PRICING_VERSION),
            "input": dict(table.meta),
            "rows": [_row_payload(i, r) for i, r in enumerate(table.priced, start=1)],
            "quotes": list(table.quotes_used),
            "observation": observation}


def shadow_lean_hint(table: CandidateTable) -> str:
    """第 7 节「影子倾向」可选的 ID（docs/置信度影子倾向计划.md 2.1）。
    build_table 先排让球主线两侧，故前两行都是让球时即 C01 / C02；否则本场缺亚盘主线。
    SHADOW_LEAN_MODE 不为 on 时返回空串（不提示）。"""
    if config.SHADOW_LEAN_MODE != "on":
        return ""
    head = table.rows[:2]
    if len(head) == 2 and all(c.play.startswith("让球 ") for c in head):
        return "- 影子倾向（第 7 节）只能在 C01 / C02 中选一个（让球主线两侧）"
    return "- 影子倾向（第 7 节）：本场缺亚盘主线，写「无（缺亚盘主线）」"


def format_table(table: CandidateTable | None) -> str:
    """注入 prompt 的【代码候选表】段落；列与 CLAUDE.md 输出格式第 8 节一致。"""
    if table is None or not table.rows:
        return ""
    out = ["### 代码候选表（第 8 节以此为准：数字照抄，不要重算）",
           f"- 节点：{table.node}；赔率列取首要分析庄 {table.bookmaker}（快照 {table.snapshot or '—'}）；"
           "p_市场 为该节点多庄平均去抽水；过渡期 p_最终 = p_市场",
           "| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |",
           "|----|------|------|-------------|--------|--------|------|------|"]
    notes = []
    for i, c in enumerate(table.rows, start=1):
        edge = "无法估" if c.edge is None else f"{c.edge * 100:+.1f}%".replace("-", "−")
        out.append(f"| C{i:02d} | {c.play} | {c.odds:.2f} | {100 / c.odds:.1f}% | {c.p_market * 100:.1f}% "
                   f"| {c.p_market * 100:.1f}% | {edge} | {'eligible' if c.eligible else 'excluded'} |")
        if c.note:
            notes.append(f"C{i:02d}：{c.note}")
    if notes:
        out.append("- 排除 / 说明：" + "；".join(notes))
    lean_hint = shadow_lean_hint(table)
    if lean_hint:
        out.append(lean_hint)
    out.append("- 可在表末追加「主队大小球 / 客队大小球」行（CSV 有数据时），ID 顺延；"
               "发现报价可疑可把资格改为 excluded 并写明理由，但不得改动数字")
    return "\n".join(out)


def candidates_block(csv_text: str, league: str = "", home: str = "主", away: str = "客") -> str:
    try:
        text = format_table(build_table(csv_text, league, home, away))
    except Exception:
        return ""
    return text + "\n\n" if text else ""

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

from . import config, form_model, goals_model, market_facts
from .market_facts import NODE_ORDER, Quote, consistent_lines, pick_bookmaker, rows_from_csv

_SUSPECT_EDGE = -0.15
_SUSPECT_NOTE = "疑似串市场/非可执行副线（两侧 edge 均 < −15%）"
_NO_LAMBDA_NOTE = "无法估 λ（缺大小球）"
PRICING_VERSION = "pricing/2"
# 融合权重（计划 8.1 / 12.2 固定选择方法）：试验只比较 0、0.10、0.20；观察页暂显示 0.10。
# 正式决策只能用通过第 12 节时间外验证的权重，验证前保持 0（只用市场基线）。
OBSERVE_WEIGHT = 0.10
ACTIVE_WEIGHT = 0.0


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
    book_role: str = ""                   # primary / league_backup / global_backup / other（新口径）
    edge_at_median: float | None = None   # 固定 s_final，换成同侧完整庄家中位价
    edge_stress: float | None = None      # 固定 s_final，参考价 ×0.98；≤1 不可执行为 None
    edge_loo: float | None = None         # 移除参考庄全部输入后重建同 key 分布（仅正值行）
    loo_status: str = ""                  # ok / unavailable / not_computed
    spread_minutes: float | None = None   # 同线完整报价的抓取时间跨度
    stale_minutes: float | None = None    # 参考报价抓取时距上游最后更新
    pool_status: str = ""                 # market_only / pooled / support_mismatch / conflict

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
    prematch_quotes: list[Quote] = field(default_factory=list, repr=False)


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
        eligible=eligible, reason=reason, book_role=spec.get("role", ""))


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


@dataclass
class _Market:
    """一个节点（或去掉某家庄后）的市场输入：胜平负、各线完整报价组、λ 与比分矩阵。"""
    p1x2: list[float] | None
    h2h: list[Quote]
    ah_groups: dict[float, list[Quote]]
    ou_groups: dict[float, list[Quote]]
    ou_rows: list[tuple]
    lam: float | None
    lam_split: tuple | None
    matrix: dict | None
    btts: list[Quote]
    team: dict[str, dict[float, list[Quote]]]
    notes: dict


def _two_sided(q: Quote, strict: bool) -> bool:
    if strict:
        return bool(q.home_water and q.away_water and q.home_water > 1.0 and q.away_water > 1.0)
    return bool(q.home_water and q.away_water)


def _dedupe(group: list[Quote]) -> list[Quote]:
    """同庄同线只留抓取最晚的一条（新口径；旧口径照旧保留原行）。"""
    best: dict[str, Quote] = {}
    for q in group:
        key = q.bookmaker.lower()
        if key not in best or (market_facts.utc_stamp(q.snapshot) or "") > (
                market_facts.utc_stamp(best[key].snapshot) or ""):
            best[key] = q
    return [q for q in group if best.get(q.bookmaker.lower()) is q]


def _market(cur: list[Quote], fit: goals_model.FitOptions, strict: bool) -> _Market:
    notes: dict = {}
    h2h = [q for q in cur if q.market == "h2h"]
    if strict:
        h2h = _dedupe([q for q in h2h if all(x and x > 1.0 for x in (q.home_odds, q.draw_odds, q.away_odds))])
    p1x2 = _avg_devig([(q.home_odds, q.draw_odds, q.away_odds) for q in h2h])
    ou_groups: dict[float, list[Quote]] = {}
    team: dict[str, dict[float, list[Quote]]] = {"ou_home": {}, "ou_away": {}}
    for q in cur:
        if q.market == "ou" and q.handicap is not None and _two_sided(q, strict):
            ou_groups.setdefault(q.handicap, []).append(q)
        elif strict and q.market in team and q.handicap is not None and _two_sided(q, True):
            team[q.market].setdefault(q.handicap, []).append(q)
    if strict:
        ou_groups = {ln: _dedupe(v) for ln, v in ou_groups.items()}
        team = {m: {ln: _dedupe(v) for ln, v in g.items()} for m, g in team.items()}
    ou_rows = [(ln, median(q.home_water for q in v), median(q.away_water for q in v))
               for ln, v in sorted(ou_groups.items())]
    lam = (goals_model.implied_total_goals(ou_rows, effective=fit.effective_fit, tail=fit.tail)
           if ou_rows else None)
    matrix, lam_split = None, None
    if lam is not None and p1x2:
        lh, la, res = goals_model.split_lambdas_from_1x2(lam, *p1x2, tail=fit.tail)
        lam_split = (lh, la, res)
        try:
            matrix = goals_model.score_matrix(lh, la, tail=fit.tail)
        except ValueError as exc:                  # DC 修正因子非正：该输入模型不可用
            notes["matrix"] = str(exc)
    ah_groups: dict[float, list[Quote]] = {}
    per_book: dict[str, list[Quote]] = {}
    for q in cur:
        if q.market == "ah" and q.handicap is not None and _two_sided(q, strict):
            per_book.setdefault(q.bookmaker, []).append(q)
    for book_quotes in per_book.values():          # 剔除各庄自相矛盾（疑似配对错位）的线
        for q in consistent_lines(book_quotes):
            ah_groups.setdefault(q.handicap, []).append(q)
    if strict:
        ah_groups = {ln: _dedupe(v) for ln, v in ah_groups.items()}
    btts = [q for q in cur if q.market == "btts" and _two_sided(q, strict)]
    if strict:
        btts = _dedupe(btts)
    return _Market(p1x2, h2h, ah_groups, ou_groups, ou_rows, lam, lam_split, matrix, btts, team, notes)


def _states_for(mk: _Market, market: str, side: str, line: float | None,
                fit: goals_model.FitOptions) -> tuple[dict | None, str, str]:
    """某个候选 key 的市场基线五态 → (states, base_source, 结构说明)。"""
    if market == "ah":
        hl = line if side == "home" else -line + 0.0
        if abs(hl) <= 0.5 + 1e-9 and mk.p1x2:
            st, src = _ah_states_1x2(hl, *mk.p1x2), "h2h_split"
        elif mk.matrix is not None:
            st, src = goals_model.ah_states(mk.matrix, hl), "market_matrix"
        else:
            return None, "unpriced", ""
        return (st if side == "home" else _mirror(st)), src, ""
    if market == "h2h":
        if not mk.p1x2:
            return None, "unpriced", ""
        return goals_model.binary_states(mk.p1x2[("home", "draw", "away").index(side)]), "h2h_devig", ""
    if market == "ou":
        why = "ok"
        if fit.strict_ou:
            st, why = goals_model.ou_market_states(mk.ou_rows, line)
        else:
            st = goals_model.ou_states_from_market(mk.ou_rows, line)
        src = "ou_market"
        if not st and mk.matrix is not None:
            st, src = goals_model.ou_states(mk.matrix, line), "market_matrix"
        if not st:
            return None, "unpriced", why
        return (st if side == "over" else _mirror(st)), src, why
    if market == "btts":
        pm = _avg_devig([(q.home_water, q.away_water) for q in mk.btts])
        return ((goals_model.binary_states(pm[0 if side == "yes" else 1]), "btts_devig", "")
                if pm else (None, "unpriced", ""))
    if market in ("ou_home", "ou_away"):
        pm = _avg_devig([(q.home_water, q.away_water) for q in mk.team[market].get(line, [])])
        return ((goals_model.binary_states(pm[0 if side == "over" else 1]), "team_market", "")
                if pm else (None, "unpriced", ""))
    return None, "unpriced", ""


def _group_for(mk: _Market, market: str, side: str, line: float | None) -> list[Quote]:
    if market == "ah":
        return mk.ah_groups.get(line if side == "home" else -line + 0.0, [])
    if market == "h2h":
        return mk.h2h
    if market == "ou":
        return mk.ou_groups.get(line, [])
    if market == "btts":
        return mk.btts
    return mk.team.get(market, {}).get(line, [])


def _side_price(q: Quote, market: str, side: str) -> float | None:
    if market == "h2h":
        return {"home": q.home_odds, "draw": q.draw_odds, "away": q.away_odds}[side]
    return q.home_water if side in ("home", "over", "yes") else q.away_water


def _pick_price(group: list[Quote], league: str) -> tuple[Quote, str]:
    """新口径：在该组实际在场的公司里按联赛顺序 → 全局备选 → 名称稳定挑一家，记录角色。
    不遍历所有报价挑最高价。"""
    book = pick_bookmaker(league, {q.bookmaker for q in group})
    quote = next(q for q in group if q.bookmaker == book)
    return quote, market_facts.bookmaker_role(league, book)


def _team_line(groups: dict[float, list[Quote]], lam_team: float | None) -> float | None:
    """单队进球：非负半球线里庄家数最多，并列取与该队市场 λ 最近（无 λ 取 1.5 最近），再取小线。"""
    halves = [ln for ln in groups if ln >= 0 and abs(ln * 2) % 2 == 1]
    if not halves:
        return None
    center = 1.5 if lam_team is None else lam_team
    return min(halves, key=lambda ln: (-len(groups[ln]), abs(ln - center), ln))


def build_table_from_quotes(quotes: list[Quote], league: str = "", home: str = "主", away: str = "客",
                            *, pricing_input: PricingInput | None = None) -> CandidateTable | None:
    """读 CSV / 历史库之后的共同计算段。历史库直接传 Quote，不造 Markdown 再解析。
    pricing_input=None 为旧口径（全场基准庄取价、无单队行、无敏感度），结果与旧版一致。"""
    v2 = pricing_input is not None
    if v2 and (pricing_input.asof_utc or pricing_input.kickoff_utc):
        asof = market_facts.to_utc(pricing_input.asof_utc)
        kickoff = market_facts.to_utc(pricing_input.kickoff_utc)
        quotes = [q for q in quotes if (t := market_facts.to_utc(q.snapshot)) is not None
                  and (not asof or t <= asof) and (not kickoff or t < kickoff)]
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
    fit = pricing_input.fit if v2 else goals_model.LEGACY_FIT
    mk = _market(cur, fit, strict=v2)
    model_notes: dict = dict(mk.notes)
    snap = ""

    def price_of(group: list[Quote]) -> tuple[Quote, str]:
        return _pick_price(group, league) if v2 else (_price(group, order), "")

    def spec(market, side, line, play, price, role, group, pm_value):
        st, src, why = _states_for(mk, market, side, line, fit)
        if why not in ("", "ok"):
            model_notes.setdefault("ou_fallback", {})[f"{line:g}"] = why
        return {"market": market, "side": side, "line": line, "play": play, "price": price,
                "role": role, "odds": _side_price(price, market, side), "p_market": pm_value,
                "states": st, "base_source": src, "n_books": len(group)}

    # 让球
    picked = _lines_by_depth(mk.ah_groups, None)
    for ln in [x for x in (picked or ()) if x is not None]:
        group = mk.ah_groups[ln]
        price, role = price_of(group)
        snap = snap or price.snapshot
        out.use(group)
        pm = _avg_devig([(q.home_water, q.away_water) for q in group])
        out.add_group([
            spec("ah", "home", ln, f"让球 {home} {_fmt_line(ln)}", price, role, group, pm[0] if pm else None),
            spec("ah", "away", -ln + 0.0, f"让球 {away} {_fmt_line(-ln)}", price, role, group,
                 pm[1] if pm else None),
        ], suspect_check=True)

    # 胜平负
    if mk.h2h and mk.p1x2:
        price, role = price_of(mk.h2h)
        snap = snap or price.snapshot
        out.use(mk.h2h)
        out.add_group([
            spec("h2h", side, None, f"胜平负 {label}", price, role, mk.h2h, p)
            for side, label, p in (("home", f"{home} 胜", mk.p1x2[0]), ("draw", "平局", mk.p1x2[1]),
                                   ("away", f"{away} 胜", mk.p1x2[2]))
            if _side_price(price, "h2h", side)
        ], suspect_check=False)

    # 全场大小球
    picked = _lines_by_depth(mk.ou_groups, mk.lam)
    for ln in [x for x in (picked or ()) if x is not None]:
        group = mk.ou_groups[ln]
        price, role = price_of(group)
        out.use(group)
        pm = _avg_devig([(q.home_water, q.away_water) for q in group])
        out.add_group([
            spec("ou", "over", ln, f"大小球 大 {ln:g}", price, role, group, pm[0] if pm else None),
            spec("ou", "under", ln, f"大小球 小 {ln:g}", price, role, group, pm[1] if pm else None),
        ], suspect_check=True)

    # 双进
    pm = _avg_devig([(q.home_water, q.away_water) for q in mk.btts])
    if mk.btts and pm:
        price, role = price_of(mk.btts)
        out.use(mk.btts)
        out.add_group([spec("btts", side, None, f"双进 {label}", price, role, mk.btts, p)
                       for side, label, p in (("yes", "Yes", pm[0]), ("no", "No", pm[1]))],
                      suspect_check=False)

    # 主队 / 客队进球（新口径由代码生成：各一条完整报价的半球线，无完整价格则不生成）
    if v2:
        lam_team = {"ou_home": mk.lam_split[0] if mk.lam_split else None,
                    "ou_away": mk.lam_split[1] if mk.lam_split else None}
        for market, team in (("ou_home", home), ("ou_away", away)):
            ln = _team_line(mk.team[market], lam_team[market])
            if ln is None:
                continue
            group = mk.team[market][ln]
            price, role = price_of(group)
            out.use(group)
            pm = _avg_devig([(q.home_water, q.away_water) for q in group])
            out.add_group([
                spec(market, "over", ln, f"{team} 队进球 大 {ln:g}", price, role, group, pm[0] if pm else None),
                spec(market, "under", ln, f"{team} 队进球 小 {ln:g}", price, role, group, pm[1] if pm else None),
            ], suspect_check=True)

    lam, lam_split = mk.lam, mk.lam_split
    meta = {"version": PRICING_VERSION, "node": node, "base_book": base,
            "lam_total": lam, "lam_home": lam_split[0] if lam_split else None,
            "lam_away": lam_split[1] if lam_split else None,
            "lam_residual": lam_split[2] if lam_split else None,
            "ou_fit_lines": [list(r) for r in mk.ou_rows], "weight": 0.0, "model_status": "market_only",
            "fit": {"strict_ou": fit.strict_ou, "effective_fit": fit.effective_fit, "tail": fit.tail},
            **model_notes}
    goals_state = None
    priced = out.priced
    if v2:
        for group in mk.ou_groups.values():
            out.use(group)
        meta.update({"fixture_id": pricing_input.fixture_id, "kickoff_utc": pricing_input.kickoff_utc,
                     "asof_utc": pricing_input.asof_utc, "league_id": pricing_input.league_id,
                     "season": pricing_input.season, "run_kind": pricing_input.run_kind,
                     "form_status": pricing_input.form_status, "version": pricing_input.version})
        if mk.matrix is not None:
            goals_state = _goals_state(lam_split, lam, mk.p1x2, mk.matrix, sorted(mk.ah_groups),
                                       mk.ou_rows, fit)
        fund = _fund_source(pricing_input, meta)
        weight = pricing_input.weight if fund is not None else 0.0
        meta.update({"weight": pricing_input.weight, "weight_effective": weight,
                     "model_status": ("pooled" if weight > 0 else
                                      "market_only:" + ("weight_zero" if fund is not None
                                                        else meta.get("fund_status", "missing")))})
        priced = _attach_fund(priced, fund)
        priced = _pool_rows(priced, mk, fit, fund, weight)
        priced = _sensitivity(priced, mk, cur, fit, league, fund, weight)
    return CandidateTable(node=node, bookmaker=base, snapshot=snap,
                          rows=[_candidate(r) for r in priced], lam_total=lam,
                          priced=priced, meta=meta, quotes_used=list(out.used.values()),
                          goals_state=goals_state, prematch_quotes=quotes if v2 else [])


STRESS_FACTOR = 0.98        # 统一的价格下降 2% 试验（不是 BCG 实测折扣）


def _minutes(a, b) -> float | None:
    return None if a is None or b is None else (a - b).total_seconds() / 60


def _sensitivity(rows: list[PricedRow], mk: _Market, cur: list[Quote], fit: goals_model.FitOptions,
                 league: str, fund=None, weight: float = 0.0) -> list[PricedRow]:
    """计划 7.3：中位价、−2% 压力、留一法（仅正值行）、同线抓取跨度与上游停更时长。
    只在同一节点、相同盘口和同一结算范围内比较；留一法固定节点/盘口/主客/价格，不重挑线、不递归。"""
    without: dict[str, _Market] = {}
    out = []
    for row in rows:
        group = _group_for(mk, row.market, row.side, row.line)
        prices = [p for p in (_side_price(q, row.market, row.side) for q in group) if p and p > 1.0]
        times = [t for t in (market_facts.to_utc(q.snapshot) for q in group) if t is not None]
        st = row.s_final
        med = median(prices) if prices else None
        stress = row.odds_ref * STRESS_FACTOR
        changes = {
            "edge_at_median": goals_model.edge_from_states(st, med) if st and med else None,
            "edge_stress": goals_model.edge_from_states(st, stress) if st and stress > 1.0 else None,
            "spread_minutes": _minutes(max(times), min(times)) if times else None,
            "stale_minutes": _minutes(market_facts.to_utc(row.snapshot),
                                      market_facts.to_utc(row.source_updated)),
            "loo_status": "not_computed", "edge_loo": None,
        }
        if row.edge_final is not None and row.edge_final > 0:
            if row.book not in without:
                without[row.book] = _market([q for q in cur if q.bookmaker != row.book], fit, strict=True)
            rest = without[row.book]
            final, _status = _pooled(rest, row.market, row.side, row.line, fit, fund, weight)
            if final is None or len(_group_for(rest, row.market, row.side, row.line)) < 2:
                changes["loo_status"] = "unavailable"
            else:
                changes["edge_loo"] = goals_model.edge_from_states(final, row.odds_ref)
                changes["loo_status"] = "ok"
        out.append(replace(row, **changes))
    return out


def _pooled(mk: _Market, market: str, side: str, line: float | None, fit: goals_model.FitOptions,
            fund, weight: float) -> tuple[dict | None, str]:
    """实际计算用分布 s_final（计划 8.1，每组只融合一次）：
    · 胜平负三项一起融合；|让球| ≤ 0.5 由融合后的胜平负拆五态，不再单独融合；
    · 双进、半球大小球与单队进球按二元成组融合；
    · 其余让球 / 大小球按同一侧完整五态融合后镜像（走盘不并入输）。
    w=0 或无独立预测时原样返回市场基线；支撑不一致保留基线并标 support_mismatch。"""
    base, _src, _why = _states_for(mk, market, side, line, fit)
    if base is None:
        return None, "unpriced"
    base = goals_model.complete_states(base)
    if fund is None or weight <= 0:
        return base, "market_only"
    home_line = None if line is None else (line if side in ("home", "over", "yes") or market != "ah"
                                           else -line + 0.0)
    if market == "h2h" or (market == "ah" and abs(home_line) <= 0.5 + 1e-9):
        sides = ("home", "draw", "away")
        f = [fund("h2h", s, None)["win"] for s in sides]
        pooled = goals_model.pool_distribution(dict(zip(sides, mk.p1x2)), dict(zip(sides, f)), weight)
        if pooled is None:
            return base, "support_mismatch"
        if market == "h2h":
            return goals_model.binary_states(pooled[side]), "pooled"
        st = goals_model.complete_states(_ah_states_1x2(home_line, *(pooled[s] for s in sides)))
        return (st if side == "home" else goals_model.mirror_states(st)), "pooled"
    half = line is not None and abs(line * 2) % 2 == 1
    if market in ("btts", "ou_home", "ou_away") or (market == "ou" and half):
        fs = fund(market, side, line)
        pooled = goals_model.pool_distribution({"x": base["win"], "y": base["lose"]},
                                               {"x": fs["win"], "y": fs["lose"]}, weight)
        if pooled is None:
            return base, "support_mismatch"
        return goals_model.binary_states(pooled["x"]), "pooled"
    ref_side = "home" if market == "ah" else "over"
    ref_line = home_line if market == "ah" else line
    ref_base, _s, _w = _states_for(mk, market, ref_side, ref_line, fit)
    pooled = goals_model.pool_distribution(goals_model.complete_states(ref_base),
                                           fund(market, ref_side, ref_line), weight)
    if pooled is None:
        return base, "support_mismatch"
    return (pooled if side == ref_side else goals_model.mirror_states(pooled)), "pooled"


def _pool_rows(rows: list[PricedRow], mk: _Market, fit: goals_model.FitOptions, fund,
               weight: float) -> list[PricedRow]:
    out = []
    for row in rows:
        if row.s_base is None:
            out.append(replace(row, pool_status="unpriced"))
            continue
        final, status = _pooled(mk, row.market, row.side, row.line, fit, fund, weight)
        terms = goals_model.pricing_terms(final)
        out.append(replace(row, s_final=final, p_final=terms.p_eff,
                           edge_final=goals_model.edge_from_states(final, row.odds_ref),
                           fair_odds=terms.fair_odds, price_room=terms.price_room(row.odds_ref),
                           pool_status=status))
    return _mark_conflicts(out)


def _mark_conflicts(rows: list[PricedRow]) -> list[PricedRow]:
    """不同盘口各自估计后的一致性：让球主队全赢率随受让增加不降、大球全赢率随线升高不升。
    冲突的行只观察（pool_status=conflict）。镜像与胜平负互斥由构造保证。"""
    bad: set[int] = set()
    for market, ref_side, rising in (("ah", "home", True), ("ou", "over", False)):
        refs = sorted(((r.line, i) for i, r in enumerate(rows)
                       if r.market == market and r.side == ref_side and r.s_final is not None),
                      key=lambda x: x[0])
        for (l1, i1), (l2, i2) in zip(refs, refs[1:]):
            w1, w2 = rows[i1].s_final["win"], rows[i2].s_final["win"]
            if (rising and w2 < w1 - 1e-12) or (not rising and w2 > w1 + 1e-12):
                bad |= {i for i, r in enumerate(rows)
                        if r.market == market and _ref_line(r) in (l1, l2)}
    return [replace(r, pool_status="conflict") if i in bad else r for i, r in enumerate(rows)]


def _ref_line(row: PricedRow) -> float | None:
    """让球统一到主队视角盘口；其他玩法原样。"""
    if row.market == "ah" and row.side == "away" and row.line is not None:
        return -row.line + 0.0
    return row.line


def _fund_source(pricing_input: PricingInput, meta: dict):
    """独立基本面分布（计划 6.2）：只读赛前快照，不读本场任何赔率；缺输入时写明原因并返回 None，
    不填默认 λ，也不拿盘口 λ 冒充独立预测。返回 (market, side, line) → 五态 的函数。"""
    snap = pricing_input.form_snapshot
    if snap is None or pricing_input.form_status != "ok":
        meta["fund_status"] = pricing_input.form_status
        return None
    lam_h, lam_a = form_model.fundamental_lambdas(snap)
    matrix = form_model.fund_matrix(lam_h, lam_a)
    meta.update({"fund_status": "ok", "lam_home_fund": lam_h, "lam_away_fund": lam_a,
                 "lam_home_gap": None if meta.get("lam_home") is None else lam_h - meta["lam_home"],
                 "lam_away_gap": None if meta.get("lam_away") is None else lam_a - meta["lam_away"],
                 "fund_outcome": goals_model.outcome_probs(matrix)})
    return lambda market, side, line: form_model.fund_states(matrix, market, side, line)


def _attach_fund(rows: list[PricedRow], fund) -> list[PricedRow]:
    if fund is None:
        return rows
    out = []
    for row in rows:
        st = fund(row.market, row.side, row.line)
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


MODEL_LABELS = {
    "model_turned_positive": "模型使估值转正",
    "price_and_model": "报价有优势，模型增强",
    "price_led": "报价主导，模型未增强",
    "model_turned_nonpositive": "模型使估值转为非正",
    "no_positive": "无正期望",
    "market_only": "仅市场估值",
    "unpriced": "无法定价",
}


def model_label(row: PricedRow) -> str:
    """计划 8.2：同一候选、同一参考价下，把收益拆成「报价」与「模型」两部分。
    model_delta = edge_final − edge_base（单位收益改变量）；p_fund − p_market 另报，不混用。"""
    if row.edge_base is None or row.edge_final is None:
        return "unpriced"
    if row.pool_status != "pooled":
        return "market_only"
    b, f = row.edge_base, row.edge_final
    if b <= 0:
        return "model_turned_positive" if f > 0 else "no_positive"
    if f <= 0:
        return "model_turned_nonpositive"
    return "price_and_model" if f - b > 0 else "price_led"


def market_view(table: CandidateTable) -> dict | None:
    """市场最可能赛果（1X2 中 p_market 最大者）。它与盘口热度不是一回事，热度另由 market_facts 给出；
    只有同一市场同一盘口才谈是否偏离主流，不把受让或大球写成「预测某队胜」。"""
    h2h = [r for r in table.priced if r.market == "h2h" and r.p_market is not None]
    if not h2h:
        return None
    top = max(h2h, key=lambda r: r.p_market)
    view = {"side": top.side, "p_market": top.p_market}
    fund = table.meta.get("fund_outcome")
    if fund:
        side = max(("home", "draw", "away"), key=lambda s: fund[s])
        view.update({"fund_side": side, "p_fund": fund[side],
                     "gap": {s: fund[s] - next(r.p_market for r in h2h if r.side == s)
                             for s in ("home", "draw", "away") if any(r.side == s for r in h2h)}})
    return view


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
            "eligible": row.eligible, "reason": row.reason, "book_role": row.book_role,
            "edge_at_median": row.edge_at_median, "edge_stress": row.edge_stress,
            "edge_loo": row.edge_loo, "loo_status": row.loo_status,
            "spread_minutes": row.spread_minutes, "stale_minutes": row.stale_minutes,
            "pool_status": row.pool_status, "label": model_label(row),
            "model_delta": (None if row.edge_base is None or row.edge_final is None
                            else row.edge_final - row.edge_base),
            "p_fund_gap": (None if row.p_fund is None or row.p_market is None
                           else row.p_fund - row.p_market)}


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


_ROLE_ZH = {"primary": "首要", "league_backup": "联赛备选", "global_backup": "全局备选", "other": "其他（只观察）"}


def format_row_v2(index: int, row: PricedRow) -> str:
    """新版候选表一行：列与旧表完全相同（8 列），数字取程序对象的完整精度再按展示精度渲染。"""
    edge = "无法估" if row.edge_final is None else f"{row.edge_final * 100:+.1f}%".replace("-", "−")
    pm = "—" if row.p_market is None else f"{row.p_market * 100:.1f}%"
    pf = "—" if row.p_final is None else f"{row.p_final * 100:.1f}%"
    ok = row.eligible and row.pool_status != "conflict"
    return (f"| C{index:02d} | {row.play} | {row.odds_ref:.2f} | {100 / row.odds_ref:.1f}% | {pm} | {pf} "
            f"| {edge} | {'eligible' if ok else 'excluded'} |")


def format_table_v2(table: CandidateTable | None) -> str:
    """DECISION_V2_MODE=active 注入 prompt 的候选表：同一张 8 列主表 + 表后短行（不另起含赔率/edge 的表）。"""
    if table is None or not table.priced:
        return ""
    meta = table.meta
    weight = meta.get("weight_effective") or 0.0
    out = ["### 代码候选表（第 8 节以此为准：行与数字逐字照抄，不得追加或重算）",
           "| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |",
           "|----|------|------|-------------|--------|--------|------|------|"]
    out += [format_row_v2(i, r) for i, r in enumerate(table.priced, start=1)]
    out.append(f"- 节点：{table.node}；p_市场 为同盘口多庄平均去抽水；p_最终 与 edge 由程序按五态分布计算"
               f"（独立基本面模型权重 {weight:g}，状态 {meta.get('model_status', '—')}）")
    out.append("- 取价公司：" + "；".join(
        f"C{i:02d} {r.book}（{_ROLE_ZH.get(r.book_role, r.book_role or '—')}）"
        for i, r in enumerate(table.priced, start=1)))
    notes = [f"C{i:02d}：{_legacy_note(r) or ('盘口间不一致，只观察' if r.pool_status == 'conflict' else '')}"
             for i, r in enumerate(table.priced, start=1)
             if _legacy_note(r) or r.pool_status == "conflict"]
    if notes:
        out.append("- 排除 / 说明：" + "；".join(notes))
    lean_hint = shadow_lean_hint(table)
    if lean_hint:
        out.append(lean_hint)
    out.append("- 程序已生成主客队进球行，不得再追加任何行；发现报价可疑只能把资格改为 excluded 并写明理由，"
               "不能恢复程序已排除的候选")
    return "\n".join(out)


def candidates_block(csv_text: str, league: str = "", home: str = "主", away: str = "客") -> str:
    try:
        text = format_table(build_table(csv_text, league, home, away))
    except Exception:
        return ""
    return text + "\n\n" if text else ""

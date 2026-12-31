"""五态定价契约、结构化候选行与 pricing_v2 归档（docs/投注决策分层改造计划.md 3.2 / 3.3 / 5 / 8）。
数字均可手算核对；赔率输入用简短固定的合成 CSV。"""

import csv
import io
import json
import sqlite3
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import analyzer, candidates, goals_model, market_facts, typesafe_decisions as td  # noqa: E402

HEADER = ["快照时间(CST)", "联赛", "开球时间(CST)", "主队", "客队", "博彩公司", "盘口类型",
          "主胜赔率", "平局赔率", "客胜赔率", "凯利(主胜)", "凯利(平局)", "凯利(客胜)",
          "让球", "主队水位", "客队水位", "凯利(主)", "凯利(客)", "数据更新(CST)"]
BOOKS = {"Bet365": 0.00, "Pinnacle": 0.02, "1xBet": -0.01, "William Hill": 0.01, "BetVictor": -0.02}


def market_csv(league="Premier League", books=BOOKS, node="即时", upd="2026-12-13 23:40",
               team_totals=True):
    """五家庄的同节点报价：欧指、让球 4 线、大小球 5 线、双进、主客队进球。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(HEADER)

    def row(book, kind, h2h=("", "", ""), line="", hw="", aw="", up=upd):
        w.writerow([f"2026-12-13 23:58（{node}）", league, "2026-12-14 00:30", "H", "A", book, kind,
                    *h2h, "", "", "", line, hw, aw, "", "", up])
    for b, d in books.items():
        row(b, "欧指", (round(1.80 + d, 2), round(3.70 + d, 2), round(4.40 - d, 2)))
        for ln, hw, aw in ((-0.5, 1.82, 2.06), (-0.75, 2.10, 1.78), (-0.25, 1.62, 2.35), (-1.0, 2.40, 1.58)):
            row(b, "亚盘", line=ln, hw=round(hw + d, 2), aw=round(aw - d, 2))
        for ln, o, u in ((2.5, 1.85, 1.98), (2.75, 2.05, 1.78), (3.0, 2.35, 1.60), (2.25, 1.65, 2.25),
                         (3.5, 2.95, 1.40)):
            row(b, "大小球", line=ln, hw=round(o + d, 2), aw=round(u - d, 2))
        if b != "Pinnacle":
            row(b, "双进", hw=round(1.72 + d, 2), aw=round(2.05 - d, 2))
        if team_totals:
            row(b, "主队大小球", line=1.5, hw=round(2.05 + d, 2), aw=round(1.75 - d, 2))
            row(b, "客队大小球", line=0.5, hw=round(1.36 + d, 2), aw=round(3.10 - d, 2),
                up="（上游未提供）")
    return buf.getvalue()


def report_from(table: candidates.CandidateTable) -> str:
    lines = candidates.format_table(table).splitlines()
    body = [ln for ln in lines if ln.startswith("|")]
    return ("## 比赛：H vs A\n### 7. 最终精算结论\n- **信号强度**：无\n- **数据质量**：100 / 100\n"
            "### 8. 投注决策\n" + "\n".join(body) + "\n- **选中候选 ID**：PASS\n- **选中项**：pass\n")


class PricingTermsTests(unittest.TestCase):
    def test_push_example_from_plan(self):
        st = {"win": 0.40, "push": 0.25, "lose": 0.35}
        t = goals_model.pricing_terms(st)
        self.assertAlmostEqual(t.D, 0.75, places=12)
        self.assertAlmostEqual(t.p_eff, 0.5333333333, places=9)
        self.assertAlmostEqual(t.fair_odds, 1.875, places=12)
        self.assertAlmostEqual(t.edge(1.95), 0.03, places=12)
        self.assertAlmostEqual(goals_model.edge_from_states(st, 1.95), 0.03, places=12)
        self.assertAlmostEqual(t.p_eff * 1.95 - 1, 0.04, places=12)     # 简化式会高估到 +4%
        self.assertAlmostEqual(t.D * (t.p_eff * 1.95 - 1), t.edge(1.95), places=12)

    def test_half_lose_example_from_plan(self):
        t = goals_model.pricing_terms({"win": 0.40, "half_lose": 0.20, "lose": 0.40})
        self.assertAlmostEqual(t.D, 0.90, places=12)
        self.assertAlmostEqual(t.p_eff, 0.4444444444, places=9)
        self.assertAlmostEqual(t.fair_odds, 2.25, places=12)
        self.assertAlmostEqual(t.edge(2.25), 0.0, places=12)
        self.assertAlmostEqual(t.price_room(2.5), 0.1, places=12)

    def test_degenerate_states_have_no_price(self):
        all_push = goals_model.pricing_terms({"push": 1.0})
        self.assertEqual((all_push.D, all_push.p_eff, all_push.fair_odds), (0.0, None, None))
        never_wins = goals_model.pricing_terms({"half_lose": 0.5, "lose": 0.5})
        self.assertIsNone(never_wins.fair_odds)
        self.assertEqual(never_wins.p_eff, 0.0)

    def test_binary_and_mirror_identities(self):
        st = goals_model.binary_states(0.37)
        self.assertAlmostEqual(sum(st.values()), 1.0, places=12)
        self.assertAlmostEqual(goals_model.edge_from_states(st, 2.9), 0.37 * 2.9 - 1, places=12)
        quarter = {"win": 0.31, "half_win": 0.22, "half_lose": 0.0, "lose": 0.47}
        mirrored = goals_model.mirror_states(quarter)
        self.assertEqual(mirrored["half_lose"], 0.22)
        self.assertEqual(goals_model.mirror_states(mirrored), goals_model.complete_states(quarter))


class QuoteTimeTests(unittest.TestCase):
    def test_csv_upstream_time_and_missing_marker(self):
        quotes = market_facts.rows_from_csv(market_csv())
        home_tt = next(q for q in quotes if q.market == "ou_home")
        away_tt = next(q for q in quotes if q.market == "ou_away")
        self.assertEqual(home_tt.source_updated, "2026-12-13 23:40")
        self.assertIsNone(away_tt.source_updated)
        self.assertEqual(market_facts.to_utc(home_tt.snapshot),
                         datetime(2026, 12, 13, 15, 58, tzinfo=timezone.utc))
        self.assertEqual(market_facts.to_utc("2026-12-13T15:58:00Z"),
                         datetime(2026, 12, 13, 15, 58, tzinfo=timezone.utc))
        self.assertIsNone(market_facts.to_utc(""))

    def test_db_without_upstream_column_does_not_guess(self):
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE odds_node_last (fixture_id INT, snapshot_utc TEXT, node_label TEXT, "
                     "bookmaker_id INT, bookmaker TEXT, market TEXT, home_odds REAL, draw_odds REAL, "
                     "away_odds REAL, kelly_home REAL, kelly_draw REAL, kelly_away REAL, handicap REAL, "
                     "home_water REAL, away_water REAL)")
        conn.execute("INSERT INTO odds_node_last VALUES (1, '2026-12-01T10:00:00Z', '即时', 8, 'Bet365', "
                     "'ou', NULL, NULL, NULL, NULL, NULL, NULL, 2.5, 1.9, 1.9)")
        (q,) = market_facts.rows_from_db(conn, 1, "odds_node_last")
        self.assertIsNone(q.source_updated)
        conn.execute("ALTER TABLE odds_node_last ADD COLUMN source_updated_utc TEXT")
        conn.execute("UPDATE odds_node_last SET source_updated_utc='2026-12-01T09:55:00Z'")
        (q,) = market_facts.rows_from_db(conn, 1, "odds_node_last")
        self.assertEqual(q.source_updated, "2026-12-01T09:55:00Z")


class PricedRowTests(unittest.TestCase):
    def setUp(self):
        self.table = candidates.build_table(market_csv(), "Premier League", "H", "A")

    def test_rows_project_to_legacy_candidates(self):
        self.assertEqual(len(self.table.priced), len(self.table.rows))
        for row, cand in zip(self.table.priced, self.table.rows):
            self.assertEqual((cand.play, cand.odds, cand.eligible), (row.play, row.odds_ref, row.eligible))
            self.assertEqual(cand.edge, row.edge_final)
            if row.s_final is not None:
                self.assertAlmostEqual(sum(row.s_final.values()), 1.0, places=9)
                self.assertEqual(set(row.s_final), set(goals_model.STATES))

    def test_line_is_stored_from_the_selected_side(self):
        ah = [r for r in self.table.priced if r.market == "ah"]
        home, away = ah[0], ah[1]
        self.assertEqual((home.side, away.side), ("home", "away"))
        self.assertEqual(home.line, -away.line)
        self.assertEqual(home.key, ("ah", "home", home.line))
        self.assertEqual(self.table.priced[4].key, ("h2h", "home", None))

    def test_real_book_and_sources_are_recorded(self):
        draw = next(r for r in self.table.priced if r.key == ("h2h", "draw", None))
        self.assertEqual((draw.book, draw.node, draw.n_books, draw.base_source),
                         ("Pinnacle", "即时", 5, "h2h_devig"))
        self.assertEqual(draw.source_updated, "2026-12-13 23:40")
        btts = next(r for r in self.table.priced if r.market == "btts")
        self.assertEqual(btts.n_books, 4)                 # Pinnacle 无双进
        self.assertAlmostEqual(btts.fair_odds, 1 / btts.p_market, places=12)

    def test_pricing_v2_round_trip_recomputes_edges(self):
        report = report_from(self.table)
        selection = td.select_decision(report, min_confidence=None, use_jev=False)
        payload = candidates.pricing_payload(self.table, {"kind": "none"})
        archived = td.apply_selection(report, replace(selection, pricing_v2=payload))
        again = td.apply_selection(archived, replace(selection, pricing_v2=payload))
        self.assertEqual(again.count("<!-- decision_final"), 1)
        stored = td.read_pricing_v2(again)
        self.assertEqual(stored["version"], candidates.PRICING_VERSION)
        self.assertEqual(len(stored["rows"]), len(self.table.priced))
        for row in stored["rows"]:
            if row["s_final"] is None:
                continue
            edge = goals_model.edge_from_states(row["s_final"], row["odds_ref"])
            self.assertAlmostEqual(edge, row["edge_final"], delta=1e-8)
        self.assertTrue(stored["quotes"])
        self.assertNotIn("pricing_v2", analyzer.strip_rules_manifest(again))
        self.assertEqual(json.loads(json.dumps(stored)), stored)

    def test_off_mode_report_has_no_pricing_key(self):
        report = report_from(self.table)
        selection = td.select_decision(report, min_confidence=None, use_jev=False)
        self.assertIsNone(td.read_pricing_v2(td.apply_selection(report, selection)))


class PoissonFixTests(unittest.TestCase):
    def test_quarter_line_effective_probability(self):
        s = {"win": 0.40, "half_win": 0.20, "lose": 0.40}
        legacy = (s["win"] + 0.5 * s["half_win"]) / (1 - 0.0)
        self.assertAlmostEqual(legacy, 0.50, places=12)
        self.assertAlmostEqual(goals_model.pricing_terms(s).p_eff, 0.5555555556, places=9)

    def test_effective_fit_only_moves_lambda_when_quarter_lines_exist(self):
        halves = [(1.5, 1.30, 3.60), (2.5, 1.95, 1.90), (3.5, 3.40, 1.33)]
        self.assertAlmostEqual(goals_model.implied_total_goals(halves),
                               goals_model.implied_total_goals(halves, effective=True), places=9)
        quarters = halves + [(2.75, 2.25, 1.67)]
        self.assertNotAlmostEqual(goals_model.implied_total_goals(quarters),
                                  goals_model.implied_total_goals(quarters, effective=True), places=4)

    def test_ou_gap_compares_model_with_market_on_the_same_line(self):
        m = goals_model.score_matrix(1.4, 1.1)
        rows = [(2.5, 2.10, 1.80)]
        gap = goals_model.ou_gaps(m, rows)
        p_mkt = (1 / 2.10) / (1 / 2.10 + 1 / 1.80)
        p_mod = goals_model.ou_states(m, 2.5)["win"]
        self.assertEqual(gap["line"], 2.5)
        self.assertAlmostEqual(gap["gap"], abs(p_mod - p_mkt), places=12)
        self.assertAlmostEqual(gap["market"], p_mkt, places=12)

    def test_line_states_mirror_and_sum(self):
        m = goals_model.score_matrix(1.6, 1.2)
        s225, s275 = goals_model.ou_states(m, 2.25), goals_model.ou_states(m, 2.75)
        s3, s35 = goals_model.ou_states(m, 3.0), goals_model.ou_states(m, 3.5)
        self.assertGreater(s225["half_lose"], 0)          # 恰 2 球：2.25 大球半输
        self.assertGreater(s275["half_win"], 0)           # 恰 3 球：2.75 大球半赢
        self.assertGreater(s3["push"], 0)
        self.assertEqual((s35["push"], s35["half_win"], s35["half_lose"]), (0.0, 0.0, 0.0))
        for s in (s225, s275, s3, s35):
            self.assertAlmostEqual(sum(s.values()), 1.0, places=12)
            under = goals_model.mirror_states(s)
            self.assertAlmostEqual(goals_model.pricing_terms(s).p_eff + goals_model.pricing_terms(under).p_eff,
                                   1.0, places=12)

    def test_non_monotone_and_missing_lines_are_not_clipped(self):
        bad = [(2.5, 2.20, 1.70), (3.5, 1.90, 1.90)]          # P(>2.5) < P(>3.5)
        self.assertEqual(goals_model.ou_market_states(bad, 3.0), (None, "non_monotone"))
        self.assertEqual(goals_model.ou_market_states(bad, 2.75), (None, "non_monotone"))
        self.assertEqual(goals_model.ou_market_states(bad, 2.0), (None, "missing_line"))
        good = [(2.5, 1.95, 1.90), (3.5, 3.40, 1.33)]
        st, why = goals_model.ou_market_states(good, 3.0)
        self.assertEqual(why, "ok")
        self.assertAlmostEqual(sum(st.values()), 1.0, places=12)
        legacy = goals_model.ou_states_from_market(bad, 3.0)
        self.assertEqual(legacy["push"], 0.0)                 # 旧口径裁成 0，总和不再为 1
        self.assertNotAlmostEqual(sum(legacy.values()), 1.0, places=3)

    def test_tail_cutoff_and_fixed_lambda_example(self):
        m8 = goals_model.score_matrix(2.865, 0.974)
        away = goals_model.mirror_states(goals_model.ah_states(m8, -2.0))
        self.assertAlmostEqual(away["win"], 0.43776316, places=7)
        self.assertAlmostEqual(away["push"], 0.20566763, places=7)
        self.assertAlmostEqual(away["lose"], 0.35656920, places=7)
        self.assertAlmostEqual(goals_model.edge_from_states(away, 1.83), 0.006774, places=5)
        m24 = goals_model.score_matrix(2.865, 0.974, max_goals=24)
        e24 = goals_model.edge_from_states(goals_model.mirror_states(goals_model.ah_states(m24, -2.0)), 1.83)
        self.assertAlmostEqual(e24, 0.003930, places=5)
        for lh, la in ((2.865, 0.974), (1.4, 1.1), (3.6, 0.5), (0.6, 0.4)):
            auto = goals_model.score_matrix(lh, la, tail=1e-8)
            ref = goals_model.score_matrix(lh, la, max_goals=24)
            for key in ("home", "draw", "away", "btts_yes"):
                self.assertLess(abs(goals_model.outcome_probs(auto)[key] - goals_model.outcome_probs(ref)[key]), 1e-7)
            self.assertGreaterEqual(max(i for i, _ in auto), 8)
        self.assertEqual(goals_model.MAX_GOALS, 8)                 # 不改模块常量

    def test_dixon_coles_direction_and_invalid_tau(self):
        base = goals_model.score_matrix(1.3, 1.1, rho=0.0)
        dc = goals_model.score_matrix(1.3, 1.1, rho=-0.05)
        self.assertGreater(dc[(0, 0)], base[(0, 0)])
        self.assertGreater(dc[(1, 1)], base[(1, 1)])
        self.assertLess(dc[(0, 1)], base[(0, 1)])
        self.assertLess(dc[(1, 0)], base[(1, 0)])
        with self.assertRaises(ValueError):
            goals_model.score_matrix(2.0, 1.5, rho=0.5, tail=1e-8)

    def test_fit_options_change_only_the_new_path(self):
        text = market_csv()
        quotes = market_facts.rows_from_csv(text)
        legacy = candidates.build_table(text, "Premier League", "H", "A")
        same = candidates.build_table_from_quotes(quotes, "Premier League", "H", "A")
        self.assertEqual(candidates.format_table(legacy), candidates.format_table(same))
        self.assertIsNone(legacy.goals_state)
        v2 = candidates.build_table_from_quotes(quotes, "Premier League", "H", "A",
                                                pricing_input=candidates.PricingInput())
        self.assertEqual(v2.meta["fit"], {"strict_ou": True, "effective_fit": True, "tail": 1e-8})
        self.assertEqual(v2.goals_state["lambda_total"], round(v2.lam_total, 3))
        self.assertIn("ou_gap_detail", v2.goals_state)
        self.assertIn("2.25 球线", goals_model.format_states_block(v2.goals_state))


def _form_input(weight):
    from test_fundamentals import ALL_TEAMS, FORM_KW, KICKOFF, _league_table
    from bot import form_model, fundamentals
    data, status = fundamentals.make_form_snapshot(_league_table(), expected_team_ids=ALL_TEAMS, **FORM_KW)
    snap, why = form_model.usable_snapshot(data, status, KICKOFF)
    return candidates.PricingInput(form_snapshot=snap, form_status=why, weight=weight)


def v2_table(weight=0.0, **kw):
    return candidates.build_table_from_quotes(market_facts.rows_from_csv(market_csv(**kw)), "Premier League",
                                              "H", "A", pricing_input=_form_input(weight))


class PoolingTests(unittest.TestCase):
    def test_pool_distribution_contract(self):
        pooled = goals_model.pool_distribution({"a": 0.5, "b": 0.5}, {"a": 0.6, "b": 0.4}, 0.20)
        self.assertAlmostEqual(pooled["a"], 0.52026215, places=8)
        base = {"h": 0.5, "d": 0.3, "a": 0.2}
        self.assertEqual(goals_model.pool_distribution(base, {"h": 0.2, "d": 0.2, "a": 0.6}, 0.0), base)
        same = goals_model.pool_distribution(base, base, 0.2)
        for k in base:
            self.assertAlmostEqual(same[k], base[k], places=12)
        five = goals_model.pool_distribution({"win": .4, "half_win": .2, "push": 0, "half_lose": 0, "lose": .4},
                                             {"win": .5, "half_win": .1, "push": 0, "half_lose": 0, "lose": .4}, .1)
        self.assertEqual((five["push"], five["half_lose"]), (0.0, 0.0))     # 结构性零保留
        self.assertAlmostEqual(sum(five.values()), 1.0, places=12)
        self.assertIsNone(goals_model.pool_distribution({"x": 0.0, "y": 1.0}, {"x": 0.1, "y": 0.9}, 0.1))

    def test_rows_pool_once_per_group(self):
        t = v2_table(0.2)
        rows = {r.key: r for r in t.priced}
        h2h = [rows[("h2h", s, None)] for s in ("home", "draw", "away")]
        self.assertAlmostEqual(sum(r.s_final["win"] for r in h2h), 1.0, places=12)
        self.assertTrue(all(r.pool_status == "pooled" for r in t.priced))
        home_q = rows[("ah", "home", -0.25)]
        self.assertAlmostEqual(home_q.s_final["win"], h2h[0].s_final["win"], places=12)   # ±0.25 由融合后胜平负拆
        self.assertAlmostEqual(home_q.s_final["half_lose"], h2h[1].s_final["win"], places=12)
        quarter = rows[("ou", "over", 2.75)]                          # 五态融合后镜像
        self.assertEqual(rows[("ou", "under", 2.75)].s_final, goals_model.mirror_states(quarter.s_final))
        self.assertGreater(quarter.s_final["half_win"], 0)
        self.assertNotEqual(quarter.s_final, quarter.s_base)
        for r in t.priced:
            self.assertAlmostEqual(r.edge_final, goals_model.edge_from_states(r.s_final, r.odds_ref), places=12)
        self.assertEqual(t.meta["model_status"], "pooled")

    def test_weight_zero_or_missing_model_returns_market(self):
        t = v2_table(0.0)
        self.assertTrue(all(r.s_final == r.s_base and r.edge_final == r.edge_base for r in t.priced))
        self.assertEqual(t.meta["model_status"], "market_only:weight_zero")
        self.assertTrue(all(candidates.model_label(r) == "market_only" for r in t.priced))
        bare = candidates.build_table_from_quotes(market_facts.rows_from_csv(market_csv()), "Premier League",
                                                  "H", "A", pricing_input=candidates.PricingInput(weight=0.2))
        self.assertEqual(bare.meta["model_status"], "market_only:missing_snapshot")
        self.assertEqual(bare.meta["weight_effective"], 0.0)

    def test_model_labels(self):
        row = v2_table(0.1).priced[0]
        cases = {(-0.01, 0.01): "model_turned_positive", (0.01, 0.02): "price_and_model",
                 (0.02, 0.01): "price_led", (0.01, -0.01): "model_turned_nonpositive",
                 (-0.02, -0.01): "no_positive"}
        for (b, f), label in cases.items():
            self.assertEqual(candidates.model_label(replace(row, edge_base=b, edge_final=f)), label)
        self.assertEqual(candidates.model_label(replace(row, pool_status="market_only")), "market_only")

    def test_conflicting_lines_are_observation_only(self):
        t = v2_table(0.0)
        rows = list(t.priced)
        ou = [i for i, r in enumerate(rows) if r.market == "ou" and r.side == "over"]
        lo, hi = sorted(ou, key=lambda i: rows[i].line)
        rows[hi] = replace(rows[hi], s_final={**rows[hi].s_final, "win": rows[lo].s_final["win"] + 0.05})
        marked = candidates._mark_conflicts(rows)
        self.assertEqual({r.pool_status for r in marked if r.market == "ou"}, {"conflict"})
        self.assertNotIn("conflict", {r.pool_status for r in marked if r.market != "ou"})


class ClassificationTests(unittest.TestCase):
    def setUp(self):
        self.table = v2_table(0.1)

    def _with(self, index, **changes):
        rows = list(self.table.priced)
        rows[index] = replace(rows[index], **changes)
        return rows

    def test_policy_a_b_c_reasons(self):
        good = dict(edge_final=0.03, edge_base=0.02, edge_fund=0.04, n_books=5, book_role="primary",
                    spread_minutes=10.0, loo_status="ok", edge_loo=0.02, edge_stress=0.01,
                    pool_status="pooled", eligible=True)
        rows = self._with(4, **good)
        for policy in ("A", "B", "C"):
            res = td.classify_candidates(rows, policy, weight_effective=0.1)
            self.assertIn("C05", res.passed_ids, policy)
        weak = self._with(4, **{**good, "n_books": 2, "book_role": "other", "spread_minutes": 90.0,
                                "loo_status": "unavailable", "edge_stress": -0.01, "edge_fund": -0.01})
        a = td.classify_candidates(weak, "A", weight_effective=0.1)
        b = td.classify_candidates(weak, "B", weight_effective=0.1)
        c = td.classify_candidates(weak, "C", weight_effective=0.1)
        self.assertIn("C05", a.passed_ids)
        self.assertEqual(b.reasons["C05"], ("few_books", "other_book", "stale_group", "loo_missing",
                                            "stress_nonpositive"))
        self.assertEqual(c.reasons["C05"][-1], "no_independent_support")
        self.assertIn("C05", b.positive_ids)
        verified = td.classify_candidates(self._with(4, **{**good, "edge_fund": -0.01}), "C",
                                          weight_effective=0.1, verified={self.table.priced[4].key})
        self.assertIn("C05", verified.passed_ids)

    def test_flags_explain_without_blocking(self):
        rows = self._with(4, edge_final=0.03, edge_at_median=-0.02)
        res = td.classify_candidates(rows, "A")
        self.assertEqual(res.flags["C05"], ("depends_on_price", "thin_edge"))
        self.assertIn("C05", res.passed_ids)

    def test_ou_focus_limits_pool_only_when_totals_are_positive(self):
        good = dict(edge_final=0.03, edge_base=0.03, eligible=True, pool_status="pooled")
        rows = self._with(4, **good)
        ou_index = next(i for i, r in enumerate(rows) if r.market == "ou")
        rows[ou_index] = replace(rows[ou_index], **good)
        res = td.classify_candidates(rows, "A", modes=("ou",))
        self.assertEqual(res.passed_ids, (f"C{ou_index + 1:02d}",))
        only_h2h = td.classify_candidates(self._with(4, **good), "A", modes=("ou",))
        self.assertEqual(only_h2h.passed_ids, ("C05",))

    def test_focus_after_filters_keeps_fallback_and_explains_omissions(self):
        good = dict(edge_final=0.04, eligible=True, n_books=4, book_role="primary",
                    spread_minutes=5, loo_status="ok", edge_loo=0.03, edge_stress=0.01)
        rows = [replace(self.table.priced[i], **good) for i in (4, 7)]
        table = replace_table(self.table, rows)
        obs = td.observe_pricing(table, modes=("ou",))
        self.assertEqual(obs["passed"], ["C02"])
        self.assertEqual(obs["blocked"][0]["primary"], "focus_ou")
        rows[1] = replace(rows[1], n_books=2)
        self.assertEqual(td.observe_pricing(replace_table(self.table, rows), modes=("ou",))["passed"], ["C01"])

    def test_time_cutoff_precedes_node_selection(self):
        quote = next(q for q in market_facts.rows_from_csv(market_csv()) if q.market == "h2h")
        early = replace(quote, node="临场④", snapshot="2026-12-13T15:00:00Z")
        for cutoff in ("15:30:00", "17:00:00"):
            pin = candidates.PricingInput(kickoff_utc="2026-12-13T15:58:00Z",
                                          asof_utc="2026-12-13T" + cutoff + "Z")
            self.assertEqual(candidates.build_table_from_quotes([early, quote], pricing_input=pin).node,
                             "临场④")

    def test_observation_records_blocked_positives_and_final_alignment(self):
        rows = self._with(4, edge_final=0.03, eligible=True, n_books=2)
        table = replace_table(self.table, rows)
        final = td.DecisionSelection(selected_id="C02", candidate=td.DecisionCandidate(
            "C02", rows[4].play, rows[4].odds_ref, 0.5, 0.5, 0.03, "eligible", ""),
            source="edge_max", fallback_reason="", evidence="none", confidence_score=None, k=0.125,
            stake=0.1, candidates=(), positive_ids=(), tier="value")
        obs = td.observe_pricing(table, "B", final=final, quality=100)
        self.assertEqual((obs["kind"], obs["reason"], obs["top"]), ("positive", "all_positive_blocked", None))
        self.assertEqual(obs["blocked"][0]["primary"], "few_books")
        self.assertEqual(obs["final_match"]["status"], "matched")      # 按 key 对齐，不看 C 编号
        self.assertFalse(obs["final_match"]["same"])
        self.assertIn("closest", obs)
        passed = td.observe_pricing(table, "A", final=final, quality=100)
        self.assertEqual(passed["top"]["id"], "C05")
        self.assertTrue(passed["final_match"]["same"])
        low = td.observe_pricing(table, "A", final=final, quality=30)
        self.assertEqual((low["kind"], low["reason"]), ("pass", "low_quality"))


def replace_table(table, rows):
    from dataclasses import replace as dc_replace
    return dc_replace(table, priced=rows)


if __name__ == "__main__":
    unittest.main()

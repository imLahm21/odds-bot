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
                         ("Bet365", "即时", 5, "h2h_devig"))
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


if __name__ == "__main__":
    unittest.main()

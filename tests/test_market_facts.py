"""bot/market_facts + bot/hypotheses + bot/candidates：用手工构造、可心算核对的盘口验证
事实（主线、上盘、欧亚差、变盘、热门方、单向升水）、假设触发与代码候选表。"""

import csv
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import candidates, hypotheses, market_facts  # noqa: E402

HEADER = ["快照时间(CST)", "联赛", "开球时间(CST)", "主队", "客队", "博彩公司", "盘口类型",
          "主胜赔率", "平局赔率", "客胜赔率", "凯利(主胜)", "凯利(平局)", "凯利(客胜)",
          "让球", "主队水位", "客队水位", "凯利(主)", "凯利(客)", "数据更新(CST)"]


def make_csv(ah_path, euro_path, *, book="Pinnacle", extra=()):
    """ah_path: [(节点, 让球, 主水, 客水)]；euro_path: [(节点, 主, 平, 客)]。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(HEADER)
    for node, hc, hw, aw in ah_path:
        w.writerow([f"2026-10-17 12:00（{node}）", "Serie A", "", "H", "A", book, "亚盘",
                    "", "", "", "", "", "", hc, hw, aw, "", "", ""])
    for node, ho, do, ao in euro_path:
        w.writerow([f"2026-10-17 12:00（{node}）", "Serie A", "", "H", "A", book, "欧指",
                    ho, do, ao, "", "", "", "", "", "", "", "", ""])
    for row in extra:
        w.writerow(row)
    return buf.getvalue()


def facts_of(text):
    return market_facts.build_facts(market_facts.rows_from_csv(text), "Serie A")


def codes(facts):
    return {t.code: t for t in hypotheses.evaluate(facts)}


class TestFacts(unittest.TestCase):
    def test_main_line_is_closest_to_even(self):
        text = make_csv([("初盘①", -0.25, 1.70, 2.20), ("初盘①", -0.5, 1.95, 1.95),
                         ("初盘①", -0.75, 2.30, 1.65)], [("初盘①", 1.90, 3.50, 4.20)])
        f = facts_of(text)
        self.assertEqual(f.lines[0].handicap, -0.5)
        self.assertEqual(f.upper, "home")

    def test_gap_against_conversion_table(self):
        # 主胜 1.90、上盘净水位 0.90 → 换算表半球（0.5）；实际 -1 → 深于换算 +0.5
        text = make_csv([("初盘①", -1.0, 1.90, 2.00), ("即时", -1.0, 1.90, 2.00)],
                        [("初盘①", 1.90, 3.50, 4.20), ("即时", 1.90, 3.50, 4.20)])
        f = facts_of(text)
        self.assertEqual(f.theory_depth, 0.5)
        self.assertEqual(f.gap_class, "deep")
        self.assertAlmostEqual(f.gap, 0.5)

    def test_moves_phase_heat_and_away_upper(self):
        # 客队让球（主队 +0.5 → +0.75），临场升盘；客胜概率上升 > 3pp → 上盘大热
        text = make_csv([("初盘①", 0.5, 1.95, 1.95), ("中盘③", 0.5, 2.00, 1.90),
                         ("临场②", 0.75, 1.85, 2.05)],
                        [("初盘①", 4.0, 3.6, 1.95), ("临场②", 4.6, 3.8, 1.75)])
        f = facts_of(text)
        self.assertEqual(f.upper, "away")
        self.assertEqual(len(f.moves), 1)
        self.assertEqual(f.moves[0].phase, "late")
        self.assertGreater(f.moves[0].delta, 0)            # 上盘让得更深 = 升盘
        self.assertEqual(f.heat_side, "away")
        self.assertTrue(f.big_heat and f.upper_heat)

    def test_monotone_rise(self):
        text = make_csv([("初盘①", -0.5, 1.85, 2.05), ("初盘②", -0.5, 1.90, 2.00),
                         ("中盘①", -0.5, 1.97, 1.93)], [("初盘①", 1.9, 3.5, 4.2)])
        self.assertTrue(facts_of(text).mono_rise)


class TestHypotheses(unittest.TestCase):
    def test_m07_shallow_no_move_upper_big_heat(self):
        # 主胜 1.60 → 换算 半一(0.75)；实际 -0.25 → 浅于换算；全程不变盘；主胜概率大幅上升
        text = make_csv([("初盘①", -0.25, 1.90, 2.00), ("即时", -0.25, 1.80, 2.10)],
                        [("初盘①", 1.60, 4.0, 5.5), ("即时", 1.45, 4.4, 6.5)])
        hits = codes(facts_of(text))
        self.assertIn("H-M07", hits)
        self.assertEqual((hits["H-M07"].market, hits["H-M07"].side), ("ah", "lower"))
        self.assertNotIn("H-M09", hits)

    def test_m09_aligned_no_move_has_no_direction(self):
        text = make_csv([("初盘①", -0.5, 1.90, 2.00), ("即时", -0.5, 1.92, 1.98)],
                        [("初盘①", 1.90, 3.50, 4.20), ("即时", 1.90, 3.50, 4.20)])
        hits = codes(facts_of(text))
        self.assertIn("H-M09", hits)
        self.assertEqual(hits["H-M09"].market, "none")

    def test_m11_and_r3b_on_aligned_upgrade_with_water_rise(self):
        text = make_csv([("初盘①", -0.5, 1.90, 2.00), ("临场②", -0.75, 2.05, 1.85)],
                        [("初盘①", 1.90, 3.50, 4.20), ("临场②", 1.75, 3.60, 4.80)])
        hits = codes(facts_of(text))
        self.assertIn("H-M11", hits)
        self.assertIn("H-R3b", hits)
        self.assertIn("H-S4", hits)

    def _late(self, ah_path, *, books=(), pin_kelly=("", "", ""), ou=()):
        """ah_path / ou 为 Pinnacle；books 为 (庄, 临场③主胜赔, 临场④主胜赔)。"""
        def row(node, book, kind, *cells):
            return [f"2026-10-17 12:00（{node}）", "Serie A", "", "H", "A", book, kind, *cells]
        extra = [row(n, "Pinnacle", "大小球", "", "", "", "", "", "", line, o, u, "", "", "") for n, line, o, u in ou]
        extra += [row(n, b, "欧指", odds, 3.6, 4.0, "", "", "", "", "", "", "", "", "")
                  for b, a, z in books for n, odds in (("临场③", a), ("临场④", z))]
        extra.append(row("临场④", "Pinnacle", "欧指", 1.95, 3.6, 4.2, *pin_kelly, "", "", "", "", "", ""))
        return facts_of(make_csv(ah_path, [("初盘①", 1.95, 3.6, 4.2)], extra=extra))

    def test_n1_only_counts_raises_in_the_last_six_hours(self):
        late = codes(self._late([("中盘③", -0.5, 1.90, 2.00), ("临场②", -0.75, 2.05, 1.85)]))
        self.assertEqual((late["H-N1"].market, late["H-N1"].side), ("ah", "lower"))
        early = codes(self._late([("初盘①", -0.5, 1.90, 2.00), ("临场①", -0.75, 2.05, 1.85), ("即时", -0.75, 2.05, 1.85)]))
        self.assertNotIn("H-N1", early)                                      # 临场① 距开球 ≥6h，算中期

    def test_n4_needs_drops_only_and_a_water_rebound(self):
        path = [("初盘①", -0.75, 2.05, 1.85), ("中盘②", -0.5, 1.85, 2.05), ("即时", -0.5, 1.90, 2.00)]
        hit = codes(self._late(path))["H-N4"]
        self.assertEqual((hit.market, hit.side), ("ah", "upper"))
        self.assertNotIn("H-N4", codes(self._late(path[:2] + [("即时", -0.5, 1.89, 2.01)])))       # 只升 0.04
        raised = [("初盘①", -0.5, 1.90, 2.00), ("初盘②", -0.75, 2.05, 1.85)] + path[1:]
        self.assertNotIn("H-N4", codes(self._late(raised)))                                      # 升过盘

    def test_total_goal_triggers_use_the_benchmark_main_line(self):
        flat = [("初盘①", -0.5, 1.90, 2.00), ("即时", -0.5, 1.96, 1.94)]
        up = self._late(flat, ou=[("初盘①", 2.5, 1.95, 1.93), ("初盘①", 3.5, 3.4, 1.30), ("即时", 2.75, 1.94, 1.94)])
        self.assertEqual([(t.line, t.over_water) for t in up.totals], [(2.5, 1.95), (2.75, 1.94)])
        self.assertEqual((codes(up)["H-N3"].market, codes(up)["H-N3"].side), ("ou", "over"))
        self.assertNotIn("H-OU09", codes(up))
        both = codes(self._late(flat, ou=[("初盘①", 2.5, 1.90, 1.98), ("即时", 2.5, 1.96, 1.92)]))
        self.assertEqual((both["H-OU09"].market, both["H-OU09"].side), ("ou", "under"))
        self.assertNotIn("H-N3", both)
        self.assertNotIn("H-N3", codes(self._late(flat)))                                        # 没有大小球数据

    def test_kd2_needs_three_books_and_pinnacle_kelly(self):
        flat = [("初盘①", -0.5, 1.90, 2.00), ("即时", -0.5, 1.90, 2.00)]
        cut = [("Bet365", 2.00, 1.95), ("SBO", 2.00, 1.90), ("1xBet", 2.02, 1.96)]
        hit = codes(self._late(flat, books=cut, pin_kelly=(0.98, 1.00, 1.06)))["H-K-D2"]
        self.assertEqual((hit.market, hit.side), ("1x2", "away"))
        self.assertNotIn("H-K-D2", codes(self._late(flat, books=cut[:2], pin_kelly=(0.98, 1.00, 1.06))))
        self.assertNotIn("H-K-D2", codes(self._late(flat, books=cut, pin_kelly=(0.98, 1.00, 1.05))))

    def test_totals_settle_on_the_final_main_line(self):
        from bot.hypothesis_settle import settle_trigger
        flat = [("初盘①", -0.5, 1.90, 2.00), ("即时", -0.5, 1.90, 2.00)]
        f = self._late(flat, ou=[("初盘①", 2.5, 1.95, 1.93), ("即时", 2.75, 1.94, 1.96)])
        over, under = (hypotheses.Trigger("H-X", "ou", side, "") for side in ("over", "under"))
        self.assertEqual(settle_trigger(over, f, (2, 1)), (0.5, 1.94))        # 大 2.75、共 3 球 → 赢半
        self.assertEqual(settle_trigger(under, f, (2, 1)), (-0.5, 1.96))
        self.assertEqual(settle_trigger(over, f, (1, 1)), (-1.0, 1.94))
        self.assertIsNone(settle_trigger(over, self._late(flat), (2, 1)))      # 没有大小球数据不结算

    def test_retired_codes_stay_out_of_the_prompt(self):
        reg = {"H-A": ("已否决", ""), "H-B": ("已停用（太少）", ""), "H-C": ("假设", "")}
        text = hypotheses.format_triggers([hypotheses.Trigger(c, "ah", "upper", "x") for c in ("H-A", "H-B", "H-C")], reg)
        self.assertIn("| H-C |", text)
        self.assertNotIn("H-A", text)
        self.assertNotIn("H-B", text)

    def test_every_code_is_registered_once(self):
        path = Path(__file__).resolve().parents[1] / "rules" / "假设登记表.md"
        listed = [c for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("| H-")
                  for c in hypotheses._expand_codes(line.strip().strip("|").split("|")[0].strip())]
        self.assertEqual([c for c in set(listed) if listed.count(c) > 1], [])
        self.assertEqual([c for c in hypotheses.REGISTRY if c not in listed], [])

    def test_registry_status_lookup_and_format(self):
        reg = hypotheses.registry_status()
        self.assertEqual(reg["H-M09"][0], "观察中")
        self.assertEqual(reg["H-D16"][0], "假设")          # 「H-D14~D17」区间展开
        self.assertTrue(reg["H-D02"][0].startswith("已否决"))
        self.assertTrue(reg["H-M07"][0].startswith("已停用"))
        text = hypotheses.format_triggers(
            [hypotheses.Trigger("H-M09", "none", "", "x")], reg)
        self.assertIn("| H-M09 |", text)
        self.assertIn("已验证假设给出的方向：无", text)

    def test_merged_row_prior_is_split_per_code(self):
        cell = "H-R3a 机判 39 / 33.3%（ROI −37.3%）；H-R3b 机判 299 / 49.1%；旧 LLM 自标 5 / 40%"
        self.assertEqual(hypotheses._prior_for("H-R3a", cell), "机判 39 / 33.3%（ROI −37.3%）")
        self.assertEqual(hypotheses._prior_for("H-R3b", cell), "机判 299 / 49.1%；旧 LLM 自标 5 / 40%")
        self.assertEqual(hypotheses._prior_for("H-D03", "H-D02 机判 214 / 47.2%"), "—")
        self.assertEqual(hypotheses._prior_for("H-OU01", "外部 32 场（未复核）"), "外部 32 场（未复核）")


class TestCandidates(unittest.TestCase):
    def test_quarter_line_edges_follow_1x2_states(self):
        euro = [("即时", 2.00, 3.40, 3.80)]
        text = make_csv([("即时", -0.25, 1.95, 1.95)], euro,
                        extra=[["2026-10-17 12:00（即时）", "Serie A", "", "H", "A", "Bet365", "亚盘",
                                "", "", "", "", "", "", -0.25, 1.93, 1.97, "", "", ""],
                               ["2026-10-17 12:00（即时）", "Serie A", "", "H", "A", "Bet365", "欧指",
                                2.05, 3.30, 3.70, "", "", "", "", "", "", "", "", ""]])
        table = candidates.build_table(text, "Serie A", "H", "A")
        self.assertEqual(table.bookmaker, "Pinnacle")      # 意甲首要分析庄
        rows = {r.play: r for r in table.rows}
        home = rows["让球 H -0.25"]
        self.assertEqual(home.odds, 1.95)                  # 取首要分析庄报价，不取最高价
        # 胜平负两庄平均隐含概率去抽水 → 让 -0.25：win=p主, half_lose=p平
        inv = [(1 / 2.00 + 1 / 2.05) / 2, (1 / 3.40 + 1 / 3.30) / 2, (1 / 3.80 + 1 / 3.70) / 2]
        ph, pd, pa = (x / sum(inv) for x in inv)
        self.assertAlmostEqual(home.edge, ph * 0.95 - pd * 0.5 - pa, places=9)
        self.assertIn("胜平负 平局", rows)
        block = candidates.format_table(table)
        self.assertIn("| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |", block)

    def test_deep_line_without_totals_cannot_be_priced(self):
        text = make_csv([("即时", -1.0, 1.95, 1.95)], [("即时", 1.40, 4.8, 7.5)])
        table = candidates.build_table(text, "Serie A")
        rows = [r for r in table.rows if r.play.startswith("让球")]
        self.assertTrue(rows and all(r.edge is None and not r.eligible for r in rows))


if __name__ == "__main__":
    unittest.main()


AJAX_1X2 = [("Pinnacle", 1.30, 6.46, 8.45), ("Bet365", 1.30, 5.75, 8.50), ("Betano", 1.34, 6.10, 9.00),
            ("1xBet", 1.30, 6.31, 8.90), ("BetVictor", 1.29, 5.75, 8.50), ("Betfair", 1.25, 6.00, 8.50),
            ("Marathonbet", 1.27, 5.95, 8.40), ("SBO", 1.29, 5.51, 6.86), ("William Hill", 1.30, 5.50, 7.50)]
FREIBURG_O15 = [("Pinnacle", 2.72, 1.49), ("Bet365", 2.50, 1.50), ("Betano", 2.47, 1.50), ("1xBet", 2.42, 1.53),
                ("BetVictor", 2.50, 1.47), ("Marathonbet", 2.55, 1.45), ("SBO", 2.42, 1.55)]


def plan_csv(league, euro=(), lines=(), reverse=False):
    """euro: [(庄, 主, 平, 客)]；lines: [(庄, 盘口类型, 线, 主/大水, 客/小水)]。"""
    rows = [[f"2026-12-06 21:08（即时）", league, "", "H", "A", b, "欧指", ho, do, ao, "", "", "",
             "", "", "", "", "", "2026-12-06 16:31"] for b, ho, do, ao in euro]
    rows += [[f"2026-12-06 21:08（即时）", league, "", "H", "A", b, kind, "", "", "", "", "", "",
              ln, hw, aw, "", "", ""] for b, kind, ln, hw, aw in lines]
    return make_csv([], [], extra=list(reversed(rows)) if reverse else rows)


def v2_table(text, league):
    quotes = market_facts.rows_from_csv(text)
    return candidates.build_table_from_quotes(quotes, league, "H", "A", pricing_input=candidates.PricingInput())


class TestReferenceBooks(unittest.TestCase):
    def test_ajax_nine_books_devig_and_draw_sensitivity(self):
        table = v2_table(plan_csv("Eredivisie", AJAX_1X2), "Eredivisie")
        rows = {r.key: r for r in table.priced}
        home, draw = rows[("h2h", "home", None)], rows[("h2h", "draw", None)]
        self.assertAlmostEqual(home.p_market, 0.72684603, places=8)
        self.assertAlmostEqual(draw.p_market, 0.15903553, places=8)
        self.assertAlmostEqual(rows[("h2h", "away", None)].p_market, 0.11411844, places=8)
        self.assertEqual((draw.book, draw.book_role, draw.odds_ref), ("Pinnacle", "primary", 6.46))
        self.assertAlmostEqual(draw.edge_final, 0.0273695, places=6)
        self.assertAlmostEqual(draw.fair_odds, 6.28790, places=4)
        self.assertAlmostEqual(home.edge_final, -0.0551002, places=6)
        self.assertAlmostEqual(goals_model_edge(draw, 5.75), -0.0855457, places=6)
        self.assertAlmostEqual(draw.edge_loo, 0.16032154 * 6.46 - 1, places=7)     # 约 +3.568%
        self.assertEqual(draw.loo_status, "ok")
        self.assertLess(draw.edge_at_median, 0)                                   # 中位平赔 5.95
        self.assertAlmostEqual(draw.edge_at_median, draw.p_final * 5.95 - 1, places=12)
        self.assertEqual(home.loo_status, "not_computed")                         # 只对正值行算
        self.assertEqual(draw.n_books, 9)

    def test_freiburg_team_total_is_built_by_code(self):
        lines = [(b, "客队大小球", 1.5, o, u) for b, o, u in FREIBURG_O15]
        table = v2_table(plan_csv("Bundesliga", [("Pinnacle", 2.4, 3.6, 2.8)], lines), "Bundesliga")
        over = next(r for r in table.priced if r.key == ("ou_away", "over", 1.5))
        self.assertEqual((over.play, over.book, over.n_books, over.base_source),
                         ("A 队进球 大 1.5", "Pinnacle", 7, "team_market"))
        self.assertAlmostEqual(over.p_market, 0.37392939, places=8)
        self.assertAlmostEqual(over.edge_final, 0.017088, places=6)
        self.assertAlmostEqual(goals_model_edge(over, 2.55), -0.046480, places=6)
        self.assertAlmostEqual(over.price_room, 0.0168, places=4)
        self.assertLess(over.edge_stress, 0)                                      # 下调 2% 后转负
        ids = candidates.format_table(table)
        self.assertIn("A 队进球 大 1.5", ids)
        bare = v2_table(plan_csv("Bundesliga", [("Pinnacle", 2.4, 3.6, 2.8)]), "Bundesliga")
        self.assertEqual(len(bare.priced), len(table.priced) - 2)
        self.assertNotIn("队进球", candidates.format_table(bare))
        self.assertEqual([r.market for r in table.priced][-2:], ["ou_away", "ou_away"])

    def test_benchmark_book_is_pinnacle_then_bet365(self):
        books = {"SBO", "Bet365", "1xBet", "Pinnacle"}
        self.assertEqual(market_facts.pick_bookmaker(books), "Pinnacle")
        self.assertEqual(market_facts.pick_bookmaker(books - {"Pinnacle"}), "Bet365")
        self.assertEqual(market_facts.pick_bookmaker({"SBO", "1xBet"}), "1xBet")          # 两家都没有：名称排序
        self.assertIsNone(market_facts.pick_bookmaker(set()))
        self.assertEqual([market_facts.bookmaker_role(b) for b in ("pinnacle", "Bet365", "SBO", "")],
                         ["primary", "backup", "other", "other"])

    def test_benchmark_book_does_not_depend_on_league(self):
        euro = [("Bet365", 2.0, 3.5, 3.8), ("SBO", 2.0, 3.3, 3.6), ("Pinnacle", 2.02, 3.5, 3.9)]
        for league in ("Premier League", "J1 League", "Primeira Liga", "FA Cup", "Eliteserien"):
            table = candidates.build_table(plan_csv(league, euro), league, "H", "A")
            self.assertEqual(table.bookmaker, "Pinnacle", league)

    def test_reference_book_per_line_falls_back_to_backup_then_other(self):
        euro = [("BetVictor", 2.0, 3.4, 3.8), ("1xBet", 2.02, 3.3, 3.7), ("Bet365", 2.0, 3.5, 3.8)]
        lines = [("BetVictor", "大小球", 3.0, 2.30, 1.62), ("1xBet", "大小球", 3.0, 2.35, 1.60)]
        table = v2_table(plan_csv("Premier League", euro, lines), "Premier League")
        over3 = next(r for r in table.priced if r.key == ("ou", "over", 3.0))
        self.assertEqual((over3.book, over3.book_role), ("1xBet", "other"))          # 首要、备选都没挂这条线
        self.assertEqual(next(r for r in table.priced if r.market == "h2h").book, "Bet365")
        only = v2_table(plan_csv("Premier League", euro, lines[1:]), "Premier League")
        over3 = next(r for r in only.priced if r.key == ("ou", "over", 3.0))
        self.assertEqual((over3.book, over3.book_role), ("1xBet", "other"))
        legacy = candidates.build_table(plan_csv("Premier League", euro, lines), "Premier League", "H", "A")
        self.assertEqual(next(c for c in legacy.rows if c.play == "大小球 大 3").odds, 2.35)   # 旧口径按字母

    def test_btts_without_primary_and_input_order(self):
        euro = [("Pinnacle", 1.30, 6.46, 8.45), ("Bet365", 1.30, 5.75, 8.50)]
        lines = [("Bet365", "双进", "", 1.51, 2.45), ("1xBet", "双进", "", 1.51, 2.39)]
        a = v2_table(plan_csv("Eredivisie", euro, lines), "Eredivisie")
        b = v2_table(plan_csv("Eredivisie", euro, lines, reverse=True), "Eredivisie")
        yes = next(r for r in a.priced if r.key == ("btts", "yes", None))
        self.assertEqual((yes.book, yes.book_role, yes.odds_ref), ("Bet365", "backup", 1.51))
        self.assertEqual([candidates._row_payload(i, r) for i, r in enumerate(a.priced)],
                         [candidates._row_payload(i, r) for i, r in enumerate(b.priced)])


def goals_model_edge(row, odds):
    from bot import goals_model
    return goals_model.edge_from_states(row.s_final, odds)


class TestConsistentLines(unittest.TestCase):
    def test_mispaired_line_is_dropped_before_main_line(self):
        # −0.5 主队约 42%，−1.5 却约 55%：后者自相矛盾（疑似配对错位），不得被选为主线
        text = make_csv([("即时", -0.5, 2.15, 1.60), ("即时", -1.5, 1.67, 2.04),
                         ("即时", 0.0, 1.75, 2.10)], [("即时", 2.6, 3.4, 2.7)])
        quotes = [q for q in market_facts.rows_from_csv(text) if q.market == "ah"]
        kept = {q.handicap for q in market_facts.consistent_lines(quotes)}
        self.assertEqual(kept, {-0.5, 0.0})
        self.assertNotEqual(market_facts.main_line(quotes).handicap, -1.5)


class TestLegacyAhSign(unittest.TestCase):
    """2026-09-06 16:50Z 之前入库的亚盘行让球符号相反（parser 旧 bug），读库时须翻回。"""

    def _conn(self, rows):
        import sqlite3
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE odds_history (fixture_id INT, snapshot_utc TEXT, node_label TEXT, "
                     "bookmaker_id INT, bookmaker TEXT, market TEXT, home_odds REAL, draw_odds REAL, "
                     "away_odds REAL, kelly_home REAL, kelly_draw REAL, kelly_away REAL, handicap REAL, "
                     "home_water REAL, away_water REAL)")
        for snap, node, market, hc, hw, aw in rows:
            conn.execute("INSERT INTO odds_history VALUES (1, ?, ?, 4, 'Pinnacle', ?, NULL, NULL, NULL, "
                         "NULL, NULL, NULL, ?, ?, ?)", (snap, node, market, hc, hw, aw))
        return conn

    def test_pre_fix_rows_are_flipped_and_merged_with_post_fix(self):
        conn = self._conn([
            ("2026-09-06T10:00:00Z", "初盘①", "ah", 0.75, 1.90, 2.00),   # 旧 bug：实为主让 −0.75
            ("2026-09-06T10:00:00Z", "初盘①", "ou", 2.5, 1.90, 2.00),    # 大小球不受影响
            ("2026-09-06T17:00:00Z", "初盘①", "ah", -0.75, 1.95, 1.95),  # 修复后同一条线
        ])
        quotes = market_facts.rows_from_db(conn, 1)
        ah = [q for q in quotes if q.market == "ah"]
        self.assertEqual([(q.handicap, q.home_water) for q in ah], [(-0.75, 1.95)])
        self.assertEqual([q.handicap for q in quotes if q.market == "ou"], [2.5])

    def test_pre_fix_only_row_is_corrected(self):
        conn = self._conn([("2026-08-20T10:00:00Z", "初盘①", "ah", -0.5, 2.10, 1.80)])
        self.assertEqual([q.handicap for q in market_facts.rows_from_db(conn, 1)], [0.5])

"""scripts/build_hypothesis_stats.write_back：「后」列写回，含合并行按编号分段。"""

import sqlite3
import sys
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import backtest_hypotheses as bt  # noqa: E402
import build_hypothesis_stats as stats  # noqa: E402
from bot import hypotheses, market_facts  # noqa: E402
from test_market_facts import make_csv  # noqa: E402

TABLE = "\n".join([
    "| 编号 | 触发摘要 | 预测 | 来源 | 机判 | 前样本 | 后 | 状态 |",
    "|------|---------|------|------|------|--------|----|------|",
    "| H-M09 | x | 无方向 | AH | ✓ | 机判触发 493 | 0 | 观察中 |",
    "| H-R3a / H-R3b | x | 上 / 下 | AH | ✓ | — | 0 | 假设 |",
    "| H-S1~S4 | x | 下 / 上 / 上 / 下 | AH | ✓ | — | 0 | 假设 |",
    "| H-T3 / H-T4 | x | 上 / 下 | AH | ✓ | — | 0 | 假设 |",
])


def tally(wins, losses):
    t = bt.Tally()
    for i in range(wins):
        t.add(1, 1.9, f"2026-12-{i + 1:02d}")
    for i in range(losses):
        t.add(-1, 1.9, f"2026-12-{i + 1:02d}")
    return t


def post_column(text, code):
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if cells[0] == code:
            return cells[6]
    raise KeyError(code)


class TestWriteBack(unittest.TestCase):
    def test_single_and_merged_rows(self):
        out = stats.write_back(TABLE, {
            "H-M09": tally(3, 1), "H-R3b": tally(1, 1), "H-S1": tally(2, 0), "H-S4": tally(0, 1)})
        self.assertEqual(post_column(out, "H-M09"), "4 / 75.0%")
        self.assertEqual(post_column(out, "H-R3a / H-R3b"), "H-R3b 2 / 50.0%")
        self.assertEqual(post_column(out, "H-S1~S4"), "H-S1 2 / 100.0%；H-S4 1 / 0.0%")
        self.assertEqual(post_column(out, "H-T3 / H-T4"), "0")      # 无后样本 → 不动
        for line in out.splitlines()[2:]:
            self.assertEqual(line.count("|"), 9)                     # 列数不变


class TestRegularTimeScores(unittest.TestCase):
    def test_status_rules(self):
        rs = bt.regular_score
        self.assertEqual(rs({"status": "FT", "home": 2, "away": 1}), ((2, 1), "ok"))
        self.assertEqual(rs({"status": "FT", "home": 2, "away": 1, "ft_home": 2, "ft_away": 1}), ((2, 1), "ok"))
        self.assertEqual(rs({"status": "AET", "home": 2, "away": 1, "ft_home": 1, "ft_away": 1}), ((1, 1), "ok"))
        self.assertEqual(rs({"status": "PEN", "home": 1, "away": 1}), (None, "extra_time_without_fulltime"))
        self.assertEqual(rs({"status": "CANC", "home": None, "away": None}), (None, "void"))
        self.assertEqual(rs({"status": "NS"}), (None, "not_final"))
        self.assertEqual(rs(None), (None, "no_score"))

    def test_legacy_loader_keeps_final_goals(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "2026-12-01.json").write_text(
                '[{"id": 7, "status": "AET", "home": 2, "away": 1},'
                ' {"id": 8, "status": "AET", "home": 3, "away": 2, "ft_home": 2, "ft_away": 2}]',
                encoding="utf-8")
            self.assertEqual(bt.load_scores(scores_dir=Path(tmp)), {7: (2, 1), 8: (3, 2)})
            self.assertEqual(bt.load_scores(regular_time=True, scores_dir=Path(tmp)), {8: (2, 2)})


def _slim_db(path, fixtures, quotes):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE fixtures (fixture_id INT, league_name TEXT, home_team TEXT, "
                 "away_team TEXT, commence_utc TEXT)")
    conn.execute("CREATE TABLE odds_node_last (fixture_id INT, snapshot_utc TEXT, node_label TEXT, "
                 "bookmaker_id INT, bookmaker TEXT, market TEXT, home_odds REAL, draw_odds REAL, "
                 "away_odds REAL, kelly_home REAL, kelly_draw REAL, kelly_away REAL, handicap REAL, "
                 "home_water REAL, away_water REAL)")
    conn.executemany("INSERT INTO fixtures VALUES (?, 'Serie A', 'H', 'A', ?)", fixtures)
    conn.executemany("INSERT INTO odds_node_last VALUES (?, ?, '即时', 4, 'Pinnacle', 'ah', NULL, NULL, "
                     "NULL, NULL, NULL, NULL, -0.5, ?, 1.9)", quotes)
    conn.commit()
    conn.close()


class TestPostRegistrationCollection(unittest.TestCase):
    def test_dedupe_prefers_latest_prekickoff_snapshot_then_source_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp, "a.db"), Path(tmp, "b.db")
            kick = "2026-12-01T12:00:00Z"
            _slim_db(a, [(1, kick), (2, kick), (3, "2026-11-01T12:00:00Z")],
                     [(1, "2026-12-01T10:00:00Z", 1.90), (2, "2026-12-01T10:00:00Z", 1.90),
                      (3, "2026-11-01T10:00:00Z", 1.90)])
            _slim_db(b, [(1, kick), (2, kick)],
                     [(1, "2026-12-01T11:00:00Z", 1.80), (1, "2026-12-01T12:30:00Z", 1.50),
                      (2, "2026-12-01T10:00:00Z", 1.70)])
            rows = stats.collect_fixtures([(a, "odds_node_last"), (b, "odds_node_last")], "2026-11-12")
            by_id = {r[0]: r for r in rows}
            self.assertEqual(sorted(by_id), [1, 2])                       # 登记前的 3 号不计
            self.assertEqual(by_id[1][4], "b.db:odds_node_last")          # 开球前更晚的快照
            self.assertEqual(by_id[1][3][0].home_water, 1.80)             # 开球后的 12:30 不用
            self.assertEqual(by_id[2][4], "a.db:odds_node_last")          # 同时刻按来源顺序


class TestFactsCache(unittest.TestCase):
    NOW = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db, self.cache = Path(tmp.name, "a.db"), Path(tmp.name, "out", "facts.pkl")
        _slim_db(self.db, [(1, "2026-12-01T12:00:00Z"), (2, "2026-12-01T13:30:00Z"), (3, "2026-12-01T20:00:00Z"),
                           (4, "2026-11-01T12:00:00Z"), (5, "2026-12-01T11:00:00Z")],
                 [(1, "2026-12-01T10:00:00Z", 1.90), (1, "2026-12-01T12:30:00Z", 1.50),
                  (2, "2026-12-01T10:00:00Z", 1.90), (3, "2026-12-01T10:00:00Z", 1.90),
                  (4, "2026-11-01T10:00:00Z", 1.90)])

    def _collect(self, **kw):
        source = (self.db, "odds_node_last")
        with patch.object(market_facts, "rows_from_db", wraps=market_facts.rows_from_db) as read:
            rows = stats.collect_facts(source, "2026-11-12", self.cache, now=self.NOW, **kw)
        return rows, sorted(c.args[1] for c in read.call_args_list)

    def test_same_facts_as_uncached_and_second_run_reads_only_unsettled(self):
        plain = [(r[0], market_facts.build_facts(r[3], r[1]))
                 for r in stats.collect_fixtures([(self.db, "odds_node_last")], "2026-11-12")]
        first, read = self._collect()
        self.assertEqual([(r[0], r[3]) for r in first], plain)               # 顺序、去开球后报价、去登记前都一致
        self.assertEqual(read, [1, 2, 3, 5])
        second, read = self._collect()
        self.assertEqual(second, first)
        self.assertEqual(read, [2, 3, 5])                                    # 刚开球、未开球、没报价的照常读
        self.assertEqual([r[0] for r in self._collect(started_only=True)[0]], [1, 2])

    def test_reschedule_algorithm_change_and_corrupt_file_recompute(self):
        self._collect()
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE fixtures SET commence_utc='2026-12-01T12:15:00Z' WHERE fixture_id=1")
        conn.commit()
        conn.close()
        self.assertIn(1, self._collect()[1])
        self.assertNotIn(1, self._collect()[1])
        with patch.object(stats, "_facts_version", return_value="new"):
            self.assertIn(1, self._collect()[1])
        self.cache.write_bytes(b"broken")
        self.assertIn(1, self._collect()[1])
        self.assertEqual([p.name for p in self.cache.parent.iterdir()], ["facts.pkl"])   # 不留临时文件


class TestCountsAndAdvice(unittest.TestCase):
    def _fixture(self, fid, ah_path, euro_path):
        quotes = market_facts.rows_from_csv(make_csv(ah_path, euro_path))
        return fid, "Serie A", "2026-12-01T12:00:00Z", quotes, "x"

    def test_missing_score_and_non_directional_are_counted_apart(self):
        m07 = self._fixture(1, [("初盘①", -0.25, 1.90, 2.00), ("即时", -0.25, 1.80, 2.10)],
                            [("初盘①", 1.60, 4.0, 5.5), ("即时", 1.45, 4.4, 6.5)])
        m09 = self._fixture(2, [("初盘①", -0.5, 1.90, 2.00), ("即时", -0.5, 1.92, 1.98)],
                            [("初盘①", 1.90, 3.50, 4.20), ("即时", 1.90, 3.50, 4.20)])
        records = {1: {"status": "PEN", "home": 1, "away": 1}, 2: {"status": "FT", "home": 0, "away": 0}}
        tallies, counts, gaps, n_fix, n_scored = stats.evaluate_post([m07, m09], records)
        self.assertEqual((n_fix, n_scored), (2, 1))
        self.assertEqual(counts["H-M07"]["missing_score"], 1)
        self.assertEqual(counts["H-M07"]["settled"], 0)
        self.assertEqual(counts["H-M09"]["non_directional"], 1)
        self.assertEqual(gaps["2026-12-01"]["extra_time_without_fulltime"], 1)
        self.assertNotIn("H-M07", tallies)

    def test_retired_codes_and_per_code_start_dates(self):
        fx = self._fixture(1, [("初盘①", -0.25, 1.90, 2.00), ("即时", -0.25, 1.80, 2.10)],
                           [("初盘①", 1.60, 4.0, 5.5), ("即时", 1.45, 4.4, 6.5)])       # 2026-12-01 开球，触发 H-M07
        records = {1: {"status": "FT", "home": 0, "away": 1}}
        run = lambda **kw: stats.evaluate_post([fx], records, **kw)[1]
        self.assertEqual(run()["H-M07"]["settled"], 1)
        self.assertNotIn("H-M07", run(registry={"H-M07": ("已停用（太少）", "")}))
        self.assertNotIn("H-M07", run(starts={"H-M07": "2026-12-02"}))
        self.assertEqual(run(starts={"H-M07": "2026-12-01"})["H-M07"]["settled"], 1)
        rows = "\n".join(["| H-N1 | 升盘（2027-01-01 起计） | 下盘 | x | ✓ | — | 0 | 假设 |",
                          "| H-Z1 | 归档（2026-12-05 登记） | 下盘 | x | ✓ | — | 0 | 假设 |",
                          "| H-M09 | 不变盘 | 无 | x | ✓ | — | 0 | 观察中 |"])
        self.assertEqual(stats.code_start_dates(rows), {"H-N1": "2027-01-01", "H-Z1": "2026-12-05"})

    def test_recommend_never_upgrades_without_priced_samples(self):
        t = tally(70, 40)                         # 110 场有赔率但前后半不全正也不升级
        t.dated = [(f"2026-12-{i:02d}", -0.5 if i < 40 else 1.0) for i in range(1, 111)]
        self.assertEqual(stats.recommend(t, Counter(), "假设"), "未达标")
        small = tally(5, 1)
        self.assertEqual(stats.recommend(small, Counter(missing_price=2), "假设"), "待补数据")
        self.assertEqual(stats.recommend(small, Counter(), "已验证（2026-12）"), "已人工登记")
        unpriced = bt.Tally()
        for i in range(120):
            unpriced.add(1 if i % 2 else -1, None, f"2026-12-{i % 28 + 1:02d}")
        self.assertEqual(unpriced.stake, 0)
        self.assertNotIn("已验证", stats.recommend(unpriced, Counter(), "假设"))

    def test_merged_row_must_be_split_before_upgrading_one_code(self):
        notes = stats._merged_rows_to_split(TABLE, {"H-R3b": "达到建议门槛（已验证）"})
        self.assertEqual(notes, ["H-R3a / H-R3b：仅 H-R3b 达到门槛，先拆行再确认状态"])
        self.assertEqual(stats.write_back(TABLE, {}), TABLE)        # 状态与表格不被改动


class TestCandidateAuthority(unittest.TestCase):
    def setUp(self):
        text = make_csv([("初盘①", -0.25, 1.90, 2.00), ("即时", -0.25, 1.80, 2.10)],
                        [("初盘①", 1.60, 4.0, 5.5), ("即时", 1.45, 4.4, 6.5)])
        self.facts = market_facts.build_facts(market_facts.rows_from_csv(text), "Serie A")
        self.triggers = hypotheses.evaluate(self.facts)          # H-M07：下盘 = 客 +0.25

    def test_registry_verified_but_not_triggered_stays_weak(self):
        dirs = hypotheses.verified_directions(self.facts, self.triggers, {"H-M01": ("已验证", "")})
        self.assertEqual(dirs, [])
        auth = hypotheses.candidate_authority(("ah", "home", -0.25), dirs, "medium")
        self.assertEqual(auth.signal, "weak")

    def test_side_and_line_must_match(self):
        dirs = hypotheses.verified_directions(self.facts, self.triggers, {"H-M07": ("已验证", "")})
        self.assertEqual(dirs, [hypotheses.VerifiedDirection("H-M07", "ah", "away", 0.25)])
        auth = hypotheses.candidate_authority
        self.assertEqual(auth(("ah", "away", 0.25), dirs, "medium").signal, "medium")
        self.assertEqual(auth(("ah", "home", -0.25), dirs, "medium").signal, "weak")   # 选了上盘
        self.assertEqual(auth(("ah", "away", 0.5), dirs, "medium").signal, "weak")     # 盘口不同
        self.assertEqual(auth(("ah", "away", 0.25), dirs, "none").signal, "none")      # 正式无不升档
        one = auth(("ah", "away", 0.25), dirs, "strong")
        self.assertEqual((one.signal, one.notes), ("medium", ("基本面同向未机判",)))

    def test_two_codes_same_line_reach_strong_and_opposites_cancel(self):
        V = hypotheses.VerifiedDirection
        same = [V("H-A", "ah", "away", 0.25), V("H-B", "ah", "away", 0.25)]
        self.assertEqual(hypotheses.candidate_authority(("ah", "away", 0.25), same, "strong").signal, "strong")
        self.assertEqual(hypotheses.candidate_authority(("ah", "away", 0.25), same, "medium").signal, "medium")
        clash = same[:1] + [V("H-C", "ah", "home", -0.25)]
        auth = hypotheses.candidate_authority(("ah", "away", 0.25), clash, "strong")
        self.assertEqual((auth.signal, auth.conflicts, auth.notes), ("weak", ("H-A", "H-C"), ("signal_conflict",)))
        draw = hypotheses.candidate_authority(("h2h", "draw", None), clash + [V("H-D", "h2h", "draw", None)], "strong")
        self.assertEqual(draw.signal, "medium")                              # 其他市场不受冲突影响

    def test_not_home_does_not_upgrade_draw_or_away(self):
        dirs = [hypotheses.VerifiedDirection("H-K", "h2h", "not_home", None)]
        for side in ("draw", "away", "home"):
            self.assertEqual(hypotheses.candidate_authority(("h2h", side, None), dirs, "strong").signal, "weak")


if __name__ == "__main__":
    unittest.main()

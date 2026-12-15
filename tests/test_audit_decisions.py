import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import config, typesafe_decisions as td  # noqa: E402
from scripts import audit_decisions as audit  # noqa: E402

REPORT = """## 比赛：Home FC vs Away FC
### 7. 最终精算结论
- **亚盘判定**：无倾向
- **信号强度**：无
- **数据质量**：100 / 100
### 8. 投注决策
| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |
|----|------|------|-------------|--------|--------|------|------|
| C01 | 让球 Home FC -0.5 | 1.95 | 51.3% | 50.0% | 50.0% | −2.5% | eligible |
| C02 | 让球 Away FC +0.5 | 1.95 | 51.3% | 50.0% | 50.0% | −2.5% | eligible |
| C03 | 胜平负 Home FC 胜 | 2.10 | 47.6% | 48.0% | 48.0% | +0.8% | eligible |
| C04 | 胜平负 平局 | 3.60 | 27.8% | 27.0% | 27.0% | −2.8% | eligible |
| C05 | 胜平负 Away FC 胜 | 4.00 | 25.0% | 25.0% | 25.0% | +0.0% | eligible |
| C06 | 大小球 大 2.5 | 1.90 | 52.6% | 53.0% | 53.0% | +0.7% | eligible |
| C07 | 大小球 小 2.5 | 1.70 | 58.8% | 47.0% | 47.0% | −20.1% | excluded |
| C08 | 双进 Yes | 1.80 | 55.6% | 52.0% | 52.0% | −6.4% | eligible |
| C09 | Home FC 队进球 大 1.5 | 2.40 | 41.7% | 42.0% | 42.0% | +0.8% | eligible |
- **选中候选 ID**：C03
- **选中项**：胜平负 Home FC 胜
"""


def _archived(report: str) -> str:
    selection = td.select_decision(report, min_confidence=None, use_jev=False)
    return td.apply_selection(report, selection)


class AuditBaselineTests(unittest.TestCase):
    def setUp(self):
        patches = {"EXPLORE_MODE": "on", "EXPLORE_STAKE": 1.0, "EXPLORE_MIN_EDGE": -0.03,
                   "PARLAY_STAKE_BANKROLL": 100.0, "PARLAY_STAKE_CAP": 12.0}
        for name, value in patches.items():
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_replay_matches_archived_and_counts_markets(self):
        row = audit.audit_report(Path("2026-12-20/Home_FC_vs_Away_FC_report.md"), _archived(REPORT))
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["basis"], "report_only")
        self.assertEqual((row["rows"], row["eligible"], row["excluded"]), (9, 8, 1))
        self.assertEqual([cid for cid, _ in row["positive"]], ["C03", "C06", "C09"])
        self.assertEqual(row["diffs"], [])
        self.assertEqual(row["archived"]["id"], row["replay"]["id"])
        self.assertEqual(row["markets"]["胜平负"], [1, 3])
        self.assertEqual(row["markets"]["单队大小"], [1, 1])
        self.assertEqual(row["markets"]["全场大小"], [1, 1])   # excluded 行不进分母

    def test_stake_difference_is_reported(self):
        text = _archived(REPORT).replace('"stake":0.1', '"stake":0.2')
        row = audit.audit_report(Path("2026-12-20/x_report.md"), text)
        self.assertEqual(row["diffs"], ["stake"])

    def test_missing_final_is_kept_out_of_denominators(self):
        good = audit.audit_report(Path("2026-12-20/a_report.md"), _archived(REPORT))
        bad = audit.audit_report(Path("2026-12-20/b_report.md"), REPORT)
        self.assertEqual(bad["status"], "missing_final")
        s = audit.summarize([good, bad])
        self.assertEqual(s["matches"], 1)
        self.assertEqual(s["eligible"], 8)
        self.assertEqual(s["zero"], 1)
        self.assertEqual(s["candidate_positive_rate"], "3/8 = 37.50%")
        self.assertEqual(s["match_staked_rate"], "1/1 = 100.00%")

    def test_unlocked_files_are_listed_as_new_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locked = root / "2026-12-06" / "Ajax_vs_Utrecht_report.md"
            extra = root / "2026-12-20" / "Home_FC_vs_Away_FC_report.md"
            for path in (locked, extra):
                path.parent.mkdir(parents=True)
                path.write_text(_archived(REPORT), encoding="utf-8-sig")
            paths = audit.collect(root)
            self.assertEqual([audit.sample_key(p) for p in paths],
                             ["2026-12-06/Ajax_vs_Utrecht_report.md",
                              "2026-12-20/Home_FC_vs_Away_FC_report.md"])
            rows = [audit.audit_report(p, p.read_text(encoding="utf-8-sig")) for p in paths]
            md = audit.render_baseline(root, [(p, audit.sha256(p)) for p in paths], rows)
            self.assertIn("锁定基线 1 份；新增样本 1 份；锁定样本缺文件 9 份", md)
            self.assertIn("## 新增样本（不进基线）", md)



def _odds_db(path, fixtures, quotes):
    import sqlite3
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE fixtures (fixture_id INT, league_name TEXT, home_team TEXT, "
                 "away_team TEXT, commence_utc TEXT)")
    conn.execute("CREATE TABLE odds_node_last (fixture_id INT, snapshot_utc TEXT, node_label TEXT, "
                 "bookmaker_id INT, bookmaker TEXT, market TEXT, home_odds REAL, draw_odds REAL, "
                 "away_odds REAL, kelly_home REAL, kelly_draw REAL, kelly_away REAL, handicap REAL, "
                 "home_water REAL, away_water REAL)")
    conn.executemany("INSERT INTO fixtures VALUES (?, 'Serie A', 'H', 'A', ?)", fixtures)
    conn.executemany("INSERT INTO odds_node_last VALUES (?, ?, '即时', 1, ?, 'h2h', ?, ?, ?, NULL, NULL, "
                     "NULL, NULL, NULL, NULL)", quotes)
    conn.commit()
    conn.close()


class AuditEvaluateTests(unittest.TestCase):
    def test_mixed_sources_count_one_prematch_report_per_fixture(self):
        import json
        from bot import candidates
        from test_typesafe_decisions import _v2_fixture
        table, _ = _v2_fixture()
        payload = candidates.pricing_payload(table)
        kickoff = "2026-12-13T16:30:00Z"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "sample.db"
            _odds_db(db, [(5, kickoff)], [(5, "2026-12-13T15:00:00Z", "Pinnacle", 2, 3, 4)])
            (root / "scores.json").write_text(json.dumps([dict(id=5, status="FT", home=1, away=1)]))
            for name, time in (("before", "16:00"), ("after", "16:40")):
                payload["input"].update(fixture_id=5, kickoff_utc=kickoff,
                                        asof_utc=f"2026-12-13T{time}:00Z", run_kind="prematch")
                data = json.dumps(dict(schema="decision_final/1", pricing_v2=payload))
                (root / f"{name}_report.md").write_text(f"<!-- decision_final {data} -->")
            args = SimpleNamespace(root=tmp, db=[db], table="odds_node_last", scores=tmp, prices=None,
                                   since=None, until=None, limit=None, r2_limit=0)
            md, data = audit.evaluate(args)
            self.assertIn("| 胜平负 | late | 1 |", md)
            self.assertIn("| 让球 | late | 1 |", md)
            self.assertEqual(data["selection"]["A:all"]["n"], 1)
            args.since = "2026-12-14"
            self.assertEqual(audit.evaluate(args)[1]["selection"]["A:all"]["n"], 0)
            (root / "before_report.md").unlink()
            self.assertFalse(audit._report_samples(root, {})[0])

    def test_days_split_into_whole_day_segments(self):
        days = [f"2026-10-{d:02d}" for d in range(1, 11)] + ["2026-10-01", "2026-10-10"]
        seg = audit.split_days(days)
        self.assertEqual([sum(v == s for v in seg.values()) for s in ("early", "middle", "late")], [6, 2, 2])
        self.assertEqual((seg["2026-10-01"], seg["2026-10-10"]), ("early", "late"))

    def test_partial_settlements_use_the_selected_side_line(self):
        self.assertEqual(audit.settle_key(("ah", "away", 0.25), (1, 1)), 0.5)      # 平局：受让 +0.25 半赢
        self.assertEqual(audit.settle_key(("ah", "home", -0.25), (1, 1)), -0.5)
        self.assertEqual(audit.settle_key(("ou", "over", 3.0), (2, 1)), 0.0)        # 恰 3 球走盘
        self.assertEqual(audit.settle_key(("ou_home", "over", 1.5), (2, 0)), 1.0)
        self.assertEqual(audit.settle_key(("h2h", "draw", None), (0, 0)), 1.0)
        self.assertEqual(audit.settle_key(("btts", "no", None), (2, 0)), 1.0)
        brier, ll = audit.score_states({"win": 0.4, "half_win": 0.2, "lose": 0.4}, "half_win")
        self.assertAlmostEqual(brier, 0.16 + 0.64 + 0.16, places=12)
        self.assertAlmostEqual(ll, -__import__("math").log(0.2), places=12)
        b, l = audit.score_1x2({"home": 0.5, "draw": 0.3, "away": 0.2}, (0, 2))
        self.assertAlmostEqual(b, 0.25 + 0.09 + 0.64, places=12)

    def test_roi_summary_and_bootstrap(self):
        picks = [{"fixture_id": i, "kickoff": f"2026-10-0{i}T12:00:00Z", "pnl": x, "stake": 1.0}
                 for i, x in enumerate([1.0, -1.0, -1.0, 2.0], start=1)]
        r = audit.roi_summary(picks)
        self.assertEqual((r["n"], r["units"], r["max_drawdown"]), (4, 1.0, 2.0))
        self.assertAlmostEqual(r["roi_drop_best"], -1 / 3, places=12)
        self.assertEqual((r["roi_first_half"], r["roi_second_half"]), (0.0, 0.5))
        self.assertEqual(audit.roi_summary([]), {"n": 0})
        by_day = {"d1": [1.0], "d2": [-1.0]}
        self.assertEqual(audit.bootstrap(by_day, reps=50), audit.bootstrap(by_day, reps=50))  # 固定种子
        self.assertEqual(audit.bootstrap({}, reps=10), {"valid": 0})
        sparse = audit.bootstrap({"d1": [1.0]}, reps=200, paired={"d2": [0.5]})
        self.assertLess(sparse["valid"], 200)                    # 空组不记 0，只计有效重复

    def test_db_samples_dedupe_and_count_missing_scores(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp, "a.db"), Path(tmp, "b.db")
            kick = "2026-10-05T12:00:00Z"
            books = [("Pinnacle", 2.0, 3.4, 3.9), ("Bet365", 2.05, 3.3, 3.8)]
            _odds_db(a, [(1, kick), (2, kick)],
                     [(fid, "2026-10-05T10:00:00Z", bk, h, d, aw) for fid in (1, 2) for bk, h, d, aw in books])
            _odds_db(b, [(1, kick)], [(1, "2026-10-05T11:00:00Z", bk, h, d, aw) for bk, h, d, aw in books]
                     + [(1, "2026-10-05T12:30:00Z", "Pinnacle", 9.0, 9.0, 9.0),
                        (1, "2026-10-05T12:00:00+00:00", "Pinnacle", 9.0, 9.0, 9.0)])
            records = {1: {"status": "FT", "home": 2, "away": 0}, 2: {"status": "PEN", "home": 1, "away": 1}}
            samples, gaps = audit._db_samples([(a, "odds_node_last"), (b, "odds_node_last")], records,
                                              None, None, None)
            self.assertEqual([s["fixture_id"] for s in samples], [1])
            self.assertEqual(samples[0]["source"], "b.db:odds_node_last")      # 开球前更晚的快照
            self.assertNotIn(9.0, [r.odds_ref for r in samples[0]["rows"]])   # 开球后报价不用
            self.assertEqual(gaps["missing_score"], 1)                         # AET/PEN 缺常规时间比分

    def test_evaluate_keeps_evidence_classes_apart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "report")
            path = root / "2026-12-20" / "Home_FC_vs_Away_FC_report.md"
            path.parent.mkdir(parents=True)
            path.write_text(_archived(REPORT), encoding="utf-8")
            args = SimpleNamespace(root=str(root), db=None, table="odds_node_last", scores=tmp, prices=None,
                                   since=None, until=None, limit=None, r2_limit=0, out=None)
            md, data = audit.evaluate(args)
        self.assertEqual(data["inputs"]["report_only"], ["2026-12-20/Home_FC_vs_Away_FC_report.md"])
        self.assertIn("真实成交记录：未提供", md)
        self.assertIn("| A | all | 0 | 无样本", md)                     # 旧报告不产生虚构 ROI
        self.assertIn("完整赛前基本面快照样本：0 场", md)


if __name__ == "__main__":
    unittest.main()

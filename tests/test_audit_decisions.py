import os
import sys
import tempfile
import unittest
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()

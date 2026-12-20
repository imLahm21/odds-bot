"""置信度研究离线工具（docs/置信度评分与决策可靠性改造计划.md 第 1~3、9.1 节 P0）。

运行：python -B -m unittest tests.test_confidence_audit -v
全部在临时目录里构造报告、最小 SQLite 库与旧缓存；只隔离比分接口这一外部边界。
"""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("APIFOOTBALL_KEY", "offline-test-key")

from bot import confidence  # noqa: E402
from scripts import backtest_reports as bt  # noqa: E402
from scripts import confidence_audit as ca  # noqa: E402

OLD_RULES = ("4f1d6b68", "131dffa9")
NEW_RULES = ("d60964b5", "131dffa9")


def manifest(rules=OLD_RULES) -> str:
    body = {"schema": "rules_manifest/1", "files": [
        {"file": "CLAUDE.md", "sha": rules[0], "chars": 1},
        {"file": "rules/风控验证/reference_staking_kelly.md", "sha": rules[1], "chars": 1}]}
    return "<!-- rules_manifest 规则版本（可追溯性，审查第 35 项） " + json.dumps(body) + " -->"


def table(home="Arsenal", away="Chelsea", with_ids=True) -> str:
    rows = [("C01", f"让球 {home} -0.25", "1.93"), ("C02", f"让球 {away} +0.25", "1.95"),
            ("C03", f"让球 {home} -0.5", "2.20"), ("C04", f"胜平负 {home} 胜", "2.10")]
    head = "| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |" if with_ids else \
        "| 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |"
    sep = "|----|------|------|------|------|------|------|------|" if with_ids else \
        "|------|------|------|------|------|------|------|"
    lines = [head, sep]
    for cid, play, odds in rows:
        cells = ([cid] if with_ids else []) + [play, odds, "50.0%", "50.0%", "50.0%", "+0.1%", "eligible"]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def final_line(lean=("C01", "让球 Arsenal -0.25", 1.93, 55), writer="gpt-6.3-astra-cpa", selected="C04",
               pass_=False, pricing=None) -> str:
    data = {"schema": "decision_final/1", "selected_id": "PASS" if pass_ else selected,
            "tier": "pass" if pass_ else "value", "signal": "none", "quality": 90, "pass": pass_,
            "play": "" if pass_ else "胜平负 Arsenal 胜", "odds": 0.0 if pass_ else 2.10,
            "edge": 0.0 if pass_ else 0.05, "p_final": 0.5, "evidence": "none", "k": 0.125,
            "stake": 0.0 if pass_ else 0.6, "source": "jev"}
    if lean:
        data["lean"] = dict(zip(("id", "play", "odds", "conf"), lean))
    if writer:
        data["writer_model"] = writer
    if pricing is not None:
        data["pricing_v2"] = pricing
    return "<!-- decision_final " + json.dumps(data, ensure_ascii=False) + " -->"


def report(home="Arsenal", away="Chelsea", kick="2026-12-01 20:00", *, final=None, rules=OLD_RULES,
           tbl=None, section7="", tail="") -> str:
    final = final_line() if final is None else final
    return (f"## 比赛：{home} vs {away}\n## 赛事：英超  开球时间：{kick}\n"
            "### 7. 最终精算结论\n- **亚盘判定**：无倾向\n- **信号强度**：无\n"
            f"- **数据质量**：90 / 100\n{section7}"
            f"### 8. 投注决策\n{tbl if tbl is not None else table(home, away)}\n{final}\n"
            f"- **选中候选 ID**：C04\n\n{manifest(rules)}\n{tail}")


def snapshot_ref(fid: int, sid: int) -> str:
    return ('<!-- fundamental_snapshot {"schema":"fundamental_snapshot/1","fixture_id":%d,"id":%d} -->'
            % (fid, sid))


def write(root: Path, rel: str, text: str, *, bom=False, crlf=False) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if crlf:
        text = text.replace("\n", "\r\n")
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    return path


def tree_hash(root: Path) -> dict:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(root).rglob("*")) if p.is_file()}


def run(*argv) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ca.main([str(a) for a in argv])
    return code, out.getvalue(), err.getvalue()


def samples(store: Path, name: str) -> list[dict]:
    path = store / "runs" / name / "samples.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def gaps(store: Path, name: str) -> list[dict]:
    path = store / "runs" / name / "gaps.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def make_db(path: Path, fixtures: list[tuple]) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE fixtures (fixture_id INTEGER PRIMARY KEY, league_id INTEGER, league_name TEXT, "
                 "season INTEGER, home_team TEXT, away_team TEXT, home_team_id INTEGER, away_team_id INTEGER, "
                 "commence_utc TEXT, status TEXT, updated_at TEXT)")
    conn.execute("CREATE TABLE fundamental_snapshots (id INTEGER PRIMARY KEY, fixture_id INTEGER, "
                 "kickoff_utc TEXT, captured_utc TEXT, source TEXT, payload_json TEXT)")
    for fid, home, away, commence in fixtures:
        conn.execute("INSERT INTO fixtures (fixture_id, league_id, league_name, home_team, away_team, "
                     "commence_utc) VALUES (?, 39, 'EPL', ?, ?, ?)", (fid, home, away, commence))
    conn.commit()
    conn.close()
    return path


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "report"
        self.store = self.tmp / "store"

    def tearDown(self):
        self._tmp.cleanup()


class TestFreeze(TempCase):
    def test_two_roots_bom_crlf_rerun_and_existing_archive(self):
        other = self.tmp / "server_report"
        text = report()
        a = write(self.root, "2026/12/2026-12-01/Arsenal_vs_Chelsea_report.md", text, bom=True, crlf=True)
        write(other, "2026/12/2026-12-01/Arsenal_vs_Chelsea_report.md", text, bom=True, crlf=True)
        before = tree_hash(self.root) | {f"other/{k}": v for k, v in tree_hash(other).items()}
        code, out, _ = run("freeze", "--root", self.root, "--root", other, "--store", self.store)
        self.assertEqual(code, 0)
        self.assertIn("新增 1，完全重复 1", out)
        code, out, _ = run("freeze", "--root", self.root, "--store", self.store)   # 有旧归档时重跑
        self.assertIn("新增 0，完全重复 1", out)
        after = tree_hash(self.root) | {f"other/{k}": v for k, v in tree_hash(other).items()}
        self.assertEqual(before, after)                                           # 原稿未被改动
        records = list(confidence.iter_records(self.store))
        self.assertEqual(len(records), 1)
        _rid, env, status = records[0]
        self.assertEqual(status, "ok")
        self.assertEqual(env["report"].encode("utf-8"), a.read_bytes())          # BOM 与 CRLF 原样恢复
        self.assertEqual(env["report_sha256"], hashlib.sha256(a.read_bytes()).hexdigest())
        self.assertNotIn(str(self.tmp), confidence.canonical_json(env["context"]))

    def test_live_record_is_kept_and_counted_once(self):
        text = report()
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_report.md", text)
        confidence.save_record(self.store, report=text, context={"origin": "live", "kind": "analyze",
                                                                 "audience": "admin"})
        code, out, _ = run("freeze", "--root", self.root, "--store", self.store)
        self.assertEqual(code, 0)
        self.assertIn("新增 0，完全重复 0，已有在线版本 1", out)
        self.assertEqual(len(list(confidence.iter_records(self.store))), 1)

    def test_conflicting_existing_file_is_not_overwritten(self):
        target = self.store / "records" / "x.json"
        self.assertEqual(confidence.write_once(target, b"a"), "new")
        self.assertEqual(confidence.write_once(target, b"a"), "duplicate")
        with self.assertRaises(confidence.StoreError):
            confidence.write_once(target, b"b")
        self.assertEqual(target.read_bytes(), b"a")

    def test_kinds_and_exclusions(self):
        text = report()
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_report.md", text)
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_consult.md", text.replace("C04", "C02"))
        write(self.root, "visitors/987654/2026/12/2026-12-01/Arsenal_vs_Chelsea_report.md",
              text.replace("胜平负 Arsenal 胜\", \"odds\": 2.1", "胜平负 Arsenal 胜\", \"odds\": 2.1 "))
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_review_consult.md", text)
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_review_blind.md", text)
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_review.md", text)
        write(self.root, "2026-12-01/parlay_1_2_3_parlay.md", text)
        write(self.root, "wechat_ready/Arsenal_vs_Chelsea_report.md", text)
        code, out, _ = run("freeze", "--root", self.root, "--store", self.store)
        self.assertEqual(code, 0)
        self.assertIn("parlay 1", out)
        self.assertIn("review 1", out)
        self.assertIn("review_blind 1", out)
        self.assertIn("review_consult 1", out)
        self.assertIn("wechat_ready 1", out)
        contexts = [env["context"] for _r, env, _s in confidence.iter_records(self.store)]
        self.assertEqual(sorted((c["kind"], c["audience"]) for c in contexts),
                         [("consult", "admin"), ("legacy_report", "admin"), ("legacy_report", "visitor")])
        self.assertTrue(all(c["origin"] == "legacy_import" and c["predicted_utc"] is None for c in contexts))
        self.assertNotIn("987654", json.dumps(contexts))                       # 不保存访客标识

    def test_body_scores_corrupt_last_final_and_missing_model(self):
        no_final = report(final="").replace("### 8.", "- **置信度**：70\n### 8.")
        write(self.root, "2026-12-01/A_vs_B_report.md", no_final)
        body_lean = report(final="", section7="- **影子倾向**：C01 让球 Arsenal -0.25｜置信度 60 / 100｜依据：x\n")
        write(self.root, "2026-12-02/A_vs_B_report.md", body_lean)
        corrupt = report(final=final_line() + "\n<!-- decision_final {\"schema\": broken} -->")
        write(self.root, "2026-12-03/A_vs_B_report.md", corrupt)
        write(self.root, "2026-12-04/Arsenal_vs_Chelsea_report.md", report(final=final_line(writer="")))
        code, out, _ = run("freeze", "--root", self.root, "--store", self.store)
        self.assertEqual(code, 0)
        self.assertIn("缺定稿 2（其中仅正文影子倾向 1、旧置信度 1），末条定稿损坏 1", out)
        self.assertIn("新增 1", out)                                             # 只封存有合法末条定稿的
        run("inventory", "--store", self.store, "--run", "r1")
        rows = samples(self.store, "r1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["writer_model"], "unknown")                     # 不用当前默认模型填补
        self.assertEqual(rows[0]["a"]["conf"], 55)                               # 分数只来自 decision_final


class TestInventory(TempCase):
    def _freeze(self):
        code, _out, err = run("freeze", "--root", self.root, "--store", self.store)
        self.assertEqual(code, 0, err)

    def test_versions_split_and_rerun_name_is_refused(self):
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_report.md",
              report(tail=snapshot_ref(101, 7)))
        write(self.root, "2026-12-02/Arsenal_vs_Chelsea_report.md",
              report(rules=NEW_RULES, tail=snapshot_ref(101, 8)))
        write(self.root, "2026-12-03/Arsenal_vs_Chelsea_report.md",
              report(rules=("ffffffff", "131dffa9"), tail=snapshot_ref(101, 9)))
        self._freeze()
        code, _out, _err = run("inventory", "--store", self.store, "--run", "r1")
        self.assertEqual(code, 0)
        rows = samples(self.store, "r1")
        self.assertEqual(sorted(r["input_version"] for r in rows), ["fund/1", "fund/2", "unknown"])
        self.assertEqual(sorted(r["lean_version"] for r in rows), ["lean/1", "lean/1", "unknown"])
        self.assertTrue(all(r["fixture_id"] == 101 and r["primary"] for r in rows))   # 各版本各自保留
        self.assertTrue(all(r["time_status"] == "legacy_unknown" for r in rows))
        self.assertTrue(all(r["snapshot_status"] == "unverified" for r in rows))      # 无库不声称已回放
        code, _out, err = run("inventory", "--store", self.store, "--run", "r1")
        self.assertNotEqual(code, 0)
        self.assertIn("请使用新的 --run 名称", err)
        code, _out, _err = run("inventory", "--store", self.store, "--run", "../escape")
        self.assertNotEqual(code, 0)

    def test_main_line_verification(self):
        cases = {
            "2026-12-01": final_line(lean=("C02", "让球 Chelsea +0.25", 1.95, 60)),      # 客 +0.25 主线
            "2026-12-02": final_line(lean=("C03", "让球 Arsenal -0.5", 2.20, 60)),       # 次线
            "2026-12-03": final_line(lean=("C02", "让球 Liverpool +0.25", 1.95, 60)),    # 错队
            "2026-12-04": final_line(lean=("C01", "让球 Arsenal -0.25", 1.99, 60)),      # 错价
        }
        for day, fl in cases.items():
            write(self.root, f"{day}/Arsenal_vs_Chelsea_report.md", report(kick=f"{day} 20:00", final=fl))
        write(self.root, "2026-12-05/Arsenal_vs_Chelsea_report.md",
              report(kick="2026-12-05 20:00", tbl=table(with_ids=False)))                 # 旧表无 ID
        self._freeze()
        run("inventory", "--store", self.store, "--run", "r1")
        by_day = {r["kickoff_date_cst"]: r["a"] for r in samples(self.store, "r1")}
        self.assertEqual(len(by_day), 5)                                                 # 全部原始行都保留
        self.assertEqual(by_day["2026-12-01"]["status"], "verified")
        self.assertEqual(by_day["2026-12-01"]["cls"], {"market": "ah", "side": "away", "line": 0.25})
        self.assertIn("not_main_pair", by_day["2026-12-02"]["reasons"])
        self.assertIn("play_mismatch", by_day["2026-12-03"]["reasons"])
        self.assertIn("odds_mismatch", by_day["2026-12-04"]["reasons"])
        self.assertEqual(by_day["2026-12-05"]["reasons"], ["no_candidate_ids"])
        for day in ("2026-12-02", "2026-12-03", "2026-12-04", "2026-12-05"):
            self.assertEqual(by_day[day]["status"], "main_line_unverified")

    def test_second_ranking_table_does_not_block_unique_match(self):
        ranking = "\n\n| 排名 | ID | 玩法 | 赔率 | edge |\n|---|---|---|---|---|\n| 1 | C01 | Arsenal -0.25 | 1.93 | +0.1% |\n"
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_report.md", report(tail=ranking))
        self._freeze()
        run("inventory", "--store", self.store, "--run", "r1")
        self.assertEqual(samples(self.store, "r1")[0]["a"]["status"], "verified")

    def test_identity_midnight_duplicates_swaps_and_conflicts(self):
        db = make_db(self.tmp / "fx.db", [
            (201, "Arsenal", "Chelsea", "2026-12-11T16:30:00+00:00"),     # 东八区 12-12 00:30
            (301, "United", "City", "2026-12-14T12:00:00+00:00"),
            (302, "United", "City", "2026-12-14T15:00:00+00:00"),         # 同日重名
            (401, "Spurs", "Fulham", "2026-12-15T12:00:00+00:00"),        # 主客互换
        ])
        db_hash = hashlib.sha256(db.read_bytes()).hexdigest()
        write(self.root, "2026-12-11/Arsenal_vs_Chelsea_report.md", report(kick="2026-12-12 00:30"))
        write(self.root, "2026-12-14/United_vs_City_report.md",
              report("United", "City", kick="2026-12-14", final=final_line(lean=None)))
        write(self.root, "2026-12-15/Fulham_vs_Spurs_report.md",
              report("Fulham", "Spurs", kick="2026-12-15 20:00", final=final_line(lean=None)))
        conflict_pricing = {"version": "pricing/2", "input": {"fixture_id": 999}, "observation": {}}
        write(self.root, "2026-12-16/Arsenal_vs_Chelsea_report.md",
              report(kick="2026-12-16 20:00", final=final_line(pricing=conflict_pricing),
                     tail=snapshot_ref(555, 1)))
        write(self.root, "2026-12-17/Arsenal_vs_Chelsea_report.md",
              report(kick="2026-12-17 20:00", tail=snapshot_ref(777, 1) + "\n" + snapshot_ref(777, 2)))
        self._freeze()
        code, _out, err = run("inventory", "--store", self.store, "--run", "r1", "--db", db)
        self.assertEqual(code, 0, err)
        rows = {r["kickoff_date_cst"]: r for r in samples(self.store, "r1")}
        self.assertEqual(rows["2026-12-14"]["fixture_id"], None)
        self.assertEqual(rows["2026-12-15"]["fixture_id"], None)
        self.assertEqual(rows["2026-12-12"]["fixture_id"], 201)                          # 按东八区日期匹配
        self.assertEqual(rows["2026-12-12"]["kickoff_utc"], "2026-12-11T16:30:00Z")
        reasons = {(g["stage"], g["reason"]) for g in gaps(self.store, "r1")}
        self.assertIn(("fixture", "fixture_ambiguous"), reasons)
        self.assertIn(("fixture", "home_away_swapped"), reasons)
        self.assertIn(("fixture", "fixture_conflict"), reasons)
        self.assertIn(("snapshot", "ref_conflict"), reasons)
        self.assertIsNone(rows["2026-12-16"]["fixture_id"])
        self.assertEqual(rows["2026-12-17"]["snapshot_status"], "ref_conflict")
        self.assertEqual(hashlib.sha256(db.read_bytes()).hexdigest(), db_hash)            # 不改数据库


class TestScores(TempCase):
    def test_regular_time_rules(self):
        self.assertEqual(ca.settle_status([{"id": 1, "status": "FT", "home": None, "away": None}])[1],
                         "no_score")
        self.assertEqual(ca.settle_status([{"id": 1, "status": "AET", "home": 2, "away": 1}])[1],
                         "extra_time_without_fulltime")
        score, reason, _ = ca.settle_status([{"id": 1, "status": "PEN", "home": 2, "away": 2,
                                              "ft_home": 1, "ft_away": 1}])
        self.assertEqual((score, reason), ((1, 1), "ok"))                                   # 不含加时与点球
        self.assertEqual(ca.settle_status([{"id": 1, "status": "CANC"}])[1], "void")
        score, reason, _ = ca.settle_status([{"id": 1, "status": "FT", "home": 0, "away": 0,
                                              "ft_home": 0, "ft_away": 0}])
        self.assertEqual((score, reason), ((0, 0), "ok"))                                   # 0∶0 可结算
        self.assertEqual(bt.settle_cls({"market": "ah", "side": "away", "line": 0.25}, *score), 0.5)
        self.assertEqual(ca.settle_status([
            {"id": 1, "status": "FT", "home": 1, "away": 0},
            {"id": 1, "status": "FT", "home": 2, "away": 0}])[1], "score_conflict")
        self.assertEqual(ca.settle_status([])[1], "no_source")

    def test_cache_formats_are_converted_at_the_boundary(self):
        fx = ca.norm_fixture_cache({"id": 5, "status": "FT", "home": "Arsenal", "away": "Chelsea",
                                    "gh": 2, "ga": 1, "ft": {"home": 2, "away": 1}})
        self.assertEqual((fx["home"], fx["away"], fx["ft_home"]), (2, 1, 2))               # 队名不当进球
        sc = ca.norm_scores_cache({"id": 5, "status": "FT", "home": 2, "away": -1, "ft_home": "x"})
        self.assertEqual((sc["home"], sc["away"], sc["ft_home"]), (2, None, None))          # 非法值不当 0
        self.assertIsNone(ca.norm_api({"fixture": {"id": 6}}, 5))                           # ID 不符

    def _setup(self):
        fixtures_cache = self.tmp / "fixtures_by_date"
        scores_cache = self.tmp / "scores_by_date"
        fixtures_cache.mkdir()
        scores_cache.mkdir()
        (fixtures_cache / "2026-12-01.json").write_text(json.dumps([
            {"id": 11, "date": "2026-12-01T20:00:00+08:00", "status": "FT", "home": "Arsenal",
             "away": "Chelsea", "gh": 2, "ga": 1, "ft": {"home": 2, "away": 1}},
            {"id": 12, "date": "2026-12-02T20:00:00+08:00", "status": "NS", "home": "Leeds",
             "away": "Wolves", "gh": None, "ga": None, "ft": {"home": None, "away": None}},
            {"id": 13, "date": "2026-12-03T20:00:00+08:00", "status": "NS", "home": "Spurs",
             "away": "Fulham", "gh": None, "ga": None, "ft": {"home": None, "away": None}},
        ]), encoding="utf-8")
        (scores_cache / "2026-12-01.json").write_text("[]", encoding="utf-8")
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_report.md", report())
        write(self.root, "2026-12-02/Leeds_vs_Wolves_report.md",
              report("Leeds", "Wolves", kick="2026-12-02 20:00", final=final_line(lean=None)))
        write(self.root, "2026-12-03/Spurs_vs_Fulham_report.md",
              report("Spurs", "Fulham", kick="2026-12-03 20:00", final=final_line(lean=None)))
        run("freeze", "--root", self.root, "--store", self.store)
        code, _out, err = run("inventory", "--store", self.store, "--run", "r1",
                              "--fixtures-cache", fixtures_cache, "--scores-cache", scores_cache)
        self.assertEqual(code, 0, err)
        return fixtures_cache, scores_cache

    def test_offline_copy_then_fetch_only_missing(self):
        fixtures_cache, scores_cache = self._setup()
        caches = tree_hash(fixtures_cache) | tree_hash(scores_cache)
        code, out, _ = run("scores", "--store", self.store, "--run", "r1")
        self.assertEqual(code, 0)
        self.assertIn("本次新增 1（旧缓存 1，接口 0），仍缺 2", out)
        self.assertIn("本次接口请求 0 次", out)
        self.assertEqual(confidence.load_result(self.store, 11)["ft_home"], 2)
        self.assertIsNone(confidence.load_result(self.store, 12))

        def fake(fid):
            if fid == 12:
                return {"fixture": {"id": 99, "status": {"short": "FT"}}, "goals": {"home": 1, "away": 0}}
            raise RuntimeError("network down")

        with mock.patch("bot.api_client.fetch_fixture_result", side_effect=fake) as api:
            code, out, _ = run("scores", "--store", self.store, "--run", "r1", "--fetch", "--limit", "5")
        self.assertEqual(code, 0)
        self.assertEqual(sorted(c.args[0] for c in api.call_args_list), [12, 13])          # 已完成项零请求
        self.assertIn("id_mismatch 1", out)
        self.assertIn("request_failed:RuntimeError 1", out)
        self.assertFalse((self.store / "results" / "12.json").exists())                   # 错误不写空文件
        self.assertFalse((self.store / "results" / "13.json").exists())

        with mock.patch("bot.api_client.fetch_fixture_result", return_value={
                "fixture": {"id": 12, "status": {"short": "FT"}}, "goals": {"home": 0, "away": 0},
                "score": {"fulltime": {"home": 0, "away": 0}}}) as api:
            run("scores", "--store", self.store, "--run", "r1", "--fetch", "--limit", "1")
        self.assertEqual([c.args[0] for c in api.call_args_list], [12])                     # 按开球时间、上限 1
        self.assertEqual(confidence.load_result(self.store, 12)["ft_home"], 0)
        with mock.patch("bot.api_client.fetch_fixture_result") as api:
            run("scores", "--store", self.store, "--run", "r1")
        api.assert_not_called()
        self.assertEqual(caches, tree_hash(fixtures_cache) | tree_hash(scores_cache))      # 旧缓存未变

    def test_fetch_requires_a_positive_limit(self):
        self._setup()
        self.assertNotEqual(run("scores", "--store", self.store, "--run", "r1", "--fetch")[0], 0)
        self.assertNotEqual(run("scores", "--store", self.store, "--run", "r1", "--fetch", "--limit", "0")[0], 0)
        self.assertNotEqual(run("scores", "--store", self.store, "--run", "nope")[0], 0)

    def test_outputs_do_not_leak_results(self):
        fixtures_cache, scores_cache = self._setup()
        run("scores", "--store", self.store, "--run", "r1")
        run("inventory", "--store", self.store, "--run", "r2", "--fixtures-cache", fixtures_cache,
            "--scores-cache", scores_cache)
        folder = self.store / "runs" / "r2"
        text = "".join((folder / name).read_text(encoding="utf-8")
                       for name in ("inventory.md", "samples.jsonl", "gaps.jsonl"))
        for word in ("命中率", "ROI", "盈亏", "比分", "ft_home", "\"gh\"", "result\":"):
            self.assertNotIn(word, text)
        row = next(r for r in samples(self.store, "r2") if r["fixture_id"] == 11)
        self.assertEqual(row["result_status"], "ok")                                     # 只有可用性


def _lean_row(day: str, model="m1", input_version="fund/1", conf=55, i=0) -> dict:
    return {"path": f"report/{day}/T{i}_vs_U{i}_report.md", "kickoff_date": day, "home": f"T{i}",
            "away": f"U{i}", "has_final": True, "writer_model": model, "input_version": input_version,
            "lean_version": "lean/1", "lean_line": "pick",
            "lean": {"id": "C01", "play": f"让球 T{i} -0.5", "odds": 1.9, "conf": conf},
            "lean_cls": {"market": "ah", "side": "home", "line": -0.5}}


class TestLeanGrouping(unittest.TestCase):
    def _cache(self, tmp: Path, rows: list[dict]) -> Path:
        by_day: dict[str, list] = {}
        for i, r in enumerate(rows):
            by_day.setdefault(r["kickoff_date"], []).append({
                "id": i, "status": "FT", "home": r["home"], "away": r["away"], "gh": 1, "ga": 0,
                "ft": {"home": 1, "away": 0}})
        for day, items in by_day.items():
            (tmp / f"{day}.json").write_text(json.dumps(items), encoding="utf-8")
        return tmp

    def _rows(self, n, **kw):
        from datetime import date, timedelta
        start = kw.pop("start", 0)
        return [_lean_row((date(2026, 12, 1) + timedelta(days=(i + start) % 300)).isoformat(),
                          i=i + start, conf=50 + (i % 4) * 5, **kw) for i in range(n)]

    def test_two_models_or_two_inputs_are_not_merged(self):
        for kw in ({"model": "m2"}, {"input_version": "fund/2"}):
            rows = self._rows(30) + self._rows(30, start=30, **kw)
            with tempfile.TemporaryDirectory() as tmp:
                md = "\n".join(bt.build_lean_md(rows, self._cache(Path(tmp), rows), threshold=0))
            self.assertEqual(md.count("还差 30 场"), 2)
            self.assertNotIn("建议检验线 T =", md)
            self.assertIn("分属 2 组", md)
            for word in ("命中率", "ROI"):
                self.assertNotIn(word, md)

    def test_all_same_score_cannot_be_split(self):
        rows = [dict(r, lean={**r["lean"], "conf": 55}) for r in self._rows(60)]
        with tempfile.TemporaryDirectory() as tmp:
            md = "\n".join(bt.build_lean_md(rows, self._cache(Path(tmp), rows), threshold=0))
        self.assertIn("全部同分（55）", md)
        self.assertNotIn("建议检验线 T =", md)

    def test_threshold_needs_since_and_single_group(self):
        rows = self._rows(30) + self._rows(30, start=30, model="m2")
        with tempfile.TemporaryDirectory() as tmp:
            cache = self._cache(Path(tmp), rows)
            refused = "\n".join(bt.build_lean_md(rows, cache, threshold=60))
            mixed = "\n".join(bt.build_lean_md(rows, cache, threshold=60, since="2026-12-01"))
            single = "\n".join(bt.build_lean_md(rows, cache, threshold=60, since="2026-12-01",
                                                 writer_model="m2"))
        self.assertIn("拒绝：检验期必须指定 --since", refused)
        self.assertNotIn("**结论", refused)
        self.assertIn("选出唯一一组", mixed)
        self.assertNotIn("**结论", mixed)
        self.assertNotIn("ROI", mixed)
        self.assertIn("**结论（旧版历史复核）：", single)
        args = mock.Mock(out=str(ROOT / "missing-out"), since="", threshold=60, writer_model="",
                         input_version="", lean_version="")
        with self.assertRaises(SystemExit):
            bt.cmd_lean(args)

    def test_unknown_version_gives_no_verdict(self):
        rows = [dict(r, input_version="unknown") for r in self._rows(10)]
        with tempfile.TemporaryDirectory() as tmp:
            md = "\n".join(bt.build_lean_md(rows, self._cache(Path(tmp), rows), threshold=60,
                                            since="2026-12-01"))
        self.assertIn("不出正式裁决", md)
        self.assertNotIn("**结论", md)

    def test_extract_one_reads_fingerprints_and_keeps_candidate_ids(self):
        row = bt.extract_one("report/2026-12-01/Arsenal_vs_Chelsea_report.md", report(rules=NEW_RULES))
        self.assertEqual((row["rules_sha"], row["input_version"], row["lean_version"]),
                         ("d60964b5", "fund/2", "lean/1"))
        self.assertEqual([r["candidate_id"] for r in row["s8"]["rows"]], ["C01", "C02", "C03", "C04"])
        legacy = bt.extract_one("report/2026-12-01/Arsenal_vs_Chelsea_report.md",
                                report(tbl=table(with_ids=False)))
        self.assertEqual({r["candidate_id"] for r in legacy["s8"]["rows"]}, {""})


# ─── P2：预登记与检验（计划第 7~8 节）─────────────────────────────────────────
def _ah_v2_rows() -> list[dict]:
    base = {"book": "Pinnacle", "n_books": 5, "p_market": 0.5, "s_fund": None, "base_source": "h2h_split",
            "edge_final": -0.02, "eligible": True, "reason": "", "book_role": "primary", "loo_status": "not_computed",
            "spread_minutes": 5.0, "pool_status": "market_only"}
    home = {"win": 0.45, "half_win": 0.0, "push": 0.0, "half_lose": 0.25, "lose": 0.30}
    away = {"win": 0.30, "half_win": 0.25, "push": 0.0, "half_lose": 0.0, "lose": 0.45}
    return [{**base, "id": "C01", "market": "ah", "side": "home", "line": -0.25, "play": "让球 Arsenal -0.25",
             "odds_ref": 1.93, "s_base": home, "s_final": home},
            {**base, "id": "C02", "market": "ah", "side": "away", "line": 0.25, "play": "让球 Chelsea +0.25",
             "odds_ref": 1.95, "s_base": away, "s_final": away}]


def live_report(fid: int, kickoff: str, asof: str, conf: int, rules=NEW_RULES, writer="gpt-6.3-astra-cpa") -> str:
    pricing = {"version": "pricing/2", "rows": _ah_v2_rows(), "quotes": [],
               "input": {"fixture_id": fid, "kickoff_utc": kickoff, "asof_utc": asof, "run_kind": "prematch",
                         "weight": 0.1, "weight_effective": 0.0, "form_status": "missing_snapshot"},
               "observation": {"strategy": "v2_observe", "policy": "B", "passed": [], "blocked": [], "top": None,
                               "final_match": {"status": "old_only"}}}
    return report(final=final_line(lean=("C01", "让球 Arsenal -0.25", 1.93, conf), writer=writer,
                                   pricing=pricing), rules=rules)


def save_live(store: Path, fid: int, kickoff: str, predicted: str, conf: int, **kw) -> None:
    confidence.save_record(store, report=live_report(fid, kickoff, predicted, conf, **kw), context={
        "origin": "live", "kind": "analyze", "audience": "admin", "fixture_id": fid, "kickoff_utc": kickoff,
        "predicted_utc": predicted, "decision_mode": "observe", "is_custom": False, "lean_version": "lean/1",
        "input_version": "fund/2", "b_version": "robustness/1"})


class TestSettlementAndStatistics(unittest.TestCase):
    def test_quarter_and_level_lines_at_nil_nil(self):
        from scripts.audit_decisions import settle_key
        got = [settle_key(k, (0, 0)) for k in (("ah", "away", 0.25), ("ah", "home", -0.25), ("ah", "home", 0.0))]
        self.assertEqual(got, [0.5, -0.5, 0.0])
        self.assertEqual([round(bt.pnl(r, 1.90), 6) for r in got], [0.45, -0.5, 0.0])

    def test_two_one_across_markets(self):
        from scripts.audit_decisions import settle_key
        keys = (("ou", "over", 2.75), ("ou_home", "over", 1.5), ("ou_away", "over", 1.5), ("btts", "yes", None),
                ("h2h", "draw", None))
        self.assertEqual([settle_key(k, (2, 1)) for k in keys], [0.5, 1.0, -1.0, 1.0, -1.0])
        states = confidence.clean_states({"win": 0.40, "push": 0.25, "lose": 0.35})
        self.assertAlmostEqual(confidence.direction_value(states), 0.05)

    def test_a1_slope_and_reproducible_day_bootstrap(self):
        self.assertAlmostEqual(ca.slope([(0, -0.5), (1, 0.0), (2, 0.5)]), 0.5)
        self.assertIsNone(ca.slope([(1, -0.5), (1, 0.0), (1, 0.5)]))                      # 常数 x 不给斜率
        by_day = {"d1": [(0, -0.5)], "d2": [(1, 0.0)], "d3": [(2, 0.5), (1, 0.2)]}
        one = ca.day_bootstrap(by_day, ca.slope, 500, 20261214)
        two = ca.day_bootstrap(by_day, ca.slope, 500, 20261214)
        self.assertEqual(one, two)
        self.assertEqual(one["valid"] + one["discarded"], 500)
        self.assertGreater(one["discarded"], 0)                                           # 无方差的重复丢弃并计数
        self.assertEqual(ca.halves(["d3", "d1", "d2", "d2"]), ({"d1"}, {"d2", "d3"}))

    def test_b1_delta_when_both_groups_lose(self):
        lock = {"reps": 300, "seed": 20261214}

        def row(fid, status, odds, day):
            return {"fixture_id": fid, "kickoff_utc": f"2026-02-{day:02d}T12:00:00Z",
                    "b": {"status": status, "key": ["h2h", "home", None], "odds_selected": odds,
                          "fund_status": "missing", "edge_base": 0.01}}

        window = [row(1, "robust", 1.96, 1), row(2, "robust", 1.96, 2), row(3, "sensitive", 1.84, 1),
                  row(4, "sensitive", 1.84, 2)]
        scores = {1: (1, 0), 2: (0, 1), 3: (1, 0), 4: (0, 1)}
        out = ca.evaluate_b(window, scores, lock)
        self.assertAlmostEqual(out["groups"]["robust"]["roi_ref"], -0.02)
        self.assertAlmostEqual(out["groups"]["sensitive"]["roi_ref"], -0.08)
        self.assertAlmostEqual(out["delta"], 0.06)
        self.assertTrue(out["both_losing"])
        missing = ca.evaluate_b(window[:2], scores, lock)
        self.assertIsNone(missing["delta"])
        self.assertEqual(missing["verdict"], "无法比较（缺任一组）")


class TestRegisterAndEvaluate(TempCase):
    LOCK_TIME = "2026-02-01T00:00:00.000000Z"

    def _inventory(self, name: str) -> list[dict]:
        code, _out, err = run("inventory", "--store", self.store, "--run", name)
        self.assertEqual(code, 0, err)
        return json.loads((self.store / "runs" / name / "groups.json").read_text(encoding="utf-8"))

    def _lock(self, group: dict, **kw) -> dict:
        body = {"study_id": "direction01", "track": "A",
                "group": {"group_id": group["group_id"], "fields": group["fields"]},
                "rule_version": ca.RULE_VERSION, "primary_metric": ca.METRIC["A"], "target_n": 3, "min_days": 2,
                "min_per_group": 1, "seed": 20261214, "reps": 400, "calibration_run": "r0",
                "created_utc": self.LOCK_TIME, **kw}
        body["lock_sha256"] = ca.lock_digest(body)
        confidence.write_once(self.store / "locks" / "direction01.json",
                              (confidence.canonical_json(body) + "\n").encode("utf-8"))
        return body

    def _seed(self):
        save_live(self.store, 900, "2026-02-05T12:00:00Z", "2026-01-20T10:00:00.000000Z", 70)   # 锁定前
        save_live(self.store, 1, "2026-02-10T12:00:00Z", "2026-02-10T10:00:00.000001Z", 50)
        save_live(self.store, 2, "2026-02-10T18:00:00Z", "2026-02-10T16:00:00.000000Z", 55)     # 同日多场
        save_live(self.store, 3, "2026-02-11T12:00:00Z", "2026-02-11T10:00:00.000000Z", 50)
        save_live(self.store, 4, "2026-02-12T12:00:00Z", "2026-02-12T10:00:00.000000Z", 55)     # 截断日之后
        save_live(self.store, 1, "2026-02-10T12:00:00Z", "2026-02-10T11:00:00.000000Z", 70)     # 重跑
        save_live(self.store, 5, "2026-02-10T12:00:00Z", "2026-02-10T10:00:00.000000Z", 60,
                  rules=("aaaaaaaa", "131dffa9"))                                              # 指纹变化
        save_live(self.store, 6, "2026-02-10T12:00:00Z", "2026-02-10T10:00:00.000000Z", 60,
                  writer="other-model")                                                         # 换模型
        for fid, score in ((1, (1, 0)), (2, (0, 0)), (3, (0, 2)), (4, (2, 2)), (900, (1, 1))):
            confidence.save_result(self.store, {"id": fid, "status": "FT", "home": score[0], "away": score[1],
                                                "ft_home": score[0], "ft_away": score[1], "source": "test"})

    def _main_group(self, groups: list[dict]) -> dict:
        return next(g for g in groups if g["track"] == "A" and g["fields"]["writer_model"] == "gpt-6.3-astra-cpa"
                    and g["fields"]["rules_sha"] == NEW_RULES[0])

    def test_register_draft_commit_and_refusals(self):
        self._seed()
        group = self._main_group(self._inventory("r0"))
        code, out, _ = run("register", "--store", self.store, "--run", "r0", "--study", "direction01",
                           "--track", "A", "--group", group["group_id"])
        self.assertEqual(code, 0)
        self.assertIn("草案", out)
        self.assertFalse((self.store / "locks").exists())                                  # 草案不落锁
        self.assertNotEqual(run("register", "--store", self.store, "--run", "r0", "--study", "x",
                                "--track", "A", "--group", "0000000000000000")[0], 0)
        args = ("register", "--store", self.store, "--run", "r0", "--study", "direction01", "--track", "A",
                "--group", group["group_id"], "--commit-lock")
        self.assertEqual(run(*args)[0], 0)
        lock = json.loads((self.store / "locks" / "direction01.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["lock_sha256"], ca.lock_digest(lock))
        self.assertEqual((lock["target_n"], lock["min_days"], lock["min_per_group"]), (100, 20, 10))
        code, _out, err = run(*args)
        self.assertNotEqual(code, 0)                                                        # 已有锁拒绝覆盖
        self.assertIn("拒绝覆盖", err)
        tampered = dict(lock, target_n=5)
        (self.store / "locks" / "direction01.json").write_text(json.dumps(tampered), encoding="utf-8")
        code, _out, err = run("evaluate", "--store", self.store, "--run", "r0", "--study", "direction01")
        self.assertNotEqual(code, 0)
        self.assertIn("已被修改", err)

    def test_window_reveal_drift_and_score_revision(self):
        import socket
        import urllib.request
        self._seed()
        lock = self._lock(self._main_group(self._inventory("r0")))
        rows = samples(self.store, "r0")
        study = ca.study_window(rows, lock)
        self.assertEqual([r["fixture_id"] for r in study["window"]], [1, 2, 3])            # 完整 UTC 日截止
        self.assertEqual(study["progress"]["cutoff_day"], "2026-02-11")
        first = next(r for r in study["window"] if r["fixture_id"] == 1)
        self.assertEqual(first["a"]["conf"], 50)                                           # 首份，不换重跑
        self.assertEqual(study["progress"]["excluded"]["before_lock_or_legacy"], 1)
        self.assertEqual(study["progress"]["excluded"]["later_rerun"], 1)
        self.assertFalse(any(r["fixture_id"] in (5, 6) for r in study["window"]))            # 其他版本不混入
        not_yet = ca.study_window(rows, lock, now=datetime(2026, 2, 11, 23, 0, tzinfo=timezone.utc))
        self.assertFalse(not_yet["complete"])                                               # 截断日未过完

        code, out, _ = run("evaluate", "--store", self.store, "--run", "r0", "--study", "direction01")
        self.assertEqual(code, 0)
        self.assertIn("加 --reveal", out)
        self.assertFalse((self.store / "evaluations").exists())                            # 未揭晓不计算
        guarded = [mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network")),
                   mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("network"))]
        before = {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest()
                  for p in ("bot/config.py", "rules/假设登记表.md", "CLAUDE.md")}
        with contextlib.ExitStack() as stack:
            for g in guarded:
                stack.enter_context(g)
            code, out, err = run("evaluate", "--store", self.store, "--run", "r0", "--study", "direction01",
                                 "--reveal")
        self.assertEqual(code, 0, err)
        folder = self.store / "evaluations" / "direction01"
        md = (folder / "evaluation.md").read_text(encoding="utf-8")
        cohort = json.loads((folder / "cohort.json").read_text(encoding="utf-8"))
        self.assertEqual(cohort["fixture_ids"], [1, 2, 3])
        for text in ("A1 主检验", "参考价模拟", "是否值得另做 C 试验", "本工具不接入 C", "需用户单独批准"):
            self.assertIn(text, md)
        self.assertEqual(before, {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in before})
        result = json.loads((folder / "evaluation.json").read_text(encoding="utf-8"))["result"]
        self.assertEqual(result["n"], 3)

        save_live(self.store, 7, "2026-02-10T20:00:00Z", "2026-02-10T18:00:00.000000Z", 55)  # 新数据晚到
        confidence.save_result(self.store, {"id": 7, "status": "FT", "home": 1, "away": 0, "ft_home": 1,
                                            "ft_away": 0, "source": "test"})
        self._inventory("r1")
        code, out, _ = run("evaluate", "--store", self.store, "--run", "r1", "--study", "direction01", "--reveal")
        self.assertIn("保留原结论", out)
        self.assertEqual((folder / "evaluation.md").read_text(encoding="utf-8"), md)          # 原窗口不漂移

        code, out, _ = run("evaluate", "--store", self.store, "--run", "r0", "--study", "direction01", "--reveal")
        self.assertIn("比分未变", out)
        (self.store / "results" / "3.json").unlink()                                       # 比分订正
        confidence.save_result(self.store, {"id": 3, "status": "FT", "home": 1, "away": 2, "ft_home": 1,
                                            "ft_away": 2, "source": "corrected"})
        code, out, _ = run("evaluate", "--store", self.store, "--run", "r0", "--study", "direction01", "--reveal")
        self.assertIn("evaluation.r2.md", out)
        self.assertEqual((folder / "evaluation.md").read_text(encoding="utf-8"), md)          # 初版保留
        self.assertIn("修订 2", (folder / "evaluation.r2.md").read_text(encoding="utf-8"))

    def test_pending_scores_block_reveal(self):
        self._seed()
        lock = self._lock(self._main_group(self._inventory("r0")))
        (self.store / "results" / "2.json").unlink()
        code, out, _ = run("evaluate", "--store", self.store, "--run", "r0", "--study", lock["study_id"], "--reveal")
        self.assertEqual(code, 0)
        self.assertIn("存在未判定的早期缺口", out)
        self.assertFalse((self.store / "evaluations").exists())


if __name__ == "__main__":
    unittest.main()

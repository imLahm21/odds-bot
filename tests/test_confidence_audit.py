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


# ─── PR #10 七项复现问题（docs/置信度PR10七项复现问题修复计划.md）共用的构造工具 ───────
KICK = "2026-02-10T12:00:00Z"
EARLY = "2026-02-10T09:00:00Z"
PRED = "2026-02-10T10:00:00Z"


def put_live(store: Path, fid: int, when: str, payload: dict, *, rules=NEW_RULES, tbl=None, **ctx) -> str:
    """把一份 decision_final 载荷包装成在线原稿存档，返回 record_id。"""
    body = "<!-- decision_final " + json.dumps(payload, ensure_ascii=False) + " -->"
    context = {"origin": "live", "kind": "analyze", "audience": "admin", "fixture_id": fid,
               "kickoff_utc": KICK, "predicted_utc": when, "decision_mode": "observe", "is_custom": False,
               "lean_version": "lean/1", "input_version": "fund/2", "b_version": "robustness/1", **ctx}
    rid, _ = confidence.save_record(store, report=report(final=body, rules=rules, kick="2026-02-10 20:00",
                                                         tbl=tbl), context=context)
    return rid


def priced_payload(fid: int, conf: int = 55, *, weak: bool = False, asof: str = PRED) -> dict:
    """带 V2 定价的定稿：A 为 C01 让球主线，B 为可评级的胜平负（weak=True 时对中位价敏感）。"""
    payload = ca.final_status(live_report(fid, KICK, asof, conf))[1]
    pricing = payload["pricing_v2"]
    pricing["rows"].append({"id": "C03", "market": "h2h", "side": "home", "line": None, "play": payload["play"],
                            "book": "Pinnacle", "book_role": "primary", "odds_ref": payload["odds"],
                            "eligible": True, "pool_status": "market_only", "n_books": 5, "spread_minutes": 5.0,
                            "s_final": {"win": 0.49, "lose": 0.51}, "edge_final": 0.029,
                            "edge_at_median": -0.01 if weak else 0.01, "edge_stress": 0.00842,
                            "edge_loo": 0.02, "loo_status": "ok"})
    pricing["observation"].update(passed=["C03"],
                                  final_match={"status": "matched", "final_key": ["h2h", "home", None]})
    return payload


def api_response(fid: int, status: str, score: tuple[int, int] | None = None) -> dict:
    """fetch_fixture_result 的测试替身返回值（response[0] 结构）。"""
    data = {"fixture": {"id": fid, "status": {"short": status}}}
    if score is not None:
        data["goals"] = {"home": score[0], "away": score[1]}
        data["score"] = {"fulltime": dict(data["goals"])}
    return data


def guard_api(case: unittest.TestCase) -> mock.MagicMock:
    """替换比分接口并阻断底层网络连接；返回接口替身。"""
    api = mock.patch("bot.api_client.fetch_fixture_result")
    net = mock.patch("socket.socket.connect", side_effect=AssertionError("network forbidden"))
    started = api.start()
    net.start()
    case.addCleanup(api.stop)
    case.addCleanup(net.stop)
    return started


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



    def test_truncated_last_marker_is_corrupt(self):
        text = report() + '\n<!-- decision_final {"schema":"decision_final/1","selected_id":"PASS"\n'
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_report.md", text)
        write(self.root, "2026-12-02/Arsenal_vs_Chelsea_report.md", report())
        code, out, _ = run("freeze", "--root", self.root, "--store", self.store)
        self.assertEqual(code, 0)
        self.assertIn("末条定稿损坏 1", out)
        self.assertIn("新增 1", out)                                             # 只封存末条完整的那份
        row = bt.extract_one("report/2026-12-01/Arsenal_vs_Chelsea_report.md", text)
        self.assertEqual((row["has_final"], row["lean"], row["writer_model"]), (False, None, ""))
        good = bt.extract_one("report/2026-12-02/Arsenal_vs_Chelsea_report.md", report())
        self.assertEqual(good["lean"]["conf"], 55)                               # 合法旧格式照常抽取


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



    def test_missing_tier_keeps_batch(self):
        legacy = ca.final_status(final_line())[1]
        del legacy["tier"]
        write(self.root, "2026-12-01/Arsenal_vs_Chelsea_report.md",
              report(final="<!-- decision_final " + json.dumps(legacy, ensure_ascii=False) + " -->"))
        explicit = dict(ca.final_status(final_line())[1], tier=None)
        write(self.root, "2026-12-02/Arsenal_vs_Chelsea_report.md",
              report(kick="2026-12-02 20:00",
                     final="<!-- decision_final " + json.dumps(explicit, ensure_ascii=False) + " -->"))
        old_pass = ca.final_status(final_line(pass_=True))[1]
        del old_pass["tier"]
        write(self.root, "2026-12-03/Arsenal_vs_Chelsea_report.md",
              report(kick="2026-12-03 20:00",
                     final="<!-- decision_final " + json.dumps(old_pass, ensure_ascii=False) + " -->"))
        self._freeze()
        put_live(self.store, 9, PRED, priced_payload(9))                         # 新稿混在后面
        code, _out, err = run("inventory", "--store", self.store, "--run", "r1")
        self.assertEqual(code, 0, err)
        rows = samples(self.store, "r1")
        self.assertEqual(len(rows), 4)
        by_day = {r["kickoff_date_cst"]: r for r in rows if r["origin"] == "legacy_import"}
        for day in ("2026-12-01", "2026-12-02"):
            self.assertEqual(by_day[day]["b"]["status"], "not_rated")
            self.assertIn("tier_not_recorded", by_day[day]["b"]["reasons"])
            self.assertEqual(by_day[day]["a"]["conf"], 55)                     # A 字段照存
        self.assertEqual(by_day["2026-12-03"]["b"]["status"], "pass")
        live = next(r for r in rows if r["origin"] == "live")
        self.assertEqual(live["b"]["status"], "robust")
        self.assertIs(live["a"]["table_excluded"], False)                      # 原表与 V2 资格都记下
        self.assertIs(live["a"]["v2"]["eligible"], True)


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



    def test_cancelled_result_survives_inventory(self):
        for fid in (1, 2, 3, 4):
            put_live(self.store, fid, PRED, priced_payload(fid))
        run("inventory", "--store", self.store, "--run", "r")
        replies = {1: {"fixture": {"id": 1, "status": {"short": "CANC"}}},
                   2: {"fixture": {"id": 2, "status": {"short": "PST"}}},           # 延期不能固化
                   3: None,                                                       # 空响应
                   4: {"fixture": {"id": 99, "status": {"short": "CANC"}}}}       # ID 不符
        with mock.patch("bot.api_client.fetch_fixture_result", side_effect=lambda f: replies[f]) as api:
            code, out, _ = run("scores", "--store", self.store, "--run", "r", "--fetch", "--limit", "10")
            self.assertEqual(code, 0)
            self.assertEqual(sorted(c.args[0] for c in api.call_args_list), [1, 2, 3, 4])
            self.assertIn("已确认取消 1 场", out)
            saved = json.loads((self.store / "results" / "1.json").read_text(encoding="utf-8"))
            self.assertEqual((saved["status"], saved["home"], saved["away"], saved["ft_home"], saved["ft_away"]),
                             ("CANC", None, None, None, None))
            for fid in (2, 3, 4):
                self.assertFalse((self.store / "results" / f"{fid}.json").exists())
            before = tree_hash(self.store / "results")
            rows = {r["fixture_id"]: r for r in samples(self.store, "r") or []}
            self.assertEqual(len(rows), 4)
            run("inventory", "--store", self.store, "--run", "r2")
            again = {r["fixture_id"]: r["result_status"] for r in samples(self.store, "r2")}
            self.assertEqual(again[1], "void")                                      # 重新盘点仍是取消
            self.assertEqual(again[2], "no_source")
            api.reset_mock()
            run("scores", "--store", self.store, "--run", "r2", "--fetch", "--limit", "10")
            self.assertNotIn(1, [c.args[0] for c in api.call_args_list])           # 取消场不再请求
        self.assertEqual(tree_hash(self.store / "results"), before)
        cancel = {"id": 1, "status": "CANC", "source": "api"}
        played = {"id": 1, "status": "FT", "home": 0, "away": 0, "ft_home": 0, "ft_away": 0}
        self.assertEqual(ca.settle_status([cancel, played])[1], "score_conflict")   # 取消与有效比分并存
        self.assertEqual(ca.settle_status([played])[:2], ((0, 0), "ok"))
        self.assertEqual(ca.settle_status([{"id": 1, "status": "PST"}]), (None, "void", None))

    def test_existing_result_rechecked_across_sources(self):
        _fixtures_cache, scores_cache = self._setup()
        run("scores", "--store", self.store, "--run", "r1")
        stored = (self.store / "results" / "11.json").read_bytes()
        (scores_cache / "2026-12-01.json").write_text(json.dumps([
            {"id": 11, "status": "FT", "home": 3, "away": 1, "ft_home": 3, "ft_away": 1}]), encoding="utf-8")
        code, out, _ = run("scores", "--store", self.store, "--run", "r1")
        self.assertEqual(code, 0)
        self.assertIn("score_conflict 1", out)
        self.assertIn("已有结果 0", out)                                          # 不因本地已有就跳过核对
        self.assertNotIn("3:1", out)
        self.assertEqual((self.store / "results" / "11.json").read_bytes(), stored)  # 不覆盖
        (scores_cache / "2026-12-01.json").write_text(json.dumps([
            {"id": 11, "status": "FT", "home": 2, "away": 1, "ft_home": 2, "ft_away": 1}]), encoding="utf-8")
        code, out, _ = run("scores", "--store", self.store, "--run", "r1")
        self.assertIn("已有结果 1", out)                                          # 来源一致照常
        import shutil
        shutil.rmtree(scores_cache)
        code, _out, err = run("scores", "--store", self.store, "--run", "r1")
        self.assertNotEqual(code, 0)
        self.assertIn("重做 inventory", err)



    # ─── Q11 · 显式补分时复查延期场（docs/置信度PR10延期补分与取消状态修复计划.md）──────
    def _seed_scores(self, *entries: dict) -> Path:
        for fid in sorted({x["id"] for x in entries}):
            save_live(self.store, fid, KICK, PRED, 55)
        cache = self.tmp / "q11_scores_cache"
        cache.mkdir(exist_ok=True)
        (cache / "2026-02-10.json").write_text(json.dumps(list(entries)), encoding="utf-8")
        code, _out, err = run("inventory", "--store", self.store, "--run", "r0", "--scores-cache", cache)
        self.assertEqual(code, 0, err)
        return cache

    def _scores(self, limit: int | None = None) -> str:
        extra = [] if limit is None else ["--fetch", "--limit", str(limit)]
        code, out, err = run("scores", "--store", self.store, "--run", "r0", *extra)
        self.assertEqual(code, 0, err or out)
        return out

    def test_postponed_fetch_only_when_explicit_and_saves_nil_nil(self):
        api = guard_api(self)
        cache = self._seed_scores({"id": 10, "status": "PST"})
        before = tree_hash(cache)
        self.assertIn("本次接口请求 0 次（离线模式，未联网）", self._scores())
        api.assert_not_called()
        self.assertIsNone(confidence.load_result(self.store, 10))                      # 离线不写空结果
        api.return_value = api_response(10, "FT", (0, 0))
        self.assertIn("接口 1", self._scores(1))
        api.assert_called_once_with(10)
        saved = confidence.load_result(self.store, 10)
        self.assertEqual((saved["status"], saved["ft_home"], saved["ft_away"]), ("FT", 0, 0))   # 0∶0 是有效比分
        self._scores(1)
        api.assert_called_once_with(10)                                                 # 已有结果零新增请求
        self.assertEqual(tree_hash(cache), before)                                      # 旧缓存原样

    def test_postponed_again_then_cancelled(self):
        api = guard_api(self)
        self._seed_scores({"id": 10, "status": "PST"})
        api.return_value = api_response(10, "PST")
        self._scores(1)
        api.assert_called_once_with(10)
        self.assertIsNone(confidence.load_result(self.store, 10))                      # 再次延期不写空结果
        api.return_value = api_response(10, "CANC")
        self.assertIn("已确认取消 1 场", self._scores(1))                                # 下次显式执行仍可复查
        self._scores(1)
        self.assertEqual(api.call_count, 2)                                             # 取消后不再请求
        saved = confidence.load_result(self.store, 10)
        self.assertEqual(saved["status"], "CANC")
        self.assertTrue(all(saved[k] is None for k in ("home", "away", "ft_home", "ft_away")))

    def test_postponed_bad_responses_are_not_saved(self):
        api = guard_api(self)
        self._seed_scores({"id": 10, "status": "PST"})
        api.side_effect = [api_response(99, "FT", (1, 0)), None, RuntimeError("offline")]
        outs = []
        for n in range(1, 4):
            outs.append(self._scores(1))
            self.assertEqual(api.call_count, n)
            self.assertIsNone(confidence.load_result(self.store, 10))
        for out, reason in zip(outs, ("id_mismatch 1", "no_response 1", "request_failed:RuntimeError 1")):
            self.assertIn(reason, out)                                                  # 不冒充成功
            self.assertIn("本次新增 0", out)

    def test_postponed_queue_skips_hard_void_conflict_and_respects_limit(self):
        api = guard_api(self)
        entries = [{"id": fid, "status": "PST"} for fid in range(1, 8)]
        entries += [{"id": i, "status": st} for i, st in enumerate(("CANC", "ABD", "AWD", "WO"), 1)]
        entries += [{"id": 5, "status": "FT", "home": 1, "away": 0}, {"id": 5, "status": "FT", "home": 0, "away": 1},
                    {"id": 6, "status": "NS"}]
        self._seed_scores(*entries)
        api.side_effect = lambda fid: api_response(fid, "FT", (1, 0))
        self._scores(1)
        self.assertEqual([c.args[0] for c in api.call_args_list], [6])
        self._scores(1)
        self.assertEqual([c.args[0] for c in api.call_args_list], [6, 7])
        self.assertEqual(confidence.load_result(self.store, 1)["status"], "CANC")       # 延期与取消并存仍是取消
        for fid in (2, 3, 4, 5):                                                       # 其他无效不伪造 CANC，冲突不覆盖
            self.assertIsNone(confidence.load_result(self.store, fid))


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
        current = hashlib.sha256((ROOT / "CLAUDE.md").read_text(encoding="utf-8").encode("utf-8")).hexdigest()[:8]
        self.assertEqual(bt.rule_versions(current, bt.STAKING_RULES_SHA), ("fund/2", "lean/1"))   # 改 CLAUDE.md 后须补登指纹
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

    def _window(self, rows: list[dict], track: str, run_name: str = "r", **kw) -> dict:
        groups = json.loads((self.store / "runs" / run_name / "groups.json").read_text(encoding="utf-8"))
        group = next(g for g in groups if g["track"] == track and g["fields"]["pricing_version"] == "pricing/2")
        lock = {"group": group, "track": track, "created_utc": self.LOCK_TIME, "target_n": 2, "min_days": 1,
                "min_per_group": 1, **kw}
        return ca.study_window(rows, lock)

    def _cache(self, name: str, entries: list[dict]) -> Path:
        folder = self.tmp / name
        folder.mkdir(exist_ok=True)
        (folder / "2026-02-10.json").write_text(json.dumps(entries), encoding="utf-8")
        return folder

    def test_score_conflict_blocks_reveal(self):
        self._seed()
        cache = self._cache("scores_cache", [{"id": 1, "status": "FT", "home": 0, "away": 3,
                                              "ft_home": 0, "ft_away": 3}])
        code, _out, err = run("inventory", "--store", self.store, "--run", "r0", "--scores-cache", cache)
        self.assertEqual(code, 0, err)
        rows = samples(self.store, "r0")
        self.assertEqual(next(r["result_status"] for r in rows if r["fixture_id"] == 1), "score_conflict")
        groups = json.loads((self.store / "runs" / "r0" / "groups.json").read_text(encoding="utf-8"))
        lock = self._lock(self._main_group(groups))
        self.assertEqual([r["fixture_id"] for r in ca.study_window(rows, lock)["window"]], [1, 2, 3])  # 不补下一场
        code, out, err = run("evaluate", "--store", self.store, "--run", "r0", "--study", "direction01", "--reveal")
        self.assertEqual(code, 0, err)
        self.assertIn("score_conflict", out)
        self.assertNotIn("0∶3", out)
        self.assertNotIn("0:3", out)
        self.assertFalse((self.store / "evaluations").exists())                   # 不建目录、不写任何揭晓文件

    def test_conflict_after_inventory_or_outside_window(self):
        self._seed()
        cache = self._cache("scores_cache", [])
        groups = self._inventory_with(cache)
        self._lock(self._main_group(groups))
        args = ("evaluate", "--store", self.store, "--run", "r0", "--study", "direction01", "--reveal")
        self._cache("scores_cache", [{"id": 2, "status": "FT", "home": 3, "away": 3, "ft_home": 3, "ft_away": 3}])
        code, out, _ = run(*args)                                                  # 盘点之后才出现的冲突
        self.assertIn("score_conflict", out)
        self.assertFalse((self.store / "evaluations").exists())
        self._cache("scores_cache", [{"id": 1, "status": "FT", "home": 1, "away": 0, "ft_home": 1, "ft_away": 0},
                                     {"id": 4, "status": "FT", "home": 0, "away": 3, "ft_home": 0, "ft_away": 3}])
        code, out, err = run(*args)                                                # 一致来源 + 窗口外冲突
        self.assertEqual(code, 0, err)
        folder = self.store / "evaluations" / "direction01"
        md = (folder / "evaluation.md").read_text(encoding="utf-8")
        self._cache("scores_cache", [{"id": 3, "status": "FT", "home": 5, "away": 0, "ft_home": 5, "ft_away": 0}])
        code, out, _ = run(*args)                                                  # 已揭晓后再出现冲突
        self.assertIn("score_conflict", out)
        self.assertEqual((folder / "evaluation.md").read_text(encoding="utf-8"), md)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["cohort.json", "evaluation.json", "evaluation.md"])

    def _inventory_with(self, cache: Path) -> list[dict]:
        code, _out, err = run("inventory", "--store", self.store, "--run", "r0", "--scores-cache", cache)
        self.assertEqual(code, 0, err)
        return json.loads((self.store / "runs" / "r0" / "groups.json").read_text(encoding="utf-8"))

    def test_a_excluded_rows_coverage_only(self):
        changes = {1: ({"eligible": False, "reason": "suspect_pair"}, None),
                   2: ({"pool_status": "conflict"}, None),
                   3: ({}, None), 4: ({}, None),
                   5: ({}, "excluded"),                                            # 原表排除、V2 合格
                   6: ({"s_base": None}, None),
                   7: ({"s_base": {"win": 0.5, "lose": 0.5}}, None)}               # 方向期望恰为 0
        for fid, (change, table_flag) in changes.items():
            payload = priced_payload(fid, 50 if fid in (3, 7) else 55)
            payload["pricing_v2"]["rows"][0].update(change)
            tbl = table().replace("| 1.93 | 50.0% | 50.0% | 50.0% | +0.1% | eligible |",
                                  "| 1.93 | 50.0% | 50.0% | 50.0% | +0.1% | excluded |") if table_flag else None
            put_live(self.store, fid, PRED, payload, tbl=tbl)
        code, _out, err = run("inventory", "--store", self.store, "--run", "r")
        self.assertEqual(code, 0, err)
        rows = samples(self.store, "r")
        self.assertEqual(len(rows), 7)                                             # 原稿照存
        study = self._window(rows, "A", target_n=3)
        self.assertEqual([r["fixture_id"] for r in study["window"]], [3, 4, 7])
        excluded = study["progress"]["excluded"]
        self.assertEqual({k: excluded.get(k) for k in ("a_v2_excluded", "a_pricing_conflict", "a_table_excluded",
                                                       "no_s_base")},
                         {"a_v2_excluded": 1, "a_pricing_conflict": 1, "a_table_excluded": 1, "no_s_base": 1})
        stale = [dict(r, a={k: v for k, v in r["a"].items() if k != "table_excluded"}) if r["fixture_id"] == 3
                 else r for r in rows]                                             # 旧派生清单缺资格字段
        study = self._window(stale, "A", target_n=3)
        self.assertNotIn(3, [r["fixture_id"] for r in study["window"]])
        self.assertEqual(study["progress"]["excluded"]["a_eligibility_unknown"], 1)

    def test_first_unpriced_pass_blocks_rerun(self):
        put_live(self.store, 1, EARLY, ca.final_status(final_line(lean=None, pass_=True))[1])
        put_live(self.store, 1, PRED, priced_payload(1))
        put_live(self.store, 2, PRED, priced_payload(2, 50, weak=True))
        code, _out, err = run("inventory", "--store", self.store, "--run", "r")
        self.assertEqual(code, 0, err)
        rows = samples(self.store, "r")
        for track in ("A", "B"):
            with self.subTest(track=track):
                study = self._window(rows, track)
                self.assertEqual(study["progress"]["entrants"], 1)
                self.assertFalse(study["complete"])
                self.assertEqual(study["progress"]["excluded"]["pricing_not_recorded"], 1)

    def test_other_first_drafts_do_not_displace_the_real_first(self):
        other_version = priced_payload(1, 70, asof="2026-02-10T08:30:00Z")
        other_version["pricing_v2"]["version"] = "pricing/3"
        put_live(self.store, 1, "2026-02-10T08:00:00Z",
                 ca.final_status(live_report(1, KICK, "2026-02-10T08:00:00Z", 70, writer="other-model"))[1])
        put_live(self.store, 1, "2026-02-10T08:30:00Z", other_version)              # 明确的其他定价版本
        put_live(self.store, 1, "2026-02-10T08:45:00Z", priced_payload(1, 70, asof="2026-02-10T08:45:00Z"),
                 audience="visitor")                                                 # 访客
        put_live(self.store, 1, "2026-01-31T08:00:00Z", priced_payload(1, 70, asof="2026-01-31T08:00:00Z"))
        put_live(self.store, 1, PRED, priced_payload(1, 50))                         # 真正的首稿
        put_live(self.store, 1, "2026-02-10T11:00:00Z", priced_payload(1, 70, asof="2026-02-10T11:00:00Z"))
        put_live(self.store, 1, "2026-02-10T13:00:00Z", priced_payload(1, 70, asof="2026-02-10T13:00:00Z"))
        put_live(self.store, 2, PRED, priced_payload(2, 55))
        code, _out, err = run("inventory", "--store", self.store, "--run", "r")
        self.assertEqual(code, 0, err)
        study = self._window(samples(self.store, "r"), "A")
        first = next(r for r in study["window"] if r["fixture_id"] == 1)
        self.assertEqual(first["a"]["conf"], 50)
        self.assertEqual(first["predicted_utc"], "2026-02-10T10:00:00Z")
        self.assertEqual(study["progress"]["excluded"]["before_lock_or_legacy"], 1)
        self.assertEqual(study["progress"]["excluded"]["time_late"], 1)

    def test_whole_second_sorts_before_microsecond(self):
        save_live(self.store, 1, KICK, PRED, 50)
        save_live(self.store, 1, KICK, "2026-02-10T10:00:00.000001Z", 65)
        save_live(self.store, 2, KICK, PRED, 55)
        code, _out, err = run("inventory", "--store", self.store, "--run", "r")
        self.assertEqual(code, 0, err)
        rows = samples(self.store, "r")
        for ordered in (rows, list(reversed(rows))):
            window = self._window(ordered, "A")["window"]
            self.assertEqual(next(r for r in window if r["fixture_id"] == 1)["a"]["conf"], 50)
        self.assertEqual(next(r for r in rows if r["fixture_id"] == 1 and r["primary"])["a"]["conf"], 50)

    def test_same_instant_in_two_formats_uses_record_id(self):
        save_live(self.store, 1, KICK, "2026-02-10T10:00:00.000000Z", 50)
        save_live(self.store, 1, KICK, "2026-02-10T18:00:00+08:00", 65)
        save_live(self.store, 2, KICK, PRED, 55)
        code, _out, err = run("inventory", "--store", self.store, "--run", "r")
        self.assertEqual(code, 0, err)
        rows = samples(self.store, "r")
        expected = min(r["record_id"] for r in rows if r["fixture_id"] == 1)
        for ordered in (rows, list(reversed(rows))):
            window = self._window(ordered, "A")["window"]
            self.assertEqual(next(r for r in window if r["fixture_id"] == 1)["record_id"], expected)
        self.assertEqual(next(r for r in rows if r["fixture_id"] == 1 and r["primary"])["record_id"], expected)

    # ─── 二次复审 Q08 / Q09（docs/置信度PR10二次复审修复计划.md）──────────────────────
    def _seed_cancelled(self, kickoff: str = "2026-02-09T11:00:00Z") -> tuple[Path, dict]:
        """在 _seed 之外加一场盘点时已确认取消的比赛 10；空缓存做 r0 并锁定主组。"""
        self._seed()
        save_live(self.store, 10, kickoff, "2026-02-09T09:30:00Z", 65)
        confidence.save_result(self.store, {"id": 10, "status": "CANC", "source": "api"})
        cache = self._cache("scores_cache", [])
        lock = self._lock(self._main_group(self._inventory_with(cache)))
        self.assertEqual(self._status("r0", 10), "void")
        return cache, lock

    def _later_ft(self) -> None:
        self._cache("scores_cache", [{"id": 10, "status": "FT", "home": 1, "away": 0, "ft_home": 1, "ft_away": 0}])

    def _status(self, run_name: str, fid: int) -> str:
        return next(r["result_status"] for r in samples(self.store, run_name) if r["fixture_id"] == fid)

    def _reveal(self, run_name: str = "r0") -> str:
        code, out, err = run("evaluate", "--store", self.store, "--run", run_name, "--study", "direction01",
                             "--reveal")
        self.assertEqual(code, 0, out + err)
        return out + err

    def test_cancel_then_conflict_blocks_old_and_new_inventory(self):
        cache, lock = self._seed_cancelled()
        self._later_ft()
        before = tree_hash(self.store)
        code, out, _ = run("scores", "--store", self.store, "--run", "r0")
        self.assertIn("score_conflict", out)
        code, _out, err = run("inventory", "--store", self.store, "--run", "r1", "--scores-cache", cache)
        self.assertEqual(code, 0, err)
        self.assertEqual((self._status("r0", 10), self._status("r1", 10)), ("void", "score_conflict"))
        study = ca.study_window(samples(self.store, "r1"), lock)
        self.assertEqual([r["fixture_id"] for r in study["window"]], [10, 1, 2])
        self.assertEqual(study["progress"]["cutoff_day"], "2026-02-10")
        for name in ("r1", "r0"):                                                  # 新旧盘点结论一致
            out = self._reveal(name)
            self.assertIn("score_conflict", out)
            self.assertIn("截断日 2026-02-10", out)
            self.assertNotIn("已揭晓", out)
        self.assertFalse((self.store / "evaluations").exists())
        after = tree_hash(self.store)
        self.assertTrue(all(after.get(k) == v for k, v in before.items()))      # CANC 与旧清单不改写
        self.assertEqual(json.loads((self.store / "results" / "10.json").read_text(encoding="utf-8"))["status"],
                         "CANC")

    def test_unchanged_cancel_reveals_and_late_conflict_keeps_files(self):
        self._seed_cancelled()
        self.assertIn("已揭晓", self._reveal())
        folder = self.store / "evaluations" / "direction01"
        self.assertEqual(json.loads((folder / "cohort.json").read_text(encoding="utf-8"))["fixture_ids"], [1, 2, 3])
        before = tree_hash(folder)
        self._later_ft()
        out = self._reveal()
        self.assertIn("score_conflict", out)
        self.assertNotIn("比分未变", out)
        self.assertEqual(tree_hash(folder), before)                                 # 原文件逐字不变，无 .r2

    def test_cancel_conflict_after_cutoff_does_not_block(self):
        self._seed_cancelled(kickoff="2026-02-15T11:00:00Z")
        self._later_ft()
        self.assertIn("已揭晓", self._reveal())
        cohort = json.loads((self.store / "evaluations" / "direction01" / "cohort.json").read_text(encoding="utf-8"))
        self.assertEqual((cohort["fixture_ids"], cohort["date_range"][1]), ([1, 2, 3], "2026-02-11"))

    def _seed_b(self) -> dict:
        for fid in (1, 2):
            put_live(self.store, fid, PRED, priced_payload(fid, 55, weak=(fid == 2)))
            confidence.save_result(self.store, {"id": fid, "status": "FT", "home": 1, "away": 0, "ft_home": 1,
                                                "ft_away": 0, "source": "test"})
        return ca.final_status(final_line(lean=None, pass_=True))[1]

    def _reveal_b(self) -> tuple[dict, str, dict]:
        groups = self._inventory("r0")
        group = next(g for g in groups if g["track"] == "B" and g["fields"]["market"] == "h2h")
        self._lock(group, track="B", primary_metric=ca.METRIC["B"], target_n=2, min_days=1, min_per_group=1)
        self.assertIn("已揭晓", self._reveal())
        folder = self.store / "evaluations" / "direction01"
        cohort = json.loads((folder / "cohort.json").read_text(encoding="utf-8"))
        self.assertEqual((cohort["fixture_ids"], cohort["date_range"]), ([1, 2], ["2026-02-10", "2026-02-10"]))
        result = json.loads((folder / "evaluation.json").read_text(encoding="utf-8"))["result"]
        return cohort, (folder / "evaluation.md").read_text(encoding="utf-8"), result

    def test_b_flow_covers_rest_of_cutoff_day(self):
        self._seed_b()
        baseline_cohort, _md, baseline = self._reveal_b()                          # 不加 PASS 的对照
        self.assertEqual(baseline_cohort["flow"], {"robust": 1, "sensitive": 1})
        self.store = self.tmp / "store_with_pass"
        passed = self._seed_b()
        put_live(self.store, 3, EARLY, passed, kickoff_utc="2026-02-10T18:00:00Z")
        put_live(self.store, 4, EARLY, passed, kickoff_utc="2026-02-11T18:00:00Z")
        cohort, md, result = self._reveal_b()
        self.assertEqual(cohort["flow"], {"robust": 1, "sensitive": 1, "pass": 1})
        self.assertIn("分母流向：pass 1；robust 1；sensitive 1", md)
        self.assertEqual(result, baseline)                                         # 主检验样本与统计量不变

    def test_b_flow_utc_midnight_is_exclusive_and_first_report_wins(self):
        passed = self._seed_b()
        put_live(self.store, 3, EARLY, passed, kickoff_utc="2026-02-10T23:59:59.999999Z")
        put_live(self.store, 4, EARLY, passed, kickoff_utc="2026-02-11T00:00:00Z")
        put_live(self.store, 5, EARLY, passed, kickoff_utc="2026-02-11T07:59:59+08:00")
        put_live(self.store, 6, EARLY, passed, kickoff_utc="2026-02-11T08:00:00+08:00")
        put_live(self.store, 7, EARLY, passed, kickoff_utc="2026-02-10T22:00:00Z", audience="visitor")
        put_live(self.store, 3, PRED, passed, kickoff_utc="2026-02-10T23:59:59.999999Z")   # 同场重跑
        cohort, md, _result = self._reveal_b()
        self.assertEqual(cohort["flow"], {"robust": 1, "sensitive": 1, "pass": 2})
        self.assertEqual(sum(cohort["flow"].values()), 4)
        self.assertIn("分母流向：pass 2；robust 1；sensitive 1", md)

    # ─── 第三次复审 Q10 · 延期赛果状态复核（docs/置信度PR10延期赛果状态复核修复计划.md）─────
    def _seed_postponed(self, old: str = "PST", kickoff: str = "2026-02-09T11:00:00Z") -> tuple[Path, dict]:
        """在 _seed 之外加比赛 10；临时缓存把它标为 old（默认延期），空本地结果做 r0 并锁定主组。"""
        self._seed()
        save_live(self.store, 10, kickoff, "2026-02-09T09:30:00Z", 65)
        cache = self._cache("scores_cache", [{"id": 10, "status": old}])
        lock = self._lock(self._main_group(self._inventory_with(cache)))
        self.assertEqual(self._status("r0", 10), "void")
        return cache, lock

    def _update_sources(self, cache: Path, entries: list[dict], save: bool = False) -> None:
        """更新同一份临时缓存；save=True 时先离线 scores 补入已核实结果，再做新盘点 r1。"""
        self._cache("scores_cache", entries)
        if save:
            self.assertEqual(run("scores", "--store", self.store, "--run", "r0")[0], 0)
        code, _out, err = run("inventory", "--store", self.store, "--run", "r1", "--scores-cache", cache)
        self.assertEqual(code, 0, err)

    def _fresh_window(self, run_name: str, lock: dict) -> list[dict]:
        """按 evaluate 的同一路径复核旧 void 再选窗，并确认传入的清单行没有被改写。"""
        rows, inputs = ca._load_run(self.store, run_name)
        original = json.loads(json.dumps(rows))
        sources, err = ca._sources_from_inputs(self.store, inputs)
        self.assertFalse(err)
        adjusted = ca.recheck_void(rows, sources)
        self.assertEqual(rows, original)
        for old, new in zip(original, adjusted, strict=True):
            self.assertEqual(dict(new, result_status=old["result_status"]), old)   # 只动本次的状态
        return ca.study_window(adjusted, lock)["window"]

    def _isolated_reveal(self, run_name: str) -> tuple[str, Path]:
        """把研究目录复制成独立副本后首次揭晓，避免已揭晓的首版保护掩盖两次是否选同一批样本。"""
        dest = self.tmp / f"copy_{run_name}_{len(list(self.tmp.glob(f'copy_{run_name}_*')))}"
        import shutil
        shutil.copytree(self.store, dest)
        before = tree_hash(dest)
        code, out, err = run("evaluate", "--store", dest, "--run", run_name, "--study", "direction01", "--reveal")
        self.assertEqual(code, 0, out + err)
        after = tree_hash(dest)
        self.assertTrue(all(after.get(k) == v for k, v in before.items()))           # 旧清单、锁与结果不变
        return out + err, dest / "evaluations" / "direction01"

    def test_postponed_then_ft_same_cohort_in_both_inventories(self):
        cache, _lock = self._seed_postponed()
        self.assertEqual(run("scores", "--store", self.store, "--run", "r0")[0], 0)
        self.assertIsNone(confidence.load_result(self.store, 10))                  # PST 不写成永久取消
        self._update_sources(cache, [{"id": 10, "status": "FT", "home": 1, "away": 0, "ft_home": 1, "ft_away": 0}],
                             save=True)
        self.assertEqual(self._status("r1", 10), "ok")
        self.assertEqual(confidence.load_result(self.store, 10)["status"], "FT")
        pairs = []
        for name in ("r0", "r1"):
            out, folder = self._isolated_reveal(name)
            self.assertIn("已揭晓", out)
            cohort = json.loads((folder / "cohort.json").read_text(encoding="utf-8"))
            result = json.loads((folder / "evaluation.json").read_text(encoding="utf-8"))
            pairs.append(({k: v for k, v in cohort.items() if k != "run"}, result))
        self.assertEqual([p[0]["fixture_ids"] for p in pairs], [[10, 1, 2], [10, 1, 2]])
        self.assertEqual(pairs[0][0]["date_range"], ["2026-02-09", "2026-02-10"])
        self.assertEqual(pairs[0][0]["record_ids"], pairs[1][0]["record_ids"])
        self.assertEqual(pairs[0][0]["results_sha256"], pairs[1][0]["results_sha256"])
        self.assertEqual(pairs[0], pairs[1])                                         # 统计结果也一致
        self.assertEqual(self._status("r0", 10), "void")                            # 旧盘点原样保留

    def test_postponed_then_not_started_holds_position(self):
        cache, _lock = self._seed_postponed()
        self._update_sources(cache, [{"id": 10, "status": "NS"}])
        for name in ("r0", "r1"):
            out, folder = self._isolated_reveal(name)
            self.assertFalse(folder.exists(), out)
            self.assertIn("截断日 2026-02-10", out)
            self.assertIn("缺核对", out)

    def test_cached_ft_needs_verified_result(self):
        cache, lock = self._seed_postponed()
        self._update_sources(cache, [{"id": 10, "status": "FT", "home": 0, "away": 0, "ft_home": 0, "ft_away": 0}])
        self.assertIsNone(confidence.load_result(self.store, 10))
        out, folder = self._isolated_reveal("r0")
        self.assertFalse(folder.exists(), out)                                       # 只有缓存不能揭晓
        self.assertIn("缺核对", out)
        self.assertEqual(run("scores", "--store", self.store, "--run", "r0")[0], 0)
        self.assertEqual(confidence.load_result(self.store, 10)["ft_home"], 0)        # 0∶0 能被识别
        self.assertEqual([r["fixture_id"] for r in self._fresh_window("r0", lock)], [10, 1, 2])
        out, folder = self._isolated_reveal("r0")
        self.assertIn("已揭晓", out)

    def test_pending_states_hold_position(self):
        _cache, lock = self._seed_postponed()
        for entries, reason in (([{"id": 10, "status": "PST"}], "not_final"),
                                ([], "no_source"),
                                ([{"id": 10, "status": "FT"}], "no_score"),
                                ([{"id": 10, "status": "PEN", "home": 5, "away": 4}], "extra_time_without_fulltime")):
            with self.subTest(reason=reason):
                self._cache("scores_cache", entries)
                window = self._fresh_window("r0", lock)
                self.assertEqual([r["fixture_id"] for r in window], [10, 1, 2])
                self.assertEqual(window[0]["result_status"], reason)
                self.assertIn("缺核对", self._reveal("r0"))
                self.assertFalse((self.store / "evaluations").exists())
                self.assertFalse((self.store / "results" / "10.json").exists())      # 不写 CANC 或空文件

    def test_confirmed_cancel_still_excluded_and_conflict_blocks(self):
        _cache, lock = self._seed_cancelled()
        self.assertEqual([r["fixture_id"] for r in self._fresh_window("r0", lock)], [1, 2, 3])
        for status in ("ABD", "AWD", "WO"):                                         # 其他已确认无效也仍单列
            with self.subTest(status=status):
                rows, inputs = ca._load_run(self.store, "r0")
                sources, _err = ca._sources_from_inputs(self.store, inputs)
                with mock.patch.object(sources, "result_records",
                                       side_effect=lambda fid, s=status: [{"id": fid, "status": s},
                                                                          {"id": fid, "status": "PST"}]):
                    adjusted = ca.recheck_void(rows, sources)
                self.assertEqual(next(r for r in adjusted if r["fixture_id"] == 10)["result_status"], "void")
        stored = (self.store / "results" / "10.json").read_bytes()
        self._later_ft()
        self.assertIn("score_conflict", self._reveal("r0"))
        self.assertFalse((self.store / "evaluations").exists())
        self.assertEqual((self.store / "results" / "10.json").read_bytes(), stored)  # CANC 记录不变

    def test_revealed_cohort_kept_when_cancel_turns_ft(self):
        cache, _lock = self._seed_postponed(old="CANC")
        self.assertIn("已揭晓", self._reveal("r0"))
        folder = self.store / "evaluations" / "direction01"
        before = tree_hash(folder)
        self.assertIsNone(confidence.load_result(self.store, 10))
        self._update_sources(cache, [{"id": 10, "status": "FT", "home": 1, "away": 0}], save=True)
        out = self._reveal("r0")
        self.assertIn("保留原结论", out)
        self.assertEqual(tree_hash(folder), before)                                   # 不生成错误修订

    def test_b_postponed_fixture_recovers_same_day(self):
        self._seed_b()
        put_live(self.store, 10, PRED, priced_payload(10))
        cache = self._cache("scores_cache", [{"id": 10, "status": "PST"}])
        groups = self._inventory_with(cache)
        group = next(g for g in groups if g["track"] == "B" and g["fields"]["market"] == "h2h")
        self._lock(group, track="B", primary_metric=ca.METRIC["B"], target_n=2, min_days=1, min_per_group=1)
        self._update_sources(cache, [{"id": 10, "status": "FT", "home": 0, "away": 0}], save=True)
        cohorts = []
        for name in ("r0", "r1"):
            out, folder = self._isolated_reveal(name)
            self.assertIn("已揭晓", out)
            cohorts.append(json.loads((folder / "cohort.json").read_text(encoding="utf-8")))
        self.assertEqual([c["fixture_ids"] for c in cohorts], [[1, 2, 10], [1, 2, 10]])
        self.assertEqual([c["date_range"] for c in cohorts], [["2026-02-10", "2026-02-10"]] * 2)

    def test_postponed_after_cutoff_does_not_block(self):
        cache, _lock = self._seed_postponed(kickoff="2026-02-15T11:00:00Z")
        self._update_sources(cache, [{"id": 10, "status": "NS"}])
        for name in ("r0", "r1"):
            out, folder = self._isolated_reveal(name)
            self.assertIn("已揭晓", out)
            cohort = json.loads((folder / "cohort.json").read_text(encoding="utf-8"))
            self.assertEqual((cohort["fixture_ids"], cohort["date_range"][1]), ([1, 2, 3], "2026-02-11"))

    # ─── Q12 · 选窗前复核两个方向的状态变化 ─────────────────────────────────────────────
    def _seed_ns(self) -> tuple[Path, dict]:
        """在 _seed 之外加比赛 10，初始缓存为未开赛 NS；做 r0 并锁定主组。"""
        self._seed()
        save_live(self.store, 10, "2026-02-09T11:00:00Z", "2026-02-09T09:30:00Z", 65)
        cache = self._cache("scores_cache", [{"id": 10, "status": "NS"}])
        lock = self._lock(self._main_group(self._inventory_with(cache)))
        self.assertEqual(self._status("r0", 10), "not_final")
        return cache, lock

    def test_not_started_then_cancelled_old_and_new_a_match(self):
        api = guard_api(self)
        cache, _lock = self._seed_ns()
        self._update_sources(cache, [{"id": 10, "status": "CANC"}], save=True)
        self.assertEqual(self._status("r1", 10), "void")
        before = tree_hash(self.store)
        pairs = []
        for name in ("r0", "r1"):
            out, folder = self._isolated_reveal(name)
            self.assertIn("已揭晓", out)
            cohort = json.loads((folder / "cohort.json").read_text(encoding="utf-8"))
            self.assertEqual((cohort["fixture_ids"], cohort["date_range"], cohort["void"]),
                             ([1, 2, 3], ["2026-02-10", "2026-02-11"], 1))
            pairs.append(({k: v for k, v in cohort.items() if k != "run"},
                          json.loads((folder / "evaluation.json").read_text(encoding="utf-8"))))
        self.assertEqual(pairs[0], pairs[1])
        self.assertEqual(tree_hash(self.store), before)
        self.assertEqual(self._status("r0", 10), "not_final")                          # 旧盘点原样保留
        api.assert_not_called()

    def test_missing_then_cancelled_b_old_and_new_match(self):
        api = guard_api(self)
        self._seed_b()
        put_live(self.store, 10, PRED, priced_payload(10))
        cache = self._cache("scores_cache", [])
        groups = self._inventory_with(cache)
        group = next(g for g in groups if g["track"] == "B" and g["fields"]["market"] == "h2h")
        self._lock(group, track="B", primary_metric=ca.METRIC["B"], target_n=2, min_days=1, min_per_group=1)
        self.assertEqual(self._status("r0", 10), "no_source")
        api.return_value = api_response(10, "CANC")
        self.assertEqual(run("scores", "--store", self.store, "--run", "r0", "--fetch", "--limit", "1")[0], 0)
        api.assert_called_once_with(10)
        self._update_sources(cache, [])
        for name in ("r0", "r1"):
            out, folder = self._isolated_reveal(name)
            self.assertIn("已揭晓", out)
            cohort = json.loads((folder / "cohort.json").read_text(encoding="utf-8"))
            self.assertEqual((cohort["fixture_ids"], cohort["void"]), ([1, 2], 1))
        api.assert_called_once_with(10)                                                # 评估期间没有额外请求

    def test_recheck_queries_once_keeps_conflict_and_does_not_mutate(self):
        cache, _lock = self._seed_ns()
        self._update_sources(cache, [{"id": 10, "status": "CANC"}], save=True)
        rows, inputs = ca._load_run(self.store, "r0")
        base = next(r for r in rows if r["fixture_id"] == 10)
        cases = [dict(base, result_status=st) for st in
                 ("not_final", "no_score", "extra_time_without_fulltime", "no_source", "score_conflict")]
        cases.append(dict(base, fixture_id=None, result_status="no_fixture_id"))
        original = json.loads(json.dumps(cases))
        sources, err = ca._sources_from_inputs(self.store, inputs)
        self.assertFalse(err)
        with mock.patch.object(sources, "result_records", wraps=sources.result_records) as observed:
            result = ca.recheck_void(cases, sources)
        observed.assert_called_once_with(10)                                           # 同场只复核一次
        self.assertEqual(cases, original)
        self.assertEqual([r["result_status"] for r in result], ["void"] * 4 + ["score_conflict", "no_fixture_id"])
        self.assertIs(result[4], cases[4])                                             # 旧冲突与无 ID 行原样
        self.assertIs(result[5], cases[5])
        for old, new in zip(original, result, strict=True):
            self.assertEqual(old, dict(new, result_status=old["result_status"]))

    def test_saved_cancel_and_final_conflict_blocks_both_inventories(self):
        api = guard_api(self)
        cache, _lock = self._seed_ns()
        confidence.save_result(self.store, {"id": 10, "status": "CANC", "source": "api"})
        self._update_sources(cache, [{"id": 10, "status": "FT", "home": 1, "away": 0}])
        for name in ("r0", "r1"):
            out, folder = self._isolated_reveal(name)
            self.assertIn("score_conflict", out)
            self.assertFalse(folder.exists())
        self.assertEqual(confidence.load_result(self.store, 10)["status"], "CANC")
        api.assert_not_called()

    def test_not_started_then_postponed_still_waits(self):
        api = guard_api(self)
        cache, lock = self._seed_ns()
        self._update_sources(cache, [{"id": 10, "status": "PST"}])
        for name in ("r0", "r1"):
            out, folder = self._isolated_reveal(name)
            self.assertIn("缺核对", out)
            self.assertFalse(folder.exists())
            self.assertEqual([r["fixture_id"] for r in self._fresh_window(name, lock)], [10, 1, 2])  # 不取后续场次凑数
        api.assert_not_called()

    def test_revealed_cohort_kept_when_cancel_conflict_appears(self):
        api = guard_api(self)
        cache, _lock = self._seed_ns()
        self._update_sources(cache, [{"id": 10, "status": "FT", "home": 1, "away": 0}], save=True)
        self.assertIn("已揭晓", self._reveal("r0"))
        folder = self.store / "evaluations" / "direction01"
        before = tree_hash(folder)
        self._cache("scores_cache", [{"id": 10, "status": "CANC"}])
        self.assertIn("score_conflict", self._reveal("r0"))
        self.assertEqual(tree_hash(folder), before)                                    # 无错误修订
        api.assert_not_called()


if __name__ == "__main__":
    unittest.main()

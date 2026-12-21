"""置信度研究在线记录与 B 分级（docs/置信度评分与决策可靠性改造计划.md 第 4~6、9.1 节 P1）。

运行：python -B -m unittest tests.test_confidence -v
只隔离 LLM 流、Telegram 发送与时钟；存档、解析、定价字段与分级都用真实函数。
"""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("APIFOOTBALL_KEY", "offline-test-key")

from offline_support import prepare_publish_stubs  # noqa: E402
prepare_publish_stubs()

from bot import analyzer, confidence, config, db, goals_model, tgbot  # noqa: E402
from bot import typesafe_decisions as td  # noqa: E402
from scripts import confidence_audit as ca  # noqa: E402
from tests.test_confidence_audit import report, final_line, run, samples  # noqa: E402

UTC = timezone.utc


def binary(p: float) -> dict:
    return goals_model.binary_states(p)


def v2_row(cid="C03", market="h2h", side="home", line=None, play="胜平负 Arsenal 胜", odds=2.10, **kw) -> dict:
    row = {"id": cid, "market": market, "side": side, "line": line, "play": play, "book": "Pinnacle",
           "n_books": 5, "odds_ref": odds, "p_market": 0.48, "s_base": binary(0.48), "s_fund": None,
           "s_final": binary(0.49), "base_source": "h2h_devig", "edge_base": 0.008, "edge_fund": None,
           "edge_final": 0.03, "eligible": True, "reason": "", "book_role": "primary",
           "edge_at_median": 0.01, "edge_stress": 0.0094, "edge_loo": 0.02, "loo_status": "ok",
           "spread_minutes": 10.0, "stale_minutes": 5.0, "pool_status": "market_only"}
    row.update(kw)
    return row


def ah_rows() -> list[dict]:
    return [v2_row("C01", "ah", "home", -0.25, "让球 Arsenal -0.25", 1.93, edge_final=-0.02,
                   s_base={"win": 0.4, "half_win": 0.0, "push": 0.0, "half_lose": 0.25, "lose": 0.35},
                   s_final={"win": 0.4, "half_win": 0.0, "push": 0.0, "half_lose": 0.25, "lose": 0.35}),
            v2_row("C02", "ah", "away", 0.25, "让球 Chelsea +0.25", 1.95, edge_final=-0.03,
                   s_base={"win": 0.35, "half_win": 0.25, "push": 0.0, "half_lose": 0.0, "lose": 0.4},
                   s_final={"win": 0.35, "half_win": 0.25, "push": 0.0, "half_lose": 0.0, "lose": 0.4})]


def payload(*, rows=None, strategy="v2_observe", passed=("C03",), blocked=(), final_match=None,
            pass_=False, tier="value", odds=2.10, stake=0.6, selected="C04", play="胜平负 Arsenal 胜",
            top=None, pricing=True) -> dict:
    data = {"schema": "decision_final/1", "selected_id": "PASS" if pass_ else selected,
            "tier": "pass" if pass_ else tier, "pass": pass_, "play": "" if pass_ else play,
            "odds": 0.0 if pass_ else odds, "stake": 0.0 if pass_ else stake, "edge": 0.05,
            "source": "jev", "signal": "none", "quality": 90}
    if pricing:
        rows = ah_rows() + [v2_row()] if rows is None else rows
        match = final_match or {"status": "matched", "final_key": ["h2h", "home", None]}
        data["pricing_v2"] = {"version": "pricing/2", "input": {"weight_effective": 0.1, "fixture_id": 101},
                              "rows": rows, "observation": {
                                  "strategy": strategy, "policy": "B", "passed": list(passed),
                                  "blocked": list(blocked), "top": top, "final_match": match}}
    return data


class TestFiveStates(unittest.TestCase):
    def test_worked_example(self):
        states = {"win": 0.40, "push": 0.25, "lose": 0.35}
        clean = confidence.clean_states(states)
        terms = goals_model.pricing_terms(clean)
        self.assertAlmostEqual(terms.W, 0.40)
        self.assertAlmostEqual(terms.L, 0.35)
        self.assertAlmostEqual(terms.p_eff, 0.40 / 0.75)
        self.assertAlmostEqual(confidence.direction_value(clean), 0.05)
        self.assertAlmostEqual(goals_model.edge_from_states(clean, 1.95), 0.03)          # 不是 4%
        self.assertIsNone(confidence.clean_states({"win": 0.5, "lose": 0.4}))           # 和不为 1
        self.assertIsNone(confidence.clean_states({"win": 1.2, "lose": -0.2}))
        self.assertIsNone(confidence.clean_states({"win": float("nan"), "lose": 1.0}))


class TestDescribeSelection(unittest.TestCase):
    def test_robust_then_each_check_turns_sensitive(self):
        b = confidence.describe_selection(payload())
        self.assertEqual(b["status"], "robust")
        self.assertEqual(b["key"], ["h2h", "home", None])
        self.assertEqual(b["b_version"], "robustness/1")
        self.assertIn("三项价格检查均通过", b["text"])
        self.assertIn("独立基本面缺失", b["text"])
        self.assertNotIn("双模型", b["text"])
        self.assertNotIn("100%", b["text"])
        for field, reason in (("edge_at_median", "median_nonpositive"), ("edge_stress", "stress_nonpositive"),
                              ("edge_loo", "loo_nonpositive")):
            rows = ah_rows() + [v2_row(**{field: 0.0})]
            b = confidence.describe_selection(payload(rows=rows))
            self.assertEqual(b["status"], "sensitive", field)
            self.assertIn(reason, b["reasons"])
        b = confidence.describe_selection(payload(rows=ah_rows() + [v2_row(edge_stress=0.0)]))
        self.assertIn("赔率下降 2% 后优势消失", b["text"])
        b = confidence.describe_selection(payload(rows=ah_rows() + [v2_row(loo_status="unavailable",
                                                                           edge_loo=None)]))
        self.assertEqual(b["status"], "insufficient")

    def test_order_of_states(self):
        top = {"id": "C10", "key": ["ou", "over", 2.5], "play": "大小球 大 2.5"}
        b = confidence.describe_selection(payload(pass_=True, top=top))
        self.assertEqual((b["status"], b["text"]), ("pass", "正式选项复核｜空仓，无正式选项可评"))
        self.assertIsNone(b["key"])                                                       # PASS 不补选
        self.assertEqual(confidence.describe_selection(payload(tier="explore", stake=1.0))["status"], "explore")
        self.assertEqual(confidence.describe_selection(payload(stake=0.0))["status"], "not_rated")
        self.assertEqual(confidence.describe_selection(payload(pricing=False))["reasons"], ["no_pricing_v2"])
        self.assertEqual(confidence.describe_selection(None)["status"], "no_final")
        bad = payload()
        bad["selected_id"] = "PASS"                                                       # 正式字段矛盾
        self.assertEqual(confidence.describe_selection(bad)["status"], "no_final")
        not_supported = confidence.describe_selection(payload(rows=ah_rows() + [v2_row(edge_final=-0.01)]))
        self.assertEqual(not_supported["status"], "not_supported")
        restricted = confidence.describe_selection(payload(passed=(), blocked=(
            {"id": "C03", "reasons": ["focus_ou"], "primary": "focus_ou"},)))
        self.assertEqual(restricted["status"], "restricted")
        self.assertIn("focus_ou", restricted["reasons"])
        few = confidence.describe_selection(payload(rows=ah_rows() + [v2_row(n_books=2)]))
        self.assertEqual((few["status"], few["reasons"][0]), ("insufficient", "few_books"))
        old_only = confidence.describe_selection(payload(final_match={"status": "old_only"}))
        self.assertEqual(old_only["status"], "insufficient")
        self.assertIn("unaligned", old_only["reasons"])
        self.assertIn("book_unverified", confidence.describe_selection(payload())["reasons"])

    def test_quote_mismatch_does_not_transfer_robustness(self):
        b = confidence.describe_selection(payload(odds=2.05))
        self.assertEqual(b["status"], "insufficient")
        self.assertIn("quote_mismatch", b["reasons"])
        self.assertEqual(b["text"], "正式选项复核｜价格不一致，未评级")
        self.assertAlmostEqual(b["edge_at_selected_odds"],
                               goals_model.edge_from_states(binary(0.49), 2.05))
        self.assertEqual(b["odds_selected"], 2.05)
        self.assertEqual(b["odds_ref"], 2.10)

    def test_active_aligns_by_selected_id_and_play_and_evaluates_the_top_level(self):
        rows = ah_rows() + [v2_row()]
        active = payload(rows=rows, strategy="v2_active", selected="C03",
                         final_match={"status": "no_final"}, top={"id": "C01", "key": ["ah", "home", -0.25]})
        b = confidence.describe_selection(active)
        self.assertEqual((b["status"], b["key"]), ("robust", ["h2h", "home", None]))
        self.assertNotIn("book_unverified", b["reasons"])
        wrong = payload(rows=rows, strategy="v2_active", selected="C01", final_match={"status": "no_final"})
        self.assertEqual(confidence.describe_selection(wrong)["status"], "insufficient")  # 同 ID 不同玩法
        fund = rows[:2] + [v2_row(s_fund=binary(0.52), edge_fund=0.09, pool_status="pooled")]
        self.assertIn("独立基本面按参考价 edge +9.0%", confidence.describe_selection(payload(rows=fund))["text"])



    def test_missing_or_null_tier_is_not_rated(self):
        legacy = payload()
        del legacy["tier"]
        b = confidence.describe_selection(legacy)
        self.assertEqual((b["status"], b["reasons"]), ("not_rated", ["tier_not_recorded"]))
        explicit = dict(payload(), tier=None)
        self.assertEqual(confidence.describe_selection(explicit)["reasons"], ["tier_not_recorded"])
        old_pass = payload(pass_=True)
        del old_pass["tier"]
        self.assertEqual(confidence.describe_selection(old_pass)["status"], "pass")      # PASS 仍优先
        self.assertEqual(confidence.describe_selection(dict(payload(), tier="bogus"))["status"], "no_final")
        self.assertEqual(confidence.describe_selection(dict(payload(), tier=None, stake=5.0))["status"],
                         "not_rated")                                                  # 不按金额推断为 value


class TestAlignmentAndRelation(unittest.TestCase):
    def _a(self, lean, status="verified"):
        from scripts import backtest_reports as bt
        return {"id": lean[0], "play": lean[1], "odds_a": lean[2], "conf": lean[3], "status": status,
                "cls": bt.classify_play(lean[1], "Arsenal", "Chelsea")}

    def test_alignment_keeps_sign_and_reports_support(self):
        rows = ah_rows() + [v2_row()]
        rows[1] = {**rows[1], "s_fund": {"win": 0.40, "half_win": 0.25, "push": 0.0, "half_lose": 0.0,
                                         "lose": 0.35}}
        out = ca.align_a(self._a(("C02", "让球 Chelsea +0.25", 1.95, 60)), {"rows": rows, "input": {}})
        self.assertEqual((out["status"], out["key"]), ("matched", ["ah", "away", 0.25]))
        self.assertAlmostEqual(out["m"], (0.35 + 0.125) - 0.4)
        self.assertEqual(out["support"], "fund_more_positive")
        self.assertFalse(out["v2_main_changed"])
        miss = ca.align_a(self._a(("C02", "让球 Chelsea -0.25", 1.95, 60)), {"rows": rows})
        self.assertEqual(miss["status"], "unmatched_line")                              # 不就近替换
        dup = ca.align_a(self._a(("C01", "让球 Arsenal -0.25", 1.93, 60)), {"rows": rows + [rows[0]]})
        self.assertEqual(dup["status"], "ambiguous_key")
        moved = [v2_row("C01", "ah", "home", -0.5, "让球 Arsenal -0.5", 2.2),
                 v2_row("C02", "ah", "away", 0.5, "让球 Chelsea +0.5", 1.7)] + rows
        self.assertTrue(ca.align_a(self._a(("C01", "让球 Arsenal -0.25", 1.93, 60)),
                                   {"rows": moved})["v2_main_changed"])

    def test_relation_same_opposite_other_and_cross_table_ids(self):
        pricing = {"rows": ah_rows() + [v2_row()], "input": {}}
        home_lean = self._a(("C01", "让球 Arsenal -0.25", 1.93, 55))
        home_lean["v2"] = ca.align_a(home_lean, pricing)
        away_lean = self._a(("C02", "让球 Chelsea +0.25", 1.95, 55))
        away_lean["v2"] = ca.align_a(away_lean, pricing)
        formal_ah = {"pass": False, "play": "让球 Arsenal -0.25", "selected_id": "C01"}
        b_ah = {"key": ["ah", "home", -0.25]}
        self.assertEqual(ca.relation(home_lean, formal_ah, b_ah, "Arsenal", "Chelsea"), "same")
        self.assertEqual(ca.relation(away_lean, formal_ah, b_ah, "Arsenal", "Chelsea"), "opposite")
        formal_1x2 = {"pass": False, "play": "胜平负 Arsenal 胜", "selected_id": "C03"}
        self.assertEqual(ca.relation(home_lean, formal_1x2, {"key": ["h2h", "home", None]},
                                     "Arsenal", "Chelsea"), "other")
        # 两张表同为 C01、盘口不同：按玩法主键比较，不按编号误配
        other_table = {"pass": False, "play": "让球 Arsenal -0.5", "selected_id": "C01"}
        self.assertEqual(ca.relation(home_lean, other_table, {"key": None}, "Arsenal", "Chelsea"), "other")
        self.assertEqual(ca.relation(None, formal_ah, b_ah, "Arsenal", "Chelsea"), "no_a")
        self.assertEqual(ca.relation(home_lean, {"pass": True}, {}, "Arsenal", "Chelsea"), "pass")
        unverified = self._a(("C03", "让球 Arsenal -0.5", 2.2, 60), status="main_line_unverified")
        unverified["v2"] = {"status": "no_pricing_v2"}
        self.assertEqual(ca.relation(unverified, formal_ah, {"key": None}, "Arsenal", "Chelsea"), "unaligned")

    def test_inventory_has_a_and_b_independently(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            store = tmp / "store"
            no_lean_v2 = final_line(lean=None).replace(
                ' -->', '').rstrip('}') + ', "pricing_v2": ' + json.dumps(payload()["pricing_v2"]) + '} -->'
            confidence.save_record(store, report=report(final=no_lean_v2), context={
                "origin": "live", "kind": "analyze", "audience": "admin", "fixture_id": 101,
                "kickoff_utc": "2026-12-01T12:00:00.000000Z", "predicted_utc": "2026-12-01T11:00:00.000000Z",
                "decision_mode": "observe", "is_custom": False, "lean_version": "lean/1",
                "input_version": "fund/2", "b_version": "robustness/1"})
            code, _out, err = run("inventory", "--store", store, "--run", "r1")
            self.assertEqual(code, 0, err)
            row = samples(store, "r1")[0]
        self.assertIsNone(row["a"])                                                       # 无 A 也照常有 B
        self.assertEqual(row["relation"], "no_a")
        self.assertEqual(row["b"]["status"], "robust")
        self.assertEqual(row["time_status"], "conflict")                                  # 定价输入缺赛前时点


META = {"home": "Arsenal", "away": "Chelsea", "league": "EPL", "kick_cst": "2026-12-01 20:00", "rows": 1,
        "fid": 101, "commence_utc": "2026-12-01T12:00:00+00:00"}
FINAL_REPORT = report()


class TestOnlineRecording(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Path(self._tmp.name) / "store"

    def tearDown(self):
        self._tmp.cleanup()

    def _record(self, mode, kind="analyze", **kw):
        with patch.object(config, "CONFIDENCE_MODE", mode):
            return confidence.record_prediction(kw.pop("text", FINAL_REPORT), kind=kind, fixture_id=101,
                                                meta=META, admin=kw.pop("admin", True), store=self.store, **kw)

    def _records(self):
        return [env for _rid, env, status in confidence.iter_records(self.store) if status == "ok"]

    def test_modes(self):
        self.assertEqual(self._record("off"), "")
        self.assertFalse(self.store.exists())                                            # off 不落研究文件
        self.assertEqual(self._record("record"), "")
        note = self._record("display")
        self.assertTrue(note.startswith("\n\n正式选项复核｜"))
        self.assertEqual(self._record("display", kind="parlay_leg"), "")                 # 串关单腿无附注
        self.assertEqual(sorted(e["context"]["kind"] for e in self._records()),
                         ["analyze", "analyze", "parlay_leg"])

    def test_context_has_no_chat_or_focus_text(self):
        now = datetime(2026, 12, 1, 11, 38, 0, 125000, tzinfo=UTC)
        with patch.object(config, "DECISION_V2_MODE", "observe"), \
                patch.object(config, "TYPESAFE_DECISION_MODE", "active"):
            self._record("record", admin=False, now=now, extra_instruction="ou|侧重大小球 secret-note")
        ctx = self._records()[0]["context"]
        self.assertEqual(ctx, {"origin": "live", "kind": "analyze", "audience": "visitor", "fixture_id": 101,
                               "kickoff_utc": "2026-12-01T12:00:00.000000Z",
                               "predicted_utc": "2026-12-01T11:38:00.125000Z", "decision_mode": "observe",
                               "is_custom": True, "lean_version": "lean/1", "input_version": "fund/2",
                               "b_version": "robustness/1"})
        self.assertNotIn("secret-note", json.dumps(ctx))

    def test_unwritable_store_logs_and_still_returns(self):
        blocker = Path(self._tmp.name) / "blocked"
        blocker.write_text("x", encoding="utf-8")
        with patch.object(config, "CONFIDENCE_MODE", "display"), \
                self.assertLogs("odds_bot.confidence", level="WARNING") as logs:
            note = confidence.record_prediction(FINAL_REPORT, kind="analyze", fixture_id=101, meta=META,
                                                admin=True, store=blocker / "store")
        self.assertTrue(note.startswith("\n\n正式选项复核"))
        self.assertIn("fixture 101", logs.output[0])
        self.assertNotIn("Arsenal", logs.output[0])                                      # 不打正文

    def test_first_pass_stays_and_late_final_is_marked(self):
        kick = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        pass_report = report(final=final_line(pass_=True))
        self._record("record", text=pass_report, now=kick - timedelta(hours=2))
        self._record("record", now=kick - timedelta(hours=1))
        self._record("record", kind="consult", now=kick + timedelta(minutes=5))
        self.assertEqual(len(self._records()), 3)                                        # 同场重跑各自保留
        code, _out, err = run("inventory", "--store", self.store, "--run", "r1")
        self.assertEqual(code, 0, err)
        rows = samples(self.store, "r1")
        analyze = sorted((r for r in rows if r["kind"] == "analyze"), key=lambda r: r["predicted_utc"])
        self.assertTrue(analyze[0]["primary"])                                            # 首份 PASS 留在分母
        self.assertEqual(analyze[0]["relation"], "pass")
        self.assertIn("duplicate_rerun", analyze[1]["exclusion_reasons"])
        late = next(r for r in rows if r["kind"] == "consult")
        self.assertEqual(late["time_status"], "late")


class TestTelegramEntries(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Path(self._tmp.name) / "store"

    def tearDown(self):
        self._tmp.cleanup()

    def _run_sop(self, mode, v2="off", cancel=None):
        with ExitStack() as st:
            st.enter_context(patch.object(config, "CONFIDENCE_MODE", mode))
            st.enter_context(patch.object(config, "CONFIDENCE_STORE", str(self.store)))
            st.enter_context(patch.object(config, "DECISION_V2_MODE", v2))
            st.enter_context(patch.object(config, "TYPESAFE_DECISION_MODE", "active"))
            st.enter_context(patch.object(analyzer, "available", return_value=True))
            st.enter_context(patch.object(analyzer, "pricing_input_for", return_value="PRICING"))
            st.enter_context(patch.object(tgbot, "_build_csv", return_value=("csv", dict(META))))
            st.enter_context(patch.object(tgbot, "_analyze_quota_left", return_value=5))
            st.enter_context(patch.object(tgbot, "_reserve_quota", return_value=(True, {})))
            st.enter_context(patch.object(tgbot, "_is_admin", return_value=True))
            st.enter_context(patch.object(tgbot, "_tier_model_label", return_value="m"))
            st.enter_context(patch.object(tgbot, "_formal_fundamentals", return_value=("fund", {})))
            st.enter_context(patch.object(tgbot, "send", return_value=1))
            st.enter_context(patch.object(tgbot, "edit_text"))
            st.enter_context(patch.object(tgbot, "_llm_audit"))
            stream = st.enter_context(patch.object(analyzer, "analyze_stream",
                                                   return_value=iter([("done", FINAL_REPORT)])))
            sent = st.enter_context(patch.object(tgbot, "_send_long"))
            archive = st.enter_context(patch.object(tgbot, "_archive_report", return_value=None))
            tgbot._run_sop(1, 101, "", cancel=cancel)
        return stream, sent, archive

    def test_modes_do_not_change_inputs_archive_or_v2(self):
        for v2 in ("off", "observe", "active"):
            base_stream, base_sent, base_archive = self._run_sop("off", v2)
            for mode in ("record", "display"):
                stream, sent, archive = self._run_sop(mode, v2)
                self.assertEqual(stream.call_args, base_stream.call_args, (mode, v2))     # 提示词与定价入参不变
                self.assertEqual(archive.call_args, base_archive.call_args)               # 归档逐字不变
                if mode == "record":
                    self.assertEqual(sent.call_args, base_sent.call_args)                 # record 下 TG 也不变
                else:
                    text = sent.call_args.args[1]
                    self.assertTrue(text.startswith(base_sent.call_args.args[1]))
                    self.assertIn("正式选项复核", text[len(base_sent.call_args.args[1]):])
            self.assertEqual("pricing_input" in base_stream.call_args.kwargs, v2 != "off")

    def test_cancel_writes_nothing(self):
        cancel = threading.Event()
        cancel.set()
        self._run_sop("record", cancel=cancel)
        self.assertFalse(self.store.exists())

    def test_parlay_leg_records_but_returns_the_same_report(self):
        with ExitStack() as st:
            st.enter_context(patch.object(config, "CONFIDENCE_MODE", "display"))
            st.enter_context(patch.object(config, "CONFIDENCE_STORE", str(self.store)))
            st.enter_context(patch.object(tgbot, "_build_csv", return_value=("csv", dict(META))))
            st.enter_context(patch.object(tgbot, "_formal_fundamentals", return_value=("fund", {})))
            st.enter_context(patch.object(tgbot, "_is_admin", return_value=True))
            st.enter_context(patch.object(tgbot, "_llm_audit"))
            st.enter_context(patch.object(analyzer, "analyze_stream", return_value=iter([("done", FINAL_REPORT)])))
            out, meta = tgbot._analyze_leg(1, 101, "", lambda *a: None, None)
        self.assertEqual(out, FINAL_REPORT)
        self.assertEqual(analyzer.prepare_report_for_publish(out),
                         analyzer.prepare_report_for_publish(FINAL_REPORT))
        self.assertNotIn("正式选项复核", out)
        kinds = [env["context"]["kind"] for _r, env, _s in confidence.iter_records(self.store)]
        self.assertEqual(kinds, ["parlay_leg"])

    def test_build_csv_adds_meta_only_and_never_triggers_pricing(self):
        path = Path(self._tmp.name) / "odds.db"
        db.init_db(str(path))
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO fixtures (fixture_id, league_id, league_name, season, home_team, away_team, "
                     "commence_utc) VALUES (101, 39, 'EPL', 2026, 'Arsenal', 'Chelsea', '2026-12-01T12:00:00+00:00')")
        conn.execute("INSERT INTO odds_history (fixture_id, snapshot_utc, node_label, bookmaker_id, bookmaker, "
                     "market, home_odds, draw_odds, away_odds) VALUES (101, '2026-11-30T12:00:00Z', '初盘②', 8, "
                     "'Bet365', 'h2h', 2.1, 3.4, 3.5)")
        conn.commit()
        conn.close()
        real = db.get_conn
        with patch.object(db, "get_conn", side_effect=lambda *a, **k: real(str(path))), \
                patch.object(config, "DECISION_V2_MODE", "off"):
            with patch.object(config, "CONFIDENCE_MODE", "off"):
                csv_off, meta_off = tgbot._build_csv(101)
            with patch.object(config, "CONFIDENCE_MODE", "record"):
                csv_on, meta_on = tgbot._build_csv(101)
        self.assertEqual(csv_off, csv_on)                                                 # 19 列 CSV 不变
        self.assertNotIn("commence_utc", meta_off)
        self.assertEqual(meta_on["commence_utc"], "2026-12-01T12:00:00+00:00")
        self.assertEqual(tgbot._pricing_kwargs(meta_on, {}), {})                          # 研究开关不触发定价


class TestConfigAndReaders(unittest.TestCase):
    def test_invalid_mode_falls_back_to_off(self):
        self.assertEqual(config._confidence_mode(" Display "), "display")
        self.assertEqual(config._confidence_mode(None), "off")
        with patch.object(config, "TYPESAFE_STARTUP_ISSUES", []) as issues, \
                self.assertLogs("odds_bot.config", level="WARNING"):
            self.assertEqual(config._confidence_mode("always"), "off")
        self.assertEqual(issues, ["CONFIDENCE_MODE 无效，已设为 off"])

    def test_read_final_payload_is_complete_and_contracts_hold(self):
        text = report(final=final_line(pricing={"version": "pricing/2", "rows": [], "input": {}}))
        data = td.read_final_payload(text)
        self.assertEqual(data["lean"]["id"], "C01")
        self.assertEqual(td.read_pricing_v2(text)["version"], "pricing/2")
        self.assertNotIn("lean", td.read_final_decision(text))                            # 原契约仍精简
        broken = text + "\n<!-- decision_final {\"schema\": oops} -->\n"
        self.assertIsNone(td.read_final_payload(broken))                                  # 末条损坏不回退
        self.assertEqual(td.play_match_key("让球 Arsenal −0.25"), td.play_match_key("让球 Arsenal -0.25"))
        self.assertNotEqual(td.play_match_key("让球 Arsenal -0.25"), td.play_match_key("让球 Arsenal +0.25"))



    def test_last_marker_matrix_offline_and_online(self):
        from scripts import backtest_reports as bt

        def line(selected, **extra):
            data = {"schema": "decision_final/1", "selected_id": selected, "tier": "value", "pass": False,
                    "play": "胜平负 Arsenal 胜", "odds": 2.1, "edge": 0.05, "p_final": 0.5, "evidence": "none",
                    "stake": 0.6, "pricing_v2": {"version": "pricing/2"}, **extra}
            return "<!-- decision_final " + json.dumps(data, ensure_ascii=False) + " -->"

        head = "## 比赛：Arsenal vs Chelsea\n### 8. 投注决策\n"
        cases = {
            "no_marker": (head + "正文\n", "missing", None),
            "single": (head + line("C04") + "\n", "ok", "C04"),
            "earlier_corrupt_later_ok": (head + "<!-- decision_final {broken -->\n" + line("C05") + "\n", "ok", "C05"),
            "earlier_ok_later_bad_json": (head + line("C04") + "\n<!-- decision_final {\"schema\": x} -->\n",
                                          "corrupt", None),
            "later_header_only": (head + line("C04") + "\n<!-- decision_final\n", "corrupt", None),
            "later_truncated": (head + line("C04") + '\n<!-- decision_final {"schema":"decision_final/1"', "corrupt",
                                None),
            "two_complete": (head + line("C04") + "\n" + line("C06") + "\n", "ok", "C06"),
            "bom_crlf": ("\ufeff" + line("C07") + "\r\n" + head.replace("\n", "\r\n"), "ok", "C07"),
            "indented_tab": (head + "\t " + line("C08") + "\n", "ok", "C08"),
            "body_mention": (head + line("C04") + "\n正文提到 decision_final 和 <!-- decision_final 的写法\n", "ok",
                             "C04"),
            "similar_prefix": (head + line("C04") + "\n<!-- decision_final_extra {\"schema\":\"x\"} -->\n", "ok",
                               "C04"),
            "wrong_schema_last": (head + line("C04") + "\n" + line("C09", schema="decision_final/2") + "\n",
                                  "corrupt", None),
        }
        for name, (text, status, selected) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(bt.decision_final_status(text)[0], status)
                self.assertEqual(ca.final_status(text)[0], status)
                offline = bt.decision_final(text)
                online = td.read_final_payload(text)
                self.assertEqual(None if offline is None else offline["selected_id"], selected)
                self.assertEqual(None if online is None else online["selected_id"], selected)
                if selected is None:
                    self.assertIsNone(td.read_final_decision(text))
                    self.assertIsNone(td.read_pricing_v2(text))
                else:
                    self.assertEqual(td.read_pricing_v2(text), {"version": "pricing/2"})
        self.assertEqual(confidence.describe_selection(td.read_final_payload(cases["later_truncated"][0]))["status"],
                         "no_final")                                                   # 不恢复旧选项
        legacy = report()                                                              # 合法旧格式一条定稿
        self.assertEqual(bt.extract_one("report/2026-12-01/Arsenal_vs_Chelsea_report.md", legacy)["lean"]["id"], "C01")
        self.assertNotIn("decision_final", analyzer.prepare_report_for_publish(legacy))  # 发布剥离不变


if __name__ == "__main__":
    unittest.main()

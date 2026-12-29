"""Offline runtime snapshots and actual-writer/auditor separation."""

from contextlib import contextmanager, ExitStack
from copy import deepcopy
import os
import sqlite3
import sys
from threading import Event
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APIFOOTBALL_KEY", "offline-test-key")

from offline_support import prepare_publish_stubs  # noqa: E402
prepare_publish_stubs()

from bot import analyzer, config, db, full_model_settings as settings, llm_client, multi_analyzer, tgbot  # noqa: E402


_SECTIONS_7_8 = (
    "### 7. 最终精算结论\n- **信号强度**：无\n- **数据质量**：85 / 100\n"
    "### 8. 投注决策\n"
    "| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |\n"
    "|----|------|------|-------------|--------|--------|------|------|\n"
    "| C01 | 主胜 | 2.00 | 50% | 54% | 54% | +8.0% | eligible |\n"
    "- **选中候选 ID**：C01\n"
)


def _report(review=False):
    if review:
        return "\n".join(f"### {n}. 分析" for n in range(1, 7)) + "\n" + "证据。" * 220
    # 精算报告须能通过确定性检查（第 7 节两行 + 可解析的第 8 节候选表）
    return ("\n".join(f"### {n}. 分析" for n in range(1, 7)) + "\n"
            + _SECTIONS_7_8 + "证据。" * 220)


# 默认的合并链（Astra → Neon → Sol）与审计链（Fable → Carbon → Sol）只在末位重叠。
# 为了让「实际写手不能审自己」在首选位就能观察到，这里把审计链换成以合并回退 Neon 开头。
_WRITER_FIRST_AUDIT = [{"model": "gemini-4-neon-op", "effort": "high"},
                       {"model": "claude-fable-5-2-op", "effort": "high"},
                       {"model": "gpt-6.2-sol-cpa", "effort": "xhigh"}]


def _defaults_with_writer_first_audit(profile):
    roles = settings.defaults(profile)
    roles["audit"] = settings.with_slots(roles["audit"], deepcopy(_WRITER_FIRST_AUDIT))
    return roles


def _expert(task, bundle):
    return {"id": task["id"], "label": task["label"], "model": task["model"],
            "effort": task["effort"], "status": "ok", "card": {}}


class TestFullModelRuntime(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(config, "TYPESAFE_DECISION_MODE", "off"))
        self.snapshot = self.stack.enter_context(patch.object(
            multi_analyzer, "profile_snapshot", side_effect=settings.defaults))
        self.expert = self.stack.enter_context(patch.object(multi_analyzer, "_run_one", side_effect=_expert))

    @contextmanager
    def _stream_transport(self, fallback=False, review=False):
        actual = "gemini-4-neon-op" if fallback else "gpt-6.2-astra-cpa"
        endpoint = {"label": "offline", "route_group": "op_gemini" if fallback else "cpa_gpt",
                    "base_url": "https://offline.invalid/v1", "key": "offline"}

        class Breaker:
            def allow(self):
                return True

            def record(self, ok):
                pass

        with ExitStack() as stack:
            stack.enter_context(patch.object(llm_client, "available", return_value=True))
            stack.enter_context(patch.object(llm_client, "get_settings", return_value={
                "stream_first_byte_timeout": 1, "stream_idle_timeout": 1, "max_retries": 0}))
            stack.enter_context(patch.object(llm_client, "_endpoints_by_priority",
                side_effect=lambda model: [(0, endpoint)] if model == actual else []))
            stack.enter_context(patch.object(llm_client, "_breakers", [Breaker()]))
            stack.enter_context(patch.object(llm_client, "_stream_one",
                side_effect=lambda *args: iter([("delta", _report(review)), ("done", _report(review))])))
            stack.enter_context(patch.object(multi_analyzer, "_synthesis_prompt", return_value=("system", "user", {})))
            stack.enter_context(patch.object(multi_analyzer, "_review_synthesis_prompt", return_value=("system", "user", {})))
            yield

    def test_actual_stream_fallback_cannot_audit_its_own_output(self):
        self.snapshot.side_effect = _defaults_with_writer_first_audit
        with self._stream_transport(fallback=True), patch.object(
            llm_client, "collect_model", return_value='{"ok":true,"issues":[]}'
        ) as chat:
            report, summary = multi_analyzer.run("csv", "fund", "Home", "Away", "League")
        self.assertTrue(report)
        self.assertEqual(summary["synthesis"], {"model": "gemini-4-neon-op", "effort": "high"})
        self.assertEqual(summary["audit"]["route"]["model"], "claude-fable-5-2-op")
        self.assertTrue(summary["audit"]["route"]["fallback_used"])
        self.assertEqual(chat.call_args.kwargs["model"], "claude-fable-5-2-op")
        self.assertEqual(chat.call_args.kwargs["effort"], "high")
        chat.assert_called_once()

    def test_stream_trace_reports_only_actual_content_model_without_extra_events(self):
        used = Mock()
        with self._stream_transport(fallback=True):
            events = list(llm_client.stream_chat_model(
                "system", "user", "gpt-6.2-astra-cpa", effort="xhigh",
                fallback_models=("gemini-4-neon-op",), fallback_efforts=("high",),
                on_model_used=used))
        self.assertEqual([event[0] for event in events], ["delta", "done"])
        used.assert_called_once_with("gemini-4-neon-op", "high")

    def test_done_only_stream_still_tracks_actual_writer(self):
        used = Mock()
        with self._stream_transport(fallback=True), patch.object(
            llm_client, "_stream_one", return_value=iter([("done", _report())])
        ):
            events = list(llm_client.stream_chat_model(
                "system", "user", "gpt-6.2-astra-cpa", effort="xhigh",
                fallback_models=("gemini-4-neon-op",), fallback_efforts=("high",),
                on_model_used=used))
        self.assertEqual([event[0] for event in events], ["done"])
        used.assert_called_once_with("gemini-4-neon-op", "high")

    def test_post_match_review_uses_same_actual_writer_exclusion(self):
        self.snapshot.side_effect = _defaults_with_writer_first_audit
        with self._stream_transport(fallback=True, review=True), patch.object(
            llm_client, "collect_model", return_value='{"ok":true,"issues":[]}'
        ) as chat:
            report, summary = multi_analyzer.run_review(
                "csv", "immutable forecast", "actual result", "fund", "Home", "Away", "League")
        self.assertTrue(report)
        self.assertEqual(summary["profile"], "review")
        self.assertEqual(summary["synthesis"]["model"], "gemini-4-neon-op")
        self.assertEqual(summary["audit"]["route"]["model"], "claude-fable-5-2-op")
        chat.assert_called_once()

    def test_repair_writers_are_excluded_in_addition_to_initial_writer(self):
        self.snapshot.side_effect = _defaults_with_writer_first_audit
        calls = []

        def chat(system, user, model, **kwargs):
            if "最终报告审计员" in system:
                calls.append(("audit", model))
                return ('{"ok":false,"issues":[{"severity":"blocker","problem":"fix"}]}'
                        if model == "gemini-4-neon-op" else '{"ok":true,"issues":[]}')
            calls.append(("repair", model))
            return "LLM 请求失败（offline）" if model == "gpt-6.2-astra-cpa" else _report() + "\n修复标记"

        with self._stream_transport(), patch.object(llm_client, "collect_model", side_effect=chat):
            report, summary = multi_analyzer.run("csv", "fund", "Home", "Away", "League")
        self.assertIn("修复标记", report)
        self.assertEqual(calls, [
            ("audit", "gemini-4-neon-op"), ("repair", "gpt-6.2-astra-cpa"),
            ("repair", "gemini-4-neon-op"), ("audit", "claude-fable-5-2-op"),
        ])
        self.assertEqual(set(summary["writers"]), {"gpt-6.2-astra-cpa", "gemini-4-neon-op"})

    def test_provider_aliases_of_same_model_are_not_independent_auditors(self):
        # 写手记为标准名 claude-fable-5-2，OP 别名 claude-fable-5-2-op 也不能审
        with patch.object(llm_client, "collect_model", return_value='{"ok":true}') as chat:
            result, route = multi_analyzer._call_route(
                "audit", "report", config.FULL_CONSULT_AUDIT, parse_json=True,
                phase="audit", excluded_models={"claude-fable-5-2"})
        self.assertTrue(result["ok"])
        self.assertEqual(route["model"], "gemini-4-carbon-op")
        self.assertEqual(chat.call_args.kwargs["model"], "gemini-4-carbon-op")

    def test_no_independent_auditor_is_explicit_failure_without_self_request(self):
        spec = deepcopy(config.FULL_CONSULT_AUDIT)
        spec["fallbacks"] = ({"model": "claude-opus-5-5", "effort": "high"},)
        with patch.object(llm_client, "collect_model") as chat:
            result, route = multi_analyzer._call_route(
                "audit", "report", spec, parse_json=True, phase="audit",
                excluded_models={"claude-fable-5-2-op", "claude-opus-5-5-high"})
        self.assertIsNone(result)
        self.assertIn("无独立审计模型", route["error"])
        self.assertEqual(route["model"], "")
        chat.assert_not_called()

    def test_filtering_writers_does_not_invalidate_original_cross_group_chain(self):
        spec = deepcopy(config.FULL_CONSULT_AUDIT)
        spec["fallbacks"] = ({"model": "gpt-6.1-sol-cpa", "effort": "high"},
                             {"model": "gpt-6-sol", "effort": "high"})
        with patch.object(llm_client, "collect_model", side_effect=["invalid json", '{"ok":true}']) as chat:
            result, route = multi_analyzer._call_route(
                "audit", "report", spec, parse_json=True, phase="audit",
                excluded_models={"claude-fable-5-2-op"})
        self.assertTrue(result["ok"])
        self.assertEqual(route["model"], "gpt-6-sol")
        self.assertEqual([call.kwargs["model"] for call in chat.call_args_list], ["gpt-6.1-sol-cpa", "gpt-6-sol"])

    def test_job_snapshots_are_not_affected_by_later_database_edits(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(db.SCHEMA)
        snapshot = db.get_full_model_profile(conn, "analyze")
        edited = False

        def progress(kind, result):
            nonlocal edited
            if kind == "module" and not edited:
                edited = True
                ok, error = db.set_full_model_slot(conn, "analyze", "market_primary", 0, "grok-4.7", "high")
                self.assertTrue(ok, error)

        with self._stream_transport(), patch.object(llm_client, "collect_model", return_value='{"ok":true}'):
            _, summary = multi_analyzer.run("csv", "fund", "Home", "Away", "League",
                                             settings=snapshot, progress=progress)
        actual = next(result for result in summary["results"] if result["id"] == "market_primary")
        self.assertEqual(actual["model"], "gpt-6.2-sol-cpa")
        self.assertEqual(db.get_full_model_profile(conn, "analyze")["market_primary"]["model"], "grok-4.7")
        self.snapshot.assert_not_called()

    def test_review_first_stage_loads_review_not_analyze_profile(self):
        routes = settings.defaults("review")
        routes["market_primary"] = settings.replace_slot(routes["market_primary"], 0, "grok-4.7", "high")
        self.snapshot.return_value = routes
        self.snapshot.side_effect = None
        with self._stream_transport(), patch.object(llm_client, "collect_model", return_value='{"ok":true}'):
            _, summary = multi_analyzer.run("csv", "", "Home", "Away", "League", profile="review")
        self.snapshot.assert_called_once_with("review")
        actual = next(result for result in summary["results"] if result["id"] == "market_primary")
        self.assertEqual(actual["model"], "grok-4.7")

    def test_invalid_snapshot_rejected_before_model_requests(self):
        routes = settings.defaults("analyze")
        routes["synthesis"]["effort"] = "not-supported"
        report, summary = multi_analyzer.run("csv", "fund", "Home", "Away", "League", settings=routes)
        self.assertEqual(report, "")
        self.assertIn("配置错误", summary["error"])
        self.expert.assert_not_called()

    def test_cancelled_jobs_do_not_start_any_model(self):
        cancel = Event()
        cancel.set()
        report, summary = multi_analyzer.run("csv", "fund", "Home", "Away", "League", cancel=cancel)
        self.assertEqual(report, "")
        self.assertTrue(summary["cancelled"])
        report, summary = multi_analyzer.run_review(
            "csv", "forecast", "result", "fund", "Home", "Away", "League", cancel=cancel)
        self.assertEqual(report, "")
        self.assertTrue(summary["cancelled"])
        self.expert.assert_not_called()
        self.snapshot.assert_not_called()


class TestFullModelTelegram(unittest.TestCase):
    def test_review_both_stages_share_one_review_snapshot(self):
        snapshot = settings.defaults("review")
        meta = {"home": "Home", "away": "Away", "league": "League"}
        from bot import fundamentals, goals_model
        with ExitStack() as stack:
            stack.enter_context(patch.object(tgbot, "_is_admin", return_value=True))
            stack.enter_context(patch.object(analyzer, "available", return_value=True))
            stack.enter_context(patch.object(tgbot, "_build_csv", return_value=("csv", meta)))
            stack.enter_context(patch.object(tgbot.api_client, "fetch_fixture_result", return_value={"result": "offline"}))
            stack.enter_context(patch.object(tgbot, "_fmt_result", return_value=("result marker", "FT")))
            stack.enter_context(patch.object(goals_model, "states_from_csv", return_value=[]))
            stack.enter_context(patch.object(goals_model, "format_states_block", return_value="goals"))
            replay = stack.enter_context(patch.object(
                fundamentals, "build_fundamentals_ex",
                return_value=("pre-match snapshot", {"snapshot": {"status": "replayed"}})))
            stack.enter_context(patch.object(tgbot, "_bound_snapshot_id", return_value=None))
            stack.enter_context(patch.object(db, "get_conn", return_value=Mock()))
            profile = stack.enter_context(patch.object(multi_analyzer, "profile_snapshot", return_value=snapshot))
            blind = stack.enter_context(patch.object(multi_analyzer, "run", return_value=("blind forecast", {})))
            review = stack.enter_context(patch.object(multi_analyzer, "run_review", return_value=("review report", {})))
            for name in ("send", "edit_text", "_send_long", "_llm_audit"):
                stack.enter_context(patch.object(tgbot, name))
            stack.enter_context(patch.object(tgbot, "_archive_report", return_value=None))
            stack.enter_context(patch.object(tgbot, "_lesson_pending", {}))
            tgbot._run_multi_review(123, 456)
        profile.assert_called_once_with("review")
        self.assertEqual(blind.call_args.args[1], "")
        self.assertNotIn("result marker", str(blind.call_args))
        self.assertEqual(blind.call_args.kwargs["profile"], "review")
        self.assertIs(blind.call_args.kwargs["settings"], snapshot)
        self.assertIs(review.call_args.kwargs["settings"], snapshot)
        self.assertEqual(review.call_args.args[1:4], ("blind forecast", "result marker", "pre-match snapshot"))
        # 赛后只读赛前快照，不重新拉取基本面
        self.assertEqual(replay.call_args.kwargs["purpose"], "review")


class TestProgressAndDelivery(unittest.TestCase):
    """WP3：同阶段进度去重、整份报告串行发送、停止不等发送锁。"""

    def test_stream_report_notifies_synthesis_once_per_candidate(self):
        def stream(*args, **kwargs):
            for i in range(1, 101):
                yield ("delta", "x" * i)
            yield ("done", "x" * 100)

        stages = []
        with patch.object(llm_client, "stream_chat_model", side_effect=stream):
            out = multi_analyzer._stream_report(
                "s", "u", {}, {"model": "gpt-6.2-astra-cpa", "effort": "high",
                               "fallbacks": ()},
                rescue=None, trace={}, cancel=None, progress=stages.append,
                stage="synthesis")
        self.assertEqual(out, "x" * 100)
        self.assertEqual(stages, ["synthesis"])

    def test_progress_message_skips_identical_edits(self):
        with patch.object(tgbot, "send", return_value=9), \
                patch.object(tgbot, "edit_text", return_value=True) as edit:
            progress = tgbot._Progress(1, "", "第一步", {"inline_keyboard": []})
            for _ in range(100):
                progress.update("第一步", {"inline_keyboard": []})
            progress.update("第二步", {"inline_keyboard": []})
            progress.update("第二步", {"inline_keyboard": []})
            progress.update("第二步", tgbot._NO_KB)
        self.assertEqual(edit.call_count, 1)

    def test_failed_edit_is_retried_next_time(self):
        with patch.object(tgbot, "send", return_value=9), \
                patch.object(tgbot, "edit_text", side_effect=[False, True]) as edit:
            progress = tgbot._Progress(1, "", "a", None)
            progress.update("b", None)
            progress.update("b", None)
        self.assertEqual(edit.call_count, 2)

    def test_full_model_progress_edits_once_per_visible_change(self):
        def run(*args, **kwargs):
            for _ in range(100):
                kwargs["progress"]("synthesis", None)
            return "", {"error": "x"}

        snapshot = settings.defaults("analyze")
        with ExitStack() as stack:
            stack.enter_context(patch.object(tgbot, "_is_admin", return_value=True))
            stack.enter_context(patch.object(analyzer, "available", return_value=True))
            stack.enter_context(patch.object(tgbot, "_build_csv", return_value=(
                "csv", {"home": "H", "away": "A", "league": "L"})))
            stack.enter_context(patch.object(multi_analyzer, "profile_snapshot",
                                             return_value=snapshot))
            stack.enter_context(patch.object(multi_analyzer, "run", side_effect=run))
            stack.enter_context(patch.object(tgbot, "_formal_fundamentals",
                                             return_value=("fund", {})))
            stack.enter_context(patch.object(tgbot, "send", return_value=1))
            edits = stack.enter_context(patch.object(tgbot, "edit_text", return_value=True))
            stack.enter_context(patch.object(tgbot, "_llm_audit"))
            tgbot._run_multi_sop(123, 456)
        synthesis_edits = [c for c in edits.call_args_list if "🔄 最终合并模型链" in c.args[2]]
        self.assertEqual(len(synthesis_edits), 1)

    def test_two_reports_are_delivered_without_interleaving(self):
        import threading
        import time as _time
        sent, lock = [], threading.Lock()

        def fake_send(chat_id, text, reply_markup=None, plain=False):
            _time.sleep(0.005)
            with lock:
                sent.append(text)
            return len(sent)

        def build(fid):
            return "csv", {"home": f"H{fid}", "away": f"A{fid}", "league": "L", "fid": fid}

        def stream(csv, funds, home, *args, **kwargs):
            tag = "A" if home == "H1" else "B"
            yield ("done", "\n".join(f"{tag}{i}" * 20 for i in range(3)))

        with ExitStack() as st:
            st.enter_context(patch.object(config, "TG_MSG_MAX", 45))
            st.enter_context(patch.object(analyzer, "available", return_value=True))
            st.enter_context(patch.object(tgbot, "_build_csv", side_effect=build))
            st.enter_context(patch.object(tgbot, "_reserve_quota", return_value=(True, {})))
            st.enter_context(patch.object(tgbot, "_is_admin", return_value=True))
            st.enter_context(patch.object(tgbot, "_tier_model_label", return_value="m"))
            st.enter_context(patch.object(tgbot, "_formal_fundamentals",
                                          return_value=("fund", {})))
            st.enter_context(patch.object(tgbot, "send", side_effect=fake_send))
            st.enter_context(patch.object(tgbot, "edit_text", return_value=True))
            st.enter_context(patch.object(tgbot, "_llm_audit"))
            st.enter_context(patch.object(tgbot, "_md_to_tg", side_effect=lambda t: t))
            st.enter_context(patch.object(tgbot.confidence, "record_prediction",
                                          return_value=""))
            st.enter_context(patch.object(tgbot, "_archive_report", return_value=None))
            st.enter_context(patch.object(analyzer, "analyze_stream", side_effect=stream))
            threads = [threading.Thread(target=tgbot._run_sop, args=(1, fid, "", "high"))
                       for fid in (1, 2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
        body = "".join(t[0] for t in sent if t[:1] in ("A", "B") and t[1:2].isdigit())
        self.assertIn(body, ("AAABBB", "BBBAAA"))

    def test_stop_does_not_wait_for_delivery_lock(self):
        import threading
        task = {"chat_id": 1, "kind": "精算", "cancel": Event(), "state": "running",
                "identity": (), "future": None, "message_id": 5}
        with patch.object(tgbot, "_analysis_tasks", {"t1": task}):
            with tgbot._delivery(1):
                done = threading.Event()
                worker = threading.Thread(
                    target=lambda: (tgbot._analysis_cancel("t1", 1), done.set()))
                worker.start()
                self.assertTrue(done.wait(1))
                worker.join(1)
        self.assertTrue(task["cancel"].is_set())


class TestFullModelAdmission(unittest.TestCase):
    """WP7：全模型精算全局最多同时推进 FULL_CONSULT_MAX_ACTIVE 场，其余在进分析池前排队。"""

    def setUp(self):
        import threading
        self.sent = []
        self._ids = iter(range(1, 10000))
        self.lock = threading.Lock()

        def fake_send(chat_id, text, reply_markup=None, plain=False):
            with self.lock:
                mid = next(self._ids)
                self.sent.append((mid, text, reply_markup))
            return mid

        for target, value in (("_analysis_tasks", {}), ("_full_waiting", []),
                              ("_warmup_leader_at", {})):
            patcher = patch.object(tgbot, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, kw in (("send", {"side_effect": fake_send}), ("edit_text", {"return_value": True}),
                         ("edit_markup", {}),
                         ("_heavy_route_group", {"return_value": "cpa_gpt"}),
                         ("_uses_network_warmup", {"return_value": True}),
                         ("_kickoff_order", {"side_effect": lambda fid: {3: 100.0, 5: 50.0}.get(fid)})):
            patcher = patch.object(tgbot, name, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _wait(self, predicate, timeout=3):
        import time as _t
        deadline = _t.monotonic() + timeout
        while not predicate() and _t.monotonic() < deadline:
            _t.sleep(0.01)
        return predicate()

    def test_only_two_run_and_waiters_are_visible_cancelable_and_kickoff_ordered(self):
        import threading
        gates = {fid: threading.Event() for fid in range(1, 7)}
        running, peak, order = set(), [0], []

        def fake_run(chat_id, fid, extra_instruction="", task_id="", cancel=None):
            with self.lock:
                running.add(fid)
                order.append(fid)
                peak[0] = max(peak[0], len(running))
            gates[fid].wait(5)
            with self.lock:
                running.discard(fid)

        results = [tgbot._submit_analysis(1, "全模型精算", fake_run, fid=fid,
                                          extra_instruction="") for fid in range(1, 7)]
        self.assertEqual([r.status for r in results], ["accepted"] * 6)
        self.assertTrue(self._wait(lambda: len(running) == 2))
        self.assertEqual([r.state for r in results[2:]], ["waiting"] * 4)
        waiting_msgs = [text for _mid, text, kb in self.sent if "排在第" in text]
        self.assertEqual(len(waiting_msgs), 4)
        self.assertTrue(all("stopan:" in str(kb) for _mid, _t, kb in self.sent))
        # 等待中的任务可直接取消，且不占分析线程
        self.assertEqual(tgbot._analysis_cancel(results[3].task_id, 1), "全模型精算")
        self.assertNotIn(results[3].task_id, tgbot._analysis_tasks)
        # 普通精算不受全模型限场影响
        normal = tgbot._submit_analysis(1, "精算", lambda chat_id, **kw: None, fid=99)
        self.assertEqual(normal.status, "accepted")
        gates[1].set()                                   # 一次只空出一个名额，补位顺序可观察
        self.assertTrue(self._wait(lambda: len(order) == 3))
        self.assertEqual(order[2], 5)                    # 已知开球的先补位（5 比 3 早）
        gates[2].set()
        self.assertTrue(self._wait(lambda: len(order) == 4))
        self.assertEqual(order[3], 3)                    # 未知开球的 6 排最后
        for gate in gates.values():
            gate.set()
        self.assertTrue(self._wait(lambda: not tgbot._analysis_tasks),
                        {k: (v["kind"], v["fid"], v["state"]) for k, v in tgbot._analysis_tasks.items()})
        self.assertEqual(peak[0], 2)
        self.assertEqual(sorted(order), [1, 2, 3, 5, 6])  # 4 已取消，从未运行

    def test_exception_in_active_run_admits_next(self):
        import threading
        release = threading.Event()
        ran = []

        def boom(chat_id, fid, **kw):
            ran.append(fid)
            if fid == 1:
                raise RuntimeError("x")
            release.wait(5)

        results = [tgbot._submit_analysis(1, "全模型精算", boom, fid=fid, extra_instruction="")
                   for fid in (1, 2, 6)]
        self.assertTrue(self._wait(lambda: sorted(ran) == [1, 2, 6]))
        release.set()
        self.assertTrue(self._wait(lambda: not tgbot._analysis_tasks))
        self.assertEqual(results[2].state, "waiting")


_MODULE_CARD = '{"module":"m","summary":"s","findings":[],"direction":"not_applicable"}'
_FULL_REPORT = ("\n".join(f"### {n}. 分析" for n in range(1, 7)) + "\n" + _SECTIONS_7_8
                + "- **影子倾向**：C01 主胜｜置信度 50 / 100｜依据：看不出差别\n" + "证据。" * 220)


class TestFullModelBatch(unittest.TestCase):
    """6 场全模型 + 1 场普通精算：从真实入口走到请求体，只替换最后一层网络。"""

    def test_six_full_consults_share_group_capacity(self):
        import threading
        import json as _json
        import time as _time
        snapshot = settings.defaults("analyze")
        models = {snapshot[t["id"]]["model"] for t in config.FULL_CONSULT_TASKS}
        for role in ("synthesis", "audit"):
            models.add(snapshot[role]["model"])
            models.update(f["model"] for f in snapshot[role].get("fallbacks", ()))
        for t in config.FULL_CONSULT_TASKS:
            models.update(f["model"] for f in snapshot[t["id"]].get("fallbacks", ()))
        models.update({"gpt-6.3-astra-cpa", "gemini-4-carbon-op"})
        groups = sorted({g for m in models for g in config.llm_route_groups_for_model(m)[:1]})
        endpoints = [{"key": f"k-{g}", "base_url": f"https://{g}.example/v1",
                      "label": g, "route_group": g} for g in groups]

        class Breaker:
            state = "CLOSED"

            def allow(self):
                return True

            def record(self, ok):
                pass

        lock = threading.Lock()
        inflight, peak, posts = {}, {}, []

        class Response:
            status_code = 200
            text = ""

            def __init__(self, group, body):
                self.group, self.body = group, body
                self.encoding = ""
                self.closed = False

            def iter_lines(self, decode_unicode=False):
                _time.sleep(0.01)
                yield "data: " + _json.dumps({"choices": [{"delta": {"content": self.body}}]})
                yield "data: " + _json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}],
                                              "usage": {"prompt_tokens": 10}})
                yield "data: [DONE]"

            def close(self):
                with lock:
                    if not self.closed:
                        self.closed = True
                        inflight[self.group] -= 1

        def fake_post(url, json=None, headers=None, stream=False, timeout=None):
            group = next(e["route_group"] for e in endpoints
                         if headers["Authorization"] == f"Bearer {e['key']}")
            system = json["messages"][0]["content"]
            system = system if isinstance(system, str) else "".join(
                part.get("text", "") for part in system)
            user = json["messages"][1]["content"]
            if "你是最终报告审计员" in system:
                body, kind = '{"ok":true,"issues":[]}', "audit"
            elif "===== 模块任务 =====" in system:
                body, kind = _MODULE_CARD, "module"
            elif "===== 精算合并要求 =====" in user:
                body, kind = _FULL_REPORT, "synthesis"
            else:
                body, kind = _FULL_REPORT, "other"
            with lock:
                inflight[group] = inflight.get(group, 0) + 1
                peak[group] = max(peak.get(group, 0), inflight[group])
                posts.append((group, kind, "prompt_cache_key" in json))
            return Response(group, body)

        active_runs, run_peak = [0], [0]
        real_run = multi_analyzer.run

        def counted_run(*args, **kwargs):
            with lock:
                active_runs[0] += 1
                run_peak[0] = max(run_peak[0], active_runs[0])
            try:
                return real_run(*args, **kwargs)
            finally:
                with lock:
                    active_runs[0] -= 1

        sent = []

        def fake_send(chat_id, text, reply_markup=None, plain=False):
            with lock:
                sent.append(text)
                return len(sent)

        def build(fid):
            return "csv", {"home": f"H{fid}", "away": f"A{fid}", "league": "L", "fid": fid,
                           "commence_utc": f"2026-12-2{fid % 7}T20:00:00Z", "kick_cst": ""}

        runtime = {"model_heavy": "gpt-6.3-astra-cpa", "fallback_heavy": "gemini-4-carbon-op"}
        with ExitStack() as st:
            for target, name, value in (
                    (tgbot, "_analysis_tasks", {}), (tgbot, "_full_waiting", []),
                    (llm_client, "_ENDPOINTS", endpoints),
                    (llm_client, "_breakers", [Breaker() for _ in endpoints]),
                    (llm_client, "_group_slots", {}), (llm_client, "_warmup_batches", {}),
                    (llm_client, "_rr_counters", {}), (llm_client, "_runtime_models", runtime),
                    (llm_client, "_QUEUE_POLL_SECONDS", 0.02),
                    (config, "TYPESAFE_DECISION_MODE", "off"), (config, "DECISION_V2_MODE", "off"),
                    (config, "CONFIDENCE_MODE", "off"), (config, "LLM_CPA_GPT_WARMUP_SECONDS", 0)):
                st.enter_context(patch.object(target, name, value))
            st.enter_context(patch.object(llm_client, "_get_disabled", return_value=set()))
            st.enter_context(patch.object(llm_client, "get_settings", return_value={
                k: spec["default"] for k, spec in config.LLM_SETTING_SPECS.items()}))
            st.enter_context(patch.object(llm_client.requests, "post", side_effect=fake_post))
            st.enter_context(patch.object(multi_analyzer, "profile_snapshot", return_value=snapshot))
            st.enter_context(patch.object(multi_analyzer, "run", side_effect=counted_run))
            for name, kw in (("send", {"side_effect": fake_send}),
                             ("edit_text", {"return_value": True}), ("edit_markup", {}),
                             ("_is_admin", {"return_value": True}),
                             ("_build_csv", {"side_effect": build}),
                             ("_formal_fundamentals", {"return_value": ("fund", {})}),
                             ("_llm_audit", {}), ("_archive_report", {"return_value": None}),
                             ("_kickoff_order", {"return_value": None}),
                             ("_heavy_route_group", {"return_value": "cpa_gpt"}),
                             ("_uses_network_warmup", {"return_value": True})):
                st.enter_context(patch.object(tgbot, name, **kw))
            st.enter_context(patch.object(analyzer, "available", return_value=True))
            for fid in range(1, 7):
                self.assertEqual(tgbot._submit_analysis(
                    1, "全模型精算", tgbot._run_multi_sop, fid=fid,
                    extra_instruction="").status, "accepted")
            # 普通精算来自另一个 chat（每个 chat 最多登记 6 个非复盘任务）
            self.assertEqual(tgbot._submit_analysis(
                2, "精算", tgbot._run_sop, fid=7, effort="high",
                extra_instruction="").status, "accepted")
            deadline = _time.monotonic() + 60
            while tgbot._analysis_tasks and _time.monotonic() < deadline:
                _time.sleep(0.05)
            self.assertFalse(tgbot._analysis_tasks)
            for group, gate in llm_client._group_slots.items():
                self.assertEqual(gate.available(), gate.capacity, group)
        modules = [p for p in posts if p[1] == "module"]
        self.assertEqual(len(modules), 54)
        by_group = {g: sum(1 for p in modules if p[0] == g) for g in ("cpa_gpt", "op_gemini",
                                                                      "op_claude")}
        self.assertEqual(by_group, {"cpa_gpt": 24, "op_gemini": 18, "op_claude": 12})
        self.assertLessEqual(peak.get("cpa_gpt", 0), 3)
        self.assertLessEqual(peak.get("op_gemini", 0), 2)
        self.assertLessEqual(peak.get("op_claude", 0), 2)
        self.assertEqual(run_peak[0], 2)
        # 固定键只出现在普通精算请求里
        self.assertEqual([p for p in posts if p[2]], [("cpa_gpt", "other", True)])
        self.assertEqual(sum("全模型精算报告" in text for text in sent), 6)


if __name__ == "__main__":
    unittest.main()

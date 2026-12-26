"""重档并发上限、缓存预热错峰与复盘串行队列的测试（不发网络请求）。"""

import os
import sys
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APIFOOTBALL_KEY", "offline-test-key")

try:
    import dotenv  # noqa: F401
except ModuleNotFoundError:
    dotenv_stub = types.ModuleType("dotenv")
    dotenv_stub.load_dotenv = lambda *args, **kwargs: None
    sys.modules["dotenv"] = dotenv_stub

try:
    import requests  # noqa: F401
except ModuleNotFoundError:
    requests_stub = types.ModuleType("requests")
    requests_stub.exceptions = types.SimpleNamespace(
        Timeout=TimeoutError, RequestException=Exception)
    requests_stub.post = lambda *args, **kwargs: None
    sys.modules["requests"] = requests_stub

from offline_support import prepare_publish_stubs  # noqa: E402

prepare_publish_stubs()

from bot import analyzer, config, llm_client, multi_analyzer, tgbot  # noqa: E402

EP = {"key": "k", "base_url": "https://cpa.example/v1", "label": "CPA-GPT",
      "route_group": "cpa_gpt"}


class GroupLimitTests(unittest.TestCase):
    def setUp(self):
        patches = [
            patch.object(llm_client, "_group_slots", {}),
            patch.dict(config.LLM_GROUP_MAX_CONCURRENT, {"cpa_gpt": 1}),
            patch.object(llm_client, "_QUEUE_POLL_SECONDS", 0.01),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_limit_falls_back_to_keys_times_per_key(self):
        endpoints = [dict(EP, route_group="ik_grok", label=f"g{i}") for i in range(3)]
        with patch.object(llm_client, "_ENDPOINTS", endpoints):
            self.assertEqual(llm_client.group_concurrency_limit("ik_grok"),
                             3 * config.LLM_GROUP_CONCURRENT_PER_KEY)
        self.assertEqual(llm_client.group_concurrency_limit("cpa_gpt"), 1)

    def test_second_stream_queues_until_first_releases(self):
        gate = threading.Event()

        def fake_stream(ep, payload, first_byte_to, idle_to, max_retries=0, ctl=None):
            gate.wait(2)
            yield ("done", "ok")

        with patch.object(llm_client, "_stream_one", fake_stream):
            first = llm_client._limited_stream(True, EP, {}, 1, 1)
            holder = threading.Thread(target=lambda: list(first))
            holder.start()
            time.sleep(0.05)
            second = llm_client._limited_stream(True, EP, {}, 1, 1)
            self.assertEqual(next(second)[0], "queued")
            gate.set()
            holder.join(2)
            events = [event for event in second if event[0] != "queued"]
        self.assertEqual(events, [("done", "ok")])

    def test_abandoned_stream_returns_its_slot(self):
        def fake_stream(ep, payload, first_byte_to, idle_to, max_retries=0, ctl=None):
            yield ("delta", "a")
            yield ("done", "a")

        with patch.object(llm_client, "_stream_one", fake_stream):
            stream = llm_client._limited_stream(True, EP, {}, 1, 1)
            self.assertEqual(next(stream), ("delta", "a"))
            stream.close()                      # 用户点了停止，消费方提前退出
            self.assertEqual(list(llm_client._limited_stream(True, EP, {}, 1, 1))[-1],
                             ("done", "a"))

    def test_unlimited_calls_never_queue(self):
        slot = llm_client._group_slot("cpa_gpt")
        slot.acquire()                          # 重档名额已被占满
        try:
            with patch.object(llm_client, "_stream_one",
                              lambda *a, **k: iter([("done", "live")])), \
                    patch.object(llm_client, "_do_chat",
                                 return_value=("live", True, "", False, False, False)):
                self.assertEqual(list(llm_client._limited_stream(False, EP, {}, 1, 1)),
                                 [("done", "live")])
                self.assertEqual(llm_client._limited_chat(False, EP, {}, 1, 0)[0], "live")
        finally:
            slot.release()

    def test_light_models_are_exempt(self):
        self.assertTrue(config.llm_model_is_light("gpt-6-luna"))
        self.assertFalse(config.llm_model_is_light("gpt-6-astra-cpa"))


class StaggerTests(unittest.TestCase):
    """提交时错峰（旧路径）：非目标组/模型保留原行为；CPA GPT 已验证模型改在发包层错峰。"""

    def setUp(self):
        patches = [
            patch.object(tgbot, "_warmup_leader_at", {}),
            patch.object(tgbot, "_analysis_tasks", {}),
            patch.object(config, "LLM_CACHE_WARMUP_SECONDS", 25),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_cpa_batch_waits_once_for_cache_warmup(self):
        # 非目标模型（如 CPA 上的其他 GPT 模型）仍按旧路径：领头立即发，其余等 25 秒
        self.assertEqual(tgbot._stagger_delay("cpa_gpt", "精算", 0), 0)
        for running in (1, 2, 5):
            delay = tgbot._stagger_delay("cpa_gpt", "精算", running)
            self.assertTrue(24 < delay <= 25, delay)

    def test_network_warmup_target_has_no_submit_wait(self):
        # 目标路径（CPA GPT 已验证模型）由发包层按实际发出时刻错峰，提交时不再叠加等待
        for running in (0, 1, 5):
            self.assertEqual(tgbot._stagger_delay(
                "cpa_gpt", "精算", running, network_warmup=True), 0)
        self.assertEqual(tgbot._warmup_leader_at, {})

    def test_uses_network_warmup_follows_current_heavy_model(self):
        with patch.object(tgbot, "_is_admin", return_value=True):
            with patch.object(llm_client, "get_tier_model", return_value="gpt-6.3-astra-cpa"):
                self.assertTrue(tgbot._uses_network_warmup(1))
            for model in ("gpt-6.2-astra-cpa", "gpt-6.3-astra-op", "gemini-4-carbon-op"):
                with patch.object(llm_client, "get_tier_model", return_value=model):
                    self.assertFalse(tgbot._uses_network_warmup(1), model)

    def test_cpa_followers_after_warmup_start_at_once(self):
        tgbot._warmup_leader_at["cpa_gpt"] = time.monotonic() - 60
        self.assertEqual(tgbot._stagger_delay("cpa_gpt", "精算", 1), 0)

    def test_openrouter_groups_also_wait_for_cache_warmup(self):
        for group in ("op_gpt", "op_gemini", "op_claude", "op_grok"):
            with self.subTest(group=group):
                tgbot._warmup_leader_at.clear()
                self.assertEqual(tgbot._stagger_delay(group, "精算", 0), 0)
                delay = tgbot._stagger_delay(group, "精算", 3)
                self.assertTrue(24 < delay <= 25, delay)
        self.assertFalse(config.llm_group_uses_cache_warmup("ik_claude"))
        self.assertFalse(config.llm_group_uses_cache_warmup(""))

    def test_warmup_can_be_disabled(self):
        with patch.object(config, "LLM_CACHE_WARMUP_SECONDS", 0):
            self.assertEqual(tgbot._stagger_delay("cpa_gpt", "精算", 0), 0)
            self.assertEqual(tgbot._stagger_delay("cpa_gpt", "精算", 3), 0)

    def test_ik_groups_keep_incremental_stagger(self):
        self.assertEqual(tgbot._stagger_delay("ik_grok", "精算", 0), 0)
        self.assertEqual(tgbot._stagger_delay("ik_grok", "精算", 2), 60)
        self.assertEqual(tgbot._stagger_delay("ik_grok", "精算", 9),
                         tgbot._ANALYSIS_STAGGER_MAX)

    def test_non_analysis_kinds_are_not_staggered(self):
        for kind in ("复盘", "基本面预分析", "全模型精算", "串关"):
            self.assertEqual(tgbot._stagger_delay("ik_grok", kind, 3), 0, kind)
            self.assertEqual(tgbot._stagger_delay("cpa_gpt", kind, 3), 0, kind)


class _TaskRegistryCase(unittest.TestCase):
    """真实分析池 + 任务登记表；只替换 TG 发送与模型组查询。"""

    def setUp(self):
        self.sent = []
        self._ids = iter(range(1000, 100000))
        lock = threading.Lock()

        def fake_send(chat_id, text, reply_markup=None, plain=False):
            with lock:
                mid = next(self._ids)
                self.sent.append((chat_id, mid, text, reply_markup))
            return mid

        patches = [
            patch.object(tgbot, "_analysis_tasks", {}),
            patch.object(tgbot, "_full_waiting", []),
            patch.object(tgbot, "_warmup_leader_at", {}),
            patch.object(tgbot, "_REVIEW_YIELD_POLL_SECONDS", 0.01),
            patch.object(tgbot, "send", side_effect=fake_send),
            patch.object(tgbot, "edit_text", return_value=True),
            patch.object(tgbot, "edit_markup"),
            patch.object(tgbot, "_heavy_route_group", return_value="cpa_gpt"),
            patch.object(tgbot, "_uses_network_warmup", return_value=True),
            patch.object(tgbot, "_kickoff_order", return_value=None),
            patch.object(config, "LLM_CACHE_WARMUP_SECONDS", 0),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _wait_idle(self):
        deadline = time.monotonic() + 3
        while tgbot._analysis_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(tgbot._analysis_tasks)


class ReviewQueueTests(_TaskRegistryCase):
    def test_reviews_run_one_at_a_time(self):
        active, peak, lock = [0], [0], threading.Lock()

        def review(chat_id, task_id, cancel, **params):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            with lock:
                active[0] -= 1

        for fid in range(3):
            self.assertEqual(tgbot._submit_analysis(1, "复盘", review, fid=fid).status,
                             "accepted")
        self._wait_idle()
        self.assertEqual(peak[0], 1)

    def test_reviews_do_not_use_analysis_quota(self):
        release = threading.Event()
        for fid in range(tgbot._ANALYSIS_MAX_PER_CHAT + 2):
            self.assertEqual(tgbot._submit_analysis(
                1, "复盘", lambda chat_id, task_id, cancel, **kw: release.wait(2),
                fid=fid).status, "accepted")
        self.assertEqual(tgbot._submit_analysis(
            1, "精算", lambda chat_id, task_id, cancel, **kw: None, fid=1).status, "accepted")
        release.set()
        self._wait_idle()

    def test_review_waits_while_an_analysis_is_running(self):
        order, release = [], threading.Event()

        def analysis(chat_id, task_id, cancel, **kw):
            release.wait(2)
            order.append("精算")

        self.assertEqual(tgbot._submit_analysis(1, "精算", analysis, fid=1).status, "accepted")
        self.assertEqual(tgbot._submit_analysis(
            1, "复盘", lambda chat_id, task_id, cancel, **kw: order.append("复盘"),
            fid=1).status, "accepted")
        time.sleep(0.1)
        self.assertEqual(order, [])
        release.set()
        self._wait_idle()
        self.assertEqual(order, ["精算", "复盘"])

    def test_queued_review_can_be_cancelled(self):
        ran, release = [], threading.Event()
        self.assertEqual(tgbot._submit_analysis(
            1, "复盘", lambda chat_id, task_id, cancel, **kw: release.wait(2),
            fid=1).status, "accepted")
        queued = tgbot._submit_analysis(
            1, "复盘", lambda chat_id, task_id, cancel, **kw: ran.append(1), fid=2)
        self.assertEqual(tgbot._analysis_cancel(queued.task_id), "复盘")
        self.assertNotIn(queued.task_id, tgbot._analysis_tasks)   # 未开跑：立即移除登记
        release.set()
        self._wait_idle()
        self.assertEqual(ran, [])


class SubmitIdentityTests(_TaskRegistryCase):
    """WP1：查重复 → 查上限 → 登记；受理即有带 stopan 的消息；按 task_id 停止。"""

    def test_seven_identical_clicks_run_once(self):
        calls, release = [], threading.Event()

        def run(chat_id, task_id, cancel, **params):
            calls.append(params)
            release.wait(2)

        results = [tgbot._submit_analysis(1, "精算", run, fid=101, effort="high",
                                          extra_instruction="")
                   for _ in range(7)]
        self.assertEqual([r.status for r in results], ["accepted"] + ["duplicate"] * 6)
        self.assertEqual({r.task_id for r in results}, {results[0].task_id})
        self.assertEqual(len(tgbot._analysis_tasks), 1)
        # 只有受理那一次发了带停止键的消息
        stop_msgs = [m for m in self.sent
                     if m[3] and "stopan:" in str(m[3])]
        self.assertEqual(len(stop_msgs), 1)
        self.assertIn(f"stopan:{results[0].task_id}", str(stop_msgs[0][3]))
        self.assertIn("fixture 101", stop_msgs[0][2])
        release.set()
        self._wait_idle()
        self.assertEqual(len(calls), 1)

    def test_focus_is_normalised_but_different_focus_runs_in_parallel(self):
        release = threading.Event()
        run = lambda chat_id, task_id, cancel, **kw: release.wait(2)  # noqa: E731
        a = tgbot._submit_analysis(1, "精算", run, fid=5, effort="high",
                                   extra_instruction="[[focus:conservative]] 保守")
        b = tgbot._submit_analysis(1, "精算", run, fid=5, effort="high",
                                   extra_instruction="保守")       # 同一语义：重复
        c = tgbot._submit_analysis(1, "精算", run, fid=5, effort="high",
                                   extra_instruction="[[focus:ou]]")
        d = tgbot._submit_analysis(1, "精算", run, fid=5, effort="low",
                                   extra_instruction="[[focus:ou]]")
        self.assertEqual([x.status for x in (a, b, c, d)],
                         ["accepted", "duplicate", "accepted", "accepted"])
        release.set()
        self._wait_idle()

    def test_six_different_tasks_fit_and_seventh_is_full(self):
        release = threading.Event()
        run = lambda chat_id, task_id, cancel, **kw: release.wait(2)  # noqa: E731
        results = [tgbot._submit_analysis(1, "精算", run, fid=fid, effort="high")
                   for fid in range(tgbot._ANALYSIS_MAX_PER_CHAT + 1)]
        self.assertEqual([r.status for r in results],
                         ["accepted"] * tgbot._ANALYSIS_MAX_PER_CHAT + ["full"])
        self.assertIsNone(results[-1].task_id)
        # 满额与重复的提示分开
        self.assertIn("上限", tgbot._submit_reply(results[-1], "", "精算"))
        self.assertIn("相同任务", tgbot._submit_reply(
            tgbot.SubmitResult("duplicate", "x", "running"), "", "精算"))
        # 其他 chat 不受影响
        self.assertEqual(tgbot._submit_analysis(2, "精算", run, fid=0).status, "accepted")
        release.set()
        self._wait_idle()

    def test_result_cannot_be_used_as_truth_value(self):
        result = tgbot.SubmitResult("duplicate", "x", "running")
        with self.assertRaises(TypeError):
            bool(result)

    def test_stopping_one_task_leaves_the_other_and_allows_resubmit(self):
        started = {1: threading.Event(), 2: threading.Event()}
        finished = []

        def run(chat_id, task_id, cancel, fid, **kw):
            started[fid].set()
            cancel.wait(2)
            finished.append((fid, cancel.is_set()))

        a = tgbot._submit_analysis(1, "精算", run, fid=1, effort="high")
        b = tgbot._submit_analysis(1, "精算", run, fid=2, effort="high")
        self.assertTrue(started[1].wait(2) and started[2].wait(2))
        self.assertIsNone(tgbot._analysis_cancel(a.task_id, chat_id=999))   # 不是本 chat
        self.assertEqual(tgbot._analysis_cancel(a.task_id, chat_id=1), "精算")
        # 停止中仍占名额，但不挡同参重新提交
        again = tgbot._submit_analysis(1, "精算", run, fid=1, effort="high")
        self.assertEqual(again.status, "accepted")
        self.assertNotEqual(again.task_id, a.task_id)
        deadline = time.monotonic() + 2
        while a.task_id in tgbot._analysis_tasks and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertNotIn(a.task_id, tgbot._analysis_tasks)
        self.assertIn(b.task_id, tgbot._analysis_tasks)
        self.assertEqual(finished, [(1, True)])
        tgbot._analysis_cancel(b.task_id)
        tgbot._analysis_cancel(again.task_id)
        self._wait_idle()

    def test_delivery_phase_cannot_be_stopped(self):
        entered, release = threading.Event(), threading.Event()

        def run(chat_id, task_id, cancel, **kw):
            self.assertTrue(tgbot._task_begin_delivery(task_id, cancel))
            entered.set()
            release.wait(2)

        a = tgbot._submit_analysis(1, "精算", run, fid=1)
        self.assertTrue(entered.wait(2))
        self.assertEqual(tgbot._task_state(a.task_id), "delivering")
        tgbot._analysis_cancel(a.task_id)
        self.assertFalse(tgbot._analysis_tasks[a.task_id]["cancel"].is_set())
        release.set()
        self._wait_idle()

    def test_exception_cleans_registration_and_tells_user(self):
        def boom(chat_id, task_id, cancel, **kw):
            raise RuntimeError("x")

        a = tgbot._submit_analysis(1, "精算", boom, fid=1)
        self._wait_idle()
        self.assertNotIn(a.task_id, tgbot._analysis_tasks)
        texts = [c.args[2] for c in tgbot.edit_text.call_args_list]
        self.assertTrue(any("异常中止" in t for t in texts))

    def test_stop_callback_checks_owner_and_reports_cancelled_queue(self):
        release = threading.Event()
        holder = tgbot._submit_analysis(
            1, "复盘", lambda chat_id, task_id, cancel, **kw: release.wait(2), fid=1)
        queued = tgbot._submit_analysis(
            1, "复盘", lambda chat_id, task_id, cancel, **kw: None, fid=2)
        with patch.object(tgbot, "_authorized", return_value=True), \
                patch.object(tgbot, "answer_callback") as answer:
            tgbot.handle_callback({"id": "cb", "data": f"stopan:{queued.task_id}",
                                   "message": {"chat": {"id": 2}, "message_id": 5}})
            answer.assert_called_with("cb", "该任务已结束或不存在")
            tgbot.handle_callback({"id": "cb", "data": f"stopan:{queued.task_id}",
                                   "message": {"chat": {"id": 1}, "message_id": 5}})
            answer.assert_called_with("cb", "已取消复盘（尚未开始）")
        self.assertNotIn(queued.task_id, tgbot._analysis_tasks)
        self.assertIn(holder.task_id, tgbot._analysis_tasks)
        release.set()
        self._wait_idle()


class QuotaAtomicTests(unittest.TestCase):
    """WP2：同一临时 SQLite 文件、每线程新建连接、同时放行，额度只能恰好用满。"""

    def setUp(self):
        import tempfile
        from bot import db
        self.db = db
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "quota.db")
        db.init_db(self.path)

    def _conn(self):
        return self.db.get_conn(self.path)

    def _set(self, table, used, chat=7, day="2026-12-21"):
        conn = self._conn()
        try:
            if table == "explore_usage":
                conn.execute("INSERT INTO explore_usage (day, used) VALUES (?,?)", (day, used))
            else:
                conn.execute(f"INSERT INTO {table} (chat_id, day, used) VALUES (?,?,?)",
                             (chat, day, used))
            conn.commit()
        finally:
            conn.close()

    def _used(self, table, chat=7, day="2026-12-21"):
        conn = self._conn()
        try:
            if table == "explore_usage":
                return self.db.get_explore_used(conn, day)
            row = conn.execute(f"SELECT used FROM {table} WHERE chat_id=? AND day=?",
                               (chat, day)).fetchone()
            return row[0] if row else 0
        finally:
            conn.close()

    def _race(self, fns):
        barrier = threading.Barrier(len(fns))
        results = [None] * len(fns)

        def worker(i, fn):
            barrier.wait(2)
            results[i] = fn()

        threads = [threading.Thread(target=worker, args=(i, fn)) for i, fn in enumerate(fns)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        return results

    def _reserve_now(self, **kw):
        conn = self._conn()
        try:
            return self.db.reserve_usage(conn, 7, "2026-12-21", **kw)
        finally:
            conn.close()

    def _reserve(self, **kw):
        def run():
            conn = self._conn()
            try:
                return self.db.reserve_usage(conn, 7, "2026-12-21", **kw)[0]
            finally:
                conn.close()
        return run

    def _explore(self, limit=5):
        def run():
            conn = self._conn()
            try:
                return self.db.reserve_explore(conn, "2026-12-21", limit)
            finally:
                conn.close()
        return run

    def test_last_visitor_quota_is_taken_once(self):
        self._set("analyze_usage", 9)
        results = self._race([self._reserve(analyze_need=1, analyze_limit=10)] * 6)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(self._used("analyze_usage"), 10)

    def test_last_explore_slot_is_taken_once(self):
        self._set("explore_usage", 4)
        results = self._race([self._explore()] * 4)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(self._used("explore_usage"), 5)

    def test_unlimited_explore_keeps_counting(self):
        self.assertTrue(self._explore(limit=0)())
        self.assertTrue(self._explore(limit=0)())
        self.assertEqual(self._used("explore_usage"), 2)

    def test_parlay_needs_both_buckets_or_writes_nothing(self):
        self._set("analyze_usage", 8)           # 只剩 2 次精算
        ok, left = self._reserve_now(analyze_need=3, analyze_limit=10,
                                     parlay_need=1, parlay_limit=2)
        self.assertFalse(ok)
        self.assertEqual(left, {"analyze": 2, "parlay": 2})
        self.assertEqual((self._used("analyze_usage"), self._used("parlay_usage")), (8, 0))

    def test_single_and_parlay_compete_for_three_left(self):
        self._set("analyze_usage", 7)           # 剩 3 次
        results = self._race([
            self._reserve(analyze_need=1, analyze_limit=10),
            self._reserve(analyze_need=3, analyze_limit=10, parlay_need=1, parlay_limit=2)])
        self.assertEqual(results.count(True), 1)
        used = self._used("analyze_usage")
        self.assertEqual(used, 8 if results[0] else 10)
        self.assertEqual(self._used("parlay_usage"), 0 if results[0] else 1)

    def test_second_bucket_failure_rolls_back_first(self):
        conn = self._conn()
        conn.execute("CREATE TRIGGER parlay_boom BEFORE INSERT ON parlay_usage "
                     "BEGIN SELECT RAISE(ABORT, 'boom'); END;")
        conn.commit()
        conn.close()
        import sqlite3
        conn = self._conn()
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                self.db.reserve_usage(conn, 7, "2026-12-21", analyze_need=3, analyze_limit=10,
                                      parlay_need=1, parlay_limit=2)
        finally:
            conn.close()
        self.assertEqual((self._used("analyze_usage"), self._used("parlay_usage")), (0, 0))

    def test_unlimited_or_zero_need_buckets_are_skipped(self):
        self.assertEqual(self._reserve_now(analyze_need=1, analyze_limit=0), (True, {}))
        ok, left = self._reserve_now(analyze_need=3, analyze_limit=0,
                                     parlay_need=1, parlay_limit=2)
        self.assertEqual((ok, left), (True, {"parlay": 1}))
        self.assertEqual(self._used("analyze_usage"), 0)

    def test_tgbot_reserve_exempts_admin_and_fails_closed_on_db_error(self):
        with patch.object(tgbot, "_is_admin", return_value=True), \
                patch.object(tgbot.db, "get_conn", side_effect=AssertionError("no db")):
            self.assertEqual(tgbot._reserve_quota(7, analyze=3, parlay=1), (True, {}))
        with patch.object(tgbot, "_is_admin", return_value=False), \
                patch.object(tgbot.db, "get_conn", side_effect=OSError("down")):
            ok, left = tgbot._reserve_quota(7, analyze=1)
        self.assertFalse(ok)
        self.assertIn("error", left)

    def test_finalize_race_gives_one_explore_and_one_rule_pass(self):
        """4/5 时两场同时定稿：只有一场出探索注，另一场按原规则无探索重选，正文与记录一致。"""
        from bot import typesafe_decisions as ts
        self._set("explore_usage", 4, day=analyzer._cst_day())
        explore, passed = Mock(tier="explore", name="explore"), Mock(tier="pass", name="pass")
        selects, logged = [], []
        barrier = threading.Barrier(2)
        real_budget = analyzer._explore_budget_left

        def budget():
            ok = real_budget()
            barrier.wait(2)                 # 两场都先读到「还剩 1 次」
            return ok

        def select(report, *a, explore_allowed=True, use_jev=True, **kw):
            selects.append((explore_allowed, use_jev))
            return explore if explore_allowed else passed

        real_conn = self.db.get_conn
        with patch.object(config, "TYPESAFE_DECISION_MODE", "active"), \
                patch.object(config, "EXPLORE_MODE", "on"), \
                patch.object(config, "EXPLORE_DAILY_MAX", 5), \
                patch.object(self.db, "get_conn", side_effect=lambda *a, **k: real_conn(self.path)), \
                patch.object(analyzer, "_explore_budget_left", side_effect=budget), \
                patch.object(ts, "select_decision", side_effect=select), \
                patch.object(ts, "log_selection", side_effect=lambda r, sel: logged.append(sel)), \
                patch.object(ts, "apply_selection", side_effect=lambda r, sel: sel.tier):
            results = self._race([lambda: analyzer.finalize_decision("r", "H", "A", "L")] * 2)
        self.assertEqual(sorted(results), ["explore", "pass"])
        self.assertEqual(self._used("explore_usage", day=analyzer._cst_day()), 5)
        self.assertIn((False, False), selects)          # 无探索、不调 Jev 的原规则重选
        self.assertEqual(sorted(s.tier for s in logged), ["explore", "pass"])


CPA = {"key": "k-cpa", "base_url": "https://cpa.example/v1", "label": "CPA-GPT",
       "route_group": "cpa_gpt"}
OPG = {"key": "k-opg", "base_url": "https://op.example/v1", "label": "OP-Gemini",
       "route_group": "op_gemini"}
OPGPT = {"key": "k-opgpt", "base_url": "https://op.example/v1", "label": "OP-GPT",
         "route_group": "op_gpt"}


class _Breaker:
    state = "CLOSED"

    def __init__(self):
        self.records = []

    def allow(self):
        return True

    def record(self, ok):
        self.records.append(ok)


class _FakeResponse:
    """最后一层网络替身：流式返回一段正文与匹配的 usage。gate 可让正文先阻塞。"""

    def __init__(self, text, usage=None, status=200, gate=None, lines=None):
        self.status_code = status
        self.text = "" if status == 200 else "upstream"
        self.encoding = ""
        self._body = text
        self._usage = usage
        self._gate = gate
        self._lines = lines
        self.closed = False

    def iter_lines(self, decode_unicode=False):
        import json as _json
        if self._lines is not None:
            yield from self._lines()
        if self._gate is not None:
            self._gate.wait(5)
        yield "data: " + _json.dumps({"choices": [{"delta": {"content": self._body}}]})
        yield "data: " + _json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}],
                                      "usage": self._usage})
        yield "data: [DONE]"

    def close(self):
        self.closed = True


class _LlmEnv(unittest.TestCase):
    """真实 stream_chat → _limited_stream → _stream_one，只替换 requests.post 与端点表。"""

    WARMUP = 0.25

    def setUp(self):
        self.posts = []
        self.post_lock = threading.Lock()
        self.respond = lambda payload, ep: _FakeResponse("报告正文", {
            "prompt_tokens": 1000, "completion_tokens": 10,
            "prompt_tokens_details": {"cached_tokens": 0}})
        self.breakers = [_Breaker(), _Breaker(), _Breaker()]
        runtime = {"model_heavy": "gpt-6.3-astra-cpa", "fallback_heavy": "gemini-4-carbon-op",
                   "model_heavy_visitor": "gpt-6.3-astra-cpa",
                   "fallback_heavy_visitor": "gemini-4-carbon-op"}

        def fake_post(url, json=None, headers=None, stream=False, timeout=None):
            ep = next(e for e in (CPA, OPG, OPGPT)
                      if headers["Authorization"] == f"Bearer {e['key']}")
            with self.post_lock:
                self.posts.append({"at": time.monotonic(), "json": json, "group": ep["route_group"],
                                   "timeout": timeout})
            return self.respond(json, ep)

        patches = [
            patch.object(llm_client, "_ENDPOINTS", [CPA, OPG, OPGPT]),
            patch.object(llm_client, "_breakers", self.breakers),
            patch.object(llm_client, "_group_slots", {}),
            patch.object(llm_client, "_warmup_batches", {}),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"] for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(llm_client, "_QUEUE_POLL_SECONDS", 0.02),
            patch.object(llm_client, "_STOP_POLL_SECONDS", 0.02),
            patch.dict(config.LLM_GROUP_MAX_CONCURRENT, {"cpa_gpt": 3}),
            patch.object(config, "LLM_CACHE_WARMUP_SECONDS", 25),
            patch.object(config, "LLM_CPA_GPT_WARMUP_SECONDS", self.WARMUP),
            patch.object(llm_client.requests, "post", side_effect=fake_post),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def _run(self, system="规则全文", user="比赛 A", purpose="prematch", **kw):
        return list(llm_client.stream_chat(system, user, effort="high", tier="heavy",
                                           purpose=purpose, **kw))

    def _threads(self, fns):
        out = [None] * len(fns)

        def wrap(i, fn):
            out[i] = fn()

        threads = [threading.Thread(target=wrap, args=(i, fn)) for i, fn in enumerate(fns)]
        for t in threads:
            t.start()
        return threads, out

    def _join(self, threads):
        for t in threads:
            t.join(10)
            self.assertFalse(t.is_alive())


class CacheKeyPayloadTests(_LlmEnv):
    WARMUP = 0      # 只看请求体；不等待也照样带键

    def test_same_system_gives_same_key_and_independent_users(self):
        baseline = llm_client._payload("gpt-6.3-astra-cpa", "规则全文", "比赛 A", 1000,
                                       "high", True, "cpa_gpt")
        for user in ("比赛 A", "比赛 B｜队名不同｜CSV 不同", "比赛 C\n本场侧重任务：大小球"):
            self.assertEqual(self._run(user=user)[-1][0], "done")
        bodies = [post["json"] for post in self.posts]
        keys = {b["prompt_cache_key"] for b in bodies}
        self.assertEqual(len(keys), 1)
        self.assertTrue(next(iter(keys)).startswith("odds-sop-v1-"))
        self.assertEqual(len(next(iter(keys))), len("odds-sop-v1-") + 32)
        self.assertEqual([b["messages"][1]["content"] for b in bodies],
                         ["比赛 A", "比赛 B｜队名不同｜CSV 不同", "比赛 C\n本场侧重任务：大小球"])
        # 除新字段外与原请求体逐字相同（模型、system、effort、预算、流式用量观测）
        first = dict(bodies[0])
        first.pop("prompt_cache_key")
        self.assertEqual({k: v for k, v in first.items() if k != "max_tokens"},
                         {k: v for k, v in baseline.items() if k != "max_tokens"})
        self.assertNotIn("prompt_cache_key", str(first["messages"]))
        self.assertEqual(bodies[0]["model"], "gpt-6.3-astra")

    def test_key_changes_with_system_and_never_leaks_to_other_routes(self):
        self._run(system="规则全文")
        self._run(system="规则全文。")             # 规则改一个字：换键
        self._run(purpose="")                      # 非普通赛前用途（复盘盲推等）：不带键
        with patch.dict(llm_client._runtime_models, {"model_heavy": "gpt-6.3-astra-op"}):
            self._run()                            # 同模型换到 OP 组：本轮范围外，不带键
        keys = [post["json"].get("prompt_cache_key") for post in self.posts]
        self.assertTrue(keys[0] and keys[1] and keys[0] != keys[1])
        self.assertEqual(keys[2:], [None, None])
        self.assertEqual(self.posts[3]["group"], "op_gpt")

    def test_explicit_model_routes_never_carry_the_key(self):
        list(llm_client.stream_chat_model("规则全文", "专家", "gpt-6.3-astra-cpa", effort="high"))
        self.assertEqual(llm_client.collect_model("规则全文", "合稿", "gpt-6.3-astra-cpa"),
                         "报告正文")
        self.assertTrue(all("prompt_cache_key" not in post["json"] for post in self.posts))

    def test_real_failure_falls_back_without_key_or_second_wait(self):
        def respond(payload, ep):
            if ep["route_group"] == "cpa_gpt":
                return _FakeResponse("", status=400)
            return _FakeResponse("回退正文")
        self.respond = respond
        events = self._run()
        self.assertEqual(events[-1], ("done", "回退正文"))
        cpa = [p for p in self.posts if p["group"] == "cpa_gpt"]
        fallback = [p for p in self.posts if p["group"] == "op_gemini"]
        self.assertTrue(cpa and all("prompt_cache_key" in p["json"] for p in cpa))
        self.assertEqual(len(fallback), 1)
        self.assertNotIn("prompt_cache_key", fallback[0]["json"])
        self.assertEqual(llm_client._warmup_batches, {})   # 零等待：不进错峰闸门

    def test_full_slots_queue_instead_of_falling_back(self):
        slot = llm_client._group_slot("cpa_gpt")
        for _ in range(3):
            slot.acquire()
        threads, out = self._threads([lambda: self._run()])
        time.sleep(0.1)
        self.assertEqual(self.posts, [])           # GPT 满额只排队，不回退到别的组
        slot.release()
        self._join(threads)
        for _ in range(2):
            slot.release()
        self.assertEqual([p["group"] for p in self.posts], ["cpa_gpt"])
        self.assertEqual(out[0][-1][0], "done")


class NetworkWarmupTests(_LlmEnv):
    def test_decision_follows_actual_send_time(self):
        """A 第 40 秒实际发出：B、C 第 46 秒才进名额竞争；第 44 秒到达的只再等 2 秒。"""
        batch = {"leader": "A", "t0": 40.0, "active": set(), "idle_since": None}
        self.assertEqual(llm_client._warmup_decide_locked(batch, "B", 6, 40.0), 6)
        self.assertEqual(llm_client._warmup_decide_locked(batch, "D", 6, 44.0), 2)
        self.assertEqual(llm_client._warmup_decide_locked(batch, "B", 6, 46.0), 0)
        self.assertEqual(llm_client._warmup_decide_locked(batch, "E", 6, 400.0), 0)
        cold = {"leader": None, "t0": None, "active": set(), "idle_since": None}
        self.assertEqual(llm_client._warmup_decide_locked(cold, "A", 6, 1.0), 0)
        self.assertEqual(cold["leader"], "A")
        self.assertIsNone(llm_client._warmup_decide_locked(cold, "B", 6, 1.0))

    def test_followers_wait_from_leader_send_not_from_arrival(self):
        slot = llm_client._group_slot("cpa_gpt")
        for _ in range(3):
            slot.acquire()                          # 名额被别的场次占满：领头也要排队
        threads, out = self._threads([lambda: self._run(user=f"比赛 {i}") for i in range(3)])
        time.sleep(0.15)
        self.assertEqual(self.posts, [])
        self.assertEqual(slot.waiting(), 1)          # 只有领头在竞争名额，跟随者不占队
        freed = time.monotonic()
        for _ in range(3):
            slot.release()
        self._join(threads)
        times = sorted(p["at"] for p in self.posts)
        self.assertEqual(len(times), 3)
        self.assertGreater(times[0], freed - 0.01)
        self.assertGreaterEqual(times[1] - times[0], self.WARMUP - 0.03)   # 从实际发出起算
        self.assertLess(times[2] - times[1], self.WARMUP / 2)              # 到点一起进竞争
        self.assertTrue(all(events[-1][0] == "done" for events in out))

    def test_late_arrival_only_waits_the_rest(self):
        self._run(user="领头")
        t0 = self.posts[0]["at"]
        time.sleep(self.WARMUP * 0.6)
        self._run(user="稍后到达")
        waited = self.posts[1]["at"] - t0
        self.assertGreaterEqual(waited, self.WARMUP - 0.03)
        self.assertLess(waited, self.WARMUP * 0.6 + self.WARMUP * 0.6)
        start = time.monotonic()
        self._run(user="已过错峰点")
        self.assertLess(self.posts[2]["at"] - start, self.WARMUP / 2)

    def test_disabled_by_old_master_switch_but_key_still_sent(self):
        with patch.object(config, "LLM_CACHE_WARMUP_SECONDS", 0):
            threads, _ = self._threads([lambda: self._run(user=f"m{i}") for i in range(3)])
            self._join(threads)
        times = sorted(p["at"] for p in self.posts)
        self.assertLess(times[-1] - times[0], self.WARMUP / 2)
        self.assertTrue(all("prompt_cache_key" in p["json"] for p in self.posts))

    def test_leader_cancel_before_send_hands_over_to_one_follower(self):
        slot = llm_client._group_slot("cpa_gpt")
        for _ in range(3):
            slot.acquire()
        cancel_a = threading.Event()
        threads, out = self._threads([lambda: self._run(user="A", cancel=cancel_a)])
        time.sleep(0.08)                              # A 已是领头、正在排名额
        more, more_out = self._threads([lambda: self._run(user="B"), lambda: self._run(user="C")])
        time.sleep(0.08)
        self.assertEqual(slot.waiting(), 1)
        cancel_a.set()
        self._join(threads)
        self.assertEqual(out[0][-1], ("error", "LLM 请求失败（已取消）"))
        time.sleep(0.1)
        self.assertEqual(slot.waiting(), 1)           # B、C 中只选一位接替领头
        for _ in range(3):
            slot.release()
        self._join(more)
        self.assertEqual(sorted(p["json"]["messages"][1]["content"] for p in self.posts),
                         ["B", "C"])                  # A 没有发出，B、C 各发一次
        self.assertEqual(slot.available(), 3)         # 没有名额泄漏
        batch = next(iter(llm_client._warmup_batches.values()))
        self.assertEqual(batch["active"], set())

    def test_follower_cancel_and_leader_failure_leave_no_waiters(self):
        def respond(payload, ep):
            if payload["messages"][1]["content"] == "A":
                return _FakeResponse("", status=503)
            return _FakeResponse("ok")
        self.respond = respond
        settings = {key: spec["default"] for key, spec in config.LLM_SETTING_SPECS.items()}
        settings["max_retries"] = 0
        cancel_c = threading.Event()
        with patch.object(llm_client, "get_settings", return_value=settings):
            threads, out = self._threads([lambda: self._run(user="A"),
                                          lambda: self._run(user="B"),
                                          lambda: self._run(user="C", cancel=cancel_c)])
            time.sleep(0.05)
            cancel_c.set()
            self._join(threads)
        c_posts = [p for p in self.posts if p["json"]["messages"][1]["content"] == "C"]
        self.assertEqual(c_posts, [])
        b_posts = [p for p in self.posts if p["json"]["messages"][1]["content"] == "B"]
        self.assertEqual(len(b_posts), 1)             # 无重复发送
        self.assertEqual(llm_client._group_slot("cpa_gpt").available(), 3)
        self.assertEqual(llm_client._group_slot("cpa_gpt").waiting(), 0)

    def test_fastest_finisher_is_replaced_immediately_without_new_wait(self):
        gates = {name: threading.Event() for name in "ABCD"}
        self.respond = lambda payload, ep: _FakeResponse(
            "ok", gate=gates[payload["messages"][1]["content"]])
        threads, _ = self._threads([lambda: self._run(user="A")])
        time.sleep(0.05)
        more, _ = self._threads([lambda: self._run(user="B"), lambda: self._run(user="C")])
        deadline = time.monotonic() + 3
        while len(self.posts) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        d_thread, _ = self._threads([lambda: self._run(user="D")])
        time.sleep(0.1)
        self.assertEqual(len(self.posts), 3)          # D 等名额
        released = time.monotonic()
        gates["B"].set()                              # B 先完成
        while len(self.posts) < 4 and time.monotonic() < deadline:
            time.sleep(0.005)
        d_post = self.posts[3]
        self.assertEqual(d_post["json"]["messages"][1]["content"], "D")
        self.assertLess(d_post["at"] - released, self.WARMUP / 2)   # 立即补位，不再等错峰
        for gate in gates.values():
            gate.set()
        self._join(threads + more + d_thread)


class SlotReleaseTests(_LlmEnv):
    WARMUP = 0

    def test_slot_is_free_before_done_reaches_finalize(self):
        """占满 3 路；A 收到终态后故意阻塞定稿，D 已能开始请求，在途数始终 ≤3。"""
        gates = {name: threading.Event() for name in "ABCD"}
        self.respond = lambda payload, ep: _FakeResponse(
            "ok", gate=gates[payload["messages"][1]["content"]])
        slot = llm_client._group_slot("cpa_gpt")
        finalize_entered, finalize_release = threading.Event(), threading.Event()
        seen_free = []

        def run_a():
            for event in llm_client.stream_chat("规则", "A", tier="heavy", purpose="prematch"):
                if event[0] == "done":
                    # 归还的名额已立刻转给排队的 D：空闲 0、排队 0，在途仍 ≤3
                    seen_free.append((slot.available(), slot.waiting()))
                    finalize_entered.set()
                    finalize_release.wait(5)          # 定稿很慢

        threads, _ = self._threads([run_a, lambda: self._run(user="B"),
                                    lambda: self._run(user="C")])
        deadline = time.monotonic() + 3
        while len(self.posts) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        d_thread, _ = self._threads([lambda: self._run(user="D")])
        time.sleep(0.05)
        self.assertEqual(len(self.posts), 3)
        gates["A"].set()
        self.assertTrue(finalize_entered.wait(3))
        self.assertEqual(seen_free, [(0, 0)])          # 定稿入口时 A 的名额已归还并补给 D
        while len(self.posts) < 4 and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertEqual(self.posts[3]["json"]["messages"][1]["content"], "D")
        self.assertLessEqual(3 - slot.available(), 3)
        for gate in gates.values():
            gate.set()
        finalize_release.set()
        self._join(threads + d_thread)
        self.assertEqual(slot.available(), 3)

    def test_single_request_slot_is_back_when_done_is_seen(self):
        slot = llm_client._group_slot("cpa_gpt")
        seen = []
        for event in llm_client.stream_chat("规则", "A", tier="heavy", purpose="prematch"):
            if event[0] == "done":
                seen.append(slot.available())       # 旧实现此处只剩 2
        self.assertEqual(seen, [3])

    def test_closing_the_generator_returns_slot_and_closes_response(self):
        responses = []

        def respond(payload, ep):
            response = _FakeResponse("ok", gate=threading.Event())
            responses.append(response)
            return response
        self.respond = respond
        stream = llm_client._limited_stream(True, CPA, {"model": "m"}, 60, 90, 0,
                                            llm_client._RequestCtl())
        holder = threading.Thread(target=lambda: next(stream, None))
        holder.start()
        time.sleep(0.05)
        responses[0]._gate.set()
        holder.join(2)
        stream.close()
        self.assertEqual(llm_client._group_slot("cpa_gpt").available(), 3)
        self.assertTrue(responses[0].closed)


class CancelDeadlineTests(_LlmEnv):
    WARMUP = 0

    def test_expired_role_budget_never_sends(self):
        """职责预算 40 毫秒、名额 120 毫秒后才释放：实际 HTTP 调用数必须为 0。"""
        with patch.dict(config.LLM_GROUP_MAX_CONCURRENT, {"cpa_gpt": 1}):
            slot = llm_client._group_slot("cpa_gpt")
            slot.acquire()
            timer = threading.Timer(0.12, slot.release)
            timer.start()
            started = time.monotonic()
            out = llm_client.collect_model("s", "u", "gpt-6.3-astra-cpa",
                                           deadline=time.monotonic() + 0.04)
            elapsed = time.monotonic() - started
            timer.join()
        self.assertEqual(self.posts, [])
        self.assertEqual(out, "LLM 请求失败（超过职责时限）")
        self.assertLess(elapsed, 0.11)
        self.assertEqual(slot.available(), 1)
        self.assertEqual(self.breakers[0].records, [])           # 不计熔断

    def test_cancel_while_queued_never_sends(self):
        slot = llm_client._group_slot("cpa_gpt")
        for _ in range(3):
            slot.acquire()
        cancel = threading.Event()
        threads, out = self._threads([lambda: self._run(cancel=cancel)])
        time.sleep(0.05)
        cancel.set()
        self._join(threads)
        for _ in range(3):
            slot.release()
        self.assertEqual(self.posts, [])
        self.assertEqual(out[0][-1], ("error", "LLM 请求失败（已取消）"))
        self.assertEqual(slot.waiting(), 0)

    def test_cancel_during_backoff_does_not_retry(self):
        cancel = threading.Event()

        def respond(payload, ep):
            threading.Timer(0.05, cancel.set).start()
            return _FakeResponse("", status=503)
        self.respond = respond
        settings = {key: spec["default"] for key, spec in config.LLM_SETTING_SPECS.items()}
        settings["max_retries"] = 3
        with patch.object(llm_client, "get_settings", return_value=settings):
            started = time.monotonic()
            out = self._run(cancel=cancel)
        self.assertLess(time.monotonic() - started, 1.0)       # 没有等满 2 秒退避
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(out[-1], ("error", "LLM 请求失败（已取消）"))
        self.assertEqual(self.breakers[0].records, [])

    def test_cancel_during_reasoning_only_heartbeat(self):
        import json as _json
        cancel = threading.Event()

        def lines():
            for _ in range(200):
                yield "data: " + _json.dumps({"choices": [{"delta": {"reasoning_content": "想"}}]})
                if len(self.posts) and not cancel.is_set():
                    cancel.set()
            yield ": keep-alive"
        self.respond = lambda payload, ep: _FakeResponse("正文", lines=lines)
        out = self._run(cancel=cancel)
        self.assertEqual(out[-1], ("error", "LLM 请求失败（已取消）"))
        self.assertFalse(any(e[0] == "delta" for e in out))
        self.assertEqual(self.breakers[0].records, [])
        self.assertEqual(llm_client._group_slot("cpa_gpt").available(), 3)

    def test_network_timeouts_are_bounded_by_remaining_budget(self):
        llm_client.collect_model("s", "u", "gpt-6.3-astra-cpa",
                                 deadline=time.monotonic() + 5)
        connect, read = self.posts[0]["timeout"]
        self.assertLessEqual(connect, 5)
        self.assertLessEqual(read, 5)


class GroupGateOrderTests(unittest.TestCase):
    """WP7：同组竞争时按开球时间、收尾阶段、到达序号补位；不抢占、队首可取消。"""

    def _order(self, hints, cancel_first=False):
        gate = llm_client._GroupGate(1)
        gate.acquire()
        tickets = [(name, gate.enqueue(hint)) for name, hint in hints]
        if cancel_first:
            head = min(tickets, key=lambda item: item[1][0])
            gate.cancel(head[1])
            tickets.remove(head)
        order = []
        for _ in tickets:
            gate.release()
            granted = [name for name, t in tickets if t[1] and name not in order]
            self.assertEqual(len(granted), 1)
            order.append(granted[0])
        return order

    def test_earlier_kickoff_first_unknown_last(self):
        self.assertEqual(self._order([
            ("unknown", {}), ("late", {"kickoff": 2000.0, "phase": "final"}),
            ("early", {"kickoff": 1000.0, "phase": "module"})]),
            ["early", "late", "unknown"])

    def test_same_kickoff_final_stage_first(self):
        self.assertEqual(self._order([
            ("module", {"kickoff": 1000.0, "phase": "module"}),
            ("synthesis", {"kickoff": 1000.0, "phase": "final"})]),
            ["synthesis", "module"])

    def test_same_kickoff_same_stage_by_arrival(self):
        self.assertEqual(self._order([
            ("first", {"kickoff": 1000.0, "phase": "module"}),
            ("second", {"kickoff": 1000.0, "phase": "module"})]),
            ["first", "second"])

    def test_cancelled_head_is_skipped(self):
        self.assertEqual(self._order([
            ("head", {"kickoff": 500.0}), ("next", {"kickoff": 900.0}),
            ("last", {})], cancel_first=True), ["next", "last"])

    def test_newcomer_cannot_jump_queue_and_running_is_not_preempted(self):
        gate = llm_client._GroupGate(1)
        gate.acquire()
        waiting = gate.enqueue({})
        self.assertFalse(gate.acquire(timeout=0.01, priority={"kickoff": 1.0, "phase": "final"}))
        self.assertEqual(gate.available(), 0)          # 正在执行的不被抢占
        gate.release()
        self.assertTrue(waiting[1])
        with self.assertRaises(ValueError):
            llm_client._GroupGate(1).release()


class CancelBeforeFinalizeTests(unittest.TestCase):
    def test_cancel_before_finalize_skips_decision_and_report(self):
        cancel = threading.Event()

        def stream(*args, **kwargs):
            yield ("delta", "### 1. 数据")
            cancel.set()                                # 正文收完前用户点了停止
            yield ("done", "完整正文")

        with patch.object(analyzer, "available", return_value=True), \
                patch.object(analyzer, "_analyze_prompts", return_value=("s", "u")), \
                patch.object(analyzer, "_stream_llm", side_effect=stream), \
                patch.object(analyzer, "_finalize_with_focus") as finalize:
            events = list(analyzer.analyze_stream("csv", "fund", "H", "A", "L", cancel=cancel))
        finalize.assert_not_called()
        self.assertFalse(any(e[0] == "done" for e in events))

    def test_full_model_modules_notice_stop_without_any_result(self):
        from bot import multi_analyzer as multi
        cancel = threading.Event()
        release = threading.Event()
        started = []

        def slow_module(task, bundle):
            started.append(task["id"])
            bundle["cancel"].wait(5)                    # 正在读流的专家收到停止信号
            release.wait(0.2)
            return {"id": task["id"], "status": "error"}

        tasks = [{"id": f"m{i}", "label": str(i)} for i in range(12)]
        with patch.object(multi, "_run_one", side_effect=slow_module), \
                patch.object(multi, "_MODULE_POLL_SECONDS", 0.02), \
                patch.object(config, "FULL_CONSULT_MAX_WORKERS", 9):
            threading.Timer(0.05, cancel.set).start()
            began = time.monotonic()
            results = multi._run_modules(tasks, {"cancel": cancel}, cancel, None, "module", "t")
            elapsed = time.monotonic() - began
        release.set()
        self.assertLess(elapsed, 1.0)
        self.assertEqual(results, [])
        self.assertLessEqual(len(started), 9)            # 未开始的专家被撤销


class SixNormalAnalysesIntegrationTests(_LlmEnv):
    """六场普通精算：真实提交入口 → _run_sop → analyze_stream → stream_chat → 请求体。"""

    WARMUP = 0.15

    def test_six_matches_peak_three_same_key_each_called_once(self):
        import json as _json
        lock = threading.Lock()
        inflight, peak = [0], [0]

        class Response(_FakeResponse):
            def iter_lines(inner, decode_unicode=False):
                with lock:
                    inflight[0] += 1
                    peak[0] = max(peak[0], inflight[0])
                try:
                    time.sleep(0.25)
                    yield "data: " + _json.dumps({"choices": [{"delta": {"content": inner._body}}]})
                    yield "data: " + _json.dumps({"choices": [{"delta": {}, "finish_reason": "stop"}],
                                                  "usage": inner._usage})
                    yield "data: [DONE]"
                finally:
                    with lock:
                        inflight[0] -= 1

        self.respond = lambda payload, ep: Response(
            "### 1. 数据提取\n报告" + payload["messages"][1]["content"][-6:],
            {"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 512}})
        sent = []

        def fake_send(chat_id, text, reply_markup=None, plain=False):
            with lock:
                sent.append(text)
                return len(sent)

        def build(fid):
            return f"csv-{fid}", {"home": f"Home{fid}", "away": f"Away{fid}", "league": "英超",
                                  "fid": fid, "commence_utc": "2026-12-21T20:00:00Z",
                                  "kick_cst": ""}

        focus_texts = ["", "[[focus:ou]]", "[[focus:score]] 伤停", "", "[[focus:conservative]]", ""]
        from contextlib import ExitStack
        with ExitStack() as st:
            for name, kw in (("send", {"side_effect": fake_send}),
                             ("edit_text", {"return_value": True}), ("edit_markup", {}),
                             ("_is_admin", {"return_value": True}),
                             ("_build_csv", {"side_effect": build}),
                             ("_formal_fundamentals", {"return_value": ("基本面", {})}),
                             ("_llm_audit", {}), ("_archive_report", {"return_value": None}),
                             ("_tier_model_label", {"return_value": "m"}),
                             ("_heavy_route_group", {"return_value": "cpa_gpt"})):
                st.enter_context(patch.object(tgbot, name, **kw))
            for target, name, value in ((tgbot, "_analysis_tasks", {}),
                                        (tgbot, "_full_waiting", []),
                                        (config, "TYPESAFE_DECISION_MODE", "off"),
                                        (config, "DECISION_V2_MODE", "off"),
                                        (config, "CONFIDENCE_MODE", "off")):
                st.enter_context(patch.object(target, name, value))
            st.enter_context(patch.object(analyzer, "load_rules", return_value="同一份规则全文"))
            logs = st.enter_context(self.assertLogs("odds_bot.llm", level="INFO"))
            results = [tgbot._submit_analysis(1, "精算", tgbot._run_sop, fid=fid, effort="high",
                                              extra_instruction=focus_texts[fid - 1])
                       for fid in range(1, 7)]
            self.assertEqual([r.status for r in results], ["accepted"] * 6)
            deadline = time.monotonic() + 20
            while tgbot._analysis_tasks and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(tgbot._analysis_tasks)
        self.assertEqual(peak[0], 3)                              # 达到 3 且不超过 3
        self.assertEqual(len(self.posts), 6)                      # 每场只请求一次
        users = [p["json"]["messages"][1]["content"] for p in self.posts]
        for fid in range(1, 7):
            self.assertEqual(sum(f"## 比赛：Home{fid} vs Away{fid}" in u for u in users), 1)
        self.assertEqual(len({p["json"]["prompt_cache_key"] for p in self.posts}), 1)
        times = sorted(p["at"] for p in self.posts)
        self.assertGreaterEqual(times[1] - times[0], self.WARMUP - 0.03)    # 跟随者等领头发出
        self.assertEqual(llm_client._group_slot("cpa_gpt").available(), 3)
        rendered = "\n".join(logs.output)
        task_ids = {r.task_id for r in results}
        logged = {line.split("task=")[1].split()[0] for line in logs.output
                  if "LLM耗时" in line and "task=" in line}
        self.assertEqual(logged, task_ids)                        # 每次请求都能关联到场次
        self.assertIn("cache_key=yes", rendered)
        self.assertIn("cached_tokens=512", rendered)
        self.assertNotIn("odds-sop-v1-", rendered)                # 不记录原始缓存键
        self.assertNotIn("同一份规则全文", rendered)               # 不记录提示词
        self.assertEqual(sum("✅ 全部 7 步完成" in t for t in sent), 0)  # 进度走编辑，不另发


class ReviewPromptTests(unittest.TestCase):
    def test_review_prompt_carries_code_triggers_and_layer_rules(self):
        with patch.object(analyzer, "load_rules", return_value="规则"), \
                patch.object(analyzer, "market_hypotheses_block",
                             return_value="【已触发假设】H-M07\n\n") as block:
            system, user = analyzer._review_prompts(
                "csv", "盲推", "2:1", "A", "B", "英超")
        block.assert_called_once_with("csv", "英超")
        self.assertIn("【已触发假设】H-M07", user)
        self.assertLess(user.index("【已触发假设】"), user.index("第一遍盲推预判"))
        for phrase in ("证据四层口径", "无倾向（不计对错）", "已触发假设逐条检验",
                       "假设样本记录"):
            self.assertIn(phrase, system)

    def test_full_model_prompts_no_longer_use_old_layer_names(self):
        bundle = {"csv_text": "csv", "league": "英超", "forecast": "盲推",
                  "fundamentals": "", "home": "A", "away": "B"}
        task = {"id": "data_audit", "label": "数据审计"}
        with patch.object(analyzer, "market_hypotheses_block",
                          return_value="【已触发假设】H-M07\n\n"):
            module_input = multi_analyzer._review_module_input(task, bundle)
        self.assertIn("【已触发假设】H-M07", module_input)
        system = multi_analyzer._review_module_system(task, bundle)
        for old in ("A层", "B层", "C层", "D层"):
            self.assertNotIn(old, system)
        self.assertIn("证据四层", system)


if __name__ == "__main__":
    unittest.main()

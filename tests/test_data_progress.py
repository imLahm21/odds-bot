"""三项数据收集进度汇总（scripts/data_progress.py）与 /progress 的接线；全部离线、只读。"""

import json
import os
import sys
import tempfile
import types
import unittest
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("APIFOOTBALL_KEY", "offline-test-key")

from offline_support import prepare_publish_stubs  # noqa: E402
prepare_publish_stubs()

import data_progress as dp  # noqa: E402
import test_confidence_audit as tca  # noqa: E402
from bot import analyzer, confidence, config, tgbot  # noqa: E402

NOW = datetime(2026, 2, 20, tzinfo=timezone.utc)
REGISTRY = "\n".join([
    "> 登记日期（部署时在此填写：2026-11-12）",
    "| 编号 | 触发摘要 | 预测 | 来源 | 机判 | 前样本 | 后 | 状态 |",
    "| H-S2 / H-S3 | 大盘降 / 小盘临场降 | 上盘 / 下盘 | AH | ✓ | — | 0 | 假设 |",
    "| H-M11 | 欧亚一致 + 升盘 | 下盘 | AH | ✓ | — | 0 | 观察中 |",
    "| H-K02 | 某项凯利高 | 难出 | KI | ✓ | — | 0 | 假设 |",
    "| H-N1 | 临场升盘（2027-01-01 起计） | 下盘 | DA | ✓ | — | 0 | 假设 |",
    "| H-D02 | 水位单向升（2027-01-01 起计） | 上盘 | DA | ✓ | — | 0 | 已否决 |"])


def tally(wins, losses, odds=1.9):
    t = dp.bt.Tally()
    for i in range(wins + losses):
        t.add(1 if i % (wins + losses) < wins else -1, odds, f"2026-12-{i % 28 + 1:02d}")
    return t


def post(tallies):
    registry = {c: (s, "") for c, s in (("H-S2", "假设"), ("H-S3", "假设"), ("H-M11", "观察中"),
                                        ("H-K02", "假设"), ("H-N1", "假设"), ("H-D02", "已否决"))}
    return dp.stats.PostStats(REGISTRY, "2026-11-12", {}, [], registry, tallies,
                              defaultdict(Counter), {}, 800, 738)


def section(tallies):
    head, lines = dp.hypothesis_section(post(tallies))
    return dp._render(head, False), dp._render("\n".join(lines), False)


class TestHypothesisSection(unittest.TestCase):
    def test_counts_labels_and_waiting_codes(self):
        head, text = section({"H-S3": tally(5, 5), "H-M11": tally(50, 54), "H-K02": tally(200, 90, None)})
        self.assertEqual(head, "最近一条 还差 90 场")
        self.assertIn("已验证 0 条｜满 100 场 1 条｜收集中 1 条", text)
        self.assertIn("🐢 还早\n⏳ 还差 90 场　H-S3\n🟦⬜⬜⬜⬜⬜⬜⬜⬜⬜ 10/100\n"
                      "小盘临场降 → 下盘\n含义：初盘让球不超过一球，最后 6 小时让球变少，看好让球方赢盘\n"
                      "命中 50.0%，每注 -5.0%", text)
        self.assertIn("上盘 = 让球方，下盘 = 受让方", text)
        self.assertIn("🏁 已满 100 场\n不用再等　H-M11　104 场，盈利不达标", text)
        self.assertNotIn("🔥", text)                                              # 空的分组不出现
        self.assertIn("📅 还没有样本（2027-01-01 起计）\nH-N1\n临场升盘 → 下盘\n含义：最后 6 小时让球变多过", text)
        self.assertNotIn("H-D02", text)                                          # 已否决的不列
        self.assertIn("不能升级\nH-K02　290 场\n某项凯利高 → 难出\n含义：开球前 Bet365", text)

    def test_every_countable_hypothesis_is_explained(self):
        """登记表里仍有效、能给出方向的编号都要有含义；停用的不用写。"""
        no_direction = {"H-M03", "H-M08", "H-M09", "H-M12", "H-M13"}
        status = dp.hypotheses.registry_status()
        active = {c for c in dp.hypotheses.REGISTRY if not status[c][0].startswith(dp.hypotheses.RETIRED)}
        self.assertEqual(active - no_direction, set(dp.MEANING))

    def test_smallest_gap_comes_first(self):
        head, text = section({"H-S2": tally(40, 35), "H-S3": tally(46, 46), "H-M11": tally(40, 34)})
        self.assertEqual(head, "最近一条 还差 8 场")
        order = [text.index(x) for x in ("🔥 快满了", "还差 8 场　H-S3", "还差 25 场　H-S2",
                                         "🐢 还早", "还差 26 场　H-M11")]
        self.assertEqual(order, sorted(order))
        self.assertIn("🟦🟦🟦🟦🟦🟦🟦🟦🟦⬜ 92/100", text)                           # 没收满不显示成全满

    def test_finished_and_doubtful_codes_say_what_to_do(self):
        with patch.object(dp.stats, "recommend", side_effect=lambda t, _c, _s: {
                120: "达到建议门槛（已验证）", 70: "达到建议门槛（命中率否决提示，须对照赔率与收益）",
                30: "已人工登记"}[t.n]):
            head, text = section({"H-S2": tally(80, 40), "H-S3": tally(20, 50), "H-M11": tally(20, 10)})
        self.assertEqual(head, "最近一条 还差 30 场｜✅ 1 条等你确认")
        self.assertIn("✅ 等你确认　H-S2　120 场，达到门槛", text)
        self.assertIn("还差 30 场　H-S3", text)
        self.assertIn("⚠️ 命中率明显偏低，建议考虑否决", text)
        self.assertIn("📌 已定状态\n观察中　H-M11　30 场", text)
        self.assertEqual(section({})[0], "没有正在收集的")


class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "confidence"
        now = dp.current_versions()
        self.rules = (now["rules_sha"], now["staking_sha"])
        for name, value in (("CONFIDENCE_MODE", "record"), ("DECISION_V2_MODE", "observe"),
                            ("TYPESAFE_DECISION_MODE", "active")):
            p = patch.object(config, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _sections(self, at=NOW) -> tuple[str, str]:
        heads, lines = dp.confidence_sections(self.store, None, None, at)
        self.heads = {k: dp._render(v, False) for k, v in heads.items()}
        a, b = dp._render("\n".join(lines), False).split("【三】")
        return a, b

    def _lock(self, track, fields, **kw):
        body = {"study_id": f"study{track}", "track": track, "group": {"group_id": "x", "fields": fields},
                "target_n": 100, "min_days": 20, "min_per_group": 10 if track == "A" else 20,
                "created_utc": "2026-02-01T00:00:00.000000Z", **kw}
        body["lock_sha256"] = dp.audit.lock_digest(body)
        confidence.write_once(self.store / "locks" / f"study{track}.json",
                              confidence.canonical_json(body).encode("utf-8"))

    def _rows(self):
        return dp.audit.collect_rows(self.store, dp.audit.Sources(self.store, None, None, None), None)[0]


class TestConfidenceSections(StoreCase):
    def test_fingerprint_matches_what_reports_carry(self):
        files = {f["file"]: f["sha"] for f in analyzer.rules_manifest()["files"]}
        self.assertEqual(files["CLAUDE.md"], self.rules[0])
        self.assertEqual(files[dp.STAKING_RULES], self.rules[1])

    def test_empty_store_tells_the_first_step(self):
        a, b = self._sections()
        for part in (a, b):
            self.assertIn("⏳ 还差 100 场\n⬜⬜⬜⬜⬜⬜⬜⬜⬜⬜ 0/100\n还没登记，登记后才开始数。", part)
        self.assertEqual(self.heads, dict.fromkeys("AB", "还差 100 场（还没登记）"))
        self.assertIn("普通精算 0 场，合格 0 场", a)
        self.assertIn("先跑一场", b)
        self.assertFalse(self.store.exists())                                     # 查看进度不产生任何文件

    def test_unregistered_counts_only_current_plain_analyses(self):
        put = lambda fid, **kw: tca.put_live(self.store, fid, tca.PRED, tca.priced_payload(fid),
                                             **{"rules": self.rules, **kw})
        put(1)
        put(2, rules=("d60964b5", self.rules[1]))                                 # 旧规则
        put(3, is_custom=True)
        put(4, kind="consult")
        put(5, audience="visitor")
        tca.put_live(self.store, 6, "2026-02-10T13:00:00Z", tca.priced_payload(6), rules=self.rules)   # 开球后
        a, b = self._sections()
        self.assertIn("现有存档：6 份，其中当前规则版本的普通精算 2 场，合格 1 场", a)
        self.assertIn("不合格原因：开球后才出稿 1", a)
        self.assertIn("可以登记了", a)
        self.assertIn("胜平负 2（稳健 2、敏感 0）", b)

    def test_locked_progress_and_stale_rules(self):
        for fid, conf in ((1, 55), (2, 60), (3, 55)):
            tca.put_live(self.store, fid, tca.PRED, tca.priced_payload(fid, conf, weak=fid == 3), rules=self.rules)
        row = self._rows()[0]
        a_fields = {k: row[k] for k in dp.audit.A_GROUP_FIELDS}
        self._lock("A", a_fields)
        self._lock("B", {**{k: row[k] for k in dp.audit.B_SCOPE_FIELDS}, "market": "h2h"})
        a, b = self._sections()
        self.assertEqual(self.heads, dict.fromkeys("AB", "还差 97 场"))
        self.assertIn("⏳ 还差 97 场\n⬜⬜⬜⬜⬜⬜⬜⬜⬜⬜ 3/100\n比赛日 1/20", a)
        self.assertIn("55 分 2 场、60 分 1 场", a)
        self.assertIn("状态：收集中", a)
        self.assertIn("玩法 胜平负", b)
        self.assertIn("稳健 2/20、敏感 1/20", b)
        for word in ("命中率", "盈亏", "ROI"):                                      # 收满前不露结果
            self.assertNotIn(word, a + b)
        with patch.object(dp, "_file_sha", return_value="ffffffff"):
            self.assertIn("需要重新登记", self._sections()[0])
            self.assertEqual(self.heads["A"], "还差 97 场（⚠️ 需要重新登记）")

    def test_enough_games_but_other_conditions_open(self):
        for fid, conf in ((1, 55), (2, 60), (3, 55)):
            tca.put_live(self.store, fid, tca.PRED, tca.priced_payload(fid, conf, weak=fid == 3), rules=self.rules)
        row = self._rows()[0]
        self._lock("A", {k: row[k] for k in dp.audit.A_GROUP_FIELDS}, target_n=3, min_days=2, min_per_group=2)
        self._lock("B", {**{k: row[k] for k in dp.audit.B_SCOPE_FIELDS}, "market": "h2h"},
                   target_n=3, min_days=1, min_per_group=2)
        a, _b = self._sections()
        self.assertEqual(self.heads["A"], "场数已满，还差 1 个比赛日、1 个分值各满 2 场")
        self.assertEqual(self.heads["B"], "场数已满，还差 敏感 1 场")
        self.assertIn("状态：收集中", a)

    def test_complete_window_and_revealed_study(self):
        for fid in (1, 2):
            tca.put_live(self.store, fid, tca.PRED, tca.priced_payload(fid, 50 + 5 * fid), rules=self.rules)
        row = self._rows()[0]
        self._lock("A", {k: row[k] for k in dp.audit.A_GROUP_FIELDS}, target_n=2, min_days=1, min_per_group=1)
        self.assertIn("已收满，可以找 Claude 揭晓结果", self._sections()[0])
        self.assertNotIn("还差", self.heads["A"])
        folder = self.store / "evaluations" / "studyA"
        folder.mkdir(parents=True)
        (folder / "evaluation.json").write_text("{}", encoding="utf-8")
        self.assertIn("已揭晓结果", self._sections()[0])

    def test_switches_off_and_broken_files_are_reported(self):
        (self.store / "records").mkdir(parents=True)
        (self.store / "records" / "bad.json").write_text("{", encoding="utf-8")
        (self.store / "locks").mkdir()
        (self.store / "locks" / "old.json").write_text(json.dumps({"track": "A"}), encoding="utf-8")
        with patch.object(config, "CONFIDENCE_MODE", "off"), patch.object(config, "DECISION_V2_MODE", "off"):
            _a, b = self._sections()
        for text in ("记录开关没开", "新版定价没生效", "1 份存档校验不通过", "old.json 读不了"):
            self.assertIn(text, b)


class TestBuildProgress(StoreCase):
    def test_one_failed_part_does_not_hide_the_other(self):
        with patch.object(dp.stats, "collect_post", side_effect=RuntimeError("x")):
            with self.assertLogs("odds_bot.data_progress", "ERROR"):
                text = dp.build_progress(tca.make_db(self.store.parent / "o.db", []), self.store, at=NOW)
        self.assertIn("❌ 统计失败：RuntimeError", text)
        self.assertIn("【二】模型置信度（A）", text)
        self.assertIn("2026-02-20 08:00（北京时间）", text)
        with patch.object(dp, "confidence_sections", side_effect=RuntimeError("x")), \
             patch.object(dp.stats, "collect_post", return_value=post({"H-M11": tally(5, 5)})):
            with self.assertLogs("odds_bot.data_progress", "ERROR"):
                text = dp.build_progress(self.store.parent / "o.db", self.store, at=NOW)
        self.assertIn("盘路假设：最近一条 还差 90 场\n模型置信度（A）：统计失败", text)
        self.assertIn("还差 90 场　H-M11", text)
        self.assertIn("【三】正式选项可靠性（B）\n❌ 统计失败：RuntimeError", text)


    def test_html_is_bold_escaped_and_safe_to_split(self):
        with patch.object(dp.stats, "collect_post", return_value=post({"H-S3": tally(46, 46)})), \
             patch.object(dp, "_registry_labels", return_value={"H-S3": "某项 <0.96 & 升 → 易出"}):
            args = (tca.make_db(self.store.parent / "o.db", []), self.store)
            text, plain = (dp.build_progress(*args, at=NOW, as_html=x) for x in (True, False))
        self.assertIn("<b>⏳ 还差多少</b>\n盘路假设：最近一条 <b>还差 8 场</b>\n"
                      "模型置信度（A）：<b>还差 100 场</b>（还没登记）", text)
        self.assertIn("<b>⏳ 还差 8 场</b>　H-S3", text)
        self.assertIn("某项 &lt;0.96 &amp; 升", text)
        for line in text.split("\n"):                                            # 按换行拆段不会拆开标签
            self.assertEqual(line.count("<b>"), line.count("</b>"))
        self.assertIn("某项 <0.96 & 升", plain)
        self.assertNotIn("<b>", plain)
        for mark in (dp._B0, dp._B1):
            self.assertNotIn(mark, text + plain)


class TestSplitMessages(unittest.TestCase):
    ENTRY = "<b>⏳ 还差 8 场</b>　H-S2\n🟦🟦⬜ 92/100\n含义：说明"

    def _text(self, entries):
        return "\n\n".join(["<b>⏳ 还差多少</b>", "<b>【一】盘路假设</b>", *[self.ENTRY] * entries,
                            "<b>【二】模型置信度（A）</b>\n0/100", "<b>【三】正式选项可靠性（B）</b>\n0/100"])

    def test_short_text_stays_one_message(self):
        text = self._text(3)
        self.assertEqual(dp.split_messages(text, 4000), [text])

    def test_long_text_is_split_between_hypotheses_and_confidence(self):
        text = self._text(6)
        parts = dp.split_messages(text, dp._size(text) - 1)
        self.assertEqual(len(parts), 2)
        self.assertTrue(parts[1].startswith("<b>【二】模型置信度（A）</b>"))
        self.assertIn("【三】", parts[1])
        self.assertEqual("\n\n".join(parts), text)                                # 一个字都不少

    def test_very_long_text_never_cuts_an_entry(self):
        text = self._text(200)
        parts = dp.split_messages(text, 1000)
        self.assertEqual("\n\n".join(parts), text)
        self.assertEqual(sum(p.count(self.ENTRY) for p in parts), 200)
        for p in parts:
            self.assertLessEqual(len(p.encode("utf-16-le")) // 2, 1000)           # 图标按两个字计

    def test_text_without_sections_is_still_split(self):
        parts = dp.split_messages("\n\n".join(["行" * 50] * 10), 200)
        self.assertGreater(len(parts), 1)


class TestTelegramWiring(unittest.TestCase):
    def _run(self, fetch=None, split=lambda text, limit: [text]):
        bt_stub = types.SimpleNamespace(fetch_scores=fetch or Mock(return_value=3))
        progress = types.SimpleNamespace(build_progress=Mock(return_value="📊 数据收集进度（Beta）"),
                                         split_messages=split)
        with patch.object(tgbot, "_import_hypothesis_scripts", return_value=(
                bt_stub, types.SimpleNamespace(FACTS_CACHE=None), progress)), \
             patch.object(tgbot, "send", return_value=1) as send:
            tgbot._run_data_progress(1)
        self.assertTrue(progress.build_progress.call_args.kwargs["as_html"])
        return send

    def test_summary_carries_detail_button(self):
        call = self._run().call_args
        self.assertEqual(call.args[1], "📊 数据收集进度（Beta）")
        self.assertEqual(call.kwargs["reply_markup"]["inline_keyboard"][0][0]["callback_data"], "hs:detail")
        self.assertFalse(call.kwargs["plain"])                                    # 按 HTML 发，加粗才生效

    def test_two_parts_go_out_in_order_with_button_on_the_last(self):
        calls = self._run(split=lambda text, limit: ["第一条", "第二条"]).call_args_list
        self.assertEqual([c.args[1] for c in calls], ["第一条", "第二条"])
        self.assertEqual(["reply_markup" in c.kwargs for c in calls], [False, True])

    def test_score_fetch_failure_still_reports(self):
        with self.assertLogs(tgbot.log, "ERROR"):
            text = self._run(Mock(side_effect=OSError("net"))).call_args.args[1]
        self.assertIn("补取比分失败", text)
        self.assertTrue(text.endswith("数据收集进度（Beta）"))

    def test_menu_and_help_are_marked_beta(self):
        with patch.object(tgbot, "_post", return_value={"ok": True}) as api:
            tgbot.setup_commands()
        item = next(c for c in api.call_args.args[1]["commands"] if c["command"] == "progress")
        for name in ("盘路假设", "模型置信度", "正式选项可靠性", "Beta"):
            self.assertIn(name, item["description"])
        self.assertRegex(item["command"], r"^[a-z0-9_]{1,32}$")
        self.assertIn("收集进度（Beta）", tgbot._HELP_ADMIN_EXTRA)

    def test_detail_button_is_admin_only(self):
        cb = {"id": "c", "data": "hs:detail", "message": {"chat": {"id": 1}, "message_id": 2}}
        for admin in (True, False):
            with patch.object(tgbot, "_authorized", return_value=True), \
                 patch.object(tgbot, "_is_admin", return_value=admin), \
                 patch.object(tgbot, "answer_callback") as answer, patch.object(tgbot, "_submit_bg") as bg:
                tgbot.handle_callback(cb)
            answer.assert_called_once()
            if admin:
                bg.assert_called_once_with(tgbot._run_data_progress_detail, 1)
            else:
                bg.assert_not_called()

    def test_long_text_puts_button_on_last_part_only(self):
        with patch.object(tgbot, "send", return_value=1) as send:
            tgbot._send_long(1, "行\n" * 3000, reply_markup=tgbot.DATA_PROGRESS_KB)
        marks = ["reply_markup" in c.kwargs for c in send.call_args_list]
        self.assertGreater(len(marks), 1)
        self.assertEqual(marks, [False] * (len(marks) - 1) + [True])


if __name__ == "__main__":
    unittest.main()

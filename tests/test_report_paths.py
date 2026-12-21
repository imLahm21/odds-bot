"""report/<年>/<月>/<日期> 路径规则的纯逻辑测试。"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import report_paths as rp   # noqa: E402


class TestReportPaths(unittest.TestCase):
    def test_canonical_year_month_date_layout(self):
        expected = os.path.join("report", "2026", "08", "2026-08-31")
        self.assertEqual(rp.canonical_date_dir("report", "2026-08-31"),
                         expected)

    def test_non_date_falls_back_to_direct_child(self):
        self.assertEqual(rp.canonical_date_dir("report", "未知日期"),
                         os.path.join("report", "未知日期"))

    def test_resolve_supports_legacy_and_prefers_canonical(self):
        with tempfile.TemporaryDirectory() as tmp:
            legacy = os.path.join(tmp, "2026-08-31")
            canonical = os.path.join(tmp, "2026", "08", "2026-08-31")
            os.makedirs(legacy)
            self.assertEqual(rp.resolve_date_dir(tmp, "2026-08-31"), legacy)
            os.makedirs(canonical)
            self.assertEqual(rp.resolve_date_dir(tmp, "2026-08-31"),
                             canonical)

    def test_iter_finds_nested_and_legacy_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "2026-06-12")
            nested = os.path.join(tmp, "2026", "08", "2026-08-31")
            os.makedirs(old)
            os.makedirs(nested)
            os.makedirs(os.path.join(tmp, "visitors", "123"))
            self.assertEqual(
                rp.iter_date_dirs(tmp),
                [("2026-08-31", nested), ("2026-06-12", old)])

    def test_iter_ignores_mismatched_year_month_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            wrong = os.path.join(tmp, "2025", "08", "2026-08-31")
            os.makedirs(wrong)
            self.assertEqual(rp.iter_date_dirs(tmp), [])


class TestVersionedArchive(unittest.TestCase):
    """WP3：标准稿 = 最近一次成功落盘；每次另存不覆盖的独立版本；历史标准稿先留版。"""

    META = {"home": "Home FC", "away": "Away", "kick_cst": "2026-12-21 03:00", "fid": 101}

    def setUp(self):
        import types
        from unittest.mock import patch
        os.environ.setdefault("APIFOOTBALL_KEY", "offline-test-key")
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        try:
            import dotenv  # noqa: F401
        except ModuleNotFoundError:
            stub = types.ModuleType("dotenv")
            stub.load_dotenv = lambda *a, **k: None
            sys.modules["dotenv"] = stub
        from offline_support import prepare_publish_stubs
        prepare_publish_stubs()
        from bot import tgbot
        self.tgbot = tgbot
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        for target, value in (("_REPORT_ROOT", self._tmp.name),):
            patcher = patch.object(tgbot, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(tgbot, "_is_admin", side_effect=lambda cid: cid == 1)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_two_versions_keep_original_bytes_and_canonical_is_latest(self):
        a = "# 侧重 A\n报告甲\r\n" + "x" * 50
        b = "# 侧重 B\n报告乙"
        pa = self.tgbot._archive_report(self.META, a, chat_id=1, task_id="taskA")
        pb = self.tgbot._archive_report(self.META, b, chat_id=1, task_id="taskB")
        self.assertEqual(str(pa), str(pb))
        self.assertEqual(self._read(pb), b.encode("utf-8"))
        self.assertNotEqual(pa.version, pb.version)
        self.assertEqual(self._read(pa.version), a.encode("utf-8"))
        self.assertEqual(self._read(pb.version), b.encode("utf-8"))
        for version in (pa.version, pb.version):
            name = os.path.basename(version)
            self.assertFalse(name.endswith(("_report.md", "_consult.md")), name)
            self.assertIn(os.path.join(".versions", "101", "report"), version)
        # 日期目录下只有标准稿是 .md（批量审计、发布列表不会把版本当成新报告）
        listed = [n for n in os.listdir(os.path.dirname(pb)) if n.endswith(".md")]
        self.assertEqual(listed, ["Home_FC_vs_Away_report.md"])
        self.assertIn("本次版本", self.tgbot._archive_receipt("报告", pb))

    def test_unversioned_legacy_canonical_is_saved_before_overwrite(self):
        path = self.tgbot._report_path(self.META, "report", 1)
        os.makedirs(os.path.dirname(path))
        with open(path, "w", encoding="utf-8") as f:
            f.write("旧标准稿")
        new = self.tgbot._archive_report(self.META, "新报告", chat_id=1, task_id="t1")
        vdir = os.path.dirname(new.version)
        contents = sorted(self._read(os.path.join(vdir, n)) for n in os.listdir(vdir))
        self.assertEqual(contents, sorted(["旧标准稿".encode(), "新报告".encode()]))
        # 再写一次：旧稿已留版，不重复另存
        self.tgbot._archive_report(self.META, "第三版", chat_id=1, task_id="t2")
        self.assertEqual(len(os.listdir(vdir)), 3)

    def test_failed_write_keeps_old_canonical(self):
        from unittest.mock import patch
        first = self.tgbot._archive_report(self.META, "可用旧稿", chat_id=1, task_id="t1")
        with patch.object(self.tgbot.os, "replace", side_effect=OSError("disk full")):
            self.assertIsNone(self.tgbot._archive_report(self.META, "坏", chat_id=1,
                                                         task_id="t2"))
        self.assertEqual(self._read(first), "可用旧稿".encode())
        self.assertIn("归档失败", self.tgbot._archive_receipt("报告", None))
        leftovers = [n for n in os.listdir(os.path.dirname(first)) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_visitor_versions_stay_in_visitor_tree(self):
        path = self.tgbot._archive_report(self.META, "访客稿", chat_id=55, task_id="t")
        self.assertIn(os.path.join("visitors", "55"), path.version)
        self.assertIn(os.path.join("visitors", "55"), str(path))

    def test_review_reads_latest_version_then_standard(self):
        meta = dict(self.META)
        self.tgbot._archive_report(meta, "盲推一", suffix="review_blind", chat_id=1, task_id="a")
        self.tgbot._archive_report(meta, "盲推二", suffix="review_blind", chat_id=1, task_id="b")
        self.assertEqual(self.tgbot._load_blind_forecast(meta, 1), "盲推二")
        # 别的 chat 读不到本 chat 的版本
        self.assertIsNone(self.tgbot._load_blind_forecast(meta, 55))

    def test_snapshot_ref_of_another_fixture_is_ignored(self):
        from bot import fundamentals
        meta = dict(self.META)
        other = fundamentals.attach_snapshot_ref("报告", {"snapshot": {
            "status": "saved", "id": 9, "fixture_id": 202}})
        mine = fundamentals.attach_snapshot_ref("报告", {"snapshot": {
            "status": "saved", "id": 7, "fixture_id": 101}})
        self.tgbot._archive_report(meta, mine, chat_id=1, task_id="old")
        self.tgbot._archive_report(meta, other, chat_id=1, task_id="new")
        # 最新版本的引用属于 202：不用于 101，退回标准稿（同为最新）也不用 → 无引用
        self.assertIsNone(self.tgbot._bound_snapshot_id(meta, 101, 1, ("report",)))


if __name__ == "__main__":
    unittest.main(verbosity=2)

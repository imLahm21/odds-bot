"""db.archive_old：清理前按「每节点最后一行 + 每庄每线最早一行」归档，且可重复执行。"""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import db  # noqa: E402


class TestArchiveOld(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        db.init_db(self.path)
        self.conn = db.get_conn(self.path)
        self.conn.execute(
            "INSERT INTO fixtures (fixture_id, league_id, league_name, season, home_team, "
            "away_team, home_team_id, away_team_id, commence_utc) VALUES "
            "(1, 39, 'PL', 2026, 'A', 'B', 10, 20, '2020-01-01T15:00:00Z'),"
            "(2, 39, 'PL', 2026, 'C', 'D', 30, 40, '2999-01-01T15:00:00Z')")
        rows = [
            # fixture 1：同节点同庄同线 3 行（取最后一行），跨两个节点
            (1, "2019-12-29T10:00:00Z", "初盘①", 8, "Bet365", "ah", -0.5, 1.90, 1.95),
            (1, "2019-12-29T12:00:00Z", "初盘①", 8, "Bet365", "ah", -0.5, 1.88, 1.97),
            (1, "2020-01-01T14:50:00Z", "即时", 8, "Bet365", "ah", -0.5, 1.80, 2.05),
            (1, "2019-12-29T10:00:00Z", "初盘①", 8, "Bet365", "btts", None, 1.70, 2.10),
            (2, "2998-12-31T10:00:00Z", "初盘②", 8, "Bet365", "ah", -1.0, 1.90, 1.95),
        ]
        self.conn.executemany(
            "INSERT INTO odds_history (fixture_id, snapshot_utc, node_label, bookmaker_id, "
            "bookmaker, market, handicap, home_water, away_water) VALUES (?,?,?,?,?,?,?,?,?)",
            rows)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.path + suffix)
            except OSError:
                pass

    def test_archive_keeps_last_per_node_and_first_per_line(self):
        fixtures, _ = db.archive_old(self.conn, days=30)
        self.assertEqual(fixtures, 1)
        got = self.conn.execute(
            "SELECT kind, node_label, market, home_water FROM odds_archive "
            "WHERE fixture_id=1 ORDER BY kind, market, node_label").fetchall()
        self.assertIn(("node_last", "初盘①", "ah", 1.88), got)
        self.assertIn(("node_last", "即时", "ah", 1.80), got)
        self.assertIn(("first", "初盘①", "ah", 1.90), got)
        self.assertIn(("node_last", "初盘①", "btts", 1.70), got)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM odds_archive WHERE fixture_id=2").fetchone()[0], 0)
        meta = self.conn.execute(
            "SELECT home_team, commence_utc FROM fixtures_archive WHERE fixture_id=1").fetchone()
        self.assertEqual(meta, ("A", "2020-01-01T15:00:00Z"))

    def test_archive_is_idempotent_and_survives_cleanup(self):
        db.archive_old(self.conn, days=30)
        before = self.conn.execute("SELECT COUNT(*) FROM odds_archive").fetchone()[0]
        db.archive_old(self.conn, days=30)
        after = self.conn.execute("SELECT COUNT(*) FROM odds_archive").fetchone()[0]
        self.assertEqual(before, after)                   # NULL 盘口线（btts）也不重复
        db.cleanup_old(self.conn, days=30)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM odds_history WHERE fixture_id=1").fetchone()[0], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM odds_archive").fetchone()[0], after)


class TestFundamentalSnapshots(unittest.TestCase):
    """计划 5.4：按时点选快照、指定 ID 精确读取、改期不套用、清理后仍可读。"""
    KICK = "2026-12-13T16:30:00.000000Z"

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(db.SCHEMA)
        self.early = self._save("14:00")
        self.late = self._save("16:00")

    def tearDown(self):
        self.conn.close()

    def _save(self, hhmm, fixture_id=1557509, kickoff=None, payload=None):
        return db.save_fundamental_snapshot(
            self.conn, fixture_id=fixture_id, kickoff_utc=kickoff or self.KICK,
            captured_utc=f"2026-12-13T{hhmm}:00.000000Z", source="analyze",
            payload=payload or {"schema": db.SNAPSHOT_SCHEMA, "at": hhmm})

    def _get(self, asof, snapshot_id=None, kickoff=None):
        return db.get_fundamental_snapshot(
            self.conn, 1557509, kickoff or self.KICK,
            f"2026-12-13T{asof}:00.000000Z", snapshot_id)

    def test_latest_snapshot_at_or_before_asof(self):
        self.assertEqual(self._get("15:00")[0]["id"], self.early)
        self.assertEqual(self._get("16:00")[0]["id"], self.late)     # 等于截止时点可用
        self.assertEqual(self._get("13:00"), (None, "missing_snapshot"))

    def test_bound_id_returns_only_that_snapshot(self):
        snap, _ = self._get("16:10", self.early)
        self.assertEqual((snap["id"], snap["payload"]["at"]), (self.early, "14:00"))
        self.assertEqual(self._get("15:00", self.late), (None, "after_asof"))
        other = self._save("15:00", fixture_id=7)
        self.assertEqual(self._get("16:10", other), (None, "fixture_mismatch"))
        self.assertEqual(self._get("16:10", 999), (None, "snapshot_not_found"))

    def test_rescheduled_kickoff_does_not_reuse_old_snapshots(self):
        new_kick = "2026-12-20T16:30:00.000000Z"
        self.assertEqual(self._get("16:10", kickoff=new_kick), (None, "missing_snapshot"))
        self.assertEqual(self._get("16:10", self.early, kickoff=new_kick),
                         (None, "kickoff_mismatch"))

    def test_capture_at_or_after_kickoff_is_rejected(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self._save("16:30")
        with self.assertRaises(ValueError):
            db.save_fundamental_snapshot(
                self.conn, fixture_id=1, kickoff_utc=self.KICK,
                captured_utc="2026-12-13T10:00:00.000000Z", source="review", payload={})

    def test_unknown_schema_is_reported(self):
        sid = self._save("15:30", payload={"schema": "fundamentals/0"})
        self.assertEqual(self._get("15:45", sid), (None, "unsupported_schema"))

    def test_snapshots_survive_archive_and_cleanup(self):
        self.conn.execute(
            "INSERT INTO fixtures (fixture_id, league_id, league_name, season, home_team, "
            "away_team, home_team_id, away_team_id, commence_utc) VALUES "
            "(1557509, 39, 'PL', 2026, 'A', 'B', 10, 20, '2020-01-01T15:00:00Z')")
        db.archive_old(self.conn, days=30)
        db.cleanup_old(self.conn, days=30)
        self.assertIsNone(db.get_fixture_meta(self.conn, 1557509))
        self.assertEqual(db.get_fixture_meta_any(self.conn, 1557509)[8], "2020-01-01T15:00:00Z")
        self.assertEqual(self._get("16:00")[0]["id"], self.late)


class TestPrematchH2H(unittest.TestCase):
    """计划 7.2 验收：按该场自己的开球时间截止，每家取最后一组完整报价。"""

    def test_last_complete_quote_before_kickoff(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(db.SCHEMA)
        kick = "2026-12-13T16:30:00.000000Z"
        conn.execute("INSERT INTO fixtures(fixture_id,league_id,home_team,away_team,commence_utc) "
                     "VALUES(7,39,'H','A',?)", (kick,))
        for tm, price in [("15:40", 2.10), ("16:15", 2.20), ("16:29", 0.0), ("16:30", 9.90)]:
            conn.execute(
                "INSERT INTO odds_history(fixture_id,snapshot_utc,bookmaker_id,bookmaker,market,"
                "home_odds,draw_odds,away_odds) VALUES(7,?,8,'Bet365','h2h',?,3.2,3.4)",
                (f"2026-12-13T{tm}:00Z", price))
        for book, kind, tm, price in [(8, "node_last", "16:15", 2.01),
                                      (10, "first", "16:16", 1.90),
                                      (11, "node_last", "16:10", 2.30)]:
            conn.execute(
                "INSERT INTO odds_archive(fixture_id,kind,snapshot_utc,bookmaker_id,bookmaker,"
                "market,home_odds,draw_odds,away_odds) VALUES(7,?,?,?,'B','h2h',?,3.2,3.4)",
                (kind, f"2026-12-13T{tm}:00Z", book, price))
        rows = db.get_last_prematch_h2h(conn, 7, kick)
        # 16:29 主胜为 0 被排除 → Bet365 取 16:15；同刻归档价让位原始库；只有 first 的庄不计
        self.assertEqual([(r[0], r[4]) for r in rows], [(8, 2.20), (11, 2.30)])
        self.assertIsNone(rows[0][3])                       # 更新时间未知，不用抓取时间代填


if __name__ == "__main__":
    unittest.main()

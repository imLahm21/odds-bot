"""赛程同步回归测试：覆盖占位日期移出短窗口、队名更新与自动换季。"""

import os
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APIFOOTBALL_KEY", "offline-test-key")

from bot import api_client, db, scheduler  # noqa: E402


def _fixture_row(*, commence="2026-09-08T19:00:00+00:00",
                 home="Old Home", away="Old Away"):
    return {
        "fixture_id": 1635606,
        "league_id": 2,
        "league_name": "欧冠 Champions Lg",
        "season": 2026,
        "home_team": home,
        "away_team": away,
        "home_team_id": 575,
        "away_team_id": 541,
        "commence_utc": commence,
        "status": "NS",
    }


class TestFixtureApiQuery(unittest.TestCase):
    @patch.object(api_client, "api_get")
    def test_full_season_query_omits_date_window(self, api_get):
        api_get.return_value = {"response": []}

        api_client.fetch_fixtures(2, 2026)

        api_get.assert_called_once_with(
            "/fixtures", {"league": 2, "season": 2026})

    @patch.object(api_client, "api_get")
    def test_date_window_remains_available(self, api_get):
        api_get.return_value = {"response": []}

        api_client.fetch_fixtures(2, 2026, "2026-09-01", "2026-09-15")

        api_get.assert_called_once_with(
            "/fixtures",
            {"league": 2, "season": 2026,
             "from": "2026-09-01", "to": "2026-09-15"})


class TestFixtureUpsert(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(db.SCHEMA)

    def tearDown(self):
        self.conn.close()

    def test_moved_fixture_updates_date_and_team_names(self):
        db.upsert_fixtures(self.conn, [_fixture_row()])

        db.upsert_fixtures(self.conn, [_fixture_row(
            commence="2026-11-04T17:45:00+00:00",
            home="AEK Athens FC", away="Real Madrid")])

        actual = self.conn.execute(
            "SELECT home_team, away_team, commence_utc FROM fixtures "
            "WHERE fixture_id=1635606").fetchone()
        self.assertEqual(actual, (
            "AEK Athens FC", "Real Madrid", "2026-11-04T17:45:00+00:00"))


class TestTaskAFixtureSync(unittest.TestCase):
    @patch.object(scheduler.time, "sleep")
    @patch.object(scheduler.db, "checkpoint_wal")
    @patch.object(scheduler.db, "cleanup_old", return_value=(0, 0))
    @patch.object(scheduler.db, "upsert_fixtures", return_value=1)
    @patch.object(scheduler.parser, "parse_fixtures_response")
    @patch.object(scheduler.api_client, "fetch_fixtures")
    @patch.object(scheduler.db, "get_enabled_leagues")
    @patch.object(scheduler.db, "get_conn")
    def test_task_a_fetches_whole_season(self, get_conn, get_enabled_leagues,
                                         fetch_fixtures, parse_fixtures,
                                         upsert_fixtures, cleanup_old,
                                         checkpoint_wal, sleep):
        conn = MagicMock()
        get_conn.return_value = conn
        get_enabled_leagues.return_value = {
            2: ("欧冠 Champions Lg", 2026),
        }
        response = [{"fixture": {"id": 1635606}}]
        parsed = [_fixture_row(
            commence="2026-11-04T17:45:00+00:00",
            home="AEK Athens FC", away="Real Madrid")]
        fetch_fixtures.return_value = response
        parse_fixtures.return_value = parsed

        with patch.object(scheduler.db, "archive_old", return_value=(0, 0)) as archive_old, \
                patch.object(scheduler, "roll_seasons"):
            result = scheduler.task_a_update_fixtures()

        self.assertEqual(result, 1)
        archive_old.assert_called_once_with(conn, scheduler.config.CLEANUP_DAYS)
        fetch_fixtures.assert_called_once_with(2, 2026)
        parse_fixtures.assert_called_once_with(
            response, 2, "欧冠 Champions Lg", 2026)
        upsert_fixtures.assert_called_once_with(conn, parsed)
        cleanup_old.assert_called_once_with(conn, scheduler.config.CLEANUP_DAYS)
        checkpoint_wal.assert_called_once_with(conn)
        sleep.assert_called_once_with(scheduler.config.REQUEST_THROTTLE_SEC)
        conn.close.assert_called_once_with()


_NOW = datetime(2027, 2, 10, 6, 0, tzinfo=timezone.utc)


def _api_fixture(days: float, status: str = "NS") -> dict:
    """开球时间为 _NOW 之后 days 天的一场上游赛程。"""
    return {"fixture": {"id": 1, "date": (_NOW + timedelta(days=days)).isoformat(),
                        "status": {"short": status}}}


class TestSeasonApi(unittest.TestCase):
    @patch.object(api_client, "api_get")
    def test_current_seasons_come_from_one_request(self, api_get):
        api_get.return_value = {"response": [
            {"league": {"id": 169}, "seasons": [{"year": 2026, "current": False},
                                                 {"year": 2027, "current": True}]},
            {"league": {"id": 5}, "seasons": []}]}
        self.assertEqual(api_client.fetch_current_seasons(), {169: 2027})
        api_get.assert_called_once_with("/leagues", {"current": "true"})

    @patch.object(api_client, "api_get")
    def test_failure_is_distinct_from_no_fixtures(self, api_get):
        api_get.return_value = None
        self.assertEqual(api_client.fetch_current_seasons(), {})
        self.assertIsNone(api_client.fetch_season_fixtures(169, 2027))
        api_get.return_value = {"response": []}
        self.assertEqual(api_client.fetch_season_fixtures(169, 2027), [])


class TestSeasonRoll(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript(db.SCHEMA)
        self.fixtures = {}
        self.current = {}
        for target, attr, kw in (
                (scheduler, "_utc_now", {"return_value": _NOW}),
                (scheduler.time, "sleep", {}),
                (api_client, "fetch_current_seasons", {"side_effect": lambda: self.current})):
            patcher = patch.object(target, attr, **kw)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(api_client, "fetch_season_fixtures",
                               side_effect=lambda lid, yr: self.fixtures[(lid, yr)])
        self.fetch = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(scheduler, "_notify_admins")
        self.notify = patcher.start()
        self.addCleanup(patcher.stop)

    def _league(self, lid, name, season, enabled, current, old=None, new=None):
        self.conn.execute(
            "INSERT INTO watched_leagues (league_id, league_name, season, enabled) "
            "VALUES (?,?,?,?)", (lid, name, season, enabled))
        self.current[lid] = current
        self.fixtures[(lid, season)], self.fixtures[(lid, current)] = old, new

    def _state(self):
        return {lid: (season, enabled) for lid, season, enabled in self.conn.execute(
            "SELECT league_id, season, enabled FROM watched_leagues")}

    def test_finished_seasons_roll_and_admins_get_one_note(self):
        done = [_api_fixture(-90, "FT"), _api_fixture(-80, "CANC")]
        self._league(169, "中超 CSL", 2026, 1, 2027, done, [_api_fixture(24)])
        self._league(357, "Premier Division", 2026, 0, 2027, done, [_api_fixture(3)])

        rolled = scheduler.roll_seasons(self.conn)

        self.assertEqual(rolled, [(169, 2026, 2027), (357, 2026, 2027)])
        self.assertEqual(self._state(), {169: (2027, 1), 357: (2027, 0)})
        self.notify.assert_called_once()
        text = self.notify.call_args.args[0]
        self.assertIn("中超 CSL：2026 → 2027，下一场 2027-03-06", text)
        self.assertIn("（抓取未启用）", text)

    def test_up_to_date_or_newer_season_costs_no_extra_request(self):
        self._league(39, "英超 EPL", 2026, 1, 2026)
        self._league(98, "日职联 J1", 2028, 1, 2027)
        self.assertEqual(scheduler.roll_seasons(self.conn), [])
        self.assertEqual(self._state(), {39: (2026, 1), 98: (2028, 1)})
        self.fetch.assert_not_called()
        self.notify.assert_not_called()

    def test_waits_when_unsure(self):
        done, soon = [_api_fixture(-90, "FT")], [_api_fixture(20)]
        cases = {
            "旧赛季请求失败": (None, soon),
            "新赛季请求失败": (done, None),
            "新赛季还没有赛程": (done, []),
            "旧赛季还有比赛": ([_api_fixture(5)], soon),
            "旧赛季比赛正在踢": ([_api_fixture(-0.05, "2H")], soon),
            "旧赛季刚延期": ([_api_fixture(-2, "PST")], soon),
        }
        for name, (old, new) in cases.items():
            with self.subTest(name):
                self.conn.execute("DELETE FROM watched_leagues")
                self._league(169, "中超 CSL", 2026, 1, 2027, old, new)
                self.assertEqual(scheduler.roll_seasons(self.conn), [])
                self.assertEqual(self._state(), {169: (2026, 1)})
                self.notify.assert_not_called()

    def test_long_postponed_match_does_not_block(self):
        self._league(265, "智利甲 Primera", 2026, 1, 2027,
                     [_api_fixture(-60, "PST"), _api_fixture(-50, "NS")], [_api_fixture(4)])
        self.assertEqual(scheduler.roll_seasons(self.conn), [(265, 2026, 2027)])

    def test_admins_are_warned_when_new_season_starts_before_old_one_ends(self):
        self._league(169, "中超 CSL", 2026, 1, 2027, [_api_fixture(9)], [_api_fixture(3)])
        self._league(71, "巴西甲 Serie A", 2026, 0, 2027, [_api_fixture(9)], [_api_fixture(3)])
        self.assertEqual(scheduler.roll_seasons(self.conn), [])
        self.notify.assert_called_once()   # 停用的联赛不提醒
        self.assertIn("暂未自动切换", self.notify.call_args.args[0])
        self.assertEqual(self.notify.call_args.kwargs, {"dedup_key": "season_blocked_169"})


class TestTaskASeasonRoll(unittest.TestCase):
    """任务 A 与换季的衔接：同一轮就抓新赛季；检查出错不影响抓赛程。"""

    def _run(self, **roll):
        conn = sqlite3.connect(":memory:")
        conn.executescript(db.SCHEMA)
        conn.execute("INSERT INTO watched_leagues (league_id, league_name, season, enabled) "
                     "VALUES (169, '中超 CSL', 2026, 1)")
        with patch.object(scheduler, "roll_seasons", **roll), \
                patch.object(scheduler.db, "get_conn", return_value=conn), \
                patch.object(scheduler.db, "checkpoint_wal"), \
                patch.object(scheduler.time, "sleep"), \
                patch.object(api_client, "fetch_fixtures", return_value=[]) as fetch:
            scheduler.task_a_update_fixtures()
        return fetch

    def test_new_season_is_fetched_in_the_same_run(self):
        fetch = self._run(side_effect=lambda conn: db.set_league_season(conn, 169, 2027))
        fetch.assert_called_once_with(169, 2027)

    def test_roll_failure_keeps_fetching_the_stored_season(self):
        with self.assertLogs("odds_bot.scheduler", level="ERROR"):
            fetch = self._run(side_effect=RuntimeError("boom"))
        fetch.assert_called_once_with(169, 2026)


if __name__ == "__main__":
    unittest.main()

"""bot/fundamentals：开球截止（F1/F4）、积分榜按 id 匹配（F2）、单块失败隔离（F3）、
结构化标志（F5）、事实表数字（F6）。API 响应为按 API-Football 结构录制的样例
（tests/fixtures/fundamentals/），不发真实请求。"""

import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import analyzer, db, fundamentals  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "fundamentals"
KICKOFF = "2026-10-17T14:00:00Z"
HOME_ID, AWAY_ID = 55, 40          # Brentford vs Liverpool（fixture 1557428）
CSL_HOME, CSL_AWAY = 830, 833       # 北京国安 vs 上海申花


def _load(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _dispatch(overrides: dict | None = None):
    """按 (endpoint, 关键参数) 返回录制响应；overrides 里的值若是异常则抛出。"""
    overrides = overrides or {}
    recorded = {
        ("/fixtures", "last", HOME_ID): _load("recent_brentford.json"),
        ("/fixtures", "last", AWAY_ID): _load("recent_liverpool.json"),
        ("/fixtures", "next", HOME_ID): _load("next_brentford.json"),
        ("/fixtures", "next", AWAY_ID): {"response": []},
        ("/fixtures/headtohead", None, None): _load("h2h.json"),
        ("/standings", None, None): _load("standings_epl.json"),
        ("/injuries", None, None): _load("injuries.json"),
        ("/teams/statistics", None, HOME_ID): _load("stats_brentford.json"),
        ("/teams/statistics", None, AWAY_ID): {"response": {}},
    }

    def fake(endpoint, params=None, max_retries=3):
        params = params or {}
        mode = "last" if "last" in params and endpoint == "/fixtures" else (
            "next" if "next" in params else None)
        team = params.get("team")
        key = (endpoint, mode, team)
        exact = key                      # overrides 也可按 (endpoint, mode, team) 精确覆盖单队
        if key not in recorded:
            key = (endpoint, None, team) if (endpoint, None, team) in recorded else (endpoint, None, None)
        if exact in overrides:
            value = overrides[exact]
        else:
            value = overrides.get(endpoint, recorded.get(key, {"response": []}))
        if isinstance(value, Exception):
            raise value
        return value
    return fake


# 默认采集时刻放在开球前 30 分钟（赛前路径）；不要用开球后的时刻，F03 起那会走历史回放
NOW = datetime(2026, 10, 17, 13, 30, tzinfo=timezone.utc)


def _mem_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(db.SCHEMA)
    return conn


def _build(meta, overrides=None, now=None, reply=None):
    conn = _mem_conn()
    try:
        with (
            patch.object(db, "get_fixture_meta", return_value=meta),
            patch.object(fundamentals.api_client, "api_get",
                         side_effect=reply or _dispatch(overrides)),
        ):
            return fundamentals.build_fundamentals_ex(conn, 1557428, now=now or NOW)
    finally:
        conn.close()


def _facts(text: str) -> str:
    return text.split("【事实表】", 1)[1].split("\n【", 1)[0]


def _missing_line(text: str) -> str:
    return next((l for l in text.splitlines() if l.startswith("基本面缺块：")), "")


EPL_META = (1557428, 39, "Premier League", 2026, "Brentford", "Liverpool",
            HOME_ID, AWAY_ID, KICKOFF)
# 计划 4.2 固定输入：同联赛错误年份放在前面，确保按赛季匹配
LEAGUE_307 = {"response": [{"league": {"id": 307}, "seasons": [
    {"year": 2025, "coverage": {"injuries": True}},
    {"year": 2026, "coverage": {"standings": True, "injuries": False,
                                "fixtures": {"lineups": True}}},
]}]}
SAUDI_META = (1603089, 307, "Pro League", 2026, "Home FC", "Away FC",
              HOME_ID, AWAY_ID, KICKOFF)


def _beyond_window(team_id: int) -> dict:
    """一条晚于「开球 + 14 天」的后续赛程，使该队 14 天窗口可确认（窗口内 0 场）。"""
    return {"response": [{
        "fixture": {"id": 9000 + team_id, "date": "2026-11-20T15:00:00+00:00",
                    "status": {"short": "NS"}},
        "league": {"id": 307, "name": "Pro League"},
        "teams": {"home": {"id": team_id, "name": "X"}, "away": {"id": 1, "name": "Y"}},
        "goals": {"home": None, "away": None}}]}


def _spy(calls: list, overrides=None):
    inner = _dispatch(overrides)

    def fake(endpoint, params=None, max_retries=3):
        calls.append((endpoint, dict(params or {})))
        return inner(endpoint, params, max_retries)
    return fake


def _endpoints(calls: list) -> list:
    return [endpoint for endpoint, _ in calls]


class _Case(unittest.TestCase):
    def setUp(self):
        fundamentals._coverage_cache.clear()     # 覆盖缓存按进程保存，用例之间清空


class TestKickoffCutoff(_Case):
    def test_matches_after_kickoff_are_excluded(self):
        text, _ = _build(EPL_META)
        # 本场（10-17 1-2）及之后的比赛不得出现在近况里
        self.assertNotIn("2026-10-17 [Premier League] Brentford 1-2 Liverpool", text)
        recent_block = text.split("【Brentford 近 ", 1)[1].split("\n【", 1)[0]
        self.assertNotIn("2026-10-25", recent_block)
        self.assertNotIn("2026-10-17", recent_block)
        first = recent_block.split("\n")[1]
        self.assertIn("2026-10-10 [Premier League] Aston Villa 2-2 Brentford", first)
        h2h_block = text.split("【历史交锋", 1)[1].split("\n【", 1)[0]
        self.assertNotIn("2026-10-17", h2h_block)

    def test_unfinished_matches_are_skipped(self):
        text, _ = _build(EPL_META)
        self.assertNotIn("Postponed FC", text)

    def test_upcoming_only_after_kickoff(self):
        text, _ = _build(EPL_META)
        block = text.split("【Brentford 未来", 1)[1]
        self.assertNotIn("2026-10-17", block.split("\n【", 1)[0])
        self.assertIn("2026-10-25", block)


class TestStandingsById(_Case):
    def test_csl_rows_match_by_team_id_with_chinese_labels(self):
        meta = (1, 169, "Super League", 2026, "Beijing Guoan", "Shanghai Shenhua",
                CSL_HOME, CSL_AWAY, KICKOFF)
        overrides = {"/standings": _load("standings_csl.json")}
        text, flags = _build(meta, overrides)
        self.assertTrue(flags["has_standings"])
        self.assertIn("北京国安 积分30", text)
        self.assertIn("上海申花 积分28", text)
        self.assertIn("积分榜：主队 第6 积30 / 客队 第7 积28，差 +2 分", text)

    def test_focus_rows_carry_home_away_split_and_form(self):
        text, _ = _build(EPL_META)
        line = next(l for l in text.splitlines() if "Brentford 积分" in l)
        self.assertIn("主场 3-1-0 进9失3", line)
        self.assertIn("form WDLWW", line)


class TestBlockIsolation(_Case):
    def test_one_failing_block_keeps_the_others(self):
        text, flags = _build(EPL_META, {"/standings": RuntimeError("boom")})
        self.assertIn("【积分榜】拉取失败（RuntimeError）", text)
        self.assertFalse(flags["has_standings"])
        self.assertTrue(flags["has_form"])
        self.assertTrue(flags["has_h2h"])
        self.assertIn("【伤停】", text)
        self.assertIn("积分榜", flags["missing"])
        self.assertIn("积分榜", _missing_line(text))
        st = flags["blocks"]["standings"]
        self.assertEqual((st["status"], st["reason"], st["count"]),
                         ("error", "exception:RuntimeError", None))

    def test_injuries_none_is_request_failure(self):
        text, flags = _build(EPL_META, {"/injuries": None})
        inj = flags["blocks"]["injuries"]
        self.assertEqual((inj["status"], inj["reason"], inj["count"]),
                         ("error", "request_failed", None))
        self.assertFalse(flags["has_injuries"])
        self.assertIn("伤停", flags["missing"])
        self.assertIn("【伤停】拉取失败（请求失败）", text)
        self.assertIn("伤停：拉取失败（请求失败）", _facts(text))
        self.assertNotIn("0 人", text)
        self.assertNotIn("健康", text)
        self.assertNotIn("【伤停】（", text)

    def test_injuries_empty_is_success_without_records(self):
        text, flags = _build(EPL_META, {"/injuries": {"response": []}})
        inj = flags["blocks"]["injuries"]
        self.assertEqual((inj["status"], inj["reason"], inj["count"], inj["coverage"]),
                         ("empty", "empty_response", 0, "unknown"))
        # F02 接入联赛覆盖前，覆盖未知 + 空列表不能当作伤停齐全
        self.assertFalse(flags["has_injuries"])
        self.assertIn("伤停：接口成功，无记录", _facts(text))
        self.assertIn("健康情况未知", text)
        self.assertNotIn("【伤停】拉取失败", text)
        self.assertNotIn("0 人", text)

    def test_empty_injuries_complete_only_when_coverage_confirmed(self):
        empty = fundamentals.BlockStatus("empty", "empty_response", 0, 0)
        block, by_team, complete = fundamentals._injury_block(
            [], empty, HOME_ID, AWAY_ID, coverage=True)
        self.assertTrue(complete)
        self.assertEqual((block["status"], block["coverage"]), ("empty", "true"))
        self.assertEqual(by_team, {HOME_ID: [], AWAY_ID: []})
        _, _, unknown = fundamentals._injury_block([], empty, HOME_ID, AWAY_ID)
        self.assertFalse(unknown)

    def test_injuries_of_another_fixture_are_an_error(self):
        foreign = {"response": [{"fixture": {"id": 999}, "team": {"id": HOME_ID},
                                 "player": {"name": "Other"}}]}
        text, flags = _build(EPL_META, {"/injuries": foreign})
        self.assertEqual(flags["blocks"]["injuries"]["reason"], "foreign_fixture")
        self.assertFalse(flags["has_injuries"])
        self.assertNotIn("Other", text)

    def test_unrelated_teams_cannot_supply_evidence(self):
        wrong = {"response": [_fx(11, _days(-3), HOME_ID, 999, "FT", (3, 0))]}
        _, flags = _build(SAUDI_META, {
            "/leagues": {"response": [{"league": {"id": 307}, "seasons": [
                {"year": 2026, "coverage": {"injuries": True}}]}]},
            "/injuries": {"response": [{"team": {"id": 999}, "player": {"name": "Other"}}]},
            "/fixtures/headtohead": wrong,
            ("/fixtures", "last", AWAY_ID): wrong,
        })
        for key in ("form", "h2h", "injuries"):
            self.assertFalse(flags["has_" + key], key)
        self.assertEqual(flags["blocks"]["injuries"]["status"], "error")

    def test_one_side_recent_failure_keeps_the_other_side(self):
        text, flags = _build(EPL_META, {("/fixtures", "last", AWAY_ID): None})
        form = flags["blocks"]["form"]
        self.assertEqual(form["status"], "partial")
        self.assertEqual(form["home"]["status"], "ok")
        self.assertEqual((form["away"]["status"], form["away"]["reason"], form["away"]["count"]),
                         ("error", "request_failed", None))
        self.assertFalse(flags["has_form"])
        self.assertIn("近况", flags["missing"])
        facts = _facts(text)
        self.assertIn("主队 Brentford 近5场 3胜1平1负 进8失4", facts)
        self.assertIn("客队 Liverpool 近况：未获得（请求失败）", facts)
        self.assertIn("客队 未获得", facts)            # 休息天数不得写成 0
        self.assertNotIn("近0场", text)
        self.assertIn("\n【近况可用侧】主\n", text)
        # 完整度为 False，但已有主队近况仍应加载近况规则
        self.assertEqual(analyzer.fund_has(text), (True, True))

    def test_both_schedules_failing_is_one_missing_block(self):
        text, flags = _build(EPL_META, {("/fixtures", "next", HOME_ID): None,
                                        ("/fixtures", "next", AWAY_ID): None})
        self.assertEqual(flags["blocks"]["schedule"]["status"], "error")
        self.assertFalse(flags["has_schedule"])
        self.assertEqual(flags["missing"].count("赛程"), 1)
        self.assertIn("本场扣 3 分", _missing_line(text))
        self.assertIn("未来 14 天赛程：主队 拉取失败（请求失败） / 客队 拉取失败（请求失败）",
                      _facts(text))
        self.assertNotIn("0 场", text)

    def test_third_place_ranking_does_not_join_different_groups(self):
        tables = [[{"rank": rank, "points": 6 - rank, "team": {"id": tid, "name": str(tid)}}
                   for rank, tid in enumerate(ids, 1)]
                  for ids in ((1, 2, HOME_ID, 3), (4, 5, AWAY_ID, 6), (HOME_ID, AWAY_ID, 7, 8, 9))]
        text, flags = _build(EPL_META, {"/standings": {"response": [{"league": {"standings": tables}}]}})
        self.assertFalse(flags["has_standings"])
        self.assertIn("主队 第3 积3 / 客队 第3 积3，两队不在同一张积分榜，不计算积分差", _facts(text))

    def test_standings_matching_only_home_is_partial(self):
        table = _load("standings_epl.json")
        rows = table["response"][0]["league"]["standings"][0]
        table["response"][0]["league"]["standings"][0] = [
            r for r in rows if r["team"]["id"] != AWAY_ID]
        text, flags = _build(EPL_META, {"/standings": table})
        st = flags["blocks"]["standings"]
        self.assertEqual((st["status"], st["away"]["status"], st["away"]["reason"]),
                         ("partial", "empty", "not_found"))
        self.assertFalse(flags["has_standings"])
        facts = _facts(text)
        self.assertIn("积分榜：主队 第8 积15 / 客队 未找到，不计算积分差", facts)
        self.assertNotIn("差 +", facts)                       # 两队之间不算积分差
        self.assertNotIn("差 -", facts)

    def test_all_requests_returning_none(self):
        text, flags = _build(EPL_META, reply=lambda *a, **k: None)
        self.assertEqual(flags["missing"], ["近况", "交锋", "赛程", "积分榜", "伤停"])
        for key in ("form", "h2h", "schedule", "standings", "injuries"):
            self.assertEqual(flags["blocks"][key]["status"], "error", key)
            self.assertIsNone(flags["blocks"][key]["count"], key)
        self.assertIn("本场扣 15 分", _missing_line(text))
        self.assertIn("【积分榜】拉取失败（请求失败）", text)
        self.assertNotIn("近0场", text)
        self.assertNotIn("0 人", text)
        self.assertNotIn("Player A", text)


class TestFlagsAndFacts(_Case):
    def test_flag_line_round_trips(self):
        text, flags = _build(EPL_META)
        parsed = fundamentals.parse_flags(text)
        keys = [key for key, _ in fundamentals._BLOCK_KEYS] + ["missing"]
        self.assertEqual({k: parsed[k] for k in keys}, {k: flags[k] for k in keys})
        self.assertEqual(analyzer.fund_has(text), (True, True))

    def test_blocks_keep_counts_before_and_after_filtering(self):
        _, flags = _build(EPL_META)
        blocks = flags["blocks"]
        # 近况：接口 8 行，开球前已完场 5 场
        self.assertEqual(blocks["form"]["home"],
                         {"status": "ok", "reason": None, "count": 5, "raw_count": 8})
        self.assertEqual(blocks["h2h"], {"status": "ok", "reason": None, "count": 3, "raw_count": 4})
        # 主队赛程只列到窗口内，客队成功返回空列表：都不能确认未来 14 天
        self.assertEqual(blocks["schedule"]["home"],
                         {"status": "partial", "reason": "window_unconfirmed", "count": 2,
                          "raw_count": 3})
        self.assertEqual(blocks["schedule"]["away"],
                         {"status": "empty", "reason": "empty_response", "count": 0, "raw_count": 0})
        self.assertFalse(flags["has_schedule"])
        self.assertEqual((blocks["stats"]["home"]["status"], blocks["stats"]["away"]["status"]),
                         ("ok", "empty"))
        self.assertEqual(blocks["lineups"]["status"], "empty")

    def test_schedule_window_wording(self):
        text, _ = _build(EPL_META)
        self.assertIn("未来 14 天赛程：主队 已知至少 2 场，窗口覆盖未确认（其中其他赛事 1 场）"
                      " / 客队 没有可核对的后续赛程", _facts(text))

    def test_keyword_fallback_ignores_fixed_hints(self):
        # 无标志行、只有固定提示语的文本：旧判据会恒为真（F5）
        text = fundamentals._CONTEXT_HINT + "\n" + fundamentals._TAIL_NOTE
        self.assertEqual(analyzer.fund_has(text), (False, False))
        self.assertEqual(analyzer.fund_has("历史交锋 3胜 近况 2胜"), (True, True))

    def test_fact_table_numbers(self):
        text, _ = _build(EPL_META)
        facts = _facts(text)
        # Brentford 开球前 5 场：W2-1, D2-2, L0-1, W3-0, W1-0（自新到旧）
        self.assertIn("主队 Brentford 近5场 3胜1平1负 进8失4", facts)
        self.assertIn("主场 3场 2胜0平1负 进3失2", facts)   # 2-1 胜、0-1 负、1-0 胜
        self.assertIn("近5场 form WWLWD（左旧右新）", facts)
        self.assertIn("休息天数：主队 7 天", facts)
        self.assertIn("交锋 近3场（主队视角）0胜1平2负，场均总进球 3.0，平局率 33%", facts)
        self.assertIn("伤停：主队 2 人（含 Player A、Player B） / 客队 1 人（含 Player C）", facts)
        self.assertIn("积分榜：主队 第8 积15 / 客队 第2 积22，差 -7 分", facts)

    def test_lineups_only_requested_near_kickoff(self):
        calls = []

        def spy(endpoint, params=None, max_retries=3):
            calls.append(endpoint)
            return {"response": []}
        conn = _mem_conn()
        self.addCleanup(conn.close)
        with (
            patch.object(db, "get_fixture_meta", return_value=EPL_META),
            patch.object(fundamentals.api_client, "api_get", side_effect=spy),
        ):
            fundamentals.build_fundamentals_ex(
                conn, 1, now=datetime(2026, 10, 16, tzinfo=timezone.utc))
            self.assertNotIn("/fixtures/lineups", calls)
            fundamentals.build_fundamentals_ex(
                conn, 1, now=datetime(2026, 10, 17, 13, 0, tzinfo=timezone.utc))
            self.assertIn("/fixtures/lineups", calls)

    def test_lineup_status_and_no_empty_formation_line(self):
        _, far = _build(EPL_META, now=datetime(2026, 10, 16, tzinfo=timezone.utc))
        self.assertEqual(far["blocks"]["lineups"]["status"], "not_due")
        self.assertIsNone(far["blocks"]["lineups"]["count"])
        lineups = {"response": [
            {"team": {"id": HOME_ID}, "formation": "4-3-3",
             "startXI": [{"player": {"name": f"H{i}"}} for i in range(11)]},
            {"team": {"id": AWAY_ID}, "formation": None, "startXI": []},
        ]}
        text, flags = _build(EPL_META, {"/fixtures/lineups": lineups})
        lu = flags["blocks"]["lineups"]
        self.assertEqual((lu["status"], lu["home"]["count"], lu["away"]["status"]),
                         ("partial", 11, "empty"))
        self.assertIn("Brentford 阵型 4-3-3：H0", text)
        self.assertNotIn("Liverpool 阵型", text)
        self.assertNotIn("—：", text)


class TestLeagueCoverage(_Case):
    def test_unsupported_injuries_are_not_requested(self):
        calls = []
        overrides = {"/leagues": LEAGUE_307,
                     ("/fixtures", "next", HOME_ID): _beyond_window(HOME_ID),
                     ("/fixtures", "next", AWAY_ID): _beyond_window(AWAY_ID)}
        text, flags = _build(SAUDI_META, reply=_spy(calls, overrides))
        endpoints = _endpoints(calls)
        self.assertNotIn("/injuries", endpoints)
        self.assertEqual([p for e, p in calls if e == "/leagues"], [{"id": 307, "season": 2026}])
        inj = flags["blocks"]["injuries"]
        self.assertEqual((inj["status"], inj["reason"], inj["count"], inj["coverage"]),
                         ("unsupported", "coverage_false", None, "false"))
        self.assertEqual({k: flags["coverage"][k] for k in ("standings", "injuries", "lineups")},
                         {"standings": "true", "injuries": "false", "lineups": "true"})
        # 其他四块齐全时只缺伤停一块，按旧表扣 3 分；不支持不算接口故障
        self.assertEqual(flags["missing"], ["伤停"])
        self.assertIn("本场扣 3 分", _missing_line(text))
        self.assertIn("伤停：本赛事该赛季不覆盖伤停（联赛 307 / 2026 赛季，未请求）", _facts(text))
        self.assertNotIn("拉取失败", text)
        self.assertNotIn("0 人", text)

    def test_coverage_is_matched_and_cached_per_season(self):
        calls = []
        reply = _spy(calls, {"/leagues": LEAGUE_307})
        clock = [1000.0]
        meta_2025 = SAUDI_META[:3] + (2025,) + SAUDI_META[4:]

        def leagues():
            return [p["season"] for e, p in calls if e == "/leagues"]
        with patch.object(fundamentals, "_clock", lambda: clock[0]):
            _build(SAUDI_META, reply=reply)
            _build(SAUDI_META, reply=reply)
            self.assertEqual(leagues(), [2026])               # 同年两次只查一次覆盖
            self.assertNotIn("/injuries", _endpoints(calls))
            text, flags = _build(meta_2025, reply=reply)      # 不复用 2026 的 false
            self.assertEqual(leagues(), [2026, 2025])
            self.assertEqual(_endpoints(calls).count("/injuries"), 1)
            self.assertEqual(flags["coverage"]["injuries"], "true")
            self.assertIn("Player A", text)
            clock[0] += 24 * 3600 + 1                         # 过期后重新查询
            _build(SAUDI_META, reply=reply)
            self.assertEqual(leagues(), [2026, 2025, 2026])

    def test_unknown_coverage_keeps_requesting_real_data(self):
        wrong_year = {"response": [{"league": {"id": 307}, "seasons": [
            {"year": 2025, "coverage": {"injuries": False}}]}]}
        no_field = {"response": [{"league": {"id": 307}, "seasons": [
            {"year": 2026, "coverage": {"standings": True}}]}]}
        for name, leagues, cached in (("none", None, False), ("wrong_year", wrong_year, False),
                                      ("no_field", no_field, True)):
            with self.subTest(name):
                fundamentals._coverage_cache.clear()
                calls = []
                reply = _spy(calls, {"/leagues": leagues})
                text, flags = _build(SAUDI_META, reply=reply)
                self.assertIn("/injuries", _endpoints(calls))
                self.assertEqual(flags["coverage"]["injuries"], "unknown")
                self.assertEqual(flags["blocks"]["injuries"]["status"], "ok")
                self.assertTrue(flags["has_injuries"])
                self.assertIn("Player A", text)
                _build(SAUDI_META, reply=reply)
                # 请求失败、找不到该赛季都不缓存；有效匹配（仅缺字段）才缓存
                self.assertEqual(_endpoints(calls).count("/leagues"), 1 if cached else 2)
        fundamentals._coverage_cache.clear()
        self.assertIn("【联赛覆盖】拉取失败（请求失败），覆盖按未确认处理", _build(
            SAUDI_META, {"/leagues": None})[0])

    def test_confirmed_coverage_makes_empty_injuries_complete(self):
        epl = {"response": [{"league": {"id": 39}, "seasons": [{"year": 2026, "coverage": {
            "standings": True, "injuries": True, "fixtures": {"lineups": True}}}]}]}
        text, flags = _build(EPL_META, {"/leagues": epl, "/injuries": {"response": []}})
        self.assertEqual(flags["blocks"]["injuries"]["status"], "empty")
        self.assertTrue(flags["has_injuries"])
        self.assertNotIn("伤停", flags["missing"])
        self.assertIn("伤停：接口成功，无记录；健康情况未知", _facts(text))
        self.assertNotIn("联赛覆盖未确认", text)
        self.assertNotIn("拉取失败", text)

    def test_unsupported_standings_and_lineups_are_skipped(self):
        cov = {"response": [{"league": {"id": 39}, "seasons": [{"year": 2026, "coverage": {
            "standings": False, "injuries": True, "fixtures": {"lineups": False}}}]}]}
        calls = []
        text, flags = _build(EPL_META, reply=_spy(calls, {"/leagues": cov}))
        self.assertNotIn("/standings", _endpoints(calls))
        self.assertNotIn("/fixtures/lineups", _endpoints(calls))   # 已在首发窗口内
        self.assertEqual(flags["blocks"]["standings"]["status"], "unsupported")
        self.assertEqual(flags["blocks"]["lineups"]["status"], "unsupported")
        self.assertFalse(flags["has_standings"])
        self.assertIn("【积分榜】本赛事该赛季不覆盖积分榜（联赛 39 / 2026 赛季，未请求）", text)

    def test_missing_league_or_season_skips_only_dependent_requests(self):
        meta = EPL_META[:1] + (None, "Unknown Cup", None) + EPL_META[4:]
        calls = []
        text, flags = _build(meta, reply=_spy(calls))
        endpoints = _endpoints(calls)
        for skipped in ("/leagues", "/standings", "/teams/statistics"):
            self.assertNotIn(skipped, endpoints)
        self.assertIn("/fixtures/headtohead", endpoints)
        self.assertIn("/injuries", endpoints)
        st = flags["blocks"]["standings"]
        self.assertEqual((st["status"], st["reason"], st["count"]),
                         ("error", "missing_meta", None))
        self.assertEqual(flags["coverage"]["reason"], "missing_meta")
        self.assertTrue(flags["has_form"])
        self.assertIn("【积分榜】未请求（缺联赛或赛季元数据）", text)


def _league_table(drop: int | None = None) -> list:
    """计划 6.2 的完整常规联赛表：10 队各主客 10 场；主场合计 100 场进 150 失 120，
    客场合计 100 场进 120 失 150。主队（55）主场进 18 失 10，客队（40）客场进 9 失 14。"""
    others = [100 + i for i in range(8)]
    home_parts = {HOME_ID: (18, 10), AWAY_ID: (12, 14)}
    away_parts = {AWAY_ID: (9, 14), HOME_ID: (15, 16)}
    for tid in others:
        home_parts[tid], away_parts[tid] = (15, 12), (12, 15)
    rows = []
    for rank, tid in enumerate([HOME_ID, AWAY_ID] + others, start=1):
        if tid == drop:
            continue
        (hf, ha), (af, aa) = home_parts[tid], away_parts[tid]
        rows.append({"rank": rank, "team": {"id": tid, "name": f"T{tid}"}, "points": 30 - rank,
                     "goalsDiff": hf + af - ha - aa, "all": {"played": 20},
                     "home": {"played": 10, "goals": {"for": hf, "against": ha}},
                     "away": {"win": 4, "draw": 3, "lose": 3,
                              "goals": {"for": af, "against": aa}}})
    return [rows]


FORM_KW = dict(fixture_id=1557428, league_id=39, league_name="Premier League", season=2026,
               home_id=HOME_ID, away_id=AWAY_ID, captured_utc="2026-10-17T13:30:00.000000Z")
ALL_TEAMS = {HOME_ID, AWAY_ID} | {100 + i for i in range(8)}


class TestFormSnapshot(_Case):
    def test_complete_table_produces_model_input(self):
        snap, status = fundamentals.make_form_snapshot(
            _league_table(), expected_team_ids=ALL_TEAMS, **FORM_KW)
        self.assertEqual(status, "ok")
        meta = {k: v for k, v in FORM_KW.items() if k != "league_name"}
        self.assertEqual(snap, {**meta, "league_games": 100, "league_home_goals": 150,
                                "league_away_goals": 120, "home_played": 10, "home_gf": 18,
                                "home_ga": 10, "away_played": 10, "away_gf": 9, "away_ga": 14})
        shuffled = [list(reversed(_league_table()[0]))]          # 行顺序不影响结果
        self.assertEqual(fundamentals.make_form_snapshot(
            shuffled, expected_team_ids=ALL_TEAMS, **FORM_KW)[0], snap)

    def test_incomplete_or_unverified_tables_are_not_model_input(self):
        dropped = _league_table(drop=105)
        self.assertEqual(fundamentals.make_form_snapshot(
            dropped, expected_team_ids=ALL_TEAMS, **FORM_KW), (None, "incomplete_table"))
        self.assertEqual(fundamentals.make_form_snapshot(_league_table(), **FORM_KW),
                         (None, "unverified_size"))
        self.assertEqual(fundamentals.make_form_snapshot(
            _league_table(), expected_team_ids=ALL_TEAMS, **{**FORM_KW, "league_id": 307}),
            (None, "unsupported_competition"))
        self.assertEqual(fundamentals.make_form_snapshot(
            _league_table() * 2, expected_team_ids=ALL_TEAMS, **FORM_KW),
            (None, "unsupported_competition"))
        self.assertEqual(fundamentals.make_form_snapshot(
            None, expected_team_ids=ALL_TEAMS, **FORM_KW), (None, "missing_table"))
        no_goals = _league_table()
        del no_goals[0][3]["home"]["goals"]["for"]                 # 缺进球不能当 0
        self.assertEqual(fundamentals.make_form_snapshot(
            no_goals, expected_team_ids=ALL_TEAMS, **FORM_KW), (None, "incomplete_table"))

    def test_small_samples_are_insufficient(self):
        table = _league_table()
        for row in table[0]:
            row["home"]["played"] = 2
            row["away"] = {"played": 2, "goals": row["away"]["goals"]}
        self.assertEqual(fundamentals.make_form_snapshot(
            table, expected_team_ids=ALL_TEAMS, **FORM_KW), (None, "insufficient_history"))

    def test_build_shows_full_table_and_keeps_model_input_separate(self):
        conn = _mem_conn()
        self.addCleanup(conn.close)
        conn.executemany(
            "INSERT INTO fixtures (fixture_id, league_id, season, home_team, away_team, "
            "home_team_id, away_team_id, commence_utc) VALUES (?,?,?,?,?,?,?,?)",
            [(i, 39, 2026, "H", "A", tid, None, KICKOFF) for i, tid in enumerate(ALL_TEAMS)])
        standings = {"response": [{"league": {"standings": _league_table()}}]}

        def build(overrides):
            with (patch.object(db, "get_fixture_meta", return_value=EPL_META),
                  patch.object(fundamentals.api_client, "api_get",
                               side_effect=_dispatch(overrides))):
                return fundamentals.build_fundamentals_ex(conn, 1557428, now=NOW)
        # 录制的 Brentford 赛季统计与这张合成表主场数字冲突：模型输入不混用两表
        _, conflict = build({"/standings": standings})
        self.assertEqual((conflict["form_snapshot"], conflict["form_status"]),
                         (None, "source_conflict"))
        text, flags = build({"/standings": standings, "/teams/statistics": {"response": {}}})
        self.assertEqual(flags["form_status"], "ok")
        self.assertEqual(flags["form_snapshot"]["captured_utc"], "2026-10-17T13:30:00.000000Z")
        block = text.split("【积分榜（完整排名", 1)[1].split("\n【", 1)[0]
        self.assertIn("10. T107 赛20 积20", block)               # 非焦点球队也完整列出
        self.assertIn("未提供区位边界", block)
        # 录制样本只有 7 行节选：能展示两队，但不能当完整表算联赛均值
        _, sample = _build(EPL_META)
        self.assertTrue(sample["has_standings"])
        self.assertEqual((sample["form_snapshot"], sample["form_status"]),
                         (None, "incomplete_table"))

    def test_gap_and_zone_lines_use_upstream_boundaries(self):
        table = _league_table()[0]
        for row in table:
            row["description"] = ("Promotion - Champions League" if row["rank"] <= 1 else
                                  "Relegation - Championship" if row["rank"] >= 9 else None)
        text = fundamentals._standings_text([table], HOME_ID, AWAY_ID)
        away_line = next(l for l in text.splitlines() if l.startswith("  T40："))
        self.assertIn("距上一名 第1 T55 差 -1 分", away_line)
        self.assertIn("距上方区位（第1 Promotion - Champions League）差 -1 分", away_line)
        self.assertIn("距安全线（第8 T105）+6 分，已赛差 +0", away_line)


def _recent(team_id, venue, games, start=1):
    """API 形状的近况：team 在 venue 主/客场对 opponent 的已完场比赛（同联赛同赛季）。"""
    out = []
    for i, (opponent, gf, ga) in enumerate(games, start=start):
        home, away = (team_id, opponent) if venue == "home" else (opponent, team_id)
        goals = {"home": gf, "away": ga} if venue == "home" else {"home": ga, "away": gf}
        out.append({"fixture": {"id": 9000 + i, "date": f"2026-10-{i:02d}T14:00:00+00:00",
                                "status": {"short": "FT"}},
                    "league": {"id": 39, "season": 2026},
                    "teams": {"home": {"id": home}, "away": {"id": away}}, "goals": goals})
    return out


class TestFormModel(_Case):
    def setUp(self):
        from bot import form_model
        self.fm = form_model
        data, status = fundamentals.make_form_snapshot(_league_table(), expected_team_ids=ALL_TEAMS,
                                                       **FORM_KW)
        self.snap, why = form_model.usable_snapshot(data, status, KICKOFF)
        self.assertEqual(why, "ok")

    def test_plan_numeric_example(self):
        lam_h, lam_a = self.fm.fundamental_lambdas(self.snap)
        self.assertAlmostEqual(lam_h, 1.62444444, places=8)
        self.assertAlmostEqual(lam_a, 0.88888889, places=8)

    def test_average_teams_restore_league_means(self):
        from dataclasses import replace
        avg = replace(self.snap, home_gf=15, home_ga=12, away_gf=12, away_ga=15)
        lam_h, lam_a = self.fm.fundamental_lambdas(avg)
        self.assertAlmostEqual(lam_h, 1.5, places=12)
        self.assertAlmostEqual(lam_a, 1.2, places=12)

    def test_snapshot_must_be_pre_kickoff_and_complete(self):
        data = {k: getattr(self.snap, k) for k in self.snap.__dataclass_fields__}
        self.assertEqual(self.fm.usable_snapshot(None, "missing_table", KICKOFF), (None, "missing_table"))
        self.assertEqual(self.fm.usable_snapshot(None, None, KICKOFF), (None, "missing_snapshot"))
        late = {**data, "captured_utc": "2026-10-17T14:00:00Z"}
        self.assertEqual(self.fm.usable_snapshot(late, "ok", KICKOFF), (None, "post_kickoff"))
        partial = {k: v for k, v in data.items() if k != "away_ga"}
        self.assertEqual(self.fm.usable_snapshot(partial, "ok", KICKOFF), (None, "missing_snapshot"))

    def test_changing_every_price_leaves_the_independent_model_unchanged(self):
        from bot import candidates, market_facts
        from test_goal_pricing import market_csv
        pin = candidates.PricingInput(form_snapshot=self.snap, form_status="ok")
        tables = []
        for books in ({"Bet365": 0.0, "Pinnacle": 0.02}, {"Bet365": 0.15, "Pinnacle": -0.1}):
            quotes = market_facts.rows_from_csv(market_csv(books=books))
            tables.append(candidates.build_table_from_quotes(quotes, "Premier League", "H", "A",
                                                             pricing_input=pin))
        a, b = tables
        self.assertEqual((a.meta["lam_home_fund"], a.meta["lam_away_fund"]),
                         (b.meta["lam_home_fund"], b.meta["lam_away_fund"]))
        self.assertNotEqual(a.meta["lam_home"], b.meta["lam_home"])
        fund_a = {r.key: r.s_fund for r in a.priced}
        for row in b.priced:
            if row.key in fund_a:
                self.assertEqual(row.s_fund, fund_a[row.key])
        draw = next(r for r in a.priced if r.key == ("h2h", "draw", None))
        self.assertAlmostEqual(draw.edge_fund, draw.p_fund * draw.odds_ref - 1, places=12)

    def test_team_totals_and_mirrors_use_marginals(self):
        lam_h, lam_a = self.fm.fundamental_lambdas(self.snap)
        m = self.fm.fund_matrix(lam_h, lam_a)
        over = self.fm.fund_states(m, "ou_home", "over", 1.5)
        import math
        p_le1 = math.exp(-lam_h) * (1 + lam_h)                 # rho=0：主队进球就是泊松边际
        self.assertAlmostEqual(over["win"], 1 - p_le1, places=7)
        under = self.fm.fund_states(m, "ou_home", "under", 1.5)
        self.assertAlmostEqual(under["win"], p_le1, places=7)
        home = self.fm.fund_states(m, "ah", "home", -0.75)
        away = self.fm.fund_states(m, "ah", "away", 0.75)
        self.assertEqual(away["half_lose"], home["half_win"])

    def test_missing_snapshot_reason_is_kept_without_default_lambdas(self):
        from bot import candidates, market_facts
        from test_goal_pricing import market_csv
        pin = candidates.PricingInput(form_snapshot=None, form_status="insufficient_history")
        t = candidates.build_table_from_quotes(market_facts.rows_from_csv(market_csv()), "Premier League",
                                               "H", "A", pricing_input=pin)
        self.assertEqual(t.meta["fund_status"], "insufficient_history")
        self.assertNotIn("lam_home_fund", t.meta)
        self.assertTrue(all(r.s_fund is None and r.edge_fund is None for r in t.priced))

    def test_f1_average_opponents_keep_actual_goals(self):
        table = _league_table()[0]
        home = _recent(HOME_ID, "home", [(100, 2, 0), (101, 1, 1), (102, 3, 1)])
        away = _recent(AWAY_ID, "away", [(103, 0, 2), (104, 1, 1), (105, 1, 0)], start=4)
        lams, detail = self.fm.recent_adjusted_lambdas(self.snap, table, home, away, KICKOFF)
        self.assertEqual(detail["status"], "ok")
        for g in detail["games"]["home"] + detail["games"]["away"]:
            self.assertAlmostEqual(g["adj_for"], g["score"][0], places=12)
            self.assertAlmostEqual(g["adj_against"], g["score"][1], places=12)
        hgf = 0.8 * 1.7 + 0.2 * 2.0
        hga = 0.8 * (16 / 15) + 0.2 * (2 / 3)
        agf = 0.8 * 1.0 + 0.2 * (2 / 3)
        aga = 0.8 * (21.5 / 15) + 0.2 * 1.0
        self.assertAlmostEqual(lams[0], hgf * aga / 1.5, places=12)
        self.assertAlmostEqual(lams[1], agf * hga / 1.2, places=12)
        short, detail = self.fm.recent_adjusted_lambdas(self.snap, table, home[:2], away, KICKOFF)
        self.assertIsNone(short)
        self.assertEqual(detail["status"], "insufficient_recent")


class TestHistoryPrices(_Case):
    """F05：近况/交锋里的历史比赛关联本库赛前末次 1X2，不新增请求。"""

    def setUp(self):
        super().setUp()
        self.conn = _mem_conn()
        self.addCleanup(self.conn.close)
        fixtures = [
            (1557428, 55, 40, KICKOFF),                    # 本场
            (780900, 55, 36, "2026-10-03T14:00:00Z"),      # Brentford 主场 vs Fulham
            (8424223, 45, 55, "2026-10-03T14:00:00Z"),     # 本库开球时间与接口不一致
            (4656407, 55, 39, "2026-09-13T14:00:00Z"),     # 只有 1 家报价
        ]
        self.conn.executemany(
            "INSERT INTO fixtures (fixture_id, league_id, league_name, season, home_team, "
            "away_team, home_team_id, away_team_id, commence_utc, status) "
            "VALUES (?, 39, 'Premier League', 2026, 'H', 'A', ?, ?, ?, 'FT')", fixtures)
        self.conn.execute("UPDATE fixtures SET status='NS' WHERE fixture_id=1557428")
        quotes = [(780900, 8, "2026-10-03T12:00:00Z"), (780900, 4, "2026-10-03T13:00:00Z"),
                  (8424223, 8, "2026-09-20T13:00:00Z"), (4656407, 4, "2026-09-13T13:30:00Z")]
        self.conn.executemany(
            "INSERT INTO odds_history (fixture_id, snapshot_utc, bookmaker_id, bookmaker, market, "
            "home_odds, draw_odds, away_odds) VALUES (?, ?, ?, 'B', 'h2h', 2.0, 3.0, 6.0)",
            [(fid, ts, book) for fid, book, ts in quotes])
        self.conn.commit()

    def test_devig_and_perspective(self):
        from bot.candidates import _avg_devig
        probs = _avg_devig([(2.0, 3.0, 6.0), (2.0, 3.0, 6.0)])
        self.assertEqual([round(p, 4) for p in probs], [0.5, 0.3333, 0.1667])
        away_game = {"fixture": {"id": 1}, "teams": {"home": {"id": 9}, "away": {"id": 55}}}
        note = fundamentals._price_note(away_game, 55, {1: {"probs": probs, "books": 2}})
        self.assertIn("本队胜 17%", note)                   # 当前队作客读客胜 16.67%

    def test_build_links_local_prices_and_reports_coverage(self):
        calls = []
        with patch.object(fundamentals.api_client, "api_get", side_effect=_spy(calls)):
            text, flags = fundamentals.build_fundamentals_ex(self.conn, 1557428, now=NOW)
        block = flags["blocks"]["history_prices"]
        self.assertEqual({k: block[k] for k in ("eligible", "any", "multi", "bet365",
                                                "unmatched", "kickoff_mismatch")},
                         {"eligible": 10, "any": 2, "multi": 1, "bet365": 1,
                          "unmatched": 7, "kickoff_mismatch": 1})
        self.assertEqual(block["status"], "partial")
        self.assertIn("Brentford 2-1 Fulham  (胜)｜本库赛前末次报价：本队胜 50%（2 家去抽水）", text)
        self.assertIn("Wolves  (胜)｜本库赛前末次报价：仅 1 家 2.0/3.0/6.0，非多庄估计", text)
        self.assertIn("多庄估计 1/10，Bet365 三项 1/10，任一报价 2/10", _facts(text))
        self.assertNotIn("99家平均终指", text)
        self.assertFalse(any(e.startswith("/odds") for e in _endpoints(calls)))   # 不新开请求

    def test_no_local_prices_keeps_the_record(self):
        _, flags = _build(EPL_META)
        text, _ = _build(EPL_META)
        self.assertIn("战绩已获取，本库赛前末次报价可用 0/10", _facts(text))
        self.assertTrue(flags["has_form"])


def _fx(fid, when, home=HOME_ID, away=1, status="NS", goals=(None, None), league=39,
        season=2026, fulltime=None):
    return {"fixture": {"id": fid, "date": when, "status": {"short": status}},
            "league": {"id": league, "name": f"L{league}", "season": season},
            "teams": {"home": {"id": home, "name": f"T{home}"},
                      "away": {"id": away, "name": f"T{away}"}},
            "goals": {"home": goals[0], "away": goals[1]},
            "score": {"fulltime": {"home": fulltime[0], "away": fulltime[1]}
                      if fulltime else None}}


def _days(n, hours=0):
    return (datetime(2026, 10, 17, 14, tzinfo=timezone.utc)
            + timedelta(days=n, hours=hours)).strftime("%Y-%m-%dT%H:%M:%S+00:00")


class TestH2HOpponentsSchedule(_Case):
    def test_h2h_home_split_and_recent_windows(self):
        h2h = _load("h2h.json")
        h2h["response"].append(h2h["response"][1])          # 重复记录先去重再取 N
        text, flags = _build(EPL_META, {"/fixtures/headtohead": h2h})
        facts = _facts(text)
        self.assertEqual(flags["blocks"]["h2h"]["count"], 3)
        self.assertIn("交锋 近3场（主队视角）0胜1平2负，场均总进球 3.0", facts)
        self.assertIn("交锋·当前主队主场对该客队：1场 0胜1平0负 进1失1", facts)
        self.assertIn("交锋·近期（时间倒序）：近3次 0胜1平2负；近5次 证据不足（实际 3 场）", facts)
        self.assertNotIn("未提供主场交锋", text)
        self.assertNotIn("1462535", json.dumps(flags))       # 同日同时间的本场已排除

    def test_extra_time_uses_regular_score(self):
        h2h = {"response": [
            _fx(11, "2026-05-01T14:00:00+00:00", HOME_ID, AWAY_ID, "AET", (2, 1), fulltime=(1, 1)),
            _fx(12, "2026-04-01T14:00:00+00:00", AWAY_ID, HOME_ID, "PEN", (3, 3))]}
        text, _ = _build(EPL_META, {"/fixtures/headtohead": h2h})
        facts = _facts(text)
        self.assertIn("交锋 近1场（主队视角）0胜1平0负", facts)
        self.assertIn("另 1 场只有最终比分", facts)
        self.assertIn("T55 2-1（常规时间 1-1） T40", text)
        self.assertIn("T40 3-3（只有最终比分） T55", text)

    def test_no_regular_scores_do_not_imply_zero_draws(self):
        final = {"response": [_fx(12, _days(-3), AWAY_ID, HOME_ID, "PEN", (3, 3))]}
        text, flags = _build(EPL_META, {"/fixtures/headtohead": final,
                                       ("/fixtures", "last", HOME_ID): final})
        self.assertFalse(flags["has_h2h"])
        self.assertFalse(flags["has_form"])
        self.assertNotIn("平局率 0%", _facts(text))
        self.assertNotIn("0胜0平0负", _facts(text))
        self.assertIn("只有最终比分", text)

    def test_schedule_window_is_counted_on_the_full_list(self):
        calls = []
        nxt = {"response": [_fx(1557428, _days(0))] + [
            _fx(500 + d, _days(d), league=39 if d % 2 else 2) for d in (1, 3, 5, 7, 9, 14, 15)]}
        text, flags = _build(EPL_META, reply=_spy(calls, {("/fixtures", "next", HOME_ID): nxt}))
        self.assertEqual({p.get("next") for e, p in calls if "next" in p}, {13})
        listing = text.split("【Brentford 未来 ", 1)[1].split("\n【", 1)[0]
        self.assertTrue(listing.startswith("5 场赛程】"))
        self.assertIn("主队 6 场（其中其他赛事 1 场）", _facts(text))  # 第 14 天同一时刻计入
        self.assertEqual(flags["blocks"]["schedule"]["home"]["status"], "ok")

        only_day15 = {"response": [_fx(1557428, _days(0)), _fx(515, _days(15))]}
        text, flags = _build(EPL_META, {("/fixtures", "next", HOME_ID): only_day15})
        self.assertIn("主队 已发布赛程内 0 场", _facts(text))
        only_this = {"response": [_fx(1557428, _days(0)),
                                  _fx(600, _days(3), status="PST"),
                                  _fx(601, _days(4), status="CANC")]}
        text, flags = _build(EPL_META, {("/fixtures", "next", HOME_ID): only_this})
        self.assertIn("主队 没有可核对的后续赛程", _facts(text))
        self.assertEqual(flags["blocks"]["schedule"]["home"]["reason"], "filtered_empty")

    def test_dates_are_shown_in_beijing_time(self):
        nxt = {"response": [_fx(700, "2026-10-25T17:00:00+00:00"), _fx(701, _days(20))]}
        text, _ = _build(EPL_META, {("/fixtures", "next", HOME_ID): nxt})
        self.assertIn("2026-10-26 [L39] T55 未赛 T1", text)

    def test_recent_opponents_get_current_rank_tiers(self):
        conn = _mem_conn()
        self.addCleanup(conn.close)
        conn.executemany(
            "INSERT INTO fixtures (fixture_id, league_id, season, home_team, away_team, "
            "home_team_id, away_team_id, commence_utc) VALUES (?,?,?,?,?,?,?,?)",
            [(i, 39, 2026, "H", "A", tid, None, KICKOFF) for i, tid in enumerate(ALL_TEAMS)])
        recent = {"response": [
            _fx(801, "2026-10-10T14:00:00+00:00", HOME_ID, 103, "FT", (1, 0)),
            _fx(802, "2026-10-03T14:00:00+00:00", 107, HOME_ID, "FT", (0, 0)),
            _fx(803, "2026-09-26T14:00:00+00:00", HOME_ID, 104, "FT", (2, 0), league=48)]}
        overrides = {"/standings": {"response": [{"league": {"standings": _league_table()}}]},
                     ("/fixtures", "last", HOME_ID): recent}
        with (patch.object(db, "get_fixture_meta", return_value=EPL_META),
              patch.object(fundamentals.api_client, "api_get",
                           side_effect=_dispatch(overrides))):
            text, _ = fundamentals.build_fundamentals_ex(conn, 1557428, now=NOW)
        self.assertIn("T103  (胜)｜对手本次分析时排名 第6/10（中段）", text)
        self.assertIn("T55  (平)｜对手本次分析时排名 第10/10（下段）", text)
        self.assertIn("近况对手（本次分析时排名，非历史比赛当日）：主队 可比 2 场"
                      "（上段 0 / 中段 1 / 下段 1）", _facts(text))


def _lineup(team_id, ids, subs=(), coach="Coach"):
    return {"team": {"id": team_id}, "formation": "4-3-3", "coach": {"name": coach},
            "startXI": [{"player": {"id": i, "name": f"P{i}", "pos": "M", "grid": None}}
                        for i in ids],
            "substitutes": [{"player": {"id": i, "name": f"P{i}", "pos": "M"}} for i in subs]}


class TestLineupsAndRotation(_Case):
    """F07：首发按球员 ID 解析，上一场对照默认关闭，伤停与首发按 ID 关联。"""
    PREV_HOME, PREV_AWAY = 7537342, 8449672         # 两队各自开球前最近一场已完场比赛

    def setUp(self):
        super().setUp()
        self.conn = _mem_conn()
        self.addCleanup(self.conn.close)
        self.conn.execute(
            "INSERT INTO fixtures (fixture_id, league_id, league_name, season, home_team, "
            "away_team, home_team_id, away_team_id, commence_utc, status) VALUES "
            "(1557428, 39, 'Premier League', 2026, 'Brentford', 'Liverpool', 55, 40, ?, 'NS')",
            (KICKOFF,))
        self.calls = []
        self.lineups = {
            1557428: {"response": [_lineup(HOME_ID, range(3, 14), subs=(40,)),
                                   _lineup(AWAY_ID, range(23, 34))]},
            self.PREV_HOME: {"response": [_lineup(HOME_ID, range(1, 12))]},
            self.PREV_AWAY: None,                    # 客队上一场首发查询失败
        }
        self.injuries = {"response": [
            {"team": {"id": HOME_ID}, "player": {"id": 1, "name": "Out", "type": "Missing Fixture"}},
            {"team": {"id": HOME_ID}, "player": {"id": 2, "name": "Doubt", "type": "Questionable"}},
            {"team": {"id": HOME_ID}, "player": {"id": 40, "name": "Bench", "type": "Questionable"}}]}

    def run_build(self, compare=True, purpose="analyze", now=NOW):
        inner = _dispatch({"/injuries": self.injuries})

        def reply(endpoint, params=None, max_retries=3):
            self.calls.append((endpoint, dict(params or {})))
            if endpoint == "/fixtures/lineups":
                return self.lineups[params["fixture"]]
            return inner(endpoint, params, max_retries)
        with (patch.object(fundamentals.config, "FUND_COMPARE_PREVIOUS_XI", compare),
              patch.object(fundamentals.api_client, "api_get", side_effect=reply)):
            return fundamentals.build_fundamentals_ex(self.conn, 1557428, now=now,
                                                      purpose=purpose)

    def lineup_requests(self):
        return [p["fixture"] for e, p in self.calls if e == "/fixtures/lineups"]

    def test_compare_with_previous_lineup(self):
        text, flags = self.run_build()
        cmp_ = flags["blocks"]["previous_lineups"]
        home = cmp_["home"]
        self.assertEqual((home["retained"], home["changes"], home["out"], home["new"]),
                         (9, 2, [1, 2], [12, 13]))
        self.assertEqual((cmp_["away"]["status"], cmp_["away"]["reason"]),
                         ("error", "request_failed"))
        self.assertEqual(cmp_["status"], "partial")
        self.assertEqual(self.lineup_requests(), [1557428, self.PREV_HOME, self.PREV_AWAY])
        self.assertIn("Brentford 对比上一场：2026-10-10 [Premier League]，首发变化 2 人；"
                      "离开首发 P1、P2；新进首发 P12、P13", text)
        self.assertIn("Liverpool 对比上一场：", text)
        self.assertIn("Brentford 阵型 4-3-3（教练 Coach）：P3、", text)
        self.assertIn("；替补：P40", text)
        self.assertIn("Out（缺阵·上场首发且本场列为缺阵）", text)
        self.assertIn("Doubt（存疑·上场首发但本场存疑）", text)
        self.assertIn("Bench（存疑·本场列入替补）", text)
        self.assertTrue(flags["has_form"])                 # 上一场失败不影响其他数据

    def test_duplicate_player_makes_the_lineup_incomplete(self):
        ids = list(range(3, 13)) + [12]
        self.lineups[1557428] = {"response": [_lineup(HOME_ID, ids), _lineup(AWAY_ID, range(23, 34))]}
        text, flags = self.run_build()
        self.assertEqual(flags["blocks"]["lineups"]["home"]["status"], "partial")
        self.assertEqual(flags["blocks"]["previous_lineups"]["home"]["reason"],
                         "current_incomplete")
        self.assertIn("名单不完整：11 人或 ID 缺失/重复", text)
        self.assertNotIn(self.PREV_HOME, self.lineup_requests())

    def test_switch_off_adds_no_requests(self):
        _, flags = self.run_build(compare=False)
        self.assertEqual(self.lineup_requests(), [1557428])
        self.assertEqual(flags["blocks"]["previous_lineups"]["reason"], "compare_off")
        self.calls.clear()
        self.run_build(purpose="preview")                 # 预览不加请求
        self.assertEqual(self.lineup_requests(), [1557428])

    def test_saved_previous_lineup_is_reused(self):
        db.save_fundamental_snapshot(
            self.conn, fixture_id=self.PREV_HOME, kickoff_utc="2026-10-10T14:00:00.000000Z",
            captured_utc="2026-10-10T13:20:00.000000Z", source="analyze",
            payload={"schema": "fundamentals/1",
                     "data": {"lineups": [_lineup(HOME_ID, range(1, 12))]}})
        _, flags = self.run_build()
        self.assertEqual(flags["blocks"]["previous_lineups"]["home"]["source"], "snapshot")
        self.assertNotIn(self.PREV_HOME, self.lineup_requests())

    def test_lineup_window_states(self):
        _, far = self.run_build(now=_at(12, 0))
        self.assertEqual(far["blocks"]["lineups"]["status"], "not_due")
        self.assertEqual(self.lineup_requests(), [])
        self.lineups[1557428] = {"response": []}
        text, flags = self.run_build()
        self.assertEqual(flags["blocks"]["lineups"]["status"], "empty")
        self.assertIn("截至采集时未返回首发", text)
        self.assertNotIn("尚未公布首发", text)


class TestSeasonStats(_Case):
    """F08：同一份 /teams/statistics 的分项场均、比率与积分榜核对。"""

    def test_recorded_numbers(self):
        s = fundamentals.season_stats_summary(_load("stats_brentford.json")["response"])
        home, away, total = s["home"], s["away"], s["total"]
        self.assertEqual((home["played"], home["gf"], home["ga"]), (4, 9, 3))
        self.assertAlmostEqual(home["gf_pg"], 2.25)
        self.assertAlmostEqual(home["ga_pg"], 0.75)
        self.assertAlmostEqual(home["cs_rate"], 0.5)          # 录制样本主场零封 2 次
        self.assertAlmostEqual(away["gf_pg"], 1.0)
        self.assertAlmostEqual(away["ga_pg"], 1.4)
        self.assertAlmostEqual(away["fts_rate"], 0.4)
        self.assertAlmostEqual(total["gf_pg"], 14 / 9)
        self.assertAlmostEqual(total["ga_pg"], 10 / 9)
        self.assertAlmostEqual(home["ppg"], 2.5)
        self.assertEqual(total["summed"], [])

    def test_missing_fields_are_not_zero_and_totals_can_be_summed(self):
        stats = _load("stats_brentford.json")["response"]
        del stats["fixtures"]["loses"]
        del stats["fixtures"]["played"]["total"]
        del stats["goals"]["for"]["total"]["total"]
        s = fundamentals.season_stats_summary(stats)
        self.assertIsNone(s["home"]["l"])
        self.assertEqual((s["total"]["played"], s["total"]["gf"]), (9, 14))
        self.assertEqual(s["total"]["summed"], ["played", "gf"])
        text = fundamentals._team_stats_text(stats, "Brentford", s)
        self.assertIn("主场 4场 3胜1平未提供负 进9失3｜场均进 2.25 失 0.75", text)
        self.assertIn("合计 9场", text)
        self.assertIn("（由主客汇总）", text)
        self.assertNotIn("0负", text)

    def test_build_shows_rates_and_checks_standings(self):
        text, flags = _build(EPL_META)
        block = text.split("【赛季统计（", 1)[1].split("\n【", 1)[0]
        self.assertIn("主场 4场 3胜1平0负 进9失3｜场均进 2.25 失 0.75｜胜率 75%｜场均积分 2.50"
                      "｜零封 2/4（50%）｜未进球 0/4（0%）", block)
        self.assertIn("客场 5场 1胜2平2负 进5失7｜场均进 1.00 失 1.40", block)
        self.assertIn("未进球 2/5（40%）", block)
        self.assertIn("与积分榜主客场次、进失球一致", block)
        # 近况里同赛事的主场：2-1、0-1、1-0 → 3 场进 3 失 2
        self.assertIn("近况同赛事主场 3 场场均进 1.00 失 0.67（较赛季主场 -1.25 / -0.08）", block)
        self.assertEqual(flags["blocks"]["stats"]["home"]["check"], "consistent")

    def test_conflict_with_standings_is_flagged(self):
        stats = _load("stats_brentford.json")
        stats["response"]["goals"]["for"]["total"]["home"] = 10
        text, flags = _build(EPL_META, {("/teams/statistics", None, HOME_ID): stats})
        self.assertIn("与积分榜不一致，待核实（两表分列，不混用）：主场 统计 4场进10失3 / "
                      "积分榜 4场进9失3", text)
        self.assertEqual(flags["blocks"]["stats"]["home"]["check"], "conflict")

    def test_incomplete_stats_cannot_confirm_both_venues(self):
        stats = _load("stats_brentford.json")
        del stats["response"]["goals"]["for"]["total"]["away"]
        text, flags = _build(EPL_META, {("/teams/statistics", None, HOME_ID): stats})
        self.assertNotIn("与积分榜主客场次、进失球一致", text)
        self.assertEqual(flags["blocks"]["stats"]["home"]["check"], "partial")


def _fund_text(missing: list) -> str:
    flags = {key: label not in missing for key, label in fundamentals._BLOCK_KEYS}
    return "=== 基本面 ===\n" + fundamentals._flag_line(flags)


def _report(non_fund: str | None = "5", quality: str = "90 / 100（模型自算）") -> str:
    lines = ["## 比赛：H vs A", "### 7. 最终精算结论", "- **信号强度**：无"]
    if non_fund is not None:
        lines.append(f"- **非基本面扣分合计**：{non_fund}")
    lines += [f"- **数据质量**：{quality}", "- **风险提示**：数据质量 70 只是举例",
              "### 8. 投注决策", "- **数据质量**：12 / 100（第 8 节的数字不算）"]
    return "\n".join(lines) + "\n"


class TestQualityLock(_Case):
    def test_only_whole_deductions_can_rewrite_quality(self):
        for amount in ("5+5=10", "5.5", "5\n- **非基本面扣分合计**：待核实"):
            out, issue = analyzer.apply_fund_quality(_report(amount), _fund_text(["伤停"]))
            self.assertIsNotNone(issue, amount)
            self.assertIn("90 / 100", out)
        report = _report("**5**").replace("**数据质量**：90", "**数据质量：**90")
        out, issue = analyzer.apply_fund_quality(report, _fund_text(["伤停"]))
        self.assertIsNone(issue)
        self.assertIn("**数据质量**： 92 / 100", out)

    """F09：程序产生五项标志时，第 7 节数据质量 = 100 − 非基本面扣分 − 基本面缺块扣分。"""

    def test_examples_from_the_plan(self):
        from bot import typesafe_decisions
        # 其他项扣 5 + 缺伤停、赛程 → 89；五项齐全（只缺首发或历史报价不算缺块）→ 95；
        # 全部核心接口失败且其他项不扣分 → 85
        cases = [(["赛程", "伤停"], "5", 89), ([], "5", 95),
                 (["近况", "交锋", "赛程", "积分榜", "伤停"], "0", 85)]
        for missing, non_fund, expected in cases:
            report, issue = analyzer.apply_fund_quality(_report(non_fund), _fund_text(missing))
            self.assertIsNone(issue)
            self.assertEqual(typesafe_decisions.parse_data_quality(report), expected, missing)
            self.assertIn("第 8 节的数字不算", report)                    # 只改第 7 节
            self.assertIn("- **数据质量**：12 / 100", report)
            again, _ = analyzer.apply_fund_quality(report, _fund_text(missing))
            self.assertEqual(again, report)                               # 重复执行结果不变
        report, _ = analyzer.apply_fund_quality(_report(), _fund_text(["伤停", "赛程"]))
        self.assertIn("- **数据质量**： 89 / 100（扣分构成：非基本面 5；基本面缺块 2 块，扣 6；程序核定）",
                      report)

    def test_missing_or_conflicting_non_fund_line_is_not_zero(self):
        from bot import typesafe_decisions
        for report in (_report(non_fund=None),
                       _report().replace("- **信号强度**：无",
                                         "- **信号强度**：无\n- **非基本面扣分合计**：7")):
            out, issue = analyzer.apply_fund_quality(report, _fund_text(["伤停"]))
            self.assertIn("非基本面扣分合计", issue)
            self.assertEqual(typesafe_decisions.parse_data_quality(out), 90)   # 保留原行，不提高
            self.assertIn(analyzer.QUALITY_UNVERIFIED, out)
            self.assertEqual(analyzer.apply_fund_quality(out, _fund_text(["伤停"]))[0], out)

    def test_manual_or_blind_inputs_keep_the_old_path(self):
        for fund in ("澳客网手动粘贴的基本面，没有标志行", ""):
            self.assertEqual(analyzer.apply_fund_quality(_report(), fund), (_report(), None))
            self.assertEqual(analyzer.fund_quality_instruction(fund), "")
        hint = analyzer.fund_quality_instruction(_fund_text(["伤停"]))
        self.assertIn("基本面缺块：伤停，扣 3 分", hint)
        self.assertIn("`- **非基本面扣分合计**：N`", hint)

    def test_analyze_rewrites_quality_before_finalizing(self):
        seen = {}

        def finalize(report, *args, **kwargs):
            seen["report"] = report
            return report
        with (patch.object(analyzer, "available", return_value=True),
              patch.object(analyzer, "_analyze_prompts", return_value=("s", "u")),
              patch.object(analyzer, "_call_llm", return_value=_report()),
              patch.object(analyzer, "_finalize_with_focus", side_effect=finalize)):
            analyzer.analyze("csv", _fund_text(["伤停", "赛程"]), "H", "A", "L")
        from bot import typesafe_decisions
        self.assertEqual(typesafe_decisions.parse_data_quality(seen["report"]), 89)

    def test_multi_model_checks_the_non_fund_line(self):
        from bot import multi_analyzer
        bundle = {"fundamentals": _fund_text(["伤停"])}
        with patch.object(multi_analyzer, "_candidate_mismatches", return_value=[]):
            missing = multi_analyzer._basic_report_issues(_report(non_fund=None), bundle=bundle)
            fine = multi_analyzer._basic_report_issues(_report(), bundle=bundle)
        self.assertTrue(any("基本面质量分无法程序核定" in i for i in missing))
        self.assertFalse(any("基本面质量分无法程序核定" in i for i in fine))

    def test_collection_summary_and_replay_keep_flags(self):
        text, flags = _build(EPL_META, now=datetime(2026, 10, 17, 12, 38, tzinfo=timezone.utc))
        self.assertIn("【基本面采集】五个核心项目中 4 项可核对：近况 主队 5 场 / 客队 2 场；交锋 3 场；"
                      "赛程窗口 主队 窗口未确认 / 客队 接口成功，无记录；积分榜 两队均匹配；伤停 3 人。", text)
        self.assertIn("首发 未到查询时间（距开球 82 分钟）", text)
        self.assertIn("本批请求开始于 2026-10-17 12:38 UTC（距开球 82 分钟）", text)
        replayed = "【基本面快照】回放 #1（analyze，…）\n" + text
        self.assertEqual(fundamentals.parse_flags(replayed)["missing"], flags["missing"])
        self.assertEqual(analyzer.fund_has(replayed), (True, True))


def _at(hh, mm, ss=0):
    return datetime(2026, 10, 17, hh, mm, ss, tzinfo=timezone.utc)


class TestSnapshotsAndReplay(_Case):
    """F03：正式入口存快照，赛后与跨开球只读回放，基本面 API 调用为 0。"""

    def setUp(self):
        super().setUp()
        self.conn = _mem_conn()
        self.addCleanup(self.conn.close)
        self.conn.execute(
            "INSERT INTO fixtures (fixture_id, league_id, league_name, season, home_team, "
            "away_team, home_team_id, away_team_id, commence_utc, status) VALUES "
            "(1557428, 39, 'Premier League', 2026, 'Brentford', 'Liverpool', 55, 40, ?, 'NS')",
            (KICKOFF,))
        self.conn.commit()
        self.calls = []

    def run_build(self, now=None, purpose="analyze", overrides=None, **kwargs):
        with patch.object(fundamentals.api_client, "api_get",
                          side_effect=_spy(self.calls, overrides)):
            return fundamentals.build_fundamentals_ex(
                self.conn, 1557428, now=now, purpose=purpose, **kwargs)

    def rows(self):
        return self.conn.execute(
            "SELECT id, captured_utc, source FROM fundamental_snapshots ORDER BY id").fetchall()

    def test_formal_entry_saves_exactly_what_the_analyzer_receives(self):
        text, flags = self.run_build(_at(13, 30))
        snap = flags["snapshot"]
        self.assertEqual((snap["status"], snap["source"]), ("saved", "analyze"))
        self.assertEqual(self.rows(), [(snap["id"], "2026-10-17T13:30:00.000000Z", "analyze")])
        payload = json.loads(self.conn.execute(
            "SELECT payload_json FROM fundamental_snapshots").fetchone()[0])
        self.assertEqual(payload["schema"], "fundamentals/1")
        self.assertEqual(payload["text"], text)
        self.assertEqual(payload["blocks"], flags["blocks"])
        self.assertEqual(payload["meta"]["kickoff_utc"], "2026-10-17T14:00:00.000000Z")
        self.assertIn("伤停", payload["requests"])
        self.assertNotIn("offline-test-only", json.dumps(payload))
        # 预览只取数不写库
        _, preview = self.run_build(_at(13, 30), purpose="preview")
        self.assertEqual(preview["snapshot"]["status"], "preview")
        self.assertEqual(len(self.rows()), 1)

    def test_replay_picks_the_snapshot_by_time_and_binding(self):
        _, first = self.run_build(_at(11, 30))
        _, second = self.run_build(_at(13, 30))
        self.calls.clear()
        text, flags = self.run_build(purpose="review", asof_utc=_at(12, 30))
        self.assertEqual(flags["snapshot"]["id"], first["snapshot"]["id"])
        self.assertIn("同场最近快照，未绑定原报告", text)
        _, flags = self.run_build(purpose="review")
        self.assertEqual(flags["snapshot"]["id"], second["snapshot"]["id"])
        text, flags = self.run_build(purpose="review", asof_utc=_at(13, 40),
                                     snapshot_id=first["snapshot"]["id"])
        self.assertEqual(flags["snapshot"]["id"], first["snapshot"]["id"])
        self.assertIn("按报告绑定", text)
        self.assertEqual(self.calls, [])                    # 回放不发任何基本面 API

    def test_capture_finishing_after_kickoff_is_discarded(self):
        ticks = [_at(13, 59, 59)]

        def clock():                                         # 先返回开始时点，之后都是完成时点
            return ticks.pop() if ticks else _at(14, 0, 1)
        text, flags = self.run_build(clock)
        self.assertEqual(self.rows(), [])
        self.assertEqual(flags["snapshot"]["status"], "missing_snapshot")
        self.assertIn("无可用赛前基本面快照", text)

    def test_after_kickoff_no_api_calls_and_missing_snapshot(self):
        for purpose in ("review", "analyze", "preview"):
            text, flags = self.run_build(_at(16, 0), purpose=purpose)
            self.assertEqual(flags["snapshot"]["status"], "missing_snapshot", purpose)
            self.assertEqual(flags["missing"], ["近况", "交锋", "赛程", "积分榜", "伤停"])
            self.assertTrue(text.startswith("（基本面快照缺失"))
        self.conn.execute("UPDATE fixtures SET status='FT' WHERE fixture_id=1557428")
        self.run_build(_at(13, 0))                           # 状态已完场，时钟再早也只读
        self.assertEqual(self.calls, [])

    def test_rescheduled_fixture_does_not_use_old_snapshot(self):
        _, flags = self.run_build(_at(13, 30))
        self.conn.execute("UPDATE fixtures SET commence_utc='2026-10-18T14:00:00Z' "
                          "WHERE fixture_id=1557428")
        _, latest = self.run_build(purpose="review")
        self.assertEqual(latest["snapshot"]["reason"], "missing_snapshot")
        _, bound = self.run_build(purpose="review", snapshot_id=flags["snapshot"]["id"])
        self.assertEqual(bound["snapshot"]["reason"], "kickoff_mismatch")

    def test_second_capture_keeps_its_own_failure(self):
        self.run_build(_at(11, 30))
        self.run_build(_at(13, 30), overrides={"/injuries": None})
        text, flags = self.run_build(purpose="review")
        self.assertEqual(flags["blocks"]["injuries"]["status"], "error")
        self.assertNotIn("Player A", text)                   # 不复制第一次的球员

    def test_snapshot_survives_archive_and_cleanup(self):
        self.run_build(_at(13, 30))
        db.archive_old(self.conn, days=30)
        db.cleanup_old(self.conn, days=30)
        self.assertIsNone(db.get_fixture_meta(self.conn, 1557428))
        text, flags = self.run_build(purpose="review")
        self.assertEqual(flags["snapshot"]["status"], "replayed")
        self.assertIn("Player A", text)

    def test_write_failure_is_reported_not_hidden(self):
        with patch.object(db, "save_fundamental_snapshot",
                          side_effect=sqlite3.OperationalError("disk I/O error")):
            text, flags = self.run_build(_at(13, 30))
        self.assertEqual(flags["snapshot"], {"status": "not_saved",
                                             "reason": "OperationalError", "id": None})
        self.assertIn("本次赛前数据未归档", text)
        self.assertIsNone(fundamentals.snapshot_ref_line(flags))

    def test_report_reference_is_unique_and_hidden_from_display(self):
        _, flags = self.run_build(_at(13, 30))
        sid = flags["snapshot"]["id"]
        report = fundamentals.attach_snapshot_ref("## 比赛\n正文\n", flags)
        report = fundamentals.attach_snapshot_ref(report, flags)
        self.assertEqual(report.count("<!-- fundamental_snapshot"), 1)
        self.assertEqual(fundamentals.parse_snapshot_ref(report, 1557428), sid)
        self.assertIsNone(fundamentals.parse_snapshot_ref(report, 999))
        shown = analyzer.prepare_report_for_display(report)
        self.assertNotIn("fundamental_snapshot", shown)
        self.assertIn("正文", shown)


if __name__ == "__main__":
    unittest.main()

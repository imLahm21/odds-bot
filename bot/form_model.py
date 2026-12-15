"""
独立基本面模型（docs/投注决策分层改造计划.md P1-02）—— 完全不读取赔率

F0：同一常规联赛、同一赛季、单张完整积分榜的主客场攻防。主队只取主场、客队只取客场，
    用联赛均值补 prior_games 场等效历史缓和小样本：

    μH = 联赛主队总进球 / 场数        μA = 联赛客队总进球 / 场数
    Hgf = (主队主场进 + k·μH) / (主队主场数 + k)    Hga = (主队主场失 + k·μA) / (主队主场数 + k)
    Agf = (客队客场进 + k·μA) / (客队客场数 + k)    Aga = (客队客场失 + k·μH) / (客队客场数 + k)
    λ_home = Hgf × Aga / μH            λ_away = Agf × Hga / μA

F1（对照试验，不参与资金决策）：近 5 个同联赛同赛季主/客场按对手强弱调整后，以 0.2 的权重
    并入上面四个均值再算 λ。两组数据有交集，只视作近期加权，不当成两份独立证据。

快照由 bot/fundamentals.make_form_snapshot 校验并随赛前基本面快照保存；赛后回放只读当时
保存的快照，不请求今天的积分榜回填过去。伤停、赛程、阵容不在这里加减概率。
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime

from . import goals_model

PRIOR_GAMES = 5            # 试验参数：补入的联赛均值等效场数
RECENT_WEIGHT = 0.2        # F1：近况调整均值的权重
RECENT_MAX = 5             # F1：每队最多取 5 场对应主/客场
RECENT_MIN = 3             # F1：每队至少 3 场可用


@dataclass(frozen=True, slots=True)
class FormSnapshot:
    league_id: int
    season: int
    fixture_id: int
    captured_utc: str
    home_id: int
    away_id: int
    league_games: int
    league_home_goals: int
    league_away_goals: int
    home_played: int
    home_gf: int
    home_ga: int
    away_played: int
    away_gf: int
    away_ga: int

    @classmethod
    def from_dict(cls, data: dict) -> "FormSnapshot":
        return cls(**{f.name: data[f.name] for f in fields(cls)})


def _utc(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def usable_snapshot(data: dict | None, status: str | None,
                    kickoff_utc: str | None) -> tuple[FormSnapshot | None, str]:
    """把基本面快照里的 form_snapshot 变成模型输入；缺失、未通过校验或采集不早于开球时给原因。"""
    if data is None:
        return None, status or "missing_snapshot"
    try:
        snap = FormSnapshot.from_dict(data)
    except (KeyError, TypeError):
        return None, "missing_snapshot"
    captured, kickoff = _utc(snap.captured_utc), _utc(kickoff_utc)
    if captured is None or (kickoff is not None and captured >= kickoff):
        return None, "post_kickoff"
    return snap, "ok"


def _means(s: FormSnapshot, k: float) -> tuple[float, float, float, float, float, float]:
    mu_h = s.league_home_goals / s.league_games
    mu_a = s.league_away_goals / s.league_games
    hgf = (s.home_gf + k * mu_h) / (s.home_played + k)
    hga = (s.home_ga + k * mu_a) / (s.home_played + k)
    agf = (s.away_gf + k * mu_a) / (s.away_played + k)
    aga = (s.away_ga + k * mu_h) / (s.away_played + k)
    return mu_h, mu_a, hgf, hga, agf, aga


def fundamental_lambdas(snapshot: FormSnapshot, prior_games: int = PRIOR_GAMES) -> tuple[float, float]:
    """F0 的 (λ_home, λ_away)。分母只除一次联赛均值；所有队处于均值时还原 μH、μA。"""
    mu_h, mu_a, hgf, hga, agf, aga = _means(snapshot, prior_games)
    return hgf * aga / mu_h, agf * hga / mu_a


def fund_matrix(lam_home: float, lam_away: float) -> dict[tuple[int, int], float]:
    """独立比分矩阵：rho=0（独立基线不用经验 DC 修正），尾部按 1e-8 自适应。"""
    return goals_model.score_matrix(lam_home, lam_away, rho=0.0, tail=goals_model.TAIL_EPS)


def fund_states(matrix: dict, market: str, side: str, line: float | None) -> dict[str, float] | None:
    """独立矩阵 → 某候选的五态（与市场基线同一结算口径）。客方让球与小球由镜像得到。"""
    o = goals_model.outcome_probs(matrix)
    if market == "h2h":
        return goals_model.binary_states(o[side])
    if market == "btts":
        return goals_model.binary_states(o["btts_yes"] if side == "yes" else o["btts_no"])
    if line is None:
        return None
    if market == "ah":
        if side == "home":
            return goals_model.complete_states(goals_model.ah_states(matrix, line))
        return goals_model.mirror_states(goals_model.ah_states(matrix, -line))
    if market in ("ou", "ou_home", "ou_away"):
        if market == "ou":
            m = matrix
        else:                                        # 单队：聚合成 (i,0) 或 (0,j) 的边际矩阵
            m = {}
            for (i, j), p in matrix.items():
                key = (i, 0) if market == "ou_home" else (0, j)
                m[key] = m.get(key, 0.0) + p
        over = goals_model.complete_states(goals_model.ou_states(m, line))
        return over if side == "over" else goals_model.mirror_states(over)
    return None


# ─── F1：对手强弱调整后的近况（对照试验）──────────────────────────────────────

def _venue_means(row: dict, venue: str, mu_h: float, mu_a: float, k: float) -> tuple[float, float] | None:
    """积分榜一行 → 该队在 venue（home/away）的 (进球均值, 失球均值)，同 F0 的收缩。"""
    rec = row.get(venue) or {}
    goals = rec.get("goals") or {}
    try:
        played = (int(rec["played"]) if rec.get("played") is not None
                  else int(rec["win"]) + int(rec["draw"]) + int(rec["lose"]))
        gf, ga = int(goals.get("for")), int(goals.get("against"))
    except (KeyError, TypeError, ValueError):
        return None
    mu_for, mu_against = (mu_h, mu_a) if venue == "home" else (mu_a, mu_h)
    return (gf + k * mu_for) / (played + k), (ga + k * mu_against) / (played + k)


def _recent_venue_games(fixtures: list | None, team_id: int, venue: str, league_id: int,
                        season: int, kickoff: datetime | None) -> list[dict]:
    games = []
    for fx in fixtures or []:
        info, league, teams = fx.get("fixture") or {}, fx.get("league") or {}, fx.get("teams") or {}
        when = _utc(info.get("date"))
        if ((info.get("status") or {}).get("short") != "FT" or league.get("id") != league_id
                or league.get("season") != season or (teams.get(venue) or {}).get("id") != team_id
                or when is None or (kickoff is not None and when >= kickoff)):
            continue
        goals = fx.get("goals") or {}
        if goals.get("home") is None or goals.get("away") is None:
            continue
        games.append({"id": info.get("id"), "date": when,
                      "opponent": (teams.get("away" if venue == "home" else "home") or {}).get("id"),
                      "gf": goals[venue], "ga": goals["away" if venue == "home" else "home"]})
    games.sort(key=lambda g: g["date"], reverse=True)
    return games[:RECENT_MAX]


def recent_adjusted_lambdas(snapshot: FormSnapshot, table: list[dict], home_recent: list | None,
                            away_recent: list | None, kickoff_utc: str | None,
                            prior_games: int = PRIOR_GAMES) -> tuple[tuple[float, float] | None, dict]:
    """F1：主队近 ≤5 个主场、客队近 ≤5 个客场，对手须在本次赛前积分榜中、每队至少 3 场。
    调整进球 = 实际进球 × 本方进球环境均值 / 对手相应场地失球均值；
    调整失球 = 实际失球 × 对方进球环境均值 / 对手相应场地进球均值。
    返回 ((λ_home, λ_away) 或 None, 明细)；缺数据只影响 F1，不影响 F0。"""
    k = prior_games
    mu_h, mu_a, hgf, hga, agf, aga = _means(snapshot, k)
    rows = {((r.get("team") or {}).get("id")): r for r in table or []}
    kickoff = _utc(kickoff_utc)
    detail: dict = {"status": "ok", "weight": RECENT_WEIGHT, "games": {}}
    adjusted = {}
    for team, venue, recent in ((snapshot.home_id, "home", home_recent),
                                (snapshot.away_id, "away", away_recent)):
        opp_venue = "away" if venue == "home" else "home"
        env_for, env_against = (mu_h, mu_a) if venue == "home" else (mu_a, mu_h)
        used = []
        for g in _recent_venue_games(recent, team, venue, snapshot.league_id, snapshot.season, kickoff):
            opp = rows.get(g["opponent"])
            means = _venue_means(opp, opp_venue, mu_h, mu_a, k) if opp else None
            if not means or means[0] <= 0 or means[1] <= 0:
                continue
            opp_for, opp_against = means
            used.append({"id": g["id"], "opponent": g["opponent"], "score": [g["gf"], g["ga"]],
                         "opp_for": opp_for, "opp_against": opp_against,
                         "adj_for": g["gf"] * env_for / opp_against,
                         "adj_against": g["ga"] * env_against / opp_for})
        detail["games"][venue] = used
        if len(used) < RECENT_MIN:
            detail["status"] = "insufficient_recent"
            continue
        adjusted[venue] = (sum(u["adj_for"] for u in used) / len(used),
                           sum(u["adj_against"] for u in used) / len(used))
    if detail["status"] != "ok":
        return None, detail
    w = RECENT_WEIGHT
    hgf = (1 - w) * hgf + w * adjusted["home"][0]
    hga = (1 - w) * hga + w * adjusted["home"][1]
    agf = (1 - w) * agf + w * adjusted["away"][0]
    aga = (1 - w) * aga + w * adjusted["away"][1]
    return (hgf * aga / mu_h, agf * hga / mu_a), detail

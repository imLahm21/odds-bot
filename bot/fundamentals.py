"""
基本面采集 —— 拉两队近况/交锋/赛程/积分榜/赛季统计/伤停/首发，拼成文本供 /analyze 使用

对应 CLAUDE.md SOP 步骤 1 第 6~8 条：
  1b 球队近况  /fixtures?team=&last=N+8 → 本地过滤「开球前已完场」再取前 N
  1c 历史交锋  /fixtures/headtohead?h2h=a-b&last=N+8 → 同上
  1d 未来赛程  /fixtures?team=&next=N → 只保留开球之后的比赛
  1d 积分榜    /standings?league=&season=（按球队 id 匹配；含主/客场分项、form、区位）
  1d 赛季统计  /teams/statistics?team=&league=&season=（两队各 1 次）
  1d 伤停      /injuries?fixture=
  1d 首发      /fixtures/lineups?fixture=（仅距开球 ≤ LINEUPS_WINDOW_MIN 分钟时请求）

全部以本场开球时间（fixtures.commence_utc）为截止：开球后再调用（/review、赛后重跑、
回测）也不会把本场及之后的比赛混进「近况」「交锋」（前视泄漏，F1）。

文本最前面是代码算好的【事实表】（胜平负、进失球、主客场分拆、form、休息天数、
未来 14 天场次、交锋场均进球、伤停人数、积分差），LLM 直接引用，不再自己数（F6）。
紧随标题的【基本面数据块】行是结构化标志，analyzer.fund_has 用它决定条件加载（F5）。

⚠️ API-Football 无澳客网的「99家平均终指/365终指」，故 SOP 的「终指质量加权」
   这一条在自动流程里跳过（CLAUDE.md 已加护栏：无终指字段则不执行、不编造）。
"""

import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from . import config, api_client

log = logging.getLogger("odds_bot.fundamentals")


# 国家队赛事：基本面须切到 reference_national_team.md 口径（先分赛制/近况分层/实力锚等）。
#
# ⚠️ 以下 ID 均经 API-Football /leagues?type=cup 实调核对，非推测值。
#    新增前请照同样方式实调，不要凭名称猜 ID——名称与主体归属经常不一致。
_NATIONAL_LEAGUE_IDS = {
    1,    # World Cup
    4,    # Euro Championship
    5,    # UEFA Nations League
    6,    # Africa Cup of Nations
    7,    # Asian Cup
    9,    # Copa America
    10,   # Friendlies（注意：667 = Friendlies Clubs 是俱乐部，不在此列）
    19,   # African Nations Championship (CHAN)：国家队赛事，但只能派本土联赛
          # 注册球员，阵容含金量远低于 AFCON——实力锚需相应下调
    21,   # Confederations Cup
    22,   # CONCACAF Gold Cup
    23,   # EAFF E-1 Football Championship
    24,   # ASEAN Championship
    25,   # Gulf Cup of Nations
    28,   # SAFF Championship
    29, 30, 31, 32, 33, 34, 37,   # World Cup - Qualification 各洲 + 洲际附加赛
    35,   # Asian Cup - Qualification
    36,   # Africa Cup of Nations - Qualification
    536,  # CONCACAF Nations League
    808,  # CONCACAF Nations League - Qualification
    858,  # CONCACAF Gold Cup - Qualification
    860,  # Arab Cup
    913,  # CONMEBOL - UEFA Finalissima
    960,  # Euro Championship - Qualification
    1008, # CAFA Nations Cup
    1163, # African Nations Championship - Qualification（同 19，CHAN 预选）
}

# 已实调确认为【俱乐部】赛事、名称却含国家队特征词的陷阱 ID（命中即直接否决）：
#   3=UEFA Europa League、848=Europa Conference League、15=FIFA Club World Cup、
#   667=Friendlies Clubs、26=International Champions Cup、12=CAF Champions League、
#   13=CONMEBOL Libertadores、1043=African Football League、
#   1168=FIFA Intercontinental Cup
_CLUB_LEAGUE_IDS = {3, 12, 13, 15, 26, 667, 848, 1043, 1168}

# 名称兜底：仅在 league_id 既不在国家队白名单、也不在俱乐部黑名单时使用。
# 实测（真实 API 联赛名 11 个俱乐部样本）：不加排除词时 7/11 误判。
_CLUB_EXCLUDE_KEYWORDS = (
    "club", "clubs", "俱乐部", "champions league", "europa", "conference",
    "libertadores", "sudamericana", "recopa", "super cup", "leagues cup",
    "youth", "u17", "u19", "u20", "u21", "u23", "青年",
    "women", "femenina", "女足",      # 女足赛事不套用本读法
    "euroleague", "de clubes", "intercontinental cup",
)
_NATIONAL_NAME_KEYWORDS = (
    "world cup", "世界杯", "nations league", "欧国联",
    "euro championship", "欧洲杯", "copa america", "美洲杯",
    "asian cup", "亚洲杯", "africa cup", "非洲杯", "afcon", "gold cup",
    "qualification", "qualifier", "预选赛", "世预赛",
    "friendlies", "友谊赛",
)


def _is_national_team_event(league_id: int | None, league_name: str) -> bool:
    """判断是否国家队赛事（世界杯/洲际杯/欧国联/世预赛/友谊赛）。

    判据优先级：俱乐部黑名单 → 国家队白名单 → 名称兜底（先排除俱乐部特征词）。

    ⚠️ 名称兜底不可用裸子串（实测误判）：
      'euro' → 命中 UEFA Europa League / Euroleague
      'world cup' → 命中 FIFA Club World Cup
      'friendl' → 命中 Friendlies Clubs
      'international' → 命中 International Champions Cup
    故关键词已收紧为 'euro championship' / 'friendlies'，并移除 'international'。
    女足赛事不套用本读法（排除词含 women/femenina/女足）。
    """
    if league_id is not None:
        if league_id in _CLUB_LEAGUE_IDS:
            return False
        if league_id in _NATIONAL_LEAGUE_IDS:
            return True
    name = (league_name or "").lower()
    if not name:
        return False
    if any(kw in name for kw in _CLUB_EXCLUDE_KEYWORDS):
        return False
    return any(kw in name for kw in _NATIONAL_NAME_KEYWORDS)


_NATIONAL_TEAM_HINT = (
    "⚠️ 本场为【国家队赛事】：基本面须切到 reference_national_team.md 口径，"
    "覆盖 CLAUDE.md 步骤 1 第 5~7 条的联赛读法——\n"
    "  ① 先分赛制：赛会制决赛圈=中立场（除东道主），禁用主场加成、废除主客场分拆；"
    "主客场制（世预赛/欧国联）=有地利但弱于俱乐部主场；友谊赛=地利近乎无意义。不可一刀切中立场；\n"
    "  ② 近 N 场按赛事性质分层：正式大赛/世预赛关键战=高权重，世预赛虐菜=进球注水，"
    "友谊赛=近乎无参考（连胜≠状态好），禁止等权数胜负；\n"
    "  ③ 无终指：改用 FIFA 排名/洲际强弱/世预赛含金量锚实力，与盘口方向并列记录（一致/背离），不据此推方向；\n"
    "  ④ 赛程改判集训磨合/休息天数/加时消耗/核心停赛/旅行气候，废除双线/分心/轮换；\n"
    "  ⑤ 小组赛须算末轮出线数学（已出线留力/默契球→利小球+冷平；生死战→强攻或崩盘）；\n"
    "  ⑥ 强弱深盘+高平赔时，冷平/受让方直接取胜是结构性尾部事件，文字结论不得因实力悬殊归零（平局概率以 p_市场 为准）；\n"
    "  ⑦ H2H 跨届换代/友谊赛≠大赛，仅作极弱背景参考，以本届状态+实力锚为准。"
)

# 赛事情境提示（所有赛事通用，注入后引导 LLM 先判阶段/赛制/赛程情境再进 SOP）。
_CONTEXT_HINT = (
    "ℹ️ 研判前先判【赛事情境】（依据下方实拉数据，见 reference_competition_context.md）——\n"
    "  · 赛事阶段：读积分榜结构（多张小表+最佳第三名=杯赛小组赛；无积分榜+杯赛=淘汰赛；"
    "单张长表=常规联赛），淘汰赛再分单场决胜 vs 两回合；\n"
    "  · 赛制：读积分榜已赛场次判单/双循环，样本不足时以近况为准、排名仅作参考；\n"
    "  · 俱乐部赛程情境：恢复天数与未来 14 天场次直接引用【事实表】（≤3 天记为体能风险，"
    "两队恢复不对称如实记录）；读未来赛程判下场对手压力/多线作战/是否留力放弃本场"
    "（无关键意义+下场紧邻高优先级赛事+多线 ≥2 项→记录留力风险，作为基本面事实）。\n"
    "  · 数据缺失（无积分榜/无赛程日期）则标注「情境无法判定」，不编造。"
)


_FINISHED = {"FT", "AET", "PEN"}
_AFTER_REGULAR = {"AET", "PEN"}              # 常规时间比分要看 score.fulltime
# 后续赛程中剔除：取消、中止、判负/弃权、无确定新日期的延期
_DROPPED_UPCOMING = {"CANC", "ABD", "AWD", "WO", "PST"}
_CST = timezone(timedelta(hours=8))
_FETCH_PAD = 8                 # last=N+8：多取几场，本地过滤掉开球后/未完场的
LINEUPS_WINDOW_MIN = 75        # 距开球 ≤ 该分钟数才请求首发（API 约开球前 1 小时才有）
UPCOMING_WINDOW_DAYS = 14
_BLOCK_KEYS = (("has_form", "近况"), ("has_h2h", "交锋"), ("has_schedule", "赛程"),
               ("has_standings", "积分榜"), ("has_injuries", "伤停"))
# 五个核心块在 flags["blocks"] 中的键（与 _BLOCK_KEYS 同序）
_CORE_BLOCKS = (("form", "近况"), ("h2h", "交锋"), ("schedule", "赛程"),
                ("standings", "积分榜"), ("injuries", "伤停"))
_FLAG_PREFIX = "【基本面数据块】"
_FLAG_RE = re.compile(rf"^{_FLAG_PREFIX}(.*)$", re.M)
# 近况只有一侧可用时的固定标志行：完整度仍为 False，但 analyzer.fund_has 据此加载近况规则。
# 只按整行锚定匹配，不对整段文本搜关键词。
_FORM_SIDE_PREFIX = "【近况可用侧】"
_FORM_SIDE_RE = re.compile(rf"^{_FORM_SIDE_PREFIX}(主|客)$", re.M)
FUND_BLOCK_PENALTY = 3         # CLAUDE.md 数据质量：基本面每缺一块扣 3 分
FUND_PENALTY_CAP = 15          # 上限 15
_COVERAGE_TTL_S = 24 * 3600    # 联赛覆盖缓存有效期（进程内，按 (league_id, season)）
# 用途：preview 只取数不写库；analyze / consult / parlay_leg 赛前采集一次并存快照；
# review 只读快照。指定历史截止时点、或请求时已开球，一律走只读回放。
Purpose = Literal["preview", "analyze", "consult", "parlay_leg", "review"]
_SNAPSHOT_PURPOSES = ("analyze", "consult", "parlay_leg")
# fixtures.status 中表示已开赛/已结束的状态码（开赛后不再用当前 API 数据生成赛前材料）
_STARTED = {"1H", "HT", "2H", "ET", "BT", "P", "SUSP", "INT", "LIVE",
            "FT", "AET", "PEN", "AWD", "WO", "ABD"}
_SNAPSHOT_REF_SCHEMA = "fundamental_snapshot/1"
# 基本面模型输入（全联赛主客攻防）首轮适用联赛：英超、西甲、德甲、意甲、法甲、荷甲
FORM_LEAGUES = {39, 140, 78, 135, 61, 88}
FORM_MIN_VENUE_GAMES = 3       # 主队主场、客队客场各至少 3 场
FORM_MIN_LEAGUE_GAMES = 30     # 全联赛至少 30 场
BET365_ID = 8                  # config.ALL_BOOKMAKERS[8]；缺则标注无该庄，不以别家冒名
_HISTORY_LABEL = "本库赛前末次报价"   # 不是澳客网的「99 家平均终指」
_SNAPSHOT_REF_RE = re.compile(
    r"(?m)^[ \t]*<!--[ \t]*fundamental_snapshot[ \t]+(\{.*?\})[ \t]*-->[ \t]*$\n?")
_COVERAGE_KEYS = ("standings", "injuries", "lineups")
_TAIL_NOTE = "⚠️ 缺失的数据不要编造；统计数字以【事实表】为准，逐场列表仅供核对。"


# ─── 采集状态（ok / empty / error / unsupported / not_due / partial） ─────────────

@dataclass(frozen=True)
class BlockStatus:
    """单块（或单队）采集状态。

    count：有效条数，error / unsupported / not_due 为 None，empty 为 0；
    raw_count：过滤前的接口条数，区分「接口无记录」与「有记录但开球前无适用项」。"""
    status: str
    reason: str | None = None
    count: int | None = None
    raw_count: int | None = None

    def as_dict(self) -> dict:
        out = {"status": self.status, "reason": self.reason, "count": self.count}
        if self.raw_count is not None:
            out["raw_count"] = self.raw_count
        return out


class _Unavailable(Exception):
    """接口失败或响应结构异常。由 _safe 与真实异常走同一出口，统一记为 error。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


_REASON_TEXT = {
    "request_failed": "请求失败",
    "invalid_response": "响应结构异常",
    "foreign_fixture": "返回数据不属于本场",
    "no_regular_score": "只有最终比分，缺少常规时间比分",
    "fixture_not_found": "无此比赛的元数据",
    "missing_ids": "缺少球队 ID",
    "missing_meta": "缺联赛或赛季元数据",
    "coverage_false": "本赛事该赛季不覆盖",
    "empty_response": "接口成功，无记录",
    "not_listed": "未列记录",
    "not_found": "未找到",
    "different_tables": "两队不在同一张积分榜",
    "outside_window": "未到首发查询时间",
    "kickoff_unknown": "开球时间未知，未查询首发",
    "missing_snapshot": "本场没有赛前快照",
    "snapshot_not_found": "报告绑定的快照不存在",
    "fixture_mismatch": "报告绑定的快照属于另一场比赛",
    "kickoff_mismatch": "开球时间已变更，旧快照不适用",
    "after_asof": "报告绑定的快照晚于截止时点",
    "unsupported_schema": "快照版本不受支持",
    "crossed_kickoff": "采集完成时已开球，本批数据作废",
}


def _error_detail(reason: str | None) -> str:
    reason = reason or ""
    if reason.startswith("exception:"):
        return reason.split(":", 1)[1]
    return _REASON_TEXT.get(reason, reason)


_NOT_REQUESTED = {"fixture_not_found", "missing_ids", "missing_meta"}


def _why(st: dict) -> str:
    """单个状态的可读原因（报告与缺块说明共用）。"""
    reason = st.get("reason") or ""
    if st["status"] == "error":
        verb = "未请求" if reason in _NOT_REQUESTED else "拉取失败"
        return f"{verb}（{_error_detail(reason)}）"
    if st["status"] == "unsupported":
        return "本赛事该赛季不覆盖（未请求）"
    if reason == "filtered_empty":
        return f"接口有 {st.get('raw_count')} 条记录，过滤后无适用项"
    if reason == "window_unconfirmed":
        return f"已知至少 {st.get('count')} 场，窗口覆盖未确认"
    return _REASON_TEXT.get(reason, reason or st["status"])


def _block_why(block: dict) -> str:
    """整块的可读原因：双方分开核对的块逐侧说明。"""
    sides = [f"{label}{_why(block[side])}"
             for side, label in (("home", "主队"), ("away", "客队"))
             if side in block and block[side]["status"] != "ok"]
    text = "；".join(sides) if sides else _why(block)
    if block["status"] == "empty" and block.get("coverage") == "unknown":
        text += "（联赛覆盖未确认）"
    return text


def _unsupported_text(label: str, coverage: dict) -> str:
    return (f"本赛事该赛季不覆盖{label}（联赛 {coverage['league_id']} / "
            f"{coverage['season']} 赛季，未请求）")


def _resp(data) -> list:
    """列表型业务响应的唯一入口。

    None（api_get 已处理的超时/HTTP 错误/body.errors）→ request_failed；
    缺 response、不是列表或含非对象元素 → invalid_response；合法 [] 原样返回，由调用方记 empty。
    结构只在这里校验一次，后续解析不再逐字段兜底。"""
    if data is None:
        raise _Unavailable("request_failed")
    resp = data.get("response") if isinstance(data, dict) else None
    if not isinstance(resp, list) or not all(isinstance(item, dict) for item in resp):
        raise _Unavailable("invalid_response")
    return resp


def _kept_status(raw: list, kept: list) -> BlockStatus:
    if kept:
        return BlockStatus("ok", None, len(kept), len(raw))
    return BlockStatus("empty", "filtered_empty" if raw else "empty_response", 0, len(raw))


def _pair(home: BlockStatus, away: BlockStatus) -> dict:
    """双方分开拉取/核对的块：顶层汇总 + home/away 各一份。"""
    if home.status == away.status:
        status = home.status
        reason = home.reason if home.reason == away.reason else "mixed"
    else:
        status = "partial"
        reason = ("home_incomplete" if away.status == "ok" else
                  "away_incomplete" if home.status == "ok" else "mixed")
    counts = [s.count for s in (home, away) if s.count is not None]
    return {"status": status, "reason": reason, "count": sum(counts) if counts else None,
            "home": home.as_dict(), "away": away.as_dict()}


# ─── 时间与比赛过滤 ───────────────────────────────────────────────────────────

def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fx_dt(m: dict) -> datetime | None:
    return _parse_dt((m.get("fixture") or {}).get("date"))


def _status(m: dict) -> str:
    return ((m.get("fixture") or {}).get("status") or {}).get("short") or ""


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def completed_before(matches: list, before: datetime | None, n: int,
                     exclude_id: int | None = None) -> list:
    """开球前已完场（FT/AET/PEN 且有比分）的比赛，排除本场并按 fixture.id 去重后，
    按时间倒序取前 n（先去重再取 N）。"""
    out, seen = [], set()
    for m in matches or []:
        fid = (m.get("fixture") or {}).get("id")
        dt = _fx_dt(m)
        if fid is not None and (fid == exclude_id or fid in seen):
            continue
        if before is not None and (dt is None or dt >= before):
            continue
        if _status(m) not in _FINISHED:
            continue
        goals = m.get("goals") or {}
        if goals.get("home") is None or goals.get("away") is None:
            continue
        seen.add(fid)
        out.append(m)
    out.sort(key=lambda m: _fx_dt(m) or _EPOCH, reverse=True)
    return out[:n]


def _regular_score(m: dict) -> tuple[int, int] | None:
    """常规时间比分：加时/点球场次取 score.fulltime；缺该字段返回 None（只有最终比分，
    不与常规时间进失球混算）。"""
    if _status(m) in _AFTER_REGULAR:
        ft = (m.get("score") or {}).get("fulltime") or {}
        if ft.get("home") is None or ft.get("away") is None:
            return None
        return ft["home"], ft["away"]
    goals = m.get("goals") or {}
    if goals.get("home") is None or goals.get("away") is None:
        return None
    return goals["home"], goals["away"]


def scheduled_after(matches: list, after: datetime | None, n: int | None = None,
                    team_id: int | None = None, exclude_id: int | None = None) -> list:
    """开球之后的有效赛程：去重、属于目标球队、开球时间已知、剔除本场与取消/中止/延期，
    按时间正序；n 为 None 时返回全部（取数与展示分离）。"""
    out, seen = [], set()
    for m in matches or []:
        fid = (m.get("fixture") or {}).get("id")
        dt = _fx_dt(m)
        teams = m.get("teams") or {}
        ids = {(teams.get("home") or {}).get("id"), (teams.get("away") or {}).get("id")}
        if (dt is None or (after is not None and dt <= after) or fid in seen
                or (fid is not None and fid == exclude_id)
                or _status(m) in _DROPPED_UPCOMING
                or (team_id is not None and team_id not in ids)):
            continue
        seen.add(fid)
        out.append(m)
    out.sort(key=lambda m: _fx_dt(m))
    return out if n is None else out[:n]


# ─── 格式化 ──────────────────────────────────────────────────────────────────

_RESULT_LABELS = {"W": "胜", "D": "平", "L": "负"}


def _fmt_match(m: dict, focus_team_id: int | None = None, prices: dict | None = None,
               ranks: dict | None = None) -> str:
    """格式化一场比赛：日期（东八区）[赛事] 主 X-Y 客（可标注 focus 队胜平负）。
    历史赛前报价优先；没有时才在同联赛同赛季下附对手的本次分析时排名。"""
    fx = m.get("fixture", {})
    dt = _fx_dt(m)
    date = dt.astimezone(_CST).strftime("%Y-%m-%d") if dt else (fx.get("date") or "")[:10]
    lg = m.get("league", {}).get("name", "")
    teams = m.get("teams", {})
    goals = m.get("goals", {})
    h = teams.get("home", {})
    a = teams.get("away", {})
    hg, ag = goals.get("home"), goals.get("away")
    score = f"{hg}-{ag}" if hg is not None and ag is not None else "未赛"
    if _status(m) in _AFTER_REGULAR and hg is not None:
        reg = _regular_score(m)
        score += f"（常规时间 {reg[0]}-{reg[1]}）" if reg else "（只有最终比分）"
    line = f"{date} [{lg}] {h.get('name','')} {score} {a.get('name','')}"
    if focus_team_id and hg is not None and ag is not None:
        res = _RESULT_LABELS.get(_result_for(m, focus_team_id))
        if res:
            line += f"  ({res})"
    note = _price_note(m, focus_team_id, prices)
    return line + (note or _rank_note(m, focus_team_id, ranks))


def _result_for(m: dict, team_id: int) -> str:
    """该队在这场的常规时间结果 W/D/L；不是该队的比赛或无常规时间比分返回 ""。"""
    teams = m.get("teams") or {}
    score = _regular_score(m)
    if score is None:
        return ""
    hg, ag = score
    if (teams.get("home") or {}).get("id") == team_id:
        mine, theirs = hg, ag
    elif (teams.get("away") or {}).get("id") == team_id:
        mine, theirs = ag, hg
    else:
        return ""
    return "W" if mine > theirs else ("D" if mine == theirs else "L")


def team_record(matches: list, team_id: int, venue: str | None = None) -> dict:
    """战绩汇总。venue=None 全部；"home" 只算该队主场；"away" 只算客场。"""
    rec = {"played": 0, "w": 0, "d": 0, "l": 0, "gf": 0, "ga": 0, "final_only": 0}
    for m in matches:
        teams = m.get("teams") or {}
        is_home = (teams.get("home") or {}).get("id") == team_id
        is_away = (teams.get("away") or {}).get("id") == team_id
        if not (is_home or is_away):
            continue
        if venue == "home" and not is_home or venue == "away" and not is_away:
            continue
        score = _regular_score(m)
        if score is None:
            rec["final_only"] += 1          # 加时/点球缺常规时间比分：单列，不混算
            continue
        hg, ag = score
        gf, ga = (hg, ag) if is_home else (ag, hg)
        rec["played"] += 1
        rec["gf"] += gf
        rec["ga"] += ga
        rec["w" if gf > ga else ("d" if gf == ga else "l")] += 1
    return rec


def _rec_text(rec: dict) -> str:
    return (f"{rec['played']}场 {rec['w']}胜{rec['d']}平{rec['l']}负 "
            f"进{rec['gf']}失{rec['ga']}")


def form_string(matches: list, team_id: int, n: int = 5) -> str:
    """近 n 场 form 串（左旧右新），如 WDWWL。"""
    recent = matches[:n]
    return "".join(_result_for(m, team_id) or "?" for m in reversed(recent))


# ─── 联赛覆盖（/leagues，F02） ─────────────────────────────────────────────────

_coverage_cache: dict[tuple[int, int], tuple[float, dict]] = {}
_clock = time.monotonic        # 缓存到期用单调时钟；测试替换它模拟过期，不做真实 sleep


def _coverage_flag(value) -> str:
    return "true" if value is True else "false" if value is False else "unknown"


def _fetch_league_seasons(league_id: int, season: int) -> tuple[list, BlockStatus]:
    """该联赛该赛季的 seasons 条目：先匹配 league.id，再匹配 seasons[].year。"""
    items = _resp(api_client.api_get("/leagues", {"id": league_id, "season": season}))
    found = [s for item in items if (item.get("league") or {}).get("id") == league_id
             for s in (item.get("seasons") if isinstance(item.get("seasons"), list) else [])
             if isinstance(s, dict) and s.get("year") == season]
    return found, _kept_status(items, found)


def _league_coverage(league_id: int | None, season: int | None) -> dict:
    """联赛该赛季的 standings / injuries / lineups 覆盖，各为 "true" / "false" / "unknown"。

    用赛程元数据里的真实赛季。只缓存唯一匹配到该赛季的结果（进程内 24 小时）；
    请求失败、找不到或匹配不唯一一律 unknown 且不缓存——unknown 不是 false，实际数据照常请求。
    覆盖只看 coverage.standings / coverage.injuries / coverage.fixtures.lineups。"""
    base = {"league_id": league_id, "season": season, "status": "ok", "reason": None,
            "fetched_at_utc": None, **{k: "unknown" for k in _COVERAGE_KEYS}}
    if league_id is None or season is None:
        return {**base, "status": "error", "reason": "missing_meta"}
    key = (league_id, season)
    hit = _coverage_cache.get(key)
    if hit and _clock() - hit[0] < _COVERAGE_TTL_S:
        return dict(hit[1])
    seasons, status = _safe("联赛覆盖", _fetch_league_seasons, league_id, season)
    if status.status == "error":
        return {**base, "status": "error", "reason": status.reason}
    if len(seasons) != 1:
        return {**base, "status": "empty",
                "reason": "season_not_found" if not seasons else "season_ambiguous"}
    cov = seasons[0].get("coverage")
    cov = cov if isinstance(cov, dict) else {}
    fixtures = cov.get("fixtures") if isinstance(cov.get("fixtures"), dict) else {}
    result = {**base,
              "fetched_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
              "standings": _coverage_flag(cov.get("standings")),
              "injuries": _coverage_flag(cov.get("injuries")),
              "lineups": _coverage_flag(fixtures.get("lineups"))}
    _coverage_cache[key] = (_clock(), result)
    return dict(result)


# ─── 各块拉取 ────────────────────────────────────────────────────────────────

# 各 _fetch_* 返回 (数据, BlockStatus)；接口失败抛 _Unavailable，由 _safe 记为 error，
# 失败时不会把 None 传进过滤函数，也不会被当成「0 条记录」。

def _record_status(raw: list, matches: list) -> BlockStatus:
    if not matches:
        return _kept_status(raw, matches)
    count = sum(_regular_score(m) is not None for m in matches)
    if not count:
        return BlockStatus("partial", "no_regular_score", 0, len(raw))
    return BlockStatus("ok", None, count, len(raw))


def _fetch_recent(team_id: int, before: datetime | None,
                  fixture_id: int | None = None) -> tuple[list, BlockStatus]:
    raw = _resp(api_client.api_get(
        "/fixtures", {"team": team_id, "last": config.FUND_RECENT_N + _FETCH_PAD}))
    own = [m for m in raw if _opponent(m, team_id) is not None]
    if raw and not own:
        raise _Unavailable("foreign_fixture")
    kept = completed_before(own, before, config.FUND_RECENT_N, fixture_id)
    return kept, _record_status(raw, kept)


def _fetch_upcoming(team_id: int, after: datetime,
                    fixture_id: int | None = None) -> tuple[list, BlockStatus]:
    """开球后的完整有效赛程（展示只取前 FUND_UPCOMING_N 场，计数用全部）。

    请求 next=FUND_UPCOMING_N+_FETCH_PAD，单队仍一次查询。只有列表里出现晚于
    「开球 + 14 天」的记录，才算确认了 14 天窗口；列表止于窗口内、为空或只有本场，
    都不能据此认定窗口内场次数。"""
    raw = _resp(api_client.api_get(
        "/fixtures", {"team": team_id, "next": config.FUND_UPCOMING_N + _FETCH_PAD}))
    future = scheduled_after(raw, after, None, team_id, fixture_id)
    status = _kept_status(raw, future)
    end = after + timedelta(days=UPCOMING_WINDOW_DAYS)
    if future and not any(_fx_dt(m) > end for m in future):
        status = BlockStatus("partial", "window_unconfirmed", len(future), len(raw))
    return future, status


def _fetch_h2h(home_id: int, away_id: int, before: datetime | None,
               fixture_id: int | None = None) -> tuple[list, BlockStatus]:
    raw = _resp(api_client.api_get(
        "/fixtures/headtohead",
        {"h2h": f"{home_id}-{away_id}", "last": config.FUND_H2H_N + _FETCH_PAD}))
    paired = [m for m in raw if _opponent(m, home_id) == away_id]
    if raw and not paired:
        raise _Unavailable("foreign_fixture")
    kept = completed_before(paired, before, config.FUND_H2H_N, fixture_id)
    return kept, _record_status(raw, kept)


def _list_block(title: str, matches: list, focus_id: int | None, empty: str,
                prices: dict | None = None, ranks: dict | None = None) -> str:
    if not matches:
        return empty
    lines = [title.format(n=len(matches))]
    lines += [f"  {_fmt_match(m, focus_id, prices, ranks)}" for m in matches]
    return "\n".join(lines)


def _opponent(m: dict, team_id: int) -> int | None:
    teams = m.get("teams") or {}
    home = (teams.get("home") or {}).get("id")
    away = (teams.get("away") or {}).get("id")
    return away if home == team_id else home if away == team_id else None


def _rank_table(tables: list | None, expected: set, league_id: int | None,
                season: int | None) -> dict | None:
    """本次赛前完整积分榜的名次表；只在单张表且队数与本赛季参赛队一致时提供（分层只在完整表上算）。"""
    if not tables or len(tables) != 1 or not expected:
        return None
    rows = {_team_id(r): r.get("rank") for r in tables[0]}
    if set(rows) != set(expected) or not all(isinstance(v, int) for v in rows.values()):
        return None
    return {"league_id": league_id, "season": season, "total": len(rows), "rank": rows}


def _opponent_tiers(matches: list | None, team_id: int, ranks: dict | None) -> str:
    """近况对手的本次分析时排名分层（只是描述，不给模型加分）。"""
    if not ranks:
        return "积分榜不完整或未核对队数，未分层"
    tiers = []
    for m in matches or []:
        league = m.get("league") or {}
        rank = ranks["rank"].get(_opponent(m, team_id))
        if (league.get("id") == ranks["league_id"] and league.get("season") == ranks["season"]
                and rank is not None):
            tiers.append(_tier(rank, ranks["total"]))
    if not tiers:
        return "无同联赛同赛季可比对手"
    return (f"可比 {len(tiers)} 场（上段 {tiers.count('上段')} / 中段 {tiers.count('中段')} / "
            f"下段 {tiers.count('下段')}）")


def _tier(rank: int, total: int) -> str:
    return "上段" if rank <= total / 3 else "中段" if rank <= total * 2 / 3 else "下段"


def _rank_note(m: dict, team_id: int | None, ranks: dict | None) -> str:
    """同联赛同赛季的近况对手，附「本次分析时」的排名（不是历史比赛当日排名）。"""
    if not ranks or team_id is None:
        return ""
    league = m.get("league") or {}
    if league.get("id") != ranks["league_id"] or league.get("season") != ranks["season"]:
        return ""
    rank = ranks["rank"].get(_opponent(m, team_id))
    if rank is None:
        return ""
    return f"｜对手本次分析时排名 第{rank}/{ranks['total']}（{_tier(rank, ranks['total'])}）"


def _standings_tables(league_id: int, season: int) -> tuple[list, BlockStatus]:
    resp = _resp(api_client.api_get("/standings", {"league": league_id, "season": season}))
    if not resp:
        return [], BlockStatus("empty", "empty_response", 0)
    try:
        tables = resp[0]["league"]["standings"]
    except (KeyError, IndexError, TypeError):
        raise _Unavailable("invalid_response")
    if not isinstance(tables, list) or not all(
            isinstance(t, list) and all(isinstance(r, dict) for r in t) for t in tables):
        raise _Unavailable("invalid_response")
    rows = sum(len(t) for t in tables)
    if not rows:
        return [], BlockStatus("empty", "empty_response", 0)
    return tables, BlockStatus("ok", None, rows)


def _team_id(row: dict):
    return (row.get("team") or {}).get("id")


def _row_line(row: dict, focus_ids: set) -> str:
    team = row.get("team") or {}
    name = config.team_label(team.get("id"), team.get("name", ""))
    all_ = row.get("all") or {}
    home = row.get("home") or {}
    away = row.get("away") or {}

    def split(part: dict) -> str:
        goals = part.get("goals") or {}
        if not part:
            return "—"
        return (f"{part.get('win')}-{part.get('draw')}-{part.get('lose')}"
                f" 进{goals.get('for')}失{goals.get('against')}")

    mark = " ◀" if team.get("id") in focus_ids else ""
    extra = ""
    if team.get("id") in focus_ids:
        extra = (f"｜主场 {split(home)}｜客场 {split(away)}"
                 f"｜净胜 {row.get('goalsDiff')}｜form {row.get('form') or '—'}"
                 + (f"｜{row['description']}" if row.get("description") else ""))
    return (f"  {row.get('rank')}. {name} 积分{row.get('points')} "
            f"{all_.get('win')}-{all_.get('draw')}-{all_.get('lose')}{extra}{mark}")


def _played(row: dict) -> int:
    all_ = row.get("all") or {}
    p = all_.get("played")
    if p is not None:
        return p
    return (all_.get("win") or 0) + (all_.get("draw") or 0) + (all_.get("lose") or 0)


def _standings_block(tables: list, fetched: BlockStatus,
                     home_id: int, away_id: int) -> tuple[dict, dict]:
    """按球队 id 匹配两队行（F2），返回 (blocks 条目, 两队行)。

    只有两队都在同一张表里、且排名与积分有效才算 ok；只匹配一队、或分处不同的表
    记 partial——此时不计算积分差，缺失的积分不当作 0。"""
    if fetched.status != "ok":
        return fetched.as_dict(), {}
    focus = (home_id, away_id)

    def valid(table) -> dict:
        return {_team_id(r): r for r in table
                if _team_id(r) in focus and r.get("rank") is not None
                and r.get("points") is not None}

    # 分组赛的第三名汇总表也可能同时列出两队，积分差只能从原小组取得。
    groups = [t for t in tables if len(t) <= 4 and any(_team_id(r) in focus for r in t)]
    found = [valid(t) for t in groups or tables]
    shared = next((f for f in found if len(f) == 2), None)
    rows = dict(shared or {})
    for f in found:
        for tid, row in f.items():
            rows.setdefault(tid, row)

    def side(tid) -> BlockStatus:
        return BlockStatus("ok", None, 1) if tid in rows else BlockStatus("empty", "not_found", 0)

    block = _pair(side(home_id), side(away_id))
    if block["status"] == "ok" and shared is None:
        block.update(status="partial", reason="different_tables")
    block["table_rows"] = fetched.count
    return block, rows


def _venue_numbers(part) -> dict | None:
    """单队某场地的已赛与进失球；缺进失球返回 None（不当 0），缺 played 时由完整胜平负补。"""
    if not isinstance(part, dict):
        return None
    goals = part.get("goals") or {}
    gf, ga = goals.get("for"), goals.get("against")
    played = part.get("played")
    if not isinstance(played, int):
        wdl = [part.get(k) for k in ("win", "draw", "lose")]
        played = sum(wdl) if all(isinstance(v, int) for v in wdl) else None
    if not all(isinstance(v, int) for v in (played, gf, ga)):
        return None
    return {"played": played, "gf": gf, "ga": ga}


def make_form_snapshot(tables: list | None, *, fixture_id: int, league_id: int | None,
                       league_name: str, season: int | None, home_id: int, away_id: int,
                       captured_utc: str,
                       expected_team_ids: set | None = None) -> tuple[dict | None, str]:
    """基本面模型输入（全联赛主客攻防，不读任何赔率），返回 (已校验快照或 None, form_status)。

    只用完整的单张常规联赛积分榜：球队 ID 唯一、与本赛季参赛队集合一致、主客已赛总数相等、
    主进 = 客失、客进 = 主失。主队只取主场、客队只取客场。不补零、不凑队数。
    form_status：ok / unsupported_competition / missing_table / incomplete_table /
    unverified_size / insufficient_history。"""
    if league_id not in FORM_LEAGUES or _is_national_team_event(league_id, league_name):
        return None, "unsupported_competition"
    if not tables:
        return None, "missing_table"
    if len(tables) != 1:                    # 分组 / 多表赛制不在首版范围
        return None, "unsupported_competition"
    venues: dict = {}
    for row in tables[0]:
        tid = _team_id(row)
        home, away = _venue_numbers(row.get("home")), _venue_numbers(row.get("away"))
        if tid is None or tid in venues or home is None or away is None:
            return None, "incomplete_table"
        venues[tid] = (home, away)
    if not expected_team_ids:
        return None, "unverified_size"
    if set(venues) != set(expected_team_ids) or home_id not in venues or away_id not in venues:
        return None, "incomplete_table"
    total, away_total = ({key: sum(v[side][key] for v in venues.values())
                          for key in ("played", "gf", "ga")} for side in (0, 1))
    if (total["played"] != away_total["played"] or total["gf"] != away_total["ga"]
            or away_total["gf"] != total["ga"]):
        return None, "incomplete_table"
    home, away = venues[home_id][0], venues[away_id][1]
    snapshot = {
        "fixture_id": fixture_id, "league_id": league_id, "season": season,
        "home_id": home_id, "away_id": away_id, "captured_utc": captured_utc,
        "league_games": total["played"],
        "league_home_goals": total["gf"], "league_away_goals": away_total["gf"],
        "home_played": home["played"], "home_gf": home["gf"], "home_ga": home["ga"],
        "away_played": away["played"], "away_gf": away["gf"], "away_ga": away["ga"],
    }
    if (home["played"] < FORM_MIN_VENUE_GAMES or away["played"] < FORM_MIN_VENUE_GAMES
            or total["played"] < FORM_MIN_LEAGUE_GAMES
            or total["gf"] <= 0 or away_total["gf"] <= 0):
        return None, "insufficient_history"
    return snapshot, "ok"


def _standings_text(tables: list, home_id: int, away_id: int) -> str:
    """积分榜展示文本（分组赛制列两队所在小组，常规联赛列完整排名）。"""
    focus = {home_id, away_id}

    def has(table, ids) -> bool:
        return any(_team_id(r) in ids for r in table)

    # 分组赛制（世界杯/杯赛小组赛）：只列两队所在小组；48 队世界杯另有「最佳第三名」
    # 聚合表（>4 队），仅当已赛 ≥1 轮且两队有人排小组第 3 时附上。
    if len(tables) > 1:
        group_tables = [t for t in tables if len(t) <= 4]
        both = [t for t in group_tables if has(t, {home_id}) and has(t, {away_id})]
        if not both:
            for tid in (home_id, away_id):
                for t in group_tables:
                    if has(t, {tid}) and t not in both:
                        both.append(t)
                        break
        if both:
            lines = ["【积分榜（两队所在小组完整排名，仅组内可比）】"]
            for table in both:
                grp = (table[0].get("group") if table else None) or "本组"
                lines.append(f"〔{grp}〕")
                lines += [_row_line(r, focus) for r in table]
            rnd = max((_played(r) for t in both for r in t), default=0)
            focus_is_third = any(r.get("rank") == 3 and _team_id(r) in focus
                                 for t in both for r in t)
            if rnd >= 1 and focus_is_third:
                third = next((t for t in tables if len(t) > 4 and has(t, focus)), None)
                if third:
                    lines.append("〔最佳第三名排名（前8晋级淘汰赛）〕")
                    lines += [_row_line(r, focus) for r in third]
            return "\n".join(lines)

    lines = ["【积分榜（完整排名，◀ 为本场两队）】"]
    for table in tables:
        ordered = sorted(table, key=_rank_key)
        lines += [_row_line(r, focus) if _team_id(r) in focus else _compact_row(r)
                  for r in ordered]
        lines += [_gap_line(ordered, r) for r in ordered if _team_id(r) in focus]
    return "\n".join(lines)


def _rank_key(row: dict):
    rank = row.get("rank")
    return (rank is None, rank if isinstance(rank, int) else 0)


def _compact_row(row: dict) -> str:
    team = row.get("team") or {}
    name = config.team_label(team.get("id"), team.get("name", ""))
    desc = f"｜{row['description']}" if row.get("description") else ""
    return (f"  {row.get('rank')}. {name} 赛{_played(row)} 积{row.get('points')} "
            f"净{row.get('goalsDiff')}{desc}")


def _is_relegation(row: dict) -> bool:
    desc = str(row.get("description") or "").lower()
    return desc.startswith("relegation") and "play" not in desc


def _gap_line(ordered: list, row: dict) -> str:
    """本队与相邻名次的积分差，以及上游 description 能明确识别时的区位边界距离。"""
    name = config.team_label(_team_id(row), (row.get("team") or {}).get("name", ""))
    idx = ordered.index(row)
    pts = row.get("points")

    def gap(other, label):
        if other is None or pts is None or other.get("points") is None:
            return None
        return (f"{label}第{other.get('rank')} {(other.get('team') or {}).get('name', '')} "
                f"差 {pts - other['points']:+d} 分")
    parts = [p for p in (gap(ordered[idx - 1] if idx > 0 else None, "距上一名 "),
                         gap(ordered[idx + 1] if idx + 1 < len(ordered) else None, "距下一名 "))
             if p]
    described = [r for r in ordered if r.get("description")]
    if not described:
        parts.append("未提供区位边界")
    else:
        upper = [r for r in ordered[:idx] if r.get("description") and not _is_relegation(r)]
        if upper and pts is not None and upper[-1].get("points") is not None:
            u = upper[-1]
            parts.append(f"距上方区位（第{u.get('rank')} {u['description']}）"
                         f"差 {pts - u['points']:+d} 分")
        rel = [i for i, r in enumerate(ordered) if _is_relegation(r)]
        # 只在降级区从某一名次连续到表尾时才算安全线（边界不明不套用倒数三名）
        if rel and rel == list(range(rel[0], len(ordered))) and rel[0] > 0:
            safe = ordered[rel[0] - 1]
            if pts is not None and safe.get("points") is not None:
                parts.append(f"距安全线（第{safe.get('rank')} "
                             f"{(safe.get('team') or {}).get('name', '')}）"
                             f"{pts - safe['points']:+d} 分，已赛差 "
                             f"{_played(row) - _played(safe):+d}")
    return f"  {name}：" + "；".join(parts)


def _fetch_injuries(fixture_id: int) -> tuple[list, BlockStatus]:
    """本场伤停。带 fixture.id 且不是本场的记录剔除；全部属于别的比赛记为 error。"""
    raw = _resp(api_client.api_get("/injuries", {"fixture": fixture_id}))
    items = [i for i in raw
             if ((i.get("fixture") or {}).get("id")) in (None, fixture_id)]
    if raw and not items:
        raise _Unavailable("foreign_fixture")
    return items, _kept_status(raw, items)


def _injury_block(items: list | None, fetched: BlockStatus, home_id: int, away_id: int,
                  coverage: bool | None = None) -> tuple[dict, dict | None, bool]:
    """伤停块：按队归属 + 完整性判据（计划 2.3），返回 (blocks 条目, 按队名单, 是否满足)。

    满足 = 有可归属本场的记录，或联赛该赛季覆盖明确为 True 且成功返回空列表。
    coverage：True / False / None（未知）。覆盖未知时成功但无记录只记 empty，
    不能当作「伤停齐全」；任何情况下空名单都不能推断全员健康。"""
    cov = _coverage_flag(coverage)
    if fetched.status in ("error", "unsupported"):
        return {**fetched.as_dict(), "coverage": cov}, None, False
    by_team: dict = {home_id: [], away_id: []}
    for item in items:
        tid = (item.get("team") or {}).get("id")
        if tid in by_team and isinstance(item.get("player"), dict) and item["player"]:
            by_team[tid].append(item["player"])
    listed = sum(len(v) for v in by_team.values())
    if items and not listed:
        reason = "invalid_response" if any(_team_id(i) in by_team for i in items) else "foreign_fixture"
        return {**BlockStatus("error", reason).as_dict(), "coverage": cov}, None, False
    if listed:
        def side(tid) -> BlockStatus:
            n = len(by_team[tid])
            return BlockStatus("ok", None, n) if n else BlockStatus("empty", "not_listed", 0)
        block = {"status": "ok", "reason": None, "count": listed,
                 "raw_count": fetched.raw_count,
                 "home": side(home_id).as_dict(), "away": side(away_id).as_dict()}
    else:
        raw = fetched.raw_count or 0
        block = BlockStatus("empty", "filtered_empty" if raw else "empty_response",
                            0, raw).as_dict()
    block["coverage"] = cov
    return block, by_team, bool(listed) or coverage is True


_INJURY_TYPES = {"missing fixture": "缺阵", "questionable": "存疑"}


def injury_role(player: dict, previous_xi: set, current: dict | None) -> str:
    """伤停球员与首发的关系（按球员 ID；没有 ID 只保留名单，不做姓名模糊合并）。"""
    pid = player.get("id")
    if not isinstance(pid, int):
        return ""
    kind = str(player.get("type") or "").lower()
    roles = []
    if pid in previous_xi:
        roles.append("上场首发且本场列为缺阵" if kind == "missing fixture"
                     else "上场首发但本场存疑" if kind == "questionable" else "上场首发")
    if current:
        if pid in {p["id"] for p in current["start"]}:
            roles.append("本场首发名单也有此人，来源冲突待核实")
        elif pid in {p["id"] for p in current["subs"]}:
            roles.append("本场列入替补")
    return "、".join(roles)


def _injuries_text(by_team: dict, home_id: int, away_id: int, home: str, away: str,
                   previous_xi: dict | None = None, lineups: dict | None = None) -> str:
    """伤停名单（仅在有可归属记录时调用），按缺阵 / 存疑 / 其他分组。
    某队没有记录只写「未列记录」，不推断可用性。"""
    order = {"missing fixture": 0, "questionable": 1}
    lines = ["【伤停】（/injuries，开球前名单）"]
    for tid, label in ((home_id, home), (away_id, away)):
        players = sorted(by_team[tid],
                         key=lambda p: order.get(str(p.get("type") or "").lower(), 2))
        if not players:
            lines.append(f"  {label}：未列记录")
            continue
        parts = []
        for pl in players:
            kind = _INJURY_TYPES.get(str(pl.get("type") or "").lower(), pl.get("type") or "")
            role = injury_role(pl, (previous_xi or {}).get(tid, set()),
                               (lineups or {}).get(tid))
            detail = "·".join(x for x in (kind, pl.get("reason") or "", role) if x)
            parts.append(f"{pl.get('name', '?')}（{detail}）" if detail else str(pl.get("name", "?")))
        lines.append(f"  {label}（{len(players)} 人）：" + "、".join(parts))
    return "\n".join(lines)


def _fetch_team_stats(team_id: int, league_id: int,
                     season: int) -> tuple[dict | None, BlockStatus]:
    """赛季统计是字典型响应，单独解析：合法空响应记 empty，非空且含 fixtures 才交给格式化。"""
    data = api_client.api_get(
        "/teams/statistics", {"team": team_id, "league": league_id, "season": season})
    if data is None:
        raise _Unavailable("request_failed")
    resp = data.get("response") if isinstance(data, dict) else None
    if isinstance(resp, (dict, list)) and not resp:
        return None, BlockStatus("empty", "empty_response", 0)
    if not isinstance(resp, dict) or not isinstance(resp.get("fixtures"), dict):
        raise _Unavailable("invalid_response")
    return resp, BlockStatus("ok", None, 1)


_STAT_SIDES = (("home", "主场"), ("away", "客场"), ("total", "合计"))


def season_stats_summary(stats: dict) -> dict:
    """/teams/statistics 的分项汇总（未格式化数值，便于验算）。

    每个分项（home / away / total）给出场数、胜平负、进失球、场均进失球、胜率、场均积分、
    零封与未进球的次数和比率。缺字段记 None（不当 0）；合计缺失而主客两侧都有时
    由主客相加并记 summed。比率只除同一分项的场数，0 场为 None（暂无样本）。"""
    fx = stats.get("fixtures") or {}
    goals = stats.get("goals") or {}
    sources = {
        "played": fx.get("played"), "w": fx.get("wins"), "d": fx.get("draws"),
        "l": fx.get("loses"),
        "gf": (goals.get("for") or {}).get("total"),
        "ga": (goals.get("against") or {}).get("total"),
        "cs": stats.get("clean_sheet"), "fts": stats.get("failed_to_score"),
    }

    def pick(src, side):
        value = (src or {}).get(side) if isinstance(src, dict) else None
        return value if isinstance(value, int) else None

    out: dict = {}
    for side, _ in _STAT_SIDES:
        row, summed = {}, []
        for key, src in sources.items():
            value = pick(src, side)
            if value is None and side == "total":
                parts = [pick(src, "home"), pick(src, "away")]
                if all(p is not None for p in parts):
                    value = sum(parts)
                    summed.append(key)
            row[key] = value
        played = row["played"]

        def rate(num):
            return num / played if played and num is not None else None
        row.update(gf_pg=rate(row["gf"]), ga_pg=rate(row["ga"]), win_rate=rate(row["w"]),
                   ppg=rate(3 * row["w"] + row["d"]
                            if row["w"] is not None and row["d"] is not None else None),
                   cs_rate=rate(row["cs"]), fts_rate=rate(row["fts"]), summed=summed)
        out[side] = row
    return out


def _num(value, fmt="{}") -> str:
    return "未提供" if value is None else fmt.format(value)


def _ratio(count, played, rate) -> str:
    if not played:
        return "暂无样本"
    return f"{_num(count)}/{played}" + ("" if rate is None else f"（{rate:.0%}）")


def _stats_side_text(row: dict) -> str:
    if not row["played"]:
        return "暂无样本" if row["played"] == 0 else "场数未提供"
    note = "（由主客汇总）" if row["summed"] else ""
    return (f"{row['played']}场 {_num(row['w'])}胜{_num(row['d'])}平{_num(row['l'])}负 "
            f"进{_num(row['gf'])}失{_num(row['ga'])}｜场均进 {_num(row['gf_pg'], '{:.2f}')} "
            f"失 {_num(row['ga_pg'], '{:.2f}')}｜胜率 {_num(row['win_rate'], '{:.0%}')}｜"
            f"场均积分 {_num(row['ppg'], '{:.2f}')}｜零封 {_ratio(row['cs'], row['played'], row['cs_rate'])}"
            f"｜未进球 {_ratio(row['fts'], row['played'], row['fts_rate'])}{note}")


def stats_vs_standings(summary: dict, row: dict | None) -> dict:
    """赛季统计与积分榜同一球队的场次、进失球核对：consistent / conflict / no_standings。
    冲突时两边分列、标待核实，不混用。"""
    if not row:
        return {"status": "no_standings", "sides": []}
    conflicts = []
    status = "consistent"
    for side in ("home", "away"):
        part = _venue_numbers(row.get(side))
        mine = summary[side]
        if part is None or None in (mine["played"], mine["gf"], mine["ga"]):
            status = "partial"
            continue
        theirs = (part["played"], part["gf"], part["ga"])
        if (mine["played"], mine["gf"], mine["ga"]) != theirs:
            conflicts.append({"side": side, "stats": [mine["played"], mine["gf"], mine["ga"]],
                              "standings": list(theirs)})
    return {"status": "conflict" if conflicts else status, "sides": conflicts}


def _recent_vs_season(recent: list | None, team_id: int, venue: str, league_id: int | None,
                      summary: dict) -> str:
    """近况与赛季的差值：只在同场地、同赛事范围内直接相减，跨赛事不比较。"""
    same = [m for m in recent or [] if (m.get("league") or {}).get("id") == league_id]
    rec = team_record(same, team_id, venue)
    season = summary[venue]
    if not rec["played"] or season["gf_pg"] is None or season["ga_pg"] is None:
        return ""
    gf, ga = rec["gf"] / rec["played"], rec["ga"] / rec["played"]
    label = "主场" if venue == "home" else "客场"
    return (f"；近况同赛事{label} {rec['played']} 场场均进 {gf:.2f} 失 {ga:.2f}"
            f"（较赛季{label} {gf - season['gf_pg']:+.2f} / {ga - season['ga_pg']:+.2f}）")


def _team_stats_text(stats: dict, label: str, summary: dict | None = None,
                     check: dict | None = None, recent_note: str = "") -> str:
    summary = summary or season_stats_summary(stats)
    form = stats.get("form")
    lines = [f"  {label}：form {form[-10:] if form else '未提供'}"
             f"（/teams/statistics 原顺序，末 10 位）{recent_note}"]
    lines += [f"    {name} {_stats_side_text(summary[side])}" for side, name in _STAT_SIDES]
    if check and check["status"] == "conflict":
        diffs = "；".join(
            f"{'主场' if c['side'] == 'home' else '客场'} 统计 {c['stats'][0]}场进{c['stats'][1]}"
            f"失{c['stats'][2]} / 积分榜 {c['standings'][0]}场进{c['standings'][1]}"
            f"失{c['standings'][2]}" for c in check["sides"])
        lines.append(f"    与积分榜不一致，待核实（两表分列，不混用）：{diffs}")
    elif check and check["status"] == "consistent":
        lines.append("    与积分榜主客场次、进失球一致")
    elif check and check["status"] == "partial":
        lines.append("    主客场次或进失球不全，无法完整核对积分榜")
    return "\n".join(lines)


def _fetch_lineups(fixture_id: int) -> tuple[list, BlockStatus]:
    raw = _resp(api_client.api_get("/fixtures/lineups", {"fixture": fixture_id}))
    return raw, _kept_status(raw, raw)


def _players(entries) -> list[dict]:
    out = []
    for entry in entries or []:
        pl = (entry or {}).get("player") or {}
        out.append({"id": pl.get("id"), "name": pl.get("name"), "pos": pl.get("pos"),
                    "grid": pl.get("grid")})
    return out


def parse_lineup(item: dict) -> dict:
    """单队首发：姓名供展示，球员 ID 供比较；缺 grid 时不从名单顺序猜位置，替补不计入先发。"""
    team = item.get("team") or {}
    return {"team_id": team.get("id"), "formation": item.get("formation"),
            "coach": (item.get("coach") or {}).get("name"),
            "start": _players(item.get("startXI")), "subs": _players(item.get("substitutes"))}


def _xi_names(item: dict) -> list[str]:
    return [p["name"] or "?" for p in _players(item.get("startXI"))]


def xi_status(lineup: dict | None) -> BlockStatus:
    """首发完整 = 11 个唯一球员 ID 且姓名齐全；否则 partial，按实际人数记。"""
    start = (lineup or {}).get("start") or []
    if not start:
        return BlockStatus("empty", "not_listed", 0)
    ids = [p["id"] for p in start]
    if (len(start) == 11 and all(isinstance(i, int) for i in ids) and len(set(ids)) == 11
            and all(p["name"] for p in start)):
        return BlockStatus("ok", None, 11)
    return BlockStatus("partial", "incomplete_xi", len(start))


def _lineup_block(items: list | None, fetched: BlockStatus,
                  home_id: int, away_id: int) -> tuple[dict, dict]:
    """首发块（扩展项，不计入五个核心块），返回 (blocks 条目, {球队: 首发})。
    成功但无名单记 empty（截至采集时未返回，不等于未公布）；人数不是 11、重复 ID 或缺姓名记 partial。"""
    if fetched.status != "ok":
        return fetched.as_dict(), {}
    parsed = {}
    for item in items:
        lineup = parse_lineup(item)
        if lineup["team_id"] in (home_id, away_id) and lineup["team_id"] not in parsed:
            parsed[lineup["team_id"]] = lineup
    return _pair(xi_status(parsed.get(home_id)), xi_status(parsed.get(away_id))), parsed


_FRIENDLY_LEAGUE_IDS = {10, 667}


def _previous_match(recent: list | None) -> dict | None:
    """该队最近一场开球前已完场的比赛；已明确的友谊赛排除。"""
    for m in recent or []:
        league = m.get("league") or {}
        name = str(league.get("name") or "").lower()
        if league.get("id") in _FRIENDLY_LEAGUE_IDS or "friendl" in name:
            continue
        return m
    return None


def compare_lineups(previous: dict, current: dict) -> dict:
    """两套首发都是 11 个唯一 ID 时才算变化人数；只说变化，不推断轮换或伤病原因。"""
    if xi_status(previous).status != "ok" or xi_status(current).status != "ok":
        return {"status": "partial", "reason": "incomplete_xi", "count": None}
    prev = {p["id"]: p["name"] for p in previous["start"]}
    cur = {p["id"]: p["name"] for p in current["start"]}
    retained = len(prev.keys() & cur.keys())
    return {"status": "ok", "reason": None, "count": retained, "retained": retained,
            "changes": 11 - retained, "previous_ids": sorted(prev),
            "new": sorted(cur.keys() - prev.keys()), "out": sorted(prev.keys() - cur.keys()),
            "new_names": [cur[i] for i in sorted(cur.keys() - prev.keys())],
            "out_names": [prev[i] for i in sorted(prev.keys() - cur.keys())]}


def _previous_lineups(conn, team_recent: dict, current: dict, grab) -> dict:
    """上一场首发对照（开关 FUND_COMPARE_PREVIOUS_XI 开启时由正式精算调用）。

    先复用本库快照里已存的历史首发，否则每个不同的历史场次最多请求一次 lineups；
    响应的球队 ID 必须与该侧一致。返回 {球队: 对照结果}。"""
    from . import db
    fetched: dict = {}
    out = {}
    for tid, recent in team_recent.items():
        if xi_status(current.get(tid)).status != "ok":
            out[tid] = {"status": "partial", "reason": "current_incomplete", "count": None}
            continue
        prev_match = _previous_match(recent)
        if prev_match is None:
            out[tid] = {"status": "empty", "reason": "no_previous_match", "count": 0}
            continue
        pid = prev_match["fixture"]["id"]
        if pid not in fetched:
            saved = db.get_saved_lineups(conn, pid) if conn is not None else []
            if saved:
                fetched[pid] = (saved, "snapshot")
            else:
                items, status = grab("上一场首发", _fetch_lineups, pid)
                fetched[pid] = (items if status.status == "ok" else None,
                                "api" if status.status != "error" else status.reason)
        items, source = fetched[pid]
        if items is None:
            out[tid] = {"status": "error", "reason": source, "count": None,
                        "previous_fixture_id": pid}
            continue
        prev = next((parse_lineup(i) for i in items
                     if (i.get("team") or {}).get("id") == tid), None)
        result = compare_lineups(prev, current[tid]) if prev else {
            "status": "empty", "reason": "team_not_in_previous", "count": 0}
        league = prev_match.get("league") or {}
        out[tid] = {**result, "previous_fixture_id": pid, "source": source,
                    "previous_date": (_fx_dt(prev_match) or _EPOCH).astimezone(_CST)
                    .strftime("%Y-%m-%d"),
                    "previous_league": league.get("name")}
    return out


def _lineups_text(parsed: dict, home_id: int, away_id: int, home: str, away: str,
                  compare: dict | None = None, league_id: int | None = None) -> str:
    """首发展示：阵型、教练、先发与替补；没有名单不输出只剩阵型冒号的空行。"""
    lines = ["【首发】（/fixtures/lineups）"]
    for tid, label in ((home_id, home), (away_id, away)):
        lineup = parsed.get(tid)
        status = xi_status(lineup)
        if status.status == "empty":
            lines.append(f"  {label}：截至采集时未返回首发（不代表球队尚未公布）")
            continue
        coach = f"（教练 {lineup['coach']}）" if lineup.get("coach") else ""
        names = "、".join(p["name"] or "?" for p in lineup["start"])
        note = "" if status.status == "ok" else f"（名单不完整：{status.count} 人或 ID 缺失/重复）"
        subs = "、".join(p["name"] or "?" for p in lineup["subs"])
        lines.append(f"  {label} 阵型 {lineup.get('formation') or '—'}{coach}：{names}{note}"
                     + (f"；替补：{subs}" if subs else ""))
        cmp_ = (compare or {}).get(tid)
        if cmp_:
            lines.append(f"  {label} 对比上一场：{_compare_text(cmp_, league_id)}")
    return "\n".join(lines)


def _compare_block(compare: dict, home_id: int, away_id: int) -> dict:
    if not config.FUND_COMPARE_PREVIOUS_XI:
        return {"status": "unsupported", "reason": "compare_off", "count": None}
    if not compare:
        return {"status": "not_due", "reason": "no_current_lineups", "count": None}
    sides = [BlockStatus(compare[t]["status"], compare[t]["reason"], compare[t]["count"])
             for t in (home_id, away_id)]
    return {**_pair(*sides), "home": compare[home_id], "away": compare[away_id]}


def _compare_text(cmp_: dict, league_id: int | None) -> str:
    if cmp_.get("reason") == "no_previous_match":
        return "无可对照比赛"
    where = ""
    if cmp_.get("previous_date"):
        nature = "" if cmp_.get("previous_league") else "，赛事性质未确认"
        where = f"{cmp_['previous_date']} [{cmp_.get('previous_league') or '未知赛事'}]{nature}，"
    if cmp_["status"] == "ok":
        return (f"{where}首发变化 {cmp_['changes']} 人"
                + (f"；离开首发 {'、'.join(cmp_['out_names'])}" if cmp_["out_names"] else "")
                + (f"；新进首发 {'、'.join(cmp_['new_names'])}" if cmp_["new_names"] else "")
                + "（只说名单变化，不推断轮换或伤病原因）")
    if cmp_["status"] == "error":
        return f"{where}上一场首发{_why(cmp_)}"
    return f"{where}名单不全或缺球员 ID，跳过变化人数"


# ─── 历史比赛的赛前报价（F05，读本库，不发请求） ────────────────────────────

def _history_candidates(groups: list, fixture_id: int, before: datetime) -> list:
    """近况与交锋里的历史比赛按 fixture.id 去重；排除本场、未完场、开球不早于本次截止和缺 ID 的。"""
    seen, out = set(), []
    for matches in groups:
        for m in matches or []:
            fid = (m.get("fixture") or {}).get("id")
            teams = m.get("teams") or {}
            dt = _fx_dt(m)
            if (fid is None or fid == fixture_id or fid in seen or dt is None or dt >= before
                    or _status(m) not in _FINISHED
                    or (teams.get("home") or {}).get("id") is None
                    or (teams.get("away") or {}).get("id") is None):
                continue
            seen.add(fid)
            out.append(m)
    return out


def history_prices(conn, groups: list, fixture_id: int,
                   before: datetime) -> tuple[dict, dict]:
    """关联历史比赛在本库的赛前末次 1X2，返回 ({历史 fixture_id: 报价}, blocks 条目)。

    截止时间取那场历史比赛自己的开球时间；先核对本库赛程的球队 ID 与开球时间（不按队名
    模糊匹配），对不上的列 unmatched / kickoff_mismatch，战绩照常保留。至少两家完整报价
    才去抽水算多庄概率（每家先 1/O 再平均后归一）；只有一家时只列原价。"""
    from . import db
    from .candidates import _avg_devig
    eligible = _history_candidates(groups, fixture_id, before)
    counts = {"eligible": len(eligible), "any": 0, "multi": 0, "bet365": 0,
              "unmatched": 0, "kickoff_mismatch": 0}
    if conn is None:
        return {}, {**BlockStatus("error", "no_db").as_dict(), **counts}
    prices: dict = {}
    try:
        for m in eligible:
            fid = m["fixture"]["id"]
            teams = m["teams"]
            local = db.get_fixture_meta_any(conn, fid)
            if local is None or (local[6], local[7]) != (teams["home"]["id"],
                                                        teams["away"]["id"]):
                counts["unmatched"] += 1
                continue
            local_kick = _parse_dt(local[8])
            if local_kick != _fx_dt(m):
                counts["kickoff_mismatch"] += 1
                continue
            rows = db.get_last_prematch_h2h(conn, fid, db.snapshot_time(local_kick))
            if not rows:
                continue
            times = [_parse_dt(r[2]) for r in rows]
            b365 = next((list(r[4:7]) for r in rows if r[0] == BET365_ID), None)
            probs = _avg_devig([tuple(r[4:7]) for r in rows]) if len(rows) >= 2 else None
            prices[fid] = {
                "kickoff_utc": db.snapshot_time(local_kick), "books": len(rows),
                "probs": probs, "bet365": b365,
                "single": list(rows[0][4:7]) if len(rows) == 1 else None,
                "minutes_before": round((local_kick - max(times)).total_seconds() / 60),
                "span_minutes": round((max(times) - min(times)).total_seconds() / 60),
                "rows": [list(r) for r in rows],
            }
            counts["any"] += 1
            counts["multi"] += probs is not None
            counts["bet365"] += b365 is not None
    except sqlite3.Error as exc:
        log.warning("历史赛前报价读取失败：%s", type(exc).__name__)
        return {}, {**BlockStatus("error", "db_error").as_dict(), **counts}
    if not eligible:
        status = BlockStatus("empty", "empty_response", 0)
    elif not counts["any"]:
        status = BlockStatus("empty", "no_local_quotes", 0)
    else:
        status = BlockStatus("ok" if counts["any"] == len(eligible) else "partial",
                             None, counts["multi"])
    return prices, {**status.as_dict(), **counts}


def _price_note(m: dict, team_id: int | None, prices: dict | None) -> str:
    """逐场列表里的历史赛前报价：多庄去抽水后本队胜的隐含概率（开球前已知的市场估计）。"""
    price = (prices or {}).get((m.get("fixture") or {}).get("id"))
    if not price or team_id is None:
        return ""
    teams = m.get("teams") or {}
    is_home = (teams.get("home") or {}).get("id") == team_id
    if price["probs"]:
        p = price["probs"][0 if is_home else 2]       # 当前队是历史客队时交换主客，平局不变
        return f"｜{_HISTORY_LABEL}：本队胜 {p:.0%}（{price['books']} 家去抽水）"
    odds = price["single"]
    return f"｜{_HISTORY_LABEL}：仅 1 家 {odds[0]}/{odds[1]}/{odds[2]}，非多庄估计"


def _history_line(block: dict) -> str:
    n = block.get("eligible", 0)
    if block["status"] == "error":
        return f"历史赛前报价：{_why(block)}；战绩照常使用"
    if not n:
        return "历史赛前报价：近况与交锋里没有可核对的历史比赛"
    extra = "".join(f"，{label} {block[key]} 场" for key, label in
                    (("unmatched", "本库未匹配"), ("kickoff_mismatch", "开球时间不一致"))
                    if block.get(key))
    if not block["any"]:
        return f"历史赛前报价：战绩已获取，{_HISTORY_LABEL}可用 0/{n}{extra}"
    return (f"历史赛前报价（{_HISTORY_LABEL}，非 99 家平均终指）：去重后 {n} 场；"
            f"多庄估计 {block['multi']}/{n}，Bet365 三项 {block['bet365']}/{n}，"
            f"任一报价 {block['any']}/{n}{extra}")


# ─── 事实表 ──────────────────────────────────────────────────────────────────

def fact_table(*, home: str, away: str, home_id: int, away_id: int,
               kickoff: datetime | None, blocks: dict,
               home_recent: list | None, away_recent: list | None,
               home_next: list | None, away_next: list | None,
               h2h: list | None, standings_rows: dict,
               injuries: dict | None, league_id: int | None = None,
               coverage: dict | None = None, ranks: dict | None = None,
               national: bool = False) -> str:
    """代码计算的基本面事实表（F6）。

    有无数据、失败原因一律读 blocks（与标志行、缺块扣分同一份状态）：请求失败写「拉取失败」
    或「未获得」，成功但无记录写「无记录」，不把失败写成 0 场 / 0 人。"""
    stamp = kickoff.strftime("%Y-%m-%d %H:%M UTC") if kickoff else "当前时间"
    lines = [f"【事实表】（代码计算，截至开球前 {stamp}；LLM 直接引用，不要自己数）"]
    form, sched = blocks["form"], blocks["schedule"]

    def recent_line(label, matches, st, tid, venue, venue_label):
        if st["status"] == "error":
            return f"{label} 近况：未获得（{_error_detail(st['reason'])}）"
        if not matches:
            return f"{label} 近况：无开球前已完场比赛" + (
                f"（接口 {st['raw_count']} 场均不符合）" if st.get("raw_count") else "")
        all_rec = team_record(matches, tid)
        if not all_rec["played"]:
            return f"{label} 近况：{_why(st)}"
        v_rec = team_record(matches, tid, venue)
        extra = (f"（另 {all_rec['final_only']} 场加时/点球只有最终比分，未计入进失球）"
                 if all_rec["final_only"] else "")
        return (f"{label} 近{all_rec['played']}场 {all_rec['w']}胜{all_rec['d']}平{all_rec['l']}负 "
                f"进{all_rec['gf']}失{all_rec['ga']}；"
                f"{venue_label} {_rec_text(v_rec)}；近5场 form {form_string(matches, tid)}（左旧右新）"
                f"{extra}")

    lines.append(recent_line(f"主队 {home}", home_recent, form["home"], home_id, "home", "主场"))
    lines.append(recent_line(f"客队 {away}", away_recent, form["away"], away_id, "away", "客场"))

    def rest(matches, st):
        if st["status"] == "error":
            return "未获得"
        if not matches or kickoff is None:
            return "—"
        last = _fx_dt(matches[0])
        return f"{(kickoff - last).days} 天" if last else "—"

    def next_count(matches, st):
        if st["status"] == "error":
            return _why(st)
        if not matches:
            return "没有可核对的后续赛程"
        if kickoff is None:
            return f"{len(matches)} 场"
        end = kickoff + timedelta(days=UPCOMING_WINDOW_DAYS)
        window = [m for m in matches if (_fx_dt(m) or _EPOCH) <= end]
        # 其他赛事只数 league.id 已知且不同的，未知不算另一赛事
        other = sum(1 for m in window
                    if league_id is not None
                    and (m.get("league") or {}).get("id") not in (None, league_id))
        suffix = f"（其中其他赛事 {other} 场）" if other else ""
        if st["status"] != "ok":
            return f"已知至少 {len(window)} 场，窗口覆盖未确认{suffix}"
        return (f"{len(window)} 场" if window else "已发布赛程内 0 场") + suffix

    lines.append(f"休息天数：主队 {rest(home_recent, form['home'])} / "
                 f"客队 {rest(away_recent, form['away'])}；"
                 f"未来 {UPCOMING_WINDOW_DAYS} 天赛程：主队 {next_count(home_next, sched['home'])} / "
                 f"客队 {next_count(away_next, sched['away'])}")
    if blocks["h2h"]["status"] == "error":
        lines.append("交锋：" + _why(blocks["h2h"]))
    elif not h2h:
        lines.append("交锋：无开球前已完场交锋（接口成功）")
    elif blocks["h2h"]["reason"] == "no_regular_score":
        lines.append("交锋：" + _why(blocks["h2h"]))
    else:
        rec = team_record(h2h, home_id)
        avg = (rec["gf"] + rec["ga"]) / rec["played"]
        draws = rec["d"] / rec["played"]
        lines.append(f"交锋 近{rec['played']}场（主队视角）{rec['w']}胜{rec['d']}平{rec['l']}负，"
                     f"场均总进球 {avg:.1f}，平局率 {draws:.0%}"
                     + (f"（另 {rec['final_only']} 场只有最终比分，未计入）"
                        if rec["final_only"] else ""))
        venue_rec = team_record(h2h, home_id, "home")
        venue_note = "（国家队赛事，主场记录不代表本场地利）" if national else ""
        if venue_rec["played"]:
            lines.append(f"交锋·当前主队主场对该客队：{_rec_text(venue_rec)}{venue_note}")
        else:
            lines.append(f"交锋·当前主队主场对该客队：这批交锋没有对应主场记录{venue_note}")
        recent_parts = []
        for need in (3, 5):
            sub = team_record(h2h[:need], home_id)
            if sub["played"] < need:
                recent_parts.append(f"近{need}次 证据不足（实际 {sub['played']} 场）")
            else:
                recent_parts.append(f"近{need}次 {sub['w']}胜{sub['d']}平{sub['l']}负")
        lines.append("交锋·近期（时间倒序）：" + "；".join(recent_parts))
    if ranks is not None or league_id is not None:
        lines.append(f"近况对手（本次分析时排名，非历史比赛当日）：主队 "
                     f"{_opponent_tiers(home_recent, home_id, ranks)} / 客队 "
                     f"{_opponent_tiers(away_recent, away_id, ranks)}")
    if "history_prices" in blocks:
        lines.append(_history_line(blocks["history_prices"]))
    inj_st = blocks["injuries"]
    if inj_st["status"] == "unsupported":
        lines.append("伤停：" + _unsupported_text("伤停", coverage) + "；健康情况未知")
    elif inj_st["status"] == "empty":
        lines.append("伤停：" + _block_why(inj_st) + "；健康情况未知")
    elif inj_st["status"] != "ok":
        lines.append("伤停：" + _block_why(inj_st))
    else:
        def inj(tid):
            players = injuries.get(tid) or []
            if not players:
                return "未列记录"
            names = "、".join(str(p.get("name", "?")) for p in players[:3])
            return f"{len(players)} 人（含 {names}）"
        lines.append(f"伤停：主队 {inj(home_id)} / 客队 {inj(away_id)}")
    st = blocks["standings"]
    hr, ar = standings_rows.get(home_id), standings_rows.get(away_id)
    if st["status"] == "error":
        lines.append("积分榜：" + _why(st))
    elif st["status"] == "unsupported":
        lines.append("积分榜：" + _unsupported_text("积分榜", coverage))
    elif st.get("reason") == "empty_response":
        lines.append("积分榜：接口成功，无积分榜（国家队赛事/杯赛常见）"
                     + ("（联赛覆盖未确认）" if st.get("coverage") == "unknown" else ""))
    elif not (hr or ar):
        lines.append("积分榜：两队均未在积分榜中找到")
    elif st["status"] == "ok":
        diff = hr["points"] - ar["points"]
        lines.append(f"积分榜：主队 第{hr.get('rank')} 积{hr.get('points')} / "
                     f"客队 第{ar.get('rank')} 积{ar.get('points')}，差 {diff:+d} 分")
    else:
        def pos(row):
            return f"第{row.get('rank')} 积{row.get('points')}" if row else "未找到"
        note = "两队不在同一张积分榜，" if st.get("reason") == "different_tables" else ""
        lines.append(f"积分榜：主队 {pos(hr)} / 客队 {pos(ar)}，{note}不计算积分差")
    return "\n".join(lines)


# ─── 结构化标志（F5） ─────────────────────────────────────────────────────────

def _flag_line(flags: dict) -> str:
    parts = [f"{label}={'有' if flags.get(key) else '无'}" for key, label in _BLOCK_KEYS]
    return _FLAG_PREFIX + " ".join(parts)


def parse_flags(text: str) -> dict | None:
    """读 build_fundamentals 写入的【基本面数据块】标志行；无此行（旧文本/手动粘贴）返回 None。"""
    match = _FLAG_RE.search(text or "")
    if not match:
        return None
    pairs = dict(re.findall(r"(\S+?)=(有|无)", match.group(1)))
    flags = {key: pairs.get(label) == "有" for key, label in _BLOCK_KEYS}
    flags["missing"] = [label for key, label in _BLOCK_KEYS if not flags[key]]
    return flags


def form_side(text: str) -> str | None:
    """读【近况可用侧】标志行（整行锚定）：近况只有一侧可用时为「主」或「客」，否则 None。"""
    match = _FORM_SIDE_RE.search(text or "")
    return match.group(1) if match else None


def fund_penalty(missing: list) -> int:
    """基本面缺块扣分：每块 3 分，上限 15（CLAUDE.md 数据质量表），由五项结果一次计算。"""
    return min(FUND_PENALTY_CAP, FUND_BLOCK_PENALTY * len(missing))


def _missing_line(flags: dict) -> str:
    """缺块、扣分与逐块原因（机器生成，紧跟标志行）。"""
    blocks = flags["blocks"]
    why = "｜".join(f"{label}={_block_why(blocks[key])}"
                    for key, label in _CORE_BLOCKS if label in flags["missing"])
    return (f"基本面缺块：{'、'.join(flags['missing'])}（每块扣 {FUND_BLOCK_PENALTY} 分，"
            f"上限 {FUND_PENALTY_CAP}，本场扣 {fund_penalty(flags['missing'])} 分）；原因：{why}")


def _side_word(st: dict, ok: str) -> str:
    if st["status"] == "ok":
        return ok.format(n=st.get("count"))
    if st["status"] == "partial" and st.get("reason") == "window_unconfirmed":
        return "窗口未确认"
    return _why(st)


def _collection_summary(blocks: dict, flags: dict, start: datetime,
                        kickoff: datetime | None) -> str:
    """标题与事实表之间的机器摘要：五个核心项各侧到没到、扩展资料状态、本批请求时点。
    请求失败、成功无记录、不支持、未到窗口用不同文字。"""
    def sides(key, ok):
        block = blocks[key]
        return (f"主队 {_side_word(block['home'], ok)} / 客队 {_side_word(block['away'], ok)}"
                if "home" in block else _side_word(block, ok))
    inj = blocks["injuries"]
    injuries = (f"{inj['count']} 人" if inj["status"] == "ok" else
                "本赛事该赛季不覆盖" if inj["status"] == "unsupported" else _block_why(inj))
    standings = blocks["standings"]
    core = [f"近况 {sides('form', '{n} 场')}",
            f"交锋 {_side_word(blocks['h2h'], '{n} 场')}",
            f"赛程窗口 {sides('schedule', '已确认')}",
            "积分榜 " + ("两队均匹配" if standings["status"] == "ok" else _block_why(standings)),
            f"伤停 {injuries}"]
    lead = (kickoff - start).total_seconds() / 60 if kickoff else None
    lineups = blocks["lineups"]
    lineup_text = (f"未到查询时间（距开球 {lead:.0f} 分钟）"
                   if lineups.get("reason") == "outside_window" and lead is not None else
                   "截至采集时未返回" if lineups["status"] == "empty" else
                   sides("lineups", "{n} 人") if "home" in lineups else _why(lineups))
    hist = blocks.get("history_prices") or {}
    history = (f"多庄 {hist['multi']}/{hist['eligible']}，任一报价 {hist['any']}/{hist['eligible']}"
               if hist.get("eligible") else _why(hist) if hist else "未查询")
    prev = blocks.get("previous_lineups") or {}
    prev_text = "未开启" if prev.get("reason") == "compare_off" else _why(prev) if prev else "—"
    when = start.strftime("%Y-%m-%d %H:%M UTC") + (f"（距开球 {lead:.0f} 分钟）"
                                                   if lead is not None else "")
    return (f"【基本面采集】五个核心项目中 {5 - len(flags['missing'])} 项可核对："
            + "；".join(core) + "。\n"
            f"【扩展资料】首发 {lineup_text}；赛季统计 {sides('stats', '已取得')}；"
            f"历史赛前报价 {history}；上一场首发对照 {prev_text}。本批请求开始于 {when}。")


def _form_side(form: dict) -> str | None:
    if form["status"] == "ok":
        return None
    ok = [label for side, label in (("home", "主"), ("away", "客"))
          if form[side]["status"] == "ok"]
    return ok[0] if len(ok) == 1 else None


def _unavailable_flags(reason: str) -> dict:
    flags = {key: False for key, _ in _BLOCK_KEYS}
    flags["missing"] = [label for _, label in _BLOCK_KEYS]
    flags["blocks"] = {key: BlockStatus("error", reason).as_dict() for key, _ in _CORE_BLOCKS}
    return flags


def strip_fixed_hints(text: str) -> str:
    """去掉固定提示语，供关键词判据使用（提示语里恒含「交锋」「近 10 场」等词）。"""
    out = text or ""
    for hint in (_NATIONAL_TEAM_HINT, _CONTEXT_HINT, _TAIL_NOTE):
        out = out.replace(hint, "")
    return out


# ─── 组装 ────────────────────────────────────────────────────────────────────

def _safe(label: str, fn, *args) -> tuple:
    """单块拉取，返回 (数据, BlockStatus)。接口返回 None / 结构异常与真实异常走同一出口，
    统一记为 error，只影响本块（F3）。"""
    try:
        return fn(*args)
    except _Unavailable as e:
        log.warning("基本面【%s】不可用: %s", label, e.reason)
        return None, BlockStatus("error", e.reason)
    except Exception as e:                 # 基本面失败不应阻断精算
        log.warning("基本面【%s】拉取失败: %s", label, e)
        return None, BlockStatus("error", f"exception:{type(e).__name__}")


# ─── 赛前快照：写入、回放与报告引用（F03） ──────────────────────────────────

def _season_team_ids(conn, league_id: int | None, season: int | None) -> set:
    """本库已同步的该联赛该赛季参赛队集合（完整赛季赛程），用来核对积分榜是否完整。"""
    from . import db
    if conn is None or league_id is None or season is None:
        return set()
    try:
        return db.get_season_team_ids(conn, league_id, season)
    except sqlite3.Error as exc:
        log.warning("读取赛季参赛队失败：%s", type(exc).__name__)
        return set()


def _make_clock(now) -> Callable[[], datetime]:
    """采集时钟：生产省略 now 取真实 UTC；测试可传固定时刻，或传可调用对象依次返回
    「开始」「完成」两个时点（用来模拟采集途中跨过开球）。"""
    if now is None:
        return lambda: datetime.now(timezone.utc)
    if callable(now):
        return now
    return lambda: now


def _missing_snapshot(reason: str) -> tuple[str, dict]:
    flags = _unavailable_flags("missing_snapshot")
    flags["snapshot"] = {"status": "missing_snapshot", "reason": reason, "id": None}
    return (f"（基本面快照缺失：无可用赛前基本面快照，{_REASON_TEXT.get(reason, reason)}。"
            "赛后不重新拉取基本面，避免把开球后的排名、伤停当成赛前材料）"), flags


def replay_fundamentals(conn, fixture_id: int, *, asof_utc: datetime | None = None,
                        snapshot_id: int | None = None) -> tuple[str, dict]:
    """只读路径：回放已保存的赛前快照，不发任何基本面 API（含覆盖查询）。

    指定 snapshot_id 只找那一份，找不到写明原因、不切换到别的采集；未指定时取截止
    时点前同场最后一份，并标明「同场最近快照，未绑定原报告」。"""
    from . import db
    meta = db.get_fixture_meta_any(conn, fixture_id)
    kickoff = _parse_dt(meta[8]) if meta else None
    if kickoff is None:
        return _missing_snapshot("fixture_not_found" if not meta else "missing_snapshot")
    asof = min(asof_utc, kickoff) if asof_utc else kickoff
    snap, reason = db.get_fundamental_snapshot(
        conn, fixture_id, db.snapshot_time(kickoff), db.snapshot_time(asof), snapshot_id)
    if snap is None:
        return _missing_snapshot(reason)
    payload = snap["payload"]
    flags = {**payload["flags"], "blocks": payload["blocks"],
             "coverage": payload["coverage"],
             "form_snapshot": payload.get("form_snapshot"),
             "form_status": payload.get("form_status")}
    flags["snapshot"] = {"status": "replayed", "id": snap["id"], "fixture_id": fixture_id,
                         "captured_utc": snap["captured_utc"], "source": snap["source"],
                         "bound": snapshot_id is not None}
    lead = (kickoff - _parse_dt(snap["captured_utc"])).total_seconds() / 60
    note = (f"【基本面快照】回放 #{snap['id']}（{snap['source']}，采集于 "
            f"{snap['captured_utc']}，距开球 {lead:.0f} 分钟；"
            + ("按报告绑定）" if snapshot_id is not None else "同场最近快照，未绑定原报告）"))
    return note + "\n" + payload["text"], flags


def snapshot_ref_line(flags: dict | None) -> str | None:
    """报告归档前追加的快照引用（HTML 注释，展示与发布时剥掉）；未保存快照返回 None。"""
    snap = (flags or {}).get("snapshot") or {}
    if snap.get("status") != "saved":
        return None
    body = json.dumps({"schema": _SNAPSHOT_REF_SCHEMA, "fixture_id": snap["fixture_id"],
                       "id": snap["id"]}, separators=(",", ":"))
    return f"<!-- fundamental_snapshot {body} -->"


def attach_snapshot_ref(report: str, flags: dict | None) -> str:
    """给最终报告追加唯一一行快照引用（先去掉旧引用，每份报告只留一个）。"""
    clean = _SNAPSHOT_REF_RE.sub("", report or "")
    line = snapshot_ref_line(flags)
    return clean if line is None else clean.rstrip("\n") + "\n\n" + line + "\n"


def parse_snapshot_ref(report: str, fixture_id: int | None = None) -> int | None:
    """读报告里的快照引用；不属于该场、格式不对或出现互相矛盾的多个引用时返回 None。"""
    ids = set()
    for match in _SNAPSHOT_REF_RE.finditer(report or ""):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        if (isinstance(data, dict) and data.get("schema") == _SNAPSHOT_REF_SCHEMA
                and isinstance(data.get("id"), int)
                and (fixture_id is None or data.get("fixture_id") == fixture_id)):
            ids.add(data["id"])
    return ids.pop() if len(ids) == 1 else None


def build_fundamentals_ex(conn, fixture_id: int, now=None, *,
                          purpose: Purpose = "preview",
                          asof_utc: datetime | None = None,
                          snapshot_id: int | None = None) -> tuple[str, dict]:
    """组装某场比赛的两队基本面文本 + 结构化标志。

    flags：五个 has_*（该块证据是否满足，不是请求成功率）、missing、
    blocks（各块 status / reason / count，双方分开核对的块另有 home / away）、
    coverage、snapshot（本次是预览 / 已保存 / 未归档 / 回放 / 缺失）。

    purpose=review、指定 asof_utc / snapshot_id、或请求时已开球：只读回放，不发 API。
    analyze / consult / parlay_leg 在全部请求完成且仍早于开球时保存一份快照。"""
    from . import db
    if purpose == "review" or asof_utc is not None or snapshot_id is not None:
        return replay_fundamentals(conn, fixture_id, asof_utc=asof_utc,
                                   snapshot_id=snapshot_id)
    clock = _make_clock(now)
    meta = db.get_fixture_meta(conn, fixture_id)
    if not meta:
        return "（无此比赛的基本面）", _unavailable_flags("fixture_not_found")
    (_fid, league_id, league_name, season, home, away,
     home_id, away_id, commence) = meta
    home_raw, away_raw = home, away
    # 队名统一中文（中超/足协杯按 team_id 映射；非中国队回退英文），与其它流程一致
    home = config.team_label(home_id, home_raw)
    away = config.team_label(away_id, away_raw)
    now = clock()
    kickoff = _parse_dt(commence)
    if ((kickoff is not None and now >= kickoff)
            or db.get_fixture_status(conn, fixture_id) in _STARTED):
        return replay_fundamentals(conn, fixture_id)
    cutoff = kickoff or now
    requested: dict[str, str] = {}

    parts = [f"=== 基本面：{home} vs {away}（{league_name}）==="]
    if not home_id or not away_id:
        flags = _unavailable_flags("missing_ids")
        flags["snapshot"] = {"status": "not_saved", "reason": "missing_ids", "id": None}
        parts.insert(1, _flag_line(flags))
        if _is_national_team_event(league_id, league_name):
            parts.append(_NATIONAL_TEAM_HINT)
        parts.append("⚠️ 该比赛缺少球队 ID（旧数据未刷新），基本面暂不可用。"
                     "等任务A刷新后重试。")
        return "\n".join(parts), flags

    errors: list[str] = []
    # 同一场只读一次覆盖表；查询失败只把能力记为 unknown，实际数据照常请求
    coverage = _league_coverage(league_id, season)
    if coverage["status"] == "error" and coverage["reason"] != "missing_meta":
        errors.append(f"【联赛覆盖】{_why(coverage)}，覆盖按未确认处理")

    def grab(label, fn, *args, cov: str | None = None, needs_meta: bool = False):
        """cov：覆盖明确为 false 的接口不请求，记 unsupported；
        needs_meta：缺联赛或赛季时不请求，记缺元数据。"""
        if cov is not None and coverage[cov] == "false":
            return None, BlockStatus("unsupported", "coverage_false")
        if needs_meta and (league_id is None or season is None):
            value, status = None, BlockStatus("error", "missing_meta")
        else:
            value, status = _safe(label, fn, *args)
            requested[label] = db.snapshot_time(clock())     # 每个响应的接收时间
        if status.status == "error":
            errors.append(f"【{label}】{_why(status.as_dict())}")
        return value, status

    home_recent, home_recent_st = grab(f"{home} 近况", _fetch_recent, home_id, cutoff,
                                       fixture_id)
    away_recent, away_recent_st = grab(f"{away} 近况", _fetch_recent, away_id, cutoff,
                                       fixture_id)
    h2h, h2h_st = grab("历史交锋", _fetch_h2h, home_id, away_id, cutoff, fixture_id)
    home_next, home_next_st = grab(f"{home} 未来赛程", _fetch_upcoming, home_id, cutoff,
                                   fixture_id)
    away_next, away_next_st = grab(f"{away} 未来赛程", _fetch_upcoming, away_id, cutoff,
                                   fixture_id)
    tables, tables_st = grab("积分榜", _standings_tables, league_id, season,
                             cov="standings", needs_meta=True)
    injuries_raw, injuries_st = grab("伤停", _fetch_injuries, fixture_id, cov="injuries")
    home_stats, home_stats_st = grab(
        f"{home} 赛季统计", _fetch_team_stats, home_id, league_id, season, needs_meta=True)
    away_stats, away_stats_st = grab(
        f"{away} 赛季统计", _fetch_team_stats, away_id, league_id, season, needs_meta=True)
    lineups_raw, lineup_map = None, {}
    if coverage["lineups"] == "false":
        lineups = BlockStatus("unsupported", "coverage_false").as_dict()
    elif kickoff is None:
        lineups = BlockStatus("not_due", "kickoff_unknown").as_dict()
    elif (kickoff - now).total_seconds() <= LINEUPS_WINDOW_MIN * 60:
        lineups_raw, lineups_st = grab("首发", _fetch_lineups, fixture_id)
        lineups, lineup_map = _lineup_block(lineups_raw, lineups_st, home_id, away_id)
    else:
        lineups = BlockStatus("not_due", "outside_window").as_dict()

    # 上一场首发对照：开关开启、正式精算、本队当前首发齐全时才尝试（预览与回放不加请求）
    compare: dict = {}
    if config.FUND_COMPARE_PREVIOUS_XI and purpose in _SNAPSHOT_PURPOSES and lineup_map:
        compare = _previous_lineups(conn, {home_id: home_recent, away_id: away_recent},
                                    lineup_map, grab)
    previous_xi = {tid: set(c["previous_ids"]) for tid, c in compare.items()
                   if c["status"] == "ok"}
    standings, standings_rows = _standings_block(tables, tables_st, home_id, away_id)
    standings["coverage"] = coverage["standings"]
    expected_teams = _season_team_ids(conn, league_id, season)
    ranks = _rank_table(tables, expected_teams, league_id, season)
    lineups["coverage"] = coverage["lineups"]
    injuries, injuries_by_team, injuries_ok = _injury_block(
        injuries_raw, injuries_st, home_id, away_id,
        coverage={"true": True, "false": False}.get(coverage["injuries"]))
    prices, history_block = history_prices(
        conn, [home_recent, away_recent, h2h], fixture_id, cutoff)
    blocks = {
        "form": _pair(home_recent_st, away_recent_st),
        "h2h": h2h_st.as_dict(),
        "schedule": _pair(home_next_st, away_next_st),
        "standings": standings,
        "injuries": injuries,
        "stats": _pair(home_stats_st, away_stats_st),
        "lineups": lineups,
        "history_prices": history_block,
        "previous_lineups": _compare_block(compare, home_id, away_id),
    }
    flags = {
        "has_form": blocks["form"]["status"] == "ok",
        "has_h2h": blocks["h2h"]["status"] == "ok",
        "has_schedule": blocks["schedule"]["status"] == "ok",
        "has_standings": blocks["standings"]["status"] == "ok",
        "has_injuries": injuries_ok,
    }
    flags["missing"] = [label for key, label in _BLOCK_KEYS if not flags[key]]
    flags["blocks"] = blocks
    flags["coverage"] = coverage

    parts.append(_flag_line(flags))
    if flags["missing"]:
        parts.append(_missing_line(flags))
    side = _form_side(blocks["form"])
    if side:
        parts.append(_FORM_SIDE_PREFIX + side)
    parts.append(_collection_summary(blocks, flags, now, kickoff))
    if _is_national_team_event(league_id, league_name):
        parts.append(_NATIONAL_TEAM_HINT)

    parts.append(fact_table(
        home=home, away=away, home_id=home_id, away_id=away_id, kickoff=kickoff,
        blocks=blocks, home_recent=home_recent, away_recent=away_recent,
        home_next=home_next, away_next=away_next, h2h=h2h,
        standings_rows=standings_rows, injuries=injuries_by_team,
        league_id=league_id, coverage=coverage, ranks=ranks,
        national=_is_national_team_event(league_id, league_name)))

    # 逐场列表：请求失败的不出列表（失败原因见文末），成功但无记录的写明「接口成功」
    # 日期一律换东八区；未来赛程只展示前 FUND_UPCOMING_N 场，14 天计数在事实表用完整列表
    show = config.FUND_UPCOMING_N
    listings = (
        (home_recent_st, home_recent, f"【{home} 近 {{n}} 场】（开球前已完场，东八区日期）",
         home_id, f"【{home} 近况】无开球前已完场比赛", ranks),
        (away_recent_st, away_recent, f"【{away} 近 {{n}} 场】（开球前已完场，东八区日期）",
         away_id, f"【{away} 近况】无开球前已完场比赛", ranks),
        (h2h_st, h2h, "【历史交锋 近 {n} 场】（开球前已完场，括注为主队结果，东八区日期）",
         home_id, f"【{home} vs {away} 历史交锋】无开球前已完场交锋（接口成功）", None),
        (home_next_st, (home_next or [])[:show], f"【{home} 未来 {{n}} 场赛程】（东八区日期）",
         home_id, f"【{home} 未来赛程】没有可核对的后续赛程（接口成功）", None),
        (away_next_st, (away_next or [])[:show], f"【{away} 未来 {{n}} 场赛程】（东八区日期）",
         away_id, f"【{away} 未来赛程】没有可核对的后续赛程（接口成功）", None),
    )
    for st, matches, title, focus_id, empty_text, rank_map in listings:
        if st.status != "error":
            parts.append(_list_block(title, matches, focus_id, empty_text, prices, rank_map))
    if tables:
        parts.append(_standings_text(tables, home_id, away_id))
    elif tables_st.status == "unsupported":
        parts.append("【积分榜】" + _unsupported_text("积分榜", coverage))
    elif tables_st.status == "empty":
        parts.append("【积分榜】接口成功，无数据（国家队赛事/杯赛通常无积分榜）"
                     + ("（联赛覆盖未确认）" if coverage["standings"] == "unknown" else ""))
    stats_lines = []
    for stats, st, label, tid, venue in ((home_stats, home_stats_st, home, home_id, "home"),
                                         (away_stats, away_stats_st, away, away_id, "away")):
        if st.status == "ok":
            summary = season_stats_summary(stats)
            check = stats_vs_standings(summary, standings_rows.get(tid))
            blocks["stats"]["home" if tid == home_id else "away"]["check"] = check["status"]
            recent = home_recent if tid == home_id else away_recent
            stats_lines.append(_team_stats_text(
                stats, label, summary, check,
                _recent_vs_season(recent, tid, venue, league_id, summary)))
        elif st.status == "empty":
            stats_lines.append(f"  {label}：接口成功，无本赛季统计")
    if stats_lines:
        stamp = requested.get(f"{home} 赛季统计") or requested.get(f"{away} 赛季统计")
        stand = requested.get("积分榜")
        parts.append(f"【赛季统计（{league_name} {season}；统计采集 {stamp or '—'}，"
                     f"积分榜采集 {stand or '—'}）】\n" + "\n".join(stats_lines))
    if injuries["status"] == "ok":
        parts.append(_injuries_text(injuries_by_team, home_id, away_id, home, away,
                                    previous_xi, lineup_map))
    elif injuries["status"] == "unsupported":
        parts.append("【伤停】" + _unsupported_text("伤停", coverage) + "；健康情况未知")
    elif injuries["status"] == "empty":
        parts.append("【伤停】（/injuries，开球前名单）" + _block_why(injuries) + "；健康情况未知")
    if lineups["status"] == "empty":
        parts.append("【首发】截至采集时未返回首发（不代表球队尚未公布；官方常见在开球前 20~40 分钟）")
    elif lineup_map:
        parts.append(_lineups_text(lineup_map, home_id, away_id, home, away, compare,
                                   league_id))
    parts.extend(errors)

    parts.append(_CONTEXT_HINT)
    parts.append(_TAIL_NOTE)
    text = "\n".join(parts)

    captured = clock()          # 全部输入就绪后的真实时刻，不用调用开始或盘口快照时间
    if kickoff is not None and captured >= kickoff:
        log.warning("基本面采集跨过开球（fixture %s），本批作废，改读赛前快照", fixture_id)
        return replay_fundamentals(conn, fixture_id)
    # 模型输入只用本次请求到的完整积分榜（结构化数据，不从报告文字反解析）
    flags["form_snapshot"], flags["form_status"] = make_form_snapshot(
        tables, fixture_id=fixture_id, league_id=league_id, league_name=league_name,
        season=season, home_id=home_id, away_id=away_id,
        captured_utc=db.snapshot_time(captured), expected_team_ids=expected_teams)
    # 赛季统计与积分榜在模型所用场地（主队主场 / 客队客场）冲突时，F0 不混用两表
    for tid, venue, stats in ((home_id, "home", home_stats), (away_id, "away", away_stats)):
        if flags["form_status"] == "ok" and stats:
            check = stats_vs_standings(season_stats_summary(stats), standings_rows.get(tid))
            if any(c["side"] == venue for c in check["sides"]):
                flags["form_snapshot"], flags["form_status"] = None, "source_conflict"
    flags["snapshot"] = {"status": "preview", "id": None}
    if purpose in _SNAPSHOT_PURPOSES:
        if kickoff is None:
            flags["snapshot"] = {"status": "not_saved", "reason": "kickoff_unknown", "id": None}
        else:
            payload = {
                "schema": db.SNAPSHOT_SCHEMA,
                "meta": {"fixture_id": fixture_id, "league_id": league_id,
                         "league_name": league_name, "season": season,
                         "home": home_raw, "away": away_raw, "home_id": home_id,
                         "away_id": away_id, "kickoff_utc": db.snapshot_time(kickoff)},
                "started_utc": db.snapshot_time(now),
                "captured_utc": db.snapshot_time(captured),
                "requests": requested,
                "coverage": coverage,
                "blocks": blocks,
                "flags": {key: flags[key] for key in
                          [k for k, _ in _BLOCK_KEYS] + ["missing"]},
                "form_snapshot": flags.get("form_snapshot"),
                "form_status": flags.get("form_status"),
                "data": {"home_recent": home_recent, "away_recent": away_recent,
                         "h2h": h2h, "home_next": home_next, "away_next": away_next,
                         "standings": tables, "injuries": injuries_raw,
                         "home_stats": home_stats, "away_stats": away_stats,
                         "lineups": lineups_raw, "history_prices": prices},
                "facts": next((p for p in parts if p.startswith("【事实表】")), ""),
                "text": text,
            }
            try:
                sid = db.save_fundamental_snapshot(
                    conn, fixture_id=fixture_id, kickoff_utc=db.snapshot_time(kickoff),
                    captured_utc=db.snapshot_time(captured), source=purpose,
                    payload=payload)
            except sqlite3.Error as exc:            # 只在写入边界处理真实数据库故障
                log.warning("基本面快照写入失败（fixture %s）：%s", fixture_id,
                            type(exc).__name__)
                flags["snapshot"] = {"status": "not_saved", "reason": type(exc).__name__,
                                     "id": None}
                text += "\n⚠️ 本次赛前数据未归档，赛后无法按本次输入回放。"
            else:
                flags["snapshot"] = {"status": "saved", "id": sid, "fixture_id": fixture_id,
                                     "captured_utc": db.snapshot_time(captured),
                                     "source": purpose}
    return text, flags


def build_fundamentals(conn, fixture_id: int) -> str:
    """组装某场比赛的两队基本面文本（默认 preview：只取数，不写快照）。"""
    return build_fundamentals_ex(conn, fixture_id)[0]

"""
配置中心 —— 联赛清单、关注庄家、轮询间隔、节点定义

所有 ID 均由阶段 0 探针（scripts/probe.py）实测确认，非猜测。
增删联赛只改这里，无需动其它代码（配置驱动）。
"""

import os
import re
import logging
import math

from dotenv import load_dotenv

# config 在导入链最前端被加载（daemon→db→config），早于 tgbot 的 load_dotenv()。
# 这里必须自己先加载 .env，否则模块体里 os.getenv(...) 读到的全是空
# （TELEGRAM_BROADCAST_TARGETS 曾因此读不到、/publish 后不弹通知按钮）。
load_dotenv()

# ─── TypeSafe / Jev：独立于现有 LLM provider 路由 ───────────────────────────
_typesafe_log = logging.getLogger("odds_bot.config")
TYPESAFE_STARTUP_ISSUES: list[str] = []


def _typesafe_mode(name: str) -> str:
    value = os.getenv(name, "off").strip().lower()
    if value in {"off", "shadow", "active"}:
        return value
    TYPESAFE_STARTUP_ISSUES.append(f"{name} 无效，已设为 off")
    return "off"


def _typesafe_confidence(name: str) -> float | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        TYPESAFE_STARTUP_ISSUES.append(f"{name} 不是有效的 0..1 数值")
        return None
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        TYPESAFE_STARTUP_ISSUES.append(f"{name} 不在 0..1 范围内")
        return None
    return value


def _typesafe_positive_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)).strip())
    except (AttributeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def _typesafe_nonnegative_int(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
    except (AttributeError, ValueError):
        return default
    return value if value >= 0 else default


TYPESAFE_API_KEY = os.getenv("TYPESAFE_API_KEY", "").strip()
TYPESAFE_BASE_URL = os.getenv("TYPESAFE_BASE_URL", "").strip()
TYPESAFE_MODEL = (
    os.getenv("TYPESAFE_MODEL", "jev-1.13.0").strip()
    or "jev-1.13.0"
)
TYPESAFE_HTTP_TIMEOUT_SECONDS = _typesafe_positive_float(
    "TYPESAFE_HTTP_TIMEOUT_SECONDS", 5.0)
TYPESAFE_MAX_RETRIES = _typesafe_nonnegative_int("TYPESAFE_MAX_RETRIES", 2)
TYPESAFE_RETRY_BUDGET_SECONDS = _typesafe_positive_float(
    "TYPESAFE_RETRY_BUDGET_SECONDS", 12.0)

TYPESAFE_LESSON_MODE = _typesafe_mode("TYPESAFE_LESSON_MODE")
TYPESAFE_DECISION_MODE = _typesafe_mode("TYPESAFE_DECISION_MODE")
TYPESAFE_LESSON_MIN_CONFIDENCE = _typesafe_confidence(
    "TYPESAFE_LESSON_MIN_CONFIDENCE")
TYPESAFE_DECISION_MIN_CONFIDENCE = _typesafe_confidence(
    "TYPESAFE_DECISION_MIN_CONFIDENCE")

for _feature, _mode, _threshold in (
    ("lesson", TYPESAFE_LESSON_MODE, TYPESAFE_LESSON_MIN_CONFIDENCE),
    ("decision", TYPESAFE_DECISION_MODE, TYPESAFE_DECISION_MIN_CONFIDENCE),
):
    if _mode == "active" and _threshold is None:
        _issue = (f"TYPESAFE_{_feature.upper()}_MODE=active 缺少经评测的 "
                  f"TYPESAFE_{_feature.upper()}_MIN_CONFIDENCE，已降级为 shadow")
        TYPESAFE_STARTUP_ISSUES.append(_issue)
        if _feature == "lesson":
            TYPESAFE_LESSON_MODE = "shadow"
        else:
            TYPESAFE_DECISION_MODE = "shadow"

if ((TYPESAFE_LESSON_MODE != "off" or TYPESAFE_DECISION_MODE != "off")
        and not TYPESAFE_API_KEY):
    TYPESAFE_STARTUP_ISSUES.append(
        "TypeSafe 模式已开启但未配置 TYPESAFE_API_KEY，功能不可用并将走现有 fallback"
    )

# 投注决策分层（docs/投注决策分层改造计划.md 10.1）：独立开关，默认 off，只在这里解析一次。
#   off     —— 完全按旧策略，不做任何新计算；
#   observe —— 第 7、8 节与提示词原样，旧策略定稿，另在 decision_final.pricing_v2 附观察记录；
#   active  —— 出稿与审计用同一份新版定价，新版程序池定稿（最多一次 Jev）。
# 只在 TYPESAFE_DECISION_MODE=active 时生效；off/shadow 下不升级、不伪造正式定稿。
DECISION_V2_MODE = os.getenv("DECISION_V2_MODE", "off").strip().lower()
if DECISION_V2_MODE not in {"off", "observe", "active"}:
    TYPESAFE_STARTUP_ISSUES.append("DECISION_V2_MODE 无效，已设为 off")
    DECISION_V2_MODE = "off"
if DECISION_V2_MODE != "off" and TYPESAFE_DECISION_MODE != "active":
    TYPESAFE_STARTUP_ISSUES.append(
        f"DECISION_V2_MODE={DECISION_V2_MODE} 需要 TYPESAFE_DECISION_MODE=active，当前未生效")


def decision_v2_mode() -> str:
    """实际生效的新版决策模式：TypeSafe 定稿不是 active 时一律视为 off。"""
    return DECISION_V2_MODE if TYPESAFE_DECISION_MODE == "active" else "off"


for _issue in TYPESAFE_STARTUP_ISSUES:
    _typesafe_log.warning("TypeSafe 启动检查：%s", _issue)


# ─── API-Football 端点 ──────────────────────────────────────────────────────
BASE_URL = "https://v3.football.api-sports.io"
AUTH_HEADER = "x-apisports-key"     # 直连鉴权头（非 RapidAPI）

# ─── 关注的联赛（league_id 与 season 均已实测）──────────────────────────────
# 格式：league_id -> (中文名, season)
# season 注意：欧洲跨年联赛 2026-27 标记为 2026；北欧/南美/世界杯为自然年；
# 日职联改秋春制后例外，2026-27 标记为 2027。年份以 /leagues?current=true 为准
# （2026-12-28 全表实测）。这里只是初值：换季由任务 A 自动推进，见 scheduler.roll_seasons；
# 手工改大年份后重启也会同步到已有数据库，见 db.seed_config。
#
# 两层结构：
#   DEFAULT_ENABLED_LEAGUES —— 开机即抓的核心联赛（enabled=1）
#   EXTRA_LEAGUES           —— 写入可选池但默认停用（enabled=0），TG bot 点开即用
# 调度器只抓数据库里 enabled=1 的，所以加进 EXTRA 不会平白消耗额度。

# 默认启用：五大联赛 + 五大杯赛 + 冰岛超/沙特联/中超 + 欧战 + 国家队大赛
DEFAULT_ENABLED_LEAGUES: dict[int, tuple[str, int]] = {
    39:  ("英超 EPL",            2026),
    140: ("西甲 La Liga",        2026),
    78:  ("德甲 Bundesliga",     2026),
    135: ("意甲 Serie A",        2026),
    61:  ("法甲 Ligue 1",        2026),
    45:  ("足总杯 FA Cup",       2026),
    143: ("西班牙国王杯 Copa del Rey", 2026),
    81:  ("德国杯 DFB Pokal",    2026),
    137: ("意大利杯 Coppa Italia", 2026),
    66:  ("法国杯 Coupe de France", 2026),
    164: ("冰岛超 Úrvalsdeild",  2026),
    307: ("沙特联 Pro League",   2026),
    169: ("中超 CSL",            2026),
    2:   ("欧冠 Champions Lg",   2026),
    3:   ("欧联 Europa Lg",      2026),
    848: ("欧协联 Conference",   2026),
    5:   ("欧国联 Nations Lg",   2026),
    # API 按目标正赛年份标记：2026-09 开始的预选赛属于 2027 届，不能填 2026。
    36:  ("非洲杯预选赛 AFCON Qualifiers", 2027),
    1:   ("世界杯 World Cup",    2026),
}

# 扩充可选池：默认停用，需要时在 TG bot /leagues 面板点开
EXTRA_LEAGUES: dict[int, tuple[str, int]] = {
    # 英格兰次级
    40:  ("英冠 Championship",   2026),
    41:  ("英甲 League One",     2026),
    42:  ("英乙 League Two",     2026),
    # 其他五大次级
    141: ("西乙 Segunda",        2026),
    79:  ("德乙 2.Bundesliga",   2026),
    136: ("意乙 Serie B",        2026),
    62:  ("法乙 Ligue 2",        2026),
    # 其他欧洲顶级
    88:  ("荷甲 Eredivisie",     2026),
    94:  ("葡超 Primeira Liga",  2026),
    144: ("比甲 Jupiler Pro",    2026),
    203: ("土超 Süper Lig",      2026),
    179: ("苏超 Premiership",    2026),
    197: ("希超 Super League 1", 2026),
    235: ("俄超 Premier League", 2026),
    207: ("瑞士超 Super League", 2026),
    218: ("奥甲 Bundesliga",     2026),
    119: ("丹超 Superliga",      2026),
    113: ("瑞典超 Allsvenskan",  2027),
    103: ("挪超 Eliteserien",    2027),
    106: ("波兰 Ekstraklasa",    2026),
    333: ("乌超 Premier League", 2026),
    210: ("克甲 HNL",            2026),
    # 美洲
    71:  ("巴西甲 Serie A",      2027),
    128: ("阿甲 Liga Pro",       2027),
    253: ("美职联 MLS",          2027),
    262: ("墨超 Liga MX",        2026),
    239: ("哥伦比亚 Primera A",  2027),
    265: ("智利甲 Primera",      2026),
    # 亚洲/大洋洲
    98:  ("日职联 J1",           2027),
    292: ("韩K联 K League 1",    2026),
    188: ("澳超 A-League",       2026),
}

# 合并：种子灌库时用（值含 enabled 标记）
WATCH_LEAGUES: dict[int, tuple[str, int]] = {
    **DEFAULT_ENABLED_LEAGUES, **EXTRA_LEAGUES,
}

# ─── 关注的庄家（bookmaker_id 已用 /odds/bookmakers 实测，共 33 家）──────────
# 全部写入可选池；DEFAULT_ENABLED_BOOKMAKERS 默认启用，其余 TG bot 点开。
ALL_BOOKMAKERS: dict[int, str] = {
    1: "10Bet", 2: "Marathonbet", 3: "Betfair", 4: "Pinnacle", 5: "SBO",
    6: "Bwin", 7: "William Hill", 8: "Bet365", 9: "Dafabet", 10: "Ladbrokes",
    11: "1xBet", 12: "BetFred", 13: "188Bet", 15: "Interwetten", 16: "Unibet",
    17: "5Dimes", 18: "Intertops", 19: "Bovada", 20: "Betcris", 21: "888Sport",
    22: "Tipico", 23: "Sportingbet", 24: "Betway", 25: "Expekt", 26: "Betsson",
    27: "NordicBet", 28: "ComeOn", 30: "Netbet", 32: "Betano", 33: "Fonbet",
    34: "Superbet", 36: "BetVictor",
}

# 默认启用的 12 家主流（前两家是风控双锚）
DEFAULT_ENABLED_BOOKMAKERS: set[int] = {
    4,   # Pinnacle  亚盘风控锚 <0.96 报警
    8,   # Bet365    欧指基准锚 >1.03 报警
    7,   # William Hill
    2,   # Marathonbet
    3,   # Betfair
    11,  # 1xBet
    16,  # Unibet
    36,  # BetVictor
    1,   # 10Bet
    5,   # SBO
    32,  # Betano
    9,   # Dafabet
}

# 兼容旧引用：种子用全集
BOOKMAKER_NAMES: dict[int, str] = ALL_BOOKMAKERS
# 凯利池 = 数据库里启用的庄家（运行时由 db.get_enabled_bookmaker_ids 提供）；
# 这里作为离线/兜底默认值
KELLY_POOL_IDS = set(DEFAULT_ENABLED_BOOKMAKERS)

# ─── bet 类型 ID（已实测）────────────────────────────────────────────────────
BET_MATCH_WINNER = 1     # 欧赔 1X2，value: Home/Draw/Away
BET_ASIAN_HANDICAP = 4   # 亚盘，value: "Home +0.75" / "Away -1.25"（含完整 1/4 盘）
BET_OVER_UNDER = 5       # 大小球（总进球数），value: "Over 2.5" / "Under 2.5"
BET_BTTS = 8             # 双进（两队都进球 BTTS），value: "Yes" / "No"（无盘口线）
BET_TOTAL_HOME = 16      # 主队大小球（主队进球总数），value: "Over 1.5" / "Under 1.5"
BET_TOTAL_AWAY = 17      # 客队大小球（客队进球总数），value: "Over 2.5" / "Under 2.5"

# ─── 走地(滚球/in-play) bet 类型 ID ─────────────────────────────────────────
# ⚠️ /odds/live 的 bet id 体系与盘前 /odds 完全不同（已用 scripts/probe_live.py 实测）。
# 走地结构：盘口线在独立 handicap 字段，value 仅 Over/Under/Home/Away；
# 亚盘/大小球每盘带 main:true 标主盘口线；欧赔(59)无 main、直接取三条 value。
BET_LIVE_1X2 = 59             # 走地欧赔 Fulltime Result（无 main，三条 value 直取）
BET_LIVE_ASIAN_HANDICAP = 33  # 走地亚盘（取 main:true 主盘口线）
BET_LIVE_OVER_UNDER = 36      # 走地大小球 Over/Under Line（取 main:true 主盘口线）

# ─── 轮询间隔与临场窗口 ──────────────────────────────────────────────────────
TASK_A_HOURS = "2,14"    # 每日赛程更新：北京时间 02:00 和 14:00 各一次
TASK_A_MINUTE = 0        # 整点触发
SEASON_ROLL_GRACE_DAYS = 7   # 自动换季：旧赛季近 N 天内开球但未完赛的场次仍算未踢完
                             # （等上游补比分/改期）；更早的多为永久延期，不再阻塞换季
SEASON_BLOCKED_ALERT_DAYS = 7  # 旧赛季未踢完、新赛季 N 天内就开打时，提醒管理员手动决定
TASK_B_HOURS = 1         # 常规赔率：每 1 小时（早节点初盘/中盘间隔大，
                         # 2h 一轮易漏抓；1h 让 -72/-48/-36/-24h 稳定落袋。
                         # Pro 额度 7500/日，每轮约 30 场，远未触顶）
TASK_C_MINUTES = 15      # 临场高频：每 15 分钟
NEAR_KICKOFF_HOURS = 2.0 # 任务 C 的"临场"定义：开球前 2 小时内
# 任务 D：临场冲刺档。开球前 SPRINT_KICKOFF_MINUTES 分钟内再加密到每
# TASK_D_MINUTES 分钟一次，专抓临场④(-0.5h)→即时这段"知情资金窗口"。
# 此窗口变盘最猛，15min 粒度偏粗，5min 把封盘前的最后异动采全。
# 临场比赛通常仅数场，每场每 5min 一次，Pro 额度(7500/日)绰绰有余。
TASK_D_MINUTES = 5
SPRINT_KICKOFF_MINUTES = 30  # 任务 D 的"冲刺"定义：开球前 30 分钟内

# ─── 任务 E：走地(滚球)实时播报 ─────────────────────────────────────────────
# 用户 /live 订阅一场进行中比赛，后台每 LIVE_MINUTES 分钟 Bulk 抓一次全部
# 进行中比赛(/odds/live 不带 fixture，一次拿全量)，按订阅 fid 过滤、检测异动、
# 有显著异动才推送。Bulk 方式成本与订阅数解耦，封顶 480 请求/天。
LIVE_MINUTES = 1              # 走地抓取/检测间隔（分钟）。1min：进球后封盘/重开/
                             # 水位剧调常在数十秒内完成，3min 粒度会漏掉关键窗口，
                             # 故加密到 1min（Bulk 一次拿全量，约 1440 请求/天，
                             # 由 LIVE_QUOTA_FLOOR=500 护栏在额度见底时自动暂停）。
LIVE_WATER_DELTA = 0.08      # 主水位跳变推送门槛（超过即视为显著异动）
LIVE_MAX_ELAPSED = 130       # 进行分钟数超此值仍在订阅中，视为已结束，自动退订
LIVE_QUOTA_FLOOR = 500       # 额度护栏：当日剩余额度 < 此值时暂停走地抓取
LIVE_MAX_SUBS_PER_CHAT = 3   # 每人最多同时订阅的走地场数（防滥用）
LIVE_ANCHOR_BM = 0           # 走地为聚合盘、不分庄家，快照 bookmaker_id 统一记 0

# API-Football fixture.status.short 状态码语义（走地阶段标注与终局判定用）。
# 进行中各阶段：1H上半 / HT中场 / 2H下半 / ET加时 / BT加时中场休息 / P点球大战 / LIVE通用进行中
# 终局：FT常规结束 / AET加时后结束 / PEN点球后结束
# 异常未开打/中断：TBD待定 / NS未开 / SUSP中断 / INT中断 / PST延期 / CANC取消 / ABD放弃 / AWD判负 / WO弃权
LIVE_STATUS_IN_PROGRESS = {"1H", "HT", "2H", "ET", "BT", "P", "LIVE"}
LIVE_STATUS_FINISHED = {"FT", "AET", "PEN"}          # 正常结束（有比分）
LIVE_STATUS_ABNORMAL_END = {"SUSP", "INT", "PST", "CANC", "ABD", "AWD", "WO"}  # 异常终止
# 走地阶段中文标签（推送里显示，让用户一眼看出是否进入加时/点球）
LIVE_PHASE_ZH = {
    "1H": "上半场", "HT": "中场", "2H": "下半场",
    "ET": "加时赛", "BT": "加时中场", "P": "点球大战",
    "LIVE": "进行中", "AET": "加时结束", "PEN": "点球结束", "FT": "完场",
}

# ─── 赛前抓取(任务 B/C/D)额度护栏 ────────────────────────────────────────────
# 走地(E)早有 LIVE_QUOTA_FLOOR 护栏，但占额度大头的赛前 B/C/D 一直裸奔——
# 只会被动撞 429 再切 key，两个 key 都耗尽就静默 None，且管理员无感知。
# 这里给 B/C/D 加额度刹车 + 管理员 TG 告警：每场抓取前检查 last_remaining()，
# 低于对应 floor 则本轮提前中止，并给管理员推一条当日去重告警。
#
# 分级护栏（让低优先的先停，保住要紧的高频抓取）：
#   任务 B(常规、每场每日抓 24 次、最吃额度) → 高 floor，最先停
#   任务 C/D(临场/冲刺、采的是最关键的封盘前异动) → 低 floor，最后停
#   任务 E(走地) → LIVE_QUOTA_FLOOR=500，最低，最后才停
# floor 越高越早触发；优先级 E ≈ C/D > B。
ODDS_QUOTA_FLOOR = 800        # 任务 B 默认护栏（最先停）
ODDS_QUOTA_FLOOR_NEAR = 550   # 任务 C/D 临场护栏（比 B 低，更晚停，略高于走地 500）
ODDS_DAYS_AHEAD = 4      # 任务 B 抓未来 N 天内的比赛。设 4(=96h)而非 3:
                         # SOP 初盘①在 -72h，若窗口恰为 72h 该点落在边缘易抓漏；
                         # 放宽到 96h 让 -72h 稳定落在窗口内，确保初盘①采到。

# 每次请求之间的节流（秒），保护每分钟 300 限速
REQUEST_THROTTLE_SEC = 0.3

# ─── 10 节点定义（距开球小时数 → 节点标签）──────────────────────────────────
# 轮询是定时的，抓到的散点按"距开球时长"对齐到最近的 SOP 节点语义。
# (小时阈值, 标签)：snapshot 距开球的小时数 >= 阈值时归入该节点
NODE_THRESHOLDS: list[tuple[float, str]] = [
    (72, "初盘①"),
    (48, "初盘②"),
    (36, "中盘①"),
    (24, "中盘②"),
    (12, "中盘③"),
    (6,  "临场①"),
    (3,  "临场②"),
    (1.5, "临场③"),
    (0.5, "临场④"),
    (0,  "即时"),
]

# ─── 数据库 ──────────────────────────────────────────────────────────────────
DB_PATH = "odds.db"

# 亚盘让球符号修复时点（UTC）。此前 parser 写成 handicap = -raw（见 parser.parse_ah_value），
# 早于此时点的 market='ah' 行让球符号整体相反；读库处一律经 db.ah_handicap_sql() 翻回，
# 不改库内原始数据。时点由导出库逐小时实测：2026-09-06 16:40Z 及以前全反、16:57Z 起全正。
AH_SIGN_FIX_UTC = "2026-09-06T16:50:00Z"

# ─── Telegram bot ────────────────────────────────────────────────────────────
# token 与白名单从 .env 读取，不写死在代码里：
#   TELEGRAM_BOT_TOKEN=123456:ABC...
#   TELEGRAM_ALLOWED_CHAT_IDS=11111111,22222222   （逗号分隔，只有这些人能操控）
TELEGRAM_API = "https://api.telegram.org"
TG_POLL_TIMEOUT = 50          # long polling 超时（秒）
TG_LEAGUES_PER_ROW = 2        # 联赛按钮每行个数
TG_BOOKMAKERS_PER_ROW = 3     # 庄家按钮每行个数
# /leagues 面板「改赛季」可选年份。watched_leagues.league_id 是主键，每个联赛只
# 持有一个 season；点某年即把该联赛的抓取赛季切到该年（覆盖旧值）。跨年联赛
# （2025-26）在 API-Football 里标记为起始年 2025，故列 2025~2030 覆盖近几季。
LEAGUE_SEASON_CHOICES = [2025, 2026, 2027, 2028, 2029, 2030]
PUBLISH_DATES_PER_PAGE = 8    # /publish 日期列表每页条数（随天数累积，需翻页）
TG_MSG_MAX = 4000             # 单条消息最大字符（Telegram 上限 4096，留余量）
# 访客每日 /analyze 次数上限（管理员不受限）。防额度被刷；0 或负数=不限制。
VISITOR_ANALYZE_DAILY_LIMIT = 10

# ─── /parlay 3串1串关分析（Beta）────────────────────────────────────────────
# 一次串关现场跑 3 场重档单场精算再串。配额「共享双扣」：
#   - 每腿各扣 1 次 VISITOR_ANALYZE_DAILY_LIMIT（共享桶，一次串关扣 3）；
#   - 另设串关专属日上限 VISITOR_PARLAY_DAILY_LIMIT（跑满 2 次 = 6 场）。
# 准入需同时满足：analyze 剩余 ≥ PARLAY_LEGS 且 parlay 剩余 ≥ 1。管理员不受限。
VISITOR_PARLAY_DAILY_LIMIT = 2   # 访客每日串关次数上限（0 或负数=不限制）
PARLAY_LEGS = 3                  # 只做 3串1（2串1 无 ×1.15 增益，见 reference_staking_kelly §5.2）
PARLAY_BCG_MULTIPLIER = 1.15     # BCG 平台 3串1 总赔率增益（抵消抽水连乘）
PARLAY_STAKE_BANKROLL = 100.0    # 凯利注额本金基准（与单场一致）
PARLAY_STAKE_CAP = 12.0          # 单注上限（$）
# 证据强度 → 凯利分数 k（同 reference_staking_kelly：强 1/2、中 1/4、弱 1/8、无 0）。
# 串关取三腿最弱腿的档位定 k（木桶效应）。
PARLAY_EVIDENCE_K = {"strong": 0.5, "medium": 0.25, "weak": 0.125, "none": 0.0}
PARLAY_MIN_EVIDENCE = "medium"   # 准入门槛：每腿信号强度须 ≥ 此档（§5.2 准入①）
# 证据四层（CLAUDE.md 步骤 7）：凯利分数 k = 信号强度基础 k × 数据质量系数。
# 信号强度只来自「已验证」假设与基本面覆盖；登记表没有「已验证」假设时，
# 代码把信号强度上限压在 weak（过渡期串关因此一律拆单关）。
SIGNAL_BASE_K = {"none": 0.125, "weak": 0.125, "medium": 0.25, "strong": 0.5}
# 数据质量 → 质量系数：(下限, 系数)，从高到低取第一个满足的档。<40 → 0（空仓）。
QUALITY_K_FACTORS = [(80, 1.0), (60, 0.75), (40, 0.5), (0, 0.0)]
QUALITY_MIN_TO_BET = 40          # 数据质量低于此值本场全部空仓（含探索注）
QUALITY_DEFAULT = 70             # 报告未写数据质量时的保守默认（取 0.75 档）
HYPOTHESIS_REGISTRY = "rules/假设登记表.md"

# 影子倾向（docs/置信度影子倾向计划.md）：只记录，不影响结论、选中项与注额。
SHADOW_LEAN_MODE = os.getenv("SHADOW_LEAN_MODE", "on").strip().lower()   # on / off
SHADOW_LEAN_CONF_MIN = 50        # 低于此值视为不合法（强制选边时把握不可能低于抛硬币）
SHADOW_LEAN_CONF_MAX = 100

# 置信度研究记录（docs/置信度评分与决策可靠性改造计划.md 4.1）：三个状态都没有修改决策的权限。
#   off     —— 默认，不写任何研究文件；
#   record  —— 每次正式定稿后把原稿与上下文存进 CONFIDENCE_STORE/records（TG 与归档逐字不变）；
#   display —— 同 record，另在普通与全模型精算的 TG 消息末尾附一行「正式选项复核」（只用于显示）。
# 不会自动修改 DECISION_V2_MODE；研究开关单独开启不触发新版定价。
def _confidence_mode(raw: str | None) -> str:
    """只在配置入口处理空格、大小写与非法值；非法值按启动检查提示并回到 off。"""
    mode = (raw or "off").strip().lower()
    if mode in {"off", "record", "display"}:
        return mode
    TYPESAFE_STARTUP_ISSUES.append("CONFIDENCE_MODE 无效，已设为 off")
    _typesafe_log.warning("TypeSafe 启动检查：%s", "CONFIDENCE_MODE 无效，已设为 off")
    return "off"


CONFIDENCE_MODE = _confidence_mode(os.getenv("CONFIDENCE_MODE"))
CONFIDENCE_STORE = "data/confidence"          # 已被 Git 忽略；清单是可重建的派生物

# 探索注（无正 edge 时收集 BCG 执行样本，见 reference_staking_kelly 3.4）
EXPLORE_MODE = os.getenv("EXPLORE_MODE", "on").strip().lower()   # on / off
EXPLORE_MIN_EDGE = float(os.getenv("EXPLORE_MIN_EDGE", "-0.03"))  # 只在价格接近公平时探索
EXPLORE_STAKE = float(os.getenv("EXPLORE_STAKE", "1.0"))          # 每注固定美元数
EXPLORE_DAILY_MAX = int(os.getenv("EXPLORE_DAILY_MAX", "5"))      # 每日探索注上限（按报告生成日）
# ─── 自定义侧重（见 docs/自定义侧重优化计划.md）─────────────────────────────
FOCUS_AGGRESSIVE_K_MULT = float(os.getenv("FOCUS_AGGRESSIVE_K_MULT", "2.0"))
FOCUS_CONSERVATIVE_K_MULT = float(os.getenv("FOCUS_CONSERVATIVE_K_MULT", "0.5"))
FOCUS_K_MAX = 0.5                 # 激进口径下凯利分数的上限
FOCUS_SCORE_TOP_N = 8             # 比分概率表行数
FOCUS_SCORE_VALUE_MARGIN = 0.15   # 波胆报价需高出公平赔率的比例
FOCUS_TEXT_MAX_CHARS = 2000
# Beta 提示：/parlay 仍在打磨，各处引用此常量，日后一键去 Beta。
PARLAY_BETA_NOTICE = ("⚠️ /parlay 为 Beta 实验功能，串关判定仍在打磨，"
                      "结果仅供参考，请自行复核。")

# /publish 发布成功后可选广播的目标（群聊/频道）。从 .env 读：
#   TELEGRAM_BROADCAST_TARGETS=群聊|-1001111111,频道|-1002222222
# 每项 "标签|chat_id"，逗号分隔。标签是按钮上显示的中文名，chat_id 是群/频道的数字 id
# （群/超级群/频道一般是 -100 开头的负数）。发布完成后机器人按你勾选的目标推送文章链接。
# 注意：机器人必须已在该群里（频道则需设为频道管理员）才能发出，否则推送会失败。
def _parse_broadcast_targets(raw: str) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for item in raw.split(","):
        item = item.strip()
        if not item or "|" not in item:
            continue
        label, _, cid = item.partition("|")
        label, cid = label.strip(), cid.strip()
        if label and cid.lstrip("-").isdigit():
            out.append((label, int(cid)))
    return out


TELEGRAM_BROADCAST_TARGETS = _parse_broadcast_targets(
    os.getenv("TELEGRAM_BROADCAST_TARGETS", ""))

# ─── 旧数据清理 ──────────────────────────────────────────────────────────────
CLEANUP_DAYS = 90             # 删除开球早于 N 天前的比赛及其快照（留 3 个月供假设回测）
CLEANUP_LIVE_DAYS = 7         # 走地快照(live_odds_history)保留 N 天。该表无 fixtures
                              # 外键，不随 CLEANUP_DAYS 的子查询一起清，需独立保留期

# ─── LLM 精算 (/analyze) ─────────────────────────────────────────────────────
# 密钥按授权组从 .env 的 LLM_ROUTE_ENDPOINTS 读取；格式 group|key|url|label。
# 模型先由档位×角色选定，再由 llm_route_groups_for_model 定位允许的密钥组。
# LLM_MODEL 是【重档默认模型】的兼容常量：等于 LLM_TIER_MODELS["heavy"]["default"]。
# 运行时实际用哪个重档模型由 db.llm_runtime_state 决定（/llm 面板可切 astra/grok），
# llm_client 按【档位 tier】而非模型名路由（见 _resolve_model）。此常量供 probe_llm 等直读兜底。
LLM_MODEL = "gpt-6.2-astra-cpa"
LLM_TIMEOUT = 300             # 秒，重档推理 + 长报告，给足超时
def _positive_env_int(name: str, default: int) -> int:
    """读取正整数环境变量；空值、非整数或非正数均安全回退默认值。"""
    try:
        value = int(os.getenv(name, str(default)).strip())
    except (AttributeError, ValueError):
        return default
    return value if value > 0 else default


def _parse_model_token_limits(raw: str) -> dict[str, int]:
    """解析 `model:tokens,model:tokens`，忽略格式错误或非正数条目。"""
    limits: dict[str, int] = {}
    for item in re.split(r"[,\n]", raw or ""):
        item = item.strip()
        if not item or ":" not in item:
            continue
        model, raw_limit = (part.strip() for part in item.rsplit(":", 1))
        try:
            limit = int(raw_limit)
        except ValueError:
            continue
        if model and limit > 0:
            limits[model] = limit
    return limits


# 重档报告的默认输出预算；可在服务器 .env 覆盖，无需改代码。
# Chat Completions 的该预算同时容纳 reasoning token 与可见正文。
LLM_MAX_TOKENS = _positive_env_int("LLM_MAX_TOKENS", 32000)
# 可选的按模型覆盖，例如：
# LLM_MODEL_MAX_TOKENS=model-id:48000,another-model:64000
# 未列出的模型继续使用上面的全局默认；走地/基本面显式传入的小预算优先级更高。
LLM_MODEL_MAX_TOKENS: dict[str, int] = _parse_model_token_limits(
    os.getenv("LLM_MODEL_MAX_TOKENS", ""))


def llm_max_tokens_for_model(model: str) -> int:
    """返回模型的重档输出预算（按模型覆盖 > 全局默认）。"""
    if model in LLM_MODEL_MAX_TOKENS:
        return LLM_MODEL_MAX_TOKENS[model]
    # 本地别名（-cpa / -op）未单列时沿用基础模型标准名的预算
    return LLM_MODEL_MAX_TOKENS.get(llm_base_model(model), LLM_MAX_TOKENS)


# 输入规模只做预警，绝不截断、不压缩、不阻止请求。估算值因不同供应商 tokenizer
# 而存在误差；完成后以接口 usage 返回的实际 token 为准。
LLM_INPUT_WARN_TOKENS = _positive_env_int("LLM_INPUT_WARN_TOKENS", 240000)
# 可选的按模型预警线，例如：model-id:220000,another-model:300000
LLM_MODEL_INPUT_WARN_TOKENS: dict[str, int] = _parse_model_token_limits(
    os.getenv("LLM_MODEL_INPUT_WARN_TOKENS", ""))


def llm_input_warn_tokens_for_model(model: str) -> int:
    """返回模型的输入 token 预警线（按模型覆盖 > 全局预警线）。"""
    if model in LLM_MODEL_INPUT_WARN_TOKENS:
        return LLM_MODEL_INPUT_WARN_TOKENS[model]
    return LLM_MODEL_INPUT_WARN_TOKENS.get(llm_base_model(model), LLM_INPUT_WARN_TOKENS)


# 推理强度（reasoning_effort）档位：/analyze 选完预设/自定义后再选一档。
# key = 传给 API 的原始 reasoning_effort 值；value = TG 中英双语按钮标签。
LLM_EFFORT_LABELS: dict[str, str] = {
    "none":   "关闭 / none",
    "low":    "低 / low",
    "medium": "普通 / medium",
    "high":   "高 / high",
    "xhigh":  "极高 / xhigh",
    "max":    "最高 / max",
    "ultra":  "超高 / ultra",
}
# 访客可选档位（管理员不受限，可用全部 LLM_EFFORT_LABELS）。
# 新增的极高/最高/超高为实验档，仅管理员可用（新档不稳定时只影响管理员自己）。
LLM_EFFORT_VISITOR_ALLOWED: set[str] = {"none", "low", "medium", "high"}
# 默认强度：未显式选择时用（如旧入口直接调 analyze 不带 effort 则传空=不附带字段）
LLM_EFFORT_DEFAULT = "high"

# ─── 模型清单（/llm 面板可选池的唯一真相源）─────────────────────────────────
# 新增候选在此登记模型名、标签、档位与实测强度；同时在部署 .env 的
# LLM_MODEL_MAX_TOKENS / LLM_MODEL_INPUT_WARN_TOKENS 中登记预算及预警线。
# 密钥组不在这里写 —— 由 llm_route_groups_for_model 按模型名前缀推导（见下文）。
#   tiers —— 允许该模型出现在哪些档位的可选池里。
#   efforts —— 该模型接受的 reasoning_effort 原始值；TG 只显示这些选项，请求层再兜底过滤。
# 默认/回退槽不因增加候选而改变。Terra、DeepSeek V4.1 Flash 与 GLM Flash
# 同时开放给 heavy 和 balanced；light 仍严格隔离，防止重模型进入走地 1min 循环。
# light 档跑在走地 1min 广播循环里、是同步阻塞调用，只放最快的模型——
# 放推理重档进去会让单次研判几十秒，拖住下一轮抓取。
# 不同厂商的档位不是同义枚举，必须按模型声明分开维护。不要为了按钮整齐
# 把不支持的值发给上游：有的网关会 400，有的会静默回落，后者更难排查。
_EFFORT_OPENAI_ASTRA = ("low", "medium", "high", "xhigh", "max", "ultra")
_EFFORT_OPENAI_SOL = ("none", "low", "medium", "high", "xhigh", "max",
                      "ultra")
# 2026-10-04 Mixed/Pro 探针均接受这五档；none/minimal/ultra 返回 400。
_EFFORT_OPENAI_61_SOL = ("low", "medium", "high", "xhigh", "max")
# 2026-11-17 CPA 探针：6.2 Sol / Astra 的报错文案列出 low/medium/high/xhigh/max；
# minimal/ultra 返回 400，none 返回 200 但不在其列表内，故不开放。OpenRouter 元数据同为这五档。
# 2026-12-07 IK 三条 GPT 端点：除 ultra 外全部 200（含 none/minimal），HTTP 200 不代表真被执行，
# IK 同样只开放上游列出的这五档。
_EFFORT_OPENAI_62 =("low", "medium", "high", "xhigh", "max")
# GPT-6.3 Astra 按 OpenAI 模型文档登记固定推理强度。
_EFFORT_OPENAI_63 = ("low", "medium", "high", "xhigh", "max")
_EFFORT_OPENAI_TERRA = ("none", "low", "medium", "high", "xhigh", "max")
# Luna max 在当前 OpenAI 端点实测返回 400，但按管理员明确要求保留。
_EFFORT_OPENAI_LUNA = ("none", "low", "medium", "high", "xhigh", "max")
# 两款 GLM 独立维护能力，避免其中一款的端点变更误改另一款。
_EFFORT_GLM_53 = ("low", "high", "max")
# 2026-10-04 两条端点均完成 low/high/max 请求。其他值可能静默回落 max，
# HTTP 200 不等于支持独立强度；只开放模型卡声明的三档。
_EFFORT_GLM_53_FLASH = ("low", "high", "max")
_EFFORT_GROK_46 = ("low", "medium", "high", "xhigh")
_EFFORT_GROK_45 = ("low", "medium", "high")
_EFFORT_DEEPSEEK = ("none", "low", "high", "max")
_EFFORT_GEMINI_38 = ("low", "medium", "high")
# Google 官方（2026-11-15 查阅）：Argon / Carbon 为 low/medium/high（默认 medium）；
# Hydrogen 另有 xhigh（默认 high，xhigh 仅 Hydrogen 支持）。Gemini 4 无法关闭思考，
# 不开放 none。IK / CPA 是否原样转发各档尚未探针验证。
# https://aistudio.google.com/docs/thinking
# https://aistudio.google.com/docs/openai
_EFFORT_GEMINI_4_ARGON = ("low", "medium", "high")
_EFFORT_GEMINI_4_HYDROGEN = ("low", "medium", "high", "xhigh")
# 两款 Claude 5.5 按官方五档登记；IK 兼容接口已通过阻塞/流式探针。
_EFFORT_CLAUDE_55 = ("low", "medium", "high", "xhigh", "max")
# OpenRouter 逐模型档位取自 /api/v1/models 的 reasoning.supported_efforts（2026-11-15）。
# 与 IK / CPA 实测表分开维护：例如 OpenRouter 的 Astra / Sol 不提供 ultra。
_EFFORT_OR_LOW_HIGH = ("low", "medium", "high")
_EFFORT_OR_LOW_XHIGH = ("low", "medium", "high", "xhigh")
_EFFORT_OR_LOW_MAX = ("low", "medium", "high", "xhigh", "max")
_EFFORT_OR_NONE_MAX = ("none", "low", "medium", "high", "xhigh", "max")

LLM_MODELS: dict[str, dict] = {
    # ── 重档池：推理能力优先，跑主 SOP 精算 ──
    # Existing consultation tasks may still use models with no menu tier.
    "gpt-6-astra":      {"label": "IK · GPT-6 Astra", "tiers": ("heavy",),
                           "efforts": _EFFORT_OPENAI_ASTRA},
    "gpt-6-sol":        {"label": "IK · GPT-6 Sol", "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_OPENAI_SOL},
    "gpt-6.1-sol":      {"label": "IK · GPT-6.1 Sol", "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_OPENAI_61_SOL},
    "claude-opus-5-5":  {"label": "IK · Claude Opus 5.5", "tiers": ("heavy",),
                           "efforts": _EFFORT_CLAUDE_55},
    "claude-sonnet-5-5": {"label": "IK · Claude Sonnet 5.5", "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_CLAUDE_55},
    "gpt-5.6-sol":      {"label": "IK · GPT-5.6 Sol", "tiers": (),
                           "efforts": _EFFORT_OPENAI_SOL},
    "glm-5.3":          {"label": "IK · GLM-5.3", "tiers": ("heavy",),
                           "efforts": _EFFORT_GLM_53},
    "grok-4.6":         {"label": "IK · Grok 4.6", "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_GROK_46},
    "deepseek-v4-pro":  {"label": "IK · DeepSeek V4 Pro", "tiers": ("heavy",),
                           "efforts": _EFFORT_DEEPSEEK},
    "gemini-3.8-flash": {"label": "IK · Gemini 3.8 Flash", "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_GEMINI_38},
    "deepseek-v4.1-flash": {
        "label": "IK · DeepSeek V4.1 Flash", "tiers": ("heavy", "balanced", "light"),
        "efforts": _EFFORT_DEEPSEEK,
    },
    # ── 中型池：基本面预分析 + SEO/科普 + 教训提炼 ──
    "gpt-5.6-terra":    {"label": "IK · GPT-5.6 Terra",
                           "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_OPENAI_TERRA},
    "glm-5.3-flash":    {"label": "IK · GLM-5.3 Flash",
                           "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_GLM_53_FLASH},
    "grok-4.5":         {"label": "IK · Grok 4.5", "tiers": ("balanced",),
                           "efforts": _EFFORT_GROK_45},
    "grok-4.7":         {"label": "IK · Grok 4.7", "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_GROK_46},
    # ── 轻型池：走地实时研判 ──
    "gpt-5.6-luna":     {"label": "CPA · GPT-5.6 Luna", "tiers": ("light",),
                           "efforts": _EFFORT_OPENAI_LUNA},
    "gpt-6-luna":      {"label": "CPA · GPT-6 Luna", "tiers": ("light",),
                           "efforts": _EFFORT_OPENAI_LUNA},
    # Append new candidates to preserve existing index-based menu callbacks.
    "gemini-4-argon":   {"label": "IK · Gemini 4 Argon", "tiers": ("heavy", "balanced"),
                           "efforts": _EFFORT_GEMINI_4_ARGON},
    # CPA 返回的完整模型 ID，与 IK 标准名分开登记；追加以保留已有菜单回调编号。
    # efforts 沿用基础模型的本地能力表，CPA 是否接受及落实各档仍需单独探针验证。
    # -high 作为模型名的一部分原样发送，不据此改写用户选择的 reasoning_effort。
    "claude-opus-5-5-high": {
        "label": "CPA · Claude Opus 5.5 High", "tiers": ("heavy",),
        "efforts": _EFFORT_CLAUDE_55,
    },
    "claude-sonnet-5-5-high": {
        "label": "CPA · Claude Sonnet 5.5 High", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_CLAUDE_55,
    },
    "gemini-3.8-flash-high": {
        "label": "CPA · Gemini 3.8 Flash High", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_GEMINI_38,
    },
    "gemini-4-argon-high": {
        "label": "CPA · Gemini 4 Argon High", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_GEMINI_4_ARGON,
    },
    # CPA 的 GPT 与 IK 上游同名，故用本地别名（-cpa 后缀）分开登记，一个模型名只属于一个
    # 授权组；请求时按 upstream 换回上游真实模型名（见 llm_upstream_model）。
    "gpt-6-astra-cpa": {
        "label": "CPA · GPT-6 Astra", "tiers": ("heavy",),
        "efforts": _EFFORT_OPENAI_ASTRA, "upstream": "gpt-6-astra",
    },
    "gpt-6.1-sol-cpa": {
        "label": "CPA · GPT-6.1 Sol", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OPENAI_61_SOL, "upstream": "gpt-6.1-sol",
    },
    "gpt-6.1-terra-cpa": {
        "label": "CPA · GPT-6.1 Terra", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OPENAI_TERRA, "upstream": "gpt-6.1-terra",
    },
    # CPA 完整 ID，-xhigh 随模型名原样发送；efforts 按基础模型 Hydrogen 登记，
    # CPA 名中的 -xhigh 与单独发送的 reasoning_effort 谁优先尚待探针验证。
    "gemini-4-hydrogen-xhigh": {
        "label": "CPA · Gemini 4 Hydrogen XHigh", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_GEMINI_4_HYDROGEN,
    },
    # IK 标准名，按 gemini 家族自动走 ik_gemini；efforts 按 Google 官方能力表登记。
    "gemini-4-carbon":   {"label": "IK · Gemini 4 Carbon", "tiers": ("heavy", "balanced"),
                          "efforts": _EFFORT_GEMINI_4_ARGON},
    "gemini-4-hydrogen": {"label": "IK · Gemini 4 Hydrogen", "tiers": ("heavy", "balanced"),
                          "efforts": _EFFORT_GEMINI_4_HYDROGEN},
    # OpenRouter：本地名 = 标准名 + -op，只走 op_* 组；upstream 是 OpenRouter 的
    # vendor/slug（Claude 用点号版本）。base 指向同一基础模型的标准名，用于继承 .env
    # 的 token 预算/预警线，并让全模型防自审把它与 IK / CPA 同款视为同一模型。
    # 档位沿用标准名；两款仅 OpenRouter 提供的 Claude：Fable 进重档，Haiku 进轻档。
    "gpt-6-astra-op": {
        "label": "OP · GPT-6 Astra", "tiers": ("heavy",), "efforts": _EFFORT_OR_LOW_MAX,
        "upstream": "openai/gpt-6-astra", "base": "gpt-6-astra",
    },
    "gpt-6.1-sol-op": {
        "label": "OP · GPT-6.1 Sol", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_MAX,
        "upstream": "openai/gpt-6.1-sol", "base": "gpt-6.1-sol",
    },
    "gpt-6.1-terra-op": {
        "label": "OP · GPT-6.1 Terra", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_NONE_MAX,
        "upstream": "openai/gpt-6.1-terra", "base": "gpt-6.1-terra",
    },
    "gpt-6-sol-op": {
        "label": "OP · GPT-6 Sol", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_NONE_MAX,
        "upstream": "openai/gpt-6-sol", "base": "gpt-6-sol",
    },
    "gpt-6-luna-op": {
        "label": "OP · GPT-6 Luna", "tiers": ("light",), "efforts": _EFFORT_OR_NONE_MAX,
        "upstream": "openai/gpt-6-luna", "base": "gpt-6-luna",
    },
    "gemini-4-carbon-op": {
        "label": "OP · Gemini 4 Carbon", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_HIGH,
        "upstream": "google/gemini-4-carbon", "base": "gemini-4-carbon",
    },
    "gemini-4-argon-op": {
        "label": "OP · Gemini 4 Argon", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_HIGH,
        "upstream": "google/gemini-4-argon", "base": "gemini-4-argon",
    },
    "gemini-4-hydrogen-op": {
        "label": "OP · Gemini 4 Hydrogen", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_XHIGH,
        "upstream": "google/gemini-4-hydrogen", "base": "gemini-4-hydrogen",
    },
    "gemini-3.8-flash-op": {
        "label": "OP · Gemini 3.8 Flash", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_HIGH,
        "upstream": "google/gemini-3.8-flash", "base": "gemini-3.8-flash",
    },
    "claude-fable-5-2-op": {
        "label": "OP · Claude Fable 5.2", "tiers": ("heavy",), "efforts": _EFFORT_OR_LOW_MAX,
        "upstream": "anthropic/claude-fable-5.2", "base": "claude-fable-5-2",
    },
    "claude-opus-5-5-op": {
        "label": "OP · Claude Opus 5.5", "tiers": ("heavy",), "efforts": _EFFORT_OR_LOW_MAX,
        "upstream": "anthropic/claude-opus-5.5", "base": "claude-opus-5-5",
    },
    "claude-sonnet-5-5-op": {
        "label": "OP · Claude Sonnet 5.5", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_MAX,
        "upstream": "anthropic/claude-sonnet-5.5", "base": "claude-sonnet-5-5",
    },
    "claude-haiku-5-5-op": {
        "label": "OP · Claude Haiku 5.5", "tiers": ("light",), "efforts": _EFFORT_OR_NONE_MAX,
        "upstream": "anthropic/claude-haiku-5.5", "base": "claude-haiku-5-5",
    },
    "grok-4.7-op": {
        "label": "OP · Grok 4.7", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_XHIGH,
        "upstream": "x-ai/grok-4.7", "base": "grok-4.7",
    },
    "grok-4.6-op": {
        "label": "OP · Grok 4.6", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_XHIGH,
        "upstream": "x-ai/grok-4.6", "base": "grok-4.6",
    },
    "grok-4.5-op": {
        "label": "OP · Grok 4.5", "tiers": ("balanced",), "efforts": _EFFORT_OR_LOW_HIGH,
        "upstream": "x-ai/grok-4.5", "base": "grok-4.5",
    },
    # CPA 的 GPT-6.2（2026-11-17 登记），同样用本地别名 -cpa、只走 cpa_gpt。
    "gpt-6.2-sol-cpa": {
        "label": "CPA · GPT-6.2 Sol", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OPENAI_62, "upstream": "gpt-6.2-sol",
    },
    "gpt-6.2-astra-cpa": {
        "label": "CPA · GPT-6.2 Astra", "tiers": ("heavy",),
        "efforts": _EFFORT_OPENAI_62, "upstream": "gpt-6.2-astra",
    },
    # OpenRouter 的 Gemini 4 Neon（2026-11-22 登记）：仅 OpenRouter 提供，档位取
    # /api/v1/models 的 supported_efforts（low~xhigh，同 Hydrogen）。
    "gemini-4-neon-op": {
        "label": "OP · Gemini 4 Neon", "tiers": ("heavy", "balanced"),
        "efforts": _EFFORT_OR_LOW_XHIGH,
        "upstream": "google/gemini-4-neon", "base": "gemini-4-neon",
    },
    # IK 的 GPT-6.2（2026-12-07 登记）：标准名按 gpt 家族走 ik_gpt，档位与强度同 CPA 的 -cpa 别名。
    "gpt-6.2-sol": {"label": "IK · GPT-6.2 Sol", "tiers": ("heavy", "balanced"),
                    "efforts": _EFFORT_OPENAI_62},
    "gpt-6.2-astra": {"label": "IK · GPT-6.2 Astra", "tiers": ("heavy",),
                      "efforts": _EFFORT_OPENAI_62},
    "gpt-6.3-astra-cpa": {
        "label": "CPA · GPT-6.3 Astra", "tiers": ("heavy",),
        "efforts": _EFFORT_OPENAI_63, "upstream": "gpt-6.3-astra",
    },
    "gpt-6.3-astra-op": {
        "label": "OP · GPT-6.3 Astra", "tiers": ("heavy",), "efforts": _EFFORT_OR_LOW_MAX,
        "upstream": "openai/gpt-6.3-astra", "base": "gpt-6.3-astra",
    },
    "claude-opus-5-6-op": {
        "label": "OP · Claude Opus 5.6", "tiers": ("heavy",),
        "efforts": _EFFORT_OR_LOW_MAX,
        "upstream": "anthropic/claude-opus-5.6", "base": "claude-opus-5-6",
    },
    "claude-sonnet-5-6-op": {
        "label": "OP · Claude Sonnet 5.6", "tiers": ("balanced",),
        "efforts": _EFFORT_OR_LOW_MAX,
        "upstream": "anthropic/claude-sonnet-5.6", "base": "claude-sonnet-5-6",
    },
}


def llm_upstream_model(model: str) -> str:
    """发给上游的真实模型名。本地别名（如 gpt-6-astra-cpa）换回 upstream，其余原样返回。"""
    return (LLM_MODELS.get(model) or {}).get("upstream") or model


def llm_base_model(model: str) -> str:
    """本地别名对应的基础模型标准名：-op 取 base，-cpa 取 upstream，其余原样返回。

    只用于继承 token 预算/预警线与判定「是否同一基础模型」，不参与选路和请求。
    """
    spec = LLM_MODELS.get(model) or {}
    return spec.get("base") or spec.get("upstream") or model


def llm_model_label(model: str) -> str:
    """模型中文标签；未登记模型原样返回模型名。"""
    return (LLM_MODELS.get(model) or {}).get("label", model)


def llm_tier_eligible_models(tier: str) -> list[str]:
    """某档位允许选的全部模型（登记顺序）。不判断有没有配密钥——
    那是运行时状态，由 llm_client 结合已配端点判定。"""
    return [name for name, spec in LLM_MODELS.items()
            if tier in spec.get("tiers", ())]


def llm_model_efforts(model: str) -> tuple[str, ...]:
    """模型允许的 reasoning_effort；未知私有模型保留旧行为（显示/透传全部）。"""
    spec = LLM_MODELS.get(model)
    if spec is None:
        return tuple(LLM_EFFORT_LABELS)
    allowed = spec.get("efforts", tuple(LLM_EFFORT_LABELS))
    return tuple(eff for eff in allowed if eff in LLM_EFFORT_LABELS)


def llm_model_supports_effort(model: str, effort: str) -> bool:
    """空强度表示不发送该参数；非空值必须属于该模型声明的能力集。"""
    return not effort or effort in llm_model_efforts(model)


# ─── 三档模型（重/平衡/轻）运行时选定（TG /llm 面板切换，落 db.llm_runtime_state）──
#   heavy    —— 主 SOP 精算（/analyze /review /parlay）
#   balanced —— 基本面预分析 + SEO/科普段 + 教训提炼
#   light    —— 走地实时研判
# 每档两个角色（管理员 / 访客 visitor=True）各存【主模型 + 回退模型】两个值，共 12 个槽位。
# 本表只提供**初值**（db seed 与「恢复默认」读它）；可选池来自 llm_tier_eligible_models，
# 运行时真值在 db.llm_runtime_state，用户可在 /llm 面板自由改，免重启。
# ⚠️ 每个 default 必须落在该档的 LLM_MODELS 池内；不属于目标档的
#    取值会被 db 的档位校验拒掉、并被 _sanitize 拉回本档默认。
# visitor_default 留空 = 默认不给访客配模型（访客调用直接报「未配置模型」），
#    由管理员在 /llm 面板按需开放。2026-12-06 按 Artificial Analysis 指数 v5.0.2 重定：
#    重档 GPT-6.2 Astra（62）、平衡 GPT-6.2 Sol（57），轻档保持 Luna（首字最快）。
LLM_TIER_MODELS: dict[str, dict] = {
    "heavy":    {"label": "重档·主精算",
                 "default": "gpt-6.2-astra-cpa",
                 "visitor_default": ""},
    "balanced": {"label": "平衡·基本面/SEO",
                 "default": "gpt-6.2-sol-cpa",
                 "visitor_default": ""},
    "light":    {"label": "轻档·走地",
                 "default": "gpt-6-luna",
                 "visitor_default": ""},
}


def llm_tier_choices(tier: str, visitor: bool = False) -> list[str]:
    """某档可选模型池。两个角色同池——访客用哪个模型由管理员在 /llm 面板指定，
    不再按角色写死候选（visitor 参数保留仅为兼容既有调用点）。"""
    return llm_tier_eligible_models(tier)


def llm_tier_default(tier: str, visitor: bool = False) -> str:
    """取某档某角色的默认主模型。访客用 visitor_default（缺键才回退 default；
    显式空串 = 访客默认不配模型）。"""
    spec = LLM_TIER_MODELS.get(tier, {})
    if visitor:
        return spec.get("visitor_default", spec.get("default", ""))
    return spec.get("default", "")
# 回退模型的【初值】：每档每角色一个。db seed 与「恢复默认」读它灌初值，
# 之后用户在 /llm 面板可自由改成任意同档合法模型（真值在 db.llm_runtime_state）。
# 「🛟 启用回退模型」= 把每个槽位当前的回退值写进主模型槽（回退槽本身不动，可反复点）。
# ⚠️ 回退模型同样必须落在【本档】池内——回退是「换模型不换档」，
#    跨档回退会让走地档跑起重档推理（几十秒）或让主精算掉到轻档模型。
#    刻意选与主模型【不同密钥组】的模型：主组整组挂掉（限流/密钥失效）时才有逃生价值。
LLM_FALLBACK_TIER_MODELS: dict[str, dict[str, str]] = {
    "heavy": {
        "admin": "gemini-4-carbon-op",     # 主 6.2 astra 走 cpa_gpt → 回退落 op_gemini
        "visitor": "",
    },
    "balanced": {
        "admin": "gemini-4-hydrogen-op",   # 主 6.2 sol 走 cpa_gpt → 回退落 op_gemini
        "visitor": "",
    },
    "light": {
        "admin": "deepseek-v4.1-flash",    # 主 luna 走 cpa_gpt → 回退落 ik_deepseek
        "visitor": "",
    },
}


def llm_tier_fallback(tier: str, visitor: bool = False) -> str:
    """取某档某角色的回退模型【初值】。运行时真值读 db.llm_runtime_state。"""
    spec = LLM_FALLBACK_TIER_MODELS.get(tier, {})
    return spec.get("visitor" if visitor else "admin", "")


# ─── 模型 → 密钥授权分组（非 secret，唯一真相源）────────────────────────────
# IKuncode / CPA 的 key 均按模型家族分组，一条 key 只属于一个授权组。
# 已知的 CPA 模型单独声明路由，避免把只在 IK 上存在的模型发给 CPA。
# 组 ID 是稳定的内部路由名，真实 key/base_url 只放 .env 的 LLM_ROUTE_ENDPOINTS。
#   provider —— 供应商（同一家族可能同时有中转与官方两个组）
#   families —— 该组承载的模型家族（模型名第一个 '-' 前的段）
LLM_ROUTE_GROUPS: dict[str, dict] = {
    "ik_gpt": {"label": "IKuncode · GPT", "provider": "ikuncode",
               "families": ("gpt",)},
    "ik_grok": {"label": "IKuncode · Grok", "provider": "ikuncode",
                "families": ("grok",)},
    "ik_deepseek": {"label": "IKuncode · DeepSeek", "provider": "ikuncode",
                    "families": ("deepseek",)},
    "ik_glm": {"label": "IKuncode · GLM", "provider": "ikuncode",
               "families": ("glm",)},
    "ik_gemini": {"label": "IKuncode · Gemini", "provider": "ikuncode",
                  "families": ("gemini",)},
    "ik_claude": {"label": "IKuncode · Claude", "provider": "ikuncode",
                  "families": ("claude",)},
    "cpa_gpt": {"label": "CPA · GPT", "provider": "cpa",
                "families": ("gpt",)},
    "cpa_claude": {"label": "CPA · Claude", "provider": "cpa",
                   "families": ("claude",)},
    "cpa_gemini": {"label": "CPA · Gemini", "provider": "cpa",
                   "families": ("gemini",)},
    # OpenRouter：Base URL 填 https://openrouter.ai/api/v1。四组各用一条独立 key
    # （同一 key 不能跨组），可在 OpenRouter 后台给每条 key 单独设额度上限。
    "op_gpt": {"label": "OpenRouter · GPT", "provider": "openrouter",
               "families": ("gpt",)},
    "op_gemini": {"label": "OpenRouter · Gemini", "provider": "openrouter",
                  "families": ("gemini",)},
    "op_claude": {"label": "OpenRouter · Claude", "provider": "openrouter",
                  "families": ("claude",)},
    "op_grok": {"label": "OpenRouter · Grok", "provider": "openrouter",
                "families": ("grok",)},
}

# 家族 → 默认密钥组。IKuncode 是主供应商，故各家族默认落到对应 ik_* 组；
# 新增同系列模型（如 grok-4.7）自动归组，无需改代码。
LLM_MODEL_FAMILY_GROUPS: dict[str, str] = {
    "gpt": "ik_gpt",
    "grok": "ik_grok",
    "deepseek": "ik_deepseek",
    "glm": "ik_glm",
    "gemini": "ik_gemini",
    "claude": "ik_claude",
}

# 供应商按模型名分离：一个模型名只属于一个授权组。标准名（GPT / Claude / Gemini…）按家族走 IK；
# CPA 的模型单独登记——Claude / Gemini 用 CPA 的 -high 完整 ID，GPT 用本地别名 -cpa
# （上游同名，发送时换回，见 llm_upstream_model），两款 Luna 只有 CPA 提供。
# 这里只声明程序允许的请求名，具体上游是否提供仍需通过该端点探针验证。
LLM_MODEL_GROUP_OVERRIDES: dict[str, tuple[str, ...]] = {
    "gpt-6-astra-cpa": ("cpa_gpt",),
    "gpt-6.1-sol-cpa": ("cpa_gpt",),
    "gpt-6.1-terra-cpa": ("cpa_gpt",),
    "gpt-6.2-sol-cpa": ("cpa_gpt",),
    "gpt-6.2-astra-cpa": ("cpa_gpt",),
    "gpt-6.3-astra-cpa": ("cpa_gpt",),
    "gpt-5.6-luna": ("cpa_gpt",),
    "gpt-6-luna": ("cpa_gpt",),
    "claude-opus-5-5-high": ("cpa_claude",),
    "claude-sonnet-5-5-high": ("cpa_claude",),
    "gemini-3.8-flash-high": ("cpa_gemini",),
    "gemini-4-argon-high": ("cpa_gemini",),
    "gemini-4-hydrogen-xhigh": ("cpa_gemini",),
    # OpenRouter 本地别名（-op），请求时换回 vendor/slug，见 LLM_MODELS 的 upstream。
    "gpt-6-astra-op": ("op_gpt",),
    "gpt-6.1-sol-op": ("op_gpt",),
    "gpt-6.1-terra-op": ("op_gpt",),
    "gpt-6-sol-op": ("op_gpt",),
    "gpt-6-luna-op": ("op_gpt",),
    "gpt-6.3-astra-op": ("op_gpt",),
    "gemini-4-carbon-op": ("op_gemini",),
    "gemini-4-argon-op": ("op_gemini",),
    "gemini-4-hydrogen-op": ("op_gemini",),
    "gemini-3.8-flash-op": ("op_gemini",),
    "gemini-4-neon-op": ("op_gemini",),
    "claude-fable-5-2-op": ("op_claude",),
    "claude-opus-5-5-op": ("op_claude",),
    "claude-sonnet-5-5-op": ("op_claude",),
    "claude-haiku-5-5-op": ("op_claude",),
    "claude-opus-5-6-op": ("op_claude",),
    "claude-sonnet-5-6-op": ("op_claude",),
    "grok-4.7-op": ("op_grok",),
    "grok-4.6-op": ("op_grok",),
    "grok-4.5-op": ("op_grok",),
}


def llm_model_family(model: str) -> str:
    """模型家族 = 模型名第一个 '-' 前的段（小写）。gpt-6-astra → gpt。"""
    return (model or "").strip().lower().split("-", 1)[0]


def llm_route_groups_for_model(model: str) -> tuple[str, ...]:
    """返回模型允许使用的有序密钥组。

    覆盖表优先；否则按家族查默认组。未知家族返回空元组，由路由层拒绝并报错
    （不静默放行——那会让错组的 key 去请求模型、白撞 403）。

    ⚠️ 这是【纯名字 → 组】的推导，不校验模型是否仍在服役：探针/诊断需要能对任意
    名字问「它该走哪组」。「这个模型还能不能用」由 llm_model_registered 判定。
    """
    override = LLM_MODEL_GROUP_OVERRIDES.get(model)
    if override:
        return override
    group = LLM_MODEL_FAMILY_GROUPS.get(llm_model_family(model))
    return (group,) if group else ()


def llm_model_registered(model: str) -> bool:
    """模型是否在服役清单里。

    前缀推导的副作用：**已下线的模型名也能推出一个组**（如 gpt-5.6-terra → ik_gpt，
    而该组确实有 key），于是它会「看起来可路由」，实际请求必然 404 model_not_found。
    所以选路前必须过这道注册闸——LLM_MODELS 才是「还能用哪些模型」的真相源。
    """
    return model in LLM_MODELS


def llm_models_in_group(group: str) -> list[str]:
    """反查该密钥组承载的已登记模型（面板「组内模型」展示用）。"""
    return [name for name in LLM_MODELS
            if group in llm_route_groups_for_model(name)]


# 显示名后缀：IK 标准名没有后缀，面板里与 CPA / OpenRouter 混在一起时分不清供应商。
_DISPLAY_SUFFIX_BY_PROVIDER = {"ikuncode": "-ikun", "cpa": "-cpa"}
# 已带这些后缀的名字本身就能区分供应商，原样显示（CPA 的 -high / -xhigh 是上游真实 ID）。
_PROVIDER_MARKED_SUFFIXES = ("-cpa", "-high", "-xhigh", "-op", "-ikun")


def llm_model_display_id(model: str) -> str:
    """TG 展示用模型名：IK 标准名加 -ikun，CPA 独有且无后缀的（两款 Luna）加 -cpa。

    只改显示，不改模型 ID：数据库已保存的选择、日志、.env 键名、回调数据和发给上游的
    名字都不变。未登记的名字原样显示，避免给私有/已下线模型套上误导性的供应商后缀。
    """
    if model not in LLM_MODELS or model.endswith(_PROVIDER_MARKED_SUFFIXES):
        return model
    providers = {LLM_ROUTE_GROUPS[group]["provider"]
                 for group in llm_route_groups_for_model(model)
                 if group in LLM_ROUTE_GROUPS}
    if len(providers) != 1:
        return model
    return model + _DISPLAY_SUFFIX_BY_PROVIDER.get(providers.pop(), "")


# 已有 odds.db 会保留运行时模型值。以下版本化映射只在本次模型方案升级时执行一次：
# 旧主模型映射到新主模型，旧回退模型映射到新回退模型；未知自定义值保持不动。
LLM_TIER_MODEL_PROFILE_VERSION = "2026-09-24-tier-pools-new-models-v4"

# 精确识别上一版方案，解决 deepseek-v4-flash 在上一版中同时可能表示主轻档或
# 回退轻档的歧义：主方案升级到 Luna，回退方案升级到 GLM Flash。
LLM_TIER_MODEL_PROFILE_UPGRADES: list[
        tuple[dict[str, str], dict[str, str]]] = [
    (
        {
            "model_heavy": "gpt-6-astra",
            "model_heavy_visitor": "grok-4.6",
            "model_balanced": "gpt-5.6-sol",
            "model_balanced_visitor": "grok-4.6",
            "model_light": "deepseek-v4-flash",
            "model_light_visitor": "deepseek-v4-flash",
        },
        {
            "model_heavy": "gpt-6-astra",
            "model_heavy_visitor": "deepseek-v4-pro",
            "model_balanced": "gpt-5.6-terra",
            "model_balanced_visitor": "deepseek-v4-flash",
            "model_light": "gpt-5.6-luna",
            "model_light_visitor": "gpt-5.6-luna",
        },
    ),
    (
        {
            "model_heavy": "grok-4.6",
            "model_heavy_visitor": "grok-4.6",
            "model_balanced": "grok-4.6",
            "model_balanced_visitor": "grok-4.6",
            "model_light": "deepseek-v4-flash",
            "model_light_visitor": "deepseek-v4-flash",
        },
        {
            "model_heavy": "grok-4.6",
            "model_heavy_visitor": "deepseek-v4-pro",
            "model_balanced": "grok-4.5",
            "model_balanced_visitor": "deepseek-v4-flash",
            "model_light": "gpt-5.6-luna",
            "model_light_visitor": "gpt-5.6-luna",
        },
    ),
]

# 单值映射：只处理**已彻底下线**的旧模型名（这些名字不在 LLM_MODELS 里，
# 上游已不认，留着必然 404）。
# ⚠️ 不要把「仍在服役、只是换了档位」的模型写进来——那类值由 db 的
#    _sanitize_llm_runtime_models 按档位池自动拉回本档默认，写在这里会与用户
#    在 /llm 面板的手动选择打架。
#    例：gpt-5.6-terra 曾被当作下线名字改写掉，现已重新登记为中型池成员，故移除。
LLM_TIER_MODEL_UPGRADE_MAP: dict[str, dict[str, str]] = {
    "model_heavy": {
        "gpt-5.5": "grok-4.6",
    },
    "model_heavy_visitor": {
        "gpt-5.5": "deepseek-v4-pro",
        "gpt-5.4-mini": "deepseek-v4-pro",
    },
    "model_balanced": {
        "gpt-5.4-mini": "grok-4.5",
    },
    "model_balanced_visitor": {
        "gpt-5.4-mini": "deepseek-v4.1-flash",
    },
    "model_light": {
        "gpt-5.4-mini": "gpt-5.6-luna",
    },
    "model_light_visitor": {
        "gpt-5.4-mini": "gpt-5.6-luna",
    },
}

# V4 Flash 更名为 V4.1 Flash。迁移函数会对所有运行时主/回退槽位
# 统一替换；历史方案快照仍保留旧值，用于识别旧数据库版本。
# Sol is retired from tier menus but remains registered for consultation tasks.
LLM_RETIRED_MODEL_UPGRADE_MAP: dict[str, str] = {
    "deepseek-v4-flash": "deepseek-v4.1-flash",
    "gpt-5.6-sol": "gpt-6-sol",
}

# IK / CPA 的 GPT 分离（2026-11）：此前这两个名字同时挂 ik_gpt 与 cpa_gpt，实际只走 CPA
# （IK-GPT 端点停用）。已保存的槽位 / 全模型职责 / 兜底一次性改写为 CPA 别名，保持原行为；
# 明确钉在 ik_gpt 的兜底不改。迁移后这两个名字只代表 IK。
LLM_CPA_GPT_SPLIT_MAP: dict[str, str] = {
    "gpt-6-astra": "gpt-6-astra-cpa",
    "gpt-6.1-sol": "gpt-6.1-sol-cpa",
}

# 全模型交叉精算/复盘的职责及初始值；各自的手动覆盖保存在 full_model_routes。
# 不读取普通三档主模型；/llm 的全模型设置可分别调整两套配置及恢复默认。
# consult_grade 是全模型专用能力等级，不等同于运行时 heavy/balanced/light 档位。
# 同一模块的回退模型必须保持同等级；每个回退模型独立声明 effort。
# max_tokens=0 表示不在模块层覆盖，让 llm_client 按 LLM_MODEL_MAX_TOKENS
# （未单列时 LLM_MAX_TOKENS）读取服务器 .env 的逐模型预算。
# Exact IDs only: GLM Flash remains available, as do ordinary tier settings.
FULL_CONSULT_EXCLUDED_MODELS = frozenset({"glm-5.3"})
FULL_CONSULT_MODEL_GRADES: dict[str, str] = {
    "gpt-6-astra": "flagship",
    "gpt-6-sol": "flagship",
    "gpt-6.1-sol": "flagship",
    "gpt-6-astra-cpa": "flagship",
    "gpt-6.1-sol-cpa": "flagship",
    "gpt-6.2-sol-cpa": "flagship",
    "gpt-6.2-astra-cpa": "flagship",
    "gpt-6.3-astra-cpa": "flagship",
    "gpt-6.2-sol": "flagship",
    "gpt-6.2-astra": "flagship",
    "gpt-5.6-sol": "flagship",
    "grok-4.6": "flagship",
    "grok-4.7": "flagship",
    "deepseek-v4-pro": "flagship",
    "claude-opus-5-5": "flagship",
    "claude-sonnet-5-5": "flagship",
    "claude-opus-5-5-high": "flagship",
    "claude-sonnet-5-5-high": "flagship",
    "gemini-4-argon": "flagship",
    "gemini-4-argon-high": "flagship",
    "gemini-4-hydrogen-xhigh": "flagship",
    "gemini-4-carbon": "flagship",
    "gemini-4-hydrogen": "flagship",
    "gpt-5.6-luna": "specialized_fast",
    "gpt-6-luna": "specialized_fast",
    "gpt-5.6-terra": "specialized_fast",
    "gpt-6.1-terra-cpa": "specialized_fast",
    "glm-5.3-flash": "specialized_fast",
    "grok-4.5": "specialized_fast",
    "deepseek-v4.1-flash": "specialized_fast",
    "gemini-3.8-flash": "specialized_fast",
    "gemini-3.8-flash-high": "specialized_fast",
    # OpenRouter -op 别名沿用标准名的等级；Fable 归旗舰，Haiku 归快速。
    "gpt-6-astra-op": "flagship",
    "gpt-6.3-astra-op": "flagship",
    "gpt-6.1-sol-op": "flagship",
    "gpt-6-sol-op": "flagship",
    "gemini-4-carbon-op": "flagship",
    "gemini-4-argon-op": "flagship",
    "gemini-4-hydrogen-op": "flagship",
    "gemini-4-neon-op": "flagship",
    "claude-fable-5-2-op": "flagship",
    "claude-opus-5-5-op": "flagship",
    "claude-sonnet-5-5-op": "flagship",
    "claude-opus-5-6-op": "flagship",
    "claude-sonnet-5-6-op": "flagship",
    "grok-4.7-op": "flagship",
    "grok-4.6-op": "flagship",
    "gpt-6.1-terra-op": "specialized_fast",
    "gpt-6-luna-op": "specialized_fast",
    "gemini-3.8-flash-op": "specialized_fast",
    "claude-haiku-5-5-op": "specialized_fast",
    "grok-4.5-op": "specialized_fast",
}

# 2026-12-06 按 Artificial Analysis 智能指数 v5.0.2 重定：只用 CPA 的 GPT 与 OpenRouter
# （其他家族一律走 OP）。读整份 CSV 的大输入职责优先 CPA（包月）；主分析与其复核/反方分属
# 不同家族；复核类偏向不乱编比例高的 Gemini；审计不读 CSV，用最高分的 Fable。
# 每个职责的第一有效回退都离开主模型授权组，多数第一/第二回退落 CPA，OP 余额耗尽时仍能接住。
FULL_CONSULT_TASKS: tuple[dict, ...] = (
    {"id": "data_audit", "label": "数据审计", "model": "gpt-6.1-terra-cpa",
     "effort": "low", "max_tokens": 0,
     "fallbacks": (
         {"model": "claude-haiku-5-5-op", "effort": "low"},
         {"model": "gpt-6-luna", "effort": "low"},
     )},
    {"id": "fundamentals", "label": "基本面主分析", "model": "claude-opus-5-5-op",
     "effort": "high", "max_tokens": 0,
     "fallbacks": (
         {"model": "gpt-6.2-sol-cpa", "effort": "high"},
         {"model": "gemini-4-neon-op", "effort": "high"},
     )},
    {"id": "fundamentals_review", "label": "基本面复核", "model": "gemini-4-carbon-op",
     "effort": "high", "max_tokens": 0,
     "fallbacks": (
         {"model": "gpt-6.2-sol-cpa", "effort": "high"},
         {"model": "claude-sonnet-5-5-op", "effort": "high"},
     )},
    {"id": "market_primary", "label": "盘口主分析", "model": "gpt-6.2-sol-cpa",
     "effort": "xhigh", "max_tokens": 0,
     "fallbacks": (
         {"model": "gemini-4-neon-op", "effort": "high"},
         {"model": "claude-opus-5-5-op", "effort": "high"},
     )},
    {"id": "market_challenge", "label": "盘口反方分析", "model": "gemini-4-neon-op",
     "effort": "high", "max_tokens": 0,
     "fallbacks": (
         {"model": "gpt-6.2-astra-cpa", "effort": "xhigh"},
         {"model": "claude-opus-5-5-op", "effort": "high"},
     )},
    {"id": "numeric_summary", "label": "数字整理", "model": "gpt-6.1-terra-cpa",
     "effort": "high", "max_tokens": 0,
     "fallbacks": (
         {"model": "claude-haiku-5-5-op", "effort": "high"},
         {"model": "gpt-6-luna", "effort": "medium"},
     )},
    {"id": "risk_review", "label": "风险复核", "model": "gpt-6.2-astra-cpa",
     "effort": "xhigh", "max_tokens": 0,
     "fallbacks": (
         {"model": "claude-opus-5-5-op", "effort": "high"},
         {"model": "gemini-4-carbon-op", "effort": "high"},
     )},
    {"id": "cross_market", "label": "跨市场检查", "model": "gemini-4-hydrogen-op",
     "effort": "xhigh", "max_tokens": 0,
     "fallbacks": (
         {"model": "gpt-6.2-sol-cpa", "effort": "xhigh"},
         {"model": "claude-sonnet-5-5-op", "effort": "high"},
     )},
    {"id": "lesson_match", "label": "教训匹配", "model": "claude-sonnet-5-5-op",
     "effort": "max", "max_tokens": 0,
     "fallbacks": (
         {"model": "gpt-6.2-sol-cpa", "effort": "high"},
         {"model": "gemini-4-neon-op", "effort": "high"},
     )},
)

FULL_CONSULT_SYNTHESIS = {
    "model": "gpt-6.2-astra-cpa", "effort": "xhigh", "max_tokens": 0,
    "fallbacks": (
        {"model": "gemini-4-neon-op", "effort": "high"},
        {"model": "gpt-6.2-sol-cpa", "effort": "xhigh"},
    ),
}
FULL_CONSULT_AUDIT = {
    "model": "claude-fable-5-2-op", "effort": "high", "max_tokens": 0,
    "fallbacks": (
        {"model": "gemini-4-carbon-op", "effort": "high"},
        {"model": "gpt-6.2-sol-cpa", "effort": "xhigh"},
    ),
}
# Only after a role's normal chain is exhausted; a group pin is mandatory.
# These are initial values, independently overridable for analysis and review.
FULL_CONSULT_RESCUE_DEFAULTS = {
    "analyze": {"model": "gpt-6.2-sol-cpa", "effort": "high", "route_group": "cpa_gpt"},
    "review": {"model": "gpt-6.2-sol-cpa", "effort": "high", "route_group": "cpa_gpt"},
}
FULL_CONSULT_MAX_WORKERS = 9          # 原为 4；实际并发由 LLM_GROUP_MAX_CONCURRENT 把关
FULL_CONSULT_TIMEOUT = 300            # 已不被全模型使用（改流式）；保留定义避免外部引用报错
FULL_CONSULT_MIN_OK_MODULES = 5       # 成功模块少于此数就不进入合并
FULL_CONSULT_ROLE_DEADLINE = 900      # 单个职责的模型链总时限（秒）；超过后不再尝试下一个模型
# 全局同时推进的全模型精算场数（候选值）；第 3 场起在进分析池之前排队、可取消。
# 不限制普通精算，也不改单场 9 个专家的 FULL_CONSULT_MAX_WORKERS。
FULL_CONSULT_MAX_ACTIVE = 2
FULL_CONSULT_CARD_MAX_CHARS = 6000    # 单张专家卡片进入合并/审计提示词的字符上限
FULL_CONSULT_REPAIR_MIN_RATIO = 0.6   # 修复后报告长度不得低于原报告的比例

# ─── 重档并发上限（按供应商授权组）───────────────────────────────────────────
# 同一授权组同时在跑的【重档/全模型】请求数上限；超出的在 llm_client 里排队，
# 不直接发出去撞上游限流。轻档（走地 1min 循环）与平衡档（基本面预览）不占名额、
# 也不排队——它们要的是秒级响应，不能被 7~8 分钟一场的重档精算堵住。
# 依据（2026-11 实测）：CPA 的 GPT 组背后只有 1 个 Plus + 1 个 Free Codex 账号，
# Astra 单场 420~495s；27 分钟窗口内要出 4~6 场，至少需要 3 路并行（两波 ≈ 17 分钟）。
# 未列出的组按「每条已配置 key × LLM_GROUP_CONCURRENT_PER_KEY」计。
# 服务器 .env 可覆盖：LLM_GROUP_MAX_CONCURRENT=cpa_gpt:3,cpa_gemini:4
LLM_GROUP_MAX_CONCURRENT: dict[str, int] = {
    "cpa_gpt": 3,
    "cpa_gemini": 3,
    "cpa_claude": 2,
    **_parse_model_token_limits(os.getenv("LLM_GROUP_MAX_CONCURRENT", "")),
}
LLM_GROUP_CONCURRENT_PER_KEY = 2


def llm_model_is_light(model: str) -> bool:
    """模型是否登记在轻档池（走地用的快模型）；这类请求不受重档并发上限约束。"""
    return "light" in ((LLM_MODELS.get(model) or {}).get("tiers") or ())


# 缓存预热错峰：同一 CPA / OpenRouter 组连点多场时，第一场立即发，其余各场只等到
# 「第一场发出后 N 秒」再一起发，让它们吃到第一场写入的输入前缀缓存
# （规则库 system prompt 约占输入一半；实测 Gemini 间隔 43s 的第二场命中 9.3 万缓存 token）。
# 设 0 关闭。IK 组仍按 tgbot 的递增错峰（多 key 按分钟限流）。
LLM_CACHE_WARMUP_SECONDS = _typesafe_nonnegative_int("LLM_CACHE_WARMUP_SECONDS", 25)
# 走缓存预热错峰的授权组前缀。OpenRouter 按 token 计费，缓存命中即省钱；它在用过缓存后
# 会把同模型的后续请求粘到同一上游（60 分钟无请求才失效），同批场次能命中第一场的缓存。
LLM_CACHE_WARMUP_GROUP_PREFIXES = ("cpa_", "op_")


def llm_group_uses_cache_warmup(group: str) -> bool:
    """该授权组是否按「领头场先发、其余等缓存写好再发」错峰（否则走递增错峰）。"""
    return bool(group) and group.startswith(LLM_CACHE_WARMUP_GROUP_PREFIXES)


# 固定输入缓存键（prompt_cache_key）只发给实测验证过的「授权组 → 本地模型名」组合：
# 普通赛前精算（预设 / 自定义）且本次实际端点在该组、实际模型在表内时，请求体顶层带
# 由 [授权组, 上游模型名, 最终 system] 算出的键；其他组、模型与链路保持原请求格式。
# 扩展到别的组或模型前须先实测（docs/多场精算三路并行与输入缓存优化执行计划.md 2.2）。
LLM_PROMPT_CACHE_KEY_ROUTES: dict[str, frozenset[str]] = {
    "cpa_gpt": frozenset({"gpt-6.3-astra-cpa"}),
}


def llm_prompt_cache_key_enabled(model: str, route_group: str) -> bool:
    """该本地模型名经该授权组发出时是否带固定缓存键（并按发包时刻短错峰）。"""
    return model in LLM_PROMPT_CACHE_KEY_ROUTES.get(route_group or "", frozenset())


# 上述目标请求的短错峰（秒，候选值）：同一缓存键的跟随者只等到「领头请求实际发出后 N 秒」
# 再进入原有的组并发名额竞争。0 = 不等待但仍带键（便于对照）。
# 旧开关 LLM_CACHE_WARMUP_SECONDS 显式为 0 时同样关闭这一等待；它仍控制其他 CPA / OP 路径的 25 秒。
LLM_CPA_GPT_WARMUP_SECONDS = _typesafe_nonnegative_int("LLM_CPA_GPT_WARMUP_SECONDS", 6)
# 同一缓存键的批次在全部任务结束后空闲多久清除（秒，初始参考值，实际缓存寿命未知）
LLM_PROMPT_CACHE_IDLE_SECONDS = 240


def llm_cpa_gpt_warmup_seconds() -> int:
    """目标请求实际生效的错峰秒数（旧总开关为 0 时一并关闭）。"""
    if LLM_CACHE_WARMUP_SECONDS <= 0:
        return 0
    return LLM_CPA_GPT_WARMUP_SECONDS


def llm_needs_system_cache_breakpoint(model: str, route_group: str) -> bool:
    """经 OpenRouter 调 Claude 时须显式标记缓存位置，否则每次输入都按全价计费。

    GPT / Gemini / Grok 在 OpenRouter 上自动缓存，不需要标记。不用 OpenRouter 的
    顶层自动缓存：它把断点放在整段提示末尾，而每场比赛的 user 内容都不同，规则库
    （system）这段公共前缀永远不会单独入缓存。
    """
    provider = (LLM_ROUTE_GROUPS.get(route_group) or {}).get("provider")
    return provider == "openrouter" and llm_model_family(model) == "claude"

# ─── LLM 故障转移 + 熔断器 可调参数（TG /llm 面板实时改，落 db.llm_settings）───
# 这里是这 10 个参数的【唯一真相源】：db seed 读它灌默认值、TG 面板展示/校验读它、
# llm_client 无 DB 值时兜底也读它。修改默认/范围只改这一处。
#   key   —— 存 db.llm_settings 的主键，也是 TG 回调 ls:<key> 的标识
#   default/min/max —— 默认值与合法闭区间（TG 改值越界即拒）
#   label —— TG 面板中文名
#   help  —— TG 面板补充说明（越界提示也用它）
# 说明：主 SOP 精算走【流式】，用 stream_first_byte_timeout + stream_idle_timeout；
# non_stream_timeout 只作用于未显式传超时的阻塞调用（走地/基本面/SEO 各有自己的短超时，
# 优先级更高、不受此值影响）。故调这些默认值不会回归已调好的走地/基本面时效。
LLM_SETTING_SPECS: dict[str, dict] = {
    "max_retries": {
        "default": 2, "min": 0, "max": 10,
        "label": "最大重试次数", "help": "单端点请求失败时的重试次数（0-10）"},
    "degrade_threshold": {
        "default": 1, "min": 1, "max": 10,
        "label": "降级阈值", "help": "连续失败多少次进入降级预警（仍在用但选路降优先，须≤失败阈值）"},
    "failure_threshold": {
        "default": 3, "min": 3, "max": 10,
        "label": "失败阈值", "help": "连续失败多少次后打开熔断器（3-10）"},
    "stream_first_byte_timeout": {
        "default": 60, "min": 1, "max": 120,
        "label": "流式首字节超时", "help": "等待首个数据块的最大秒数（1-120，默认60）"},
    "stream_idle_timeout": {
        "default": 90, "min": 0, "max": 600,
        "label": "流式静默超时", "help": "数据块之间最大间隔秒数（60-600，填0禁用）"},
    "non_stream_timeout": {
        "default": 180, "min": 60, "max": 1200,
        "label": "非流式超时", "help": "非流式请求总超时秒数（60-1200，默认180）"},
    "recovery_success_threshold": {
        "default": 3, "min": 1, "max": 20,
        "label": "恢复成功阈值", "help": "半开状态下成功多少次后关闭熔断器"},
    "recovery_wait_seconds": {
        "default": 90, "min": 30, "max": 120,
        "label": "恢复等待时间", "help": "熔断打开后等待多久尝试恢复（30-120秒）"},
    "error_rate_threshold_pct": {
        "default": 70, "min": 1, "max": 100,
        "label": "错误率阈值%", "help": "滚动错误率超此值打开熔断器（1-100）"},
    "min_requests": {
        "default": 15, "min": 1, "max": 200,
        "label": "最小请求数", "help": "计算错误率前的最小请求数"},
}

# ─── 走地(滚球)实时研判专用 LLM ──────────────────────────────────────────────
# 走地 live_brief 跑在 1min 一轮的广播循环里、是同步阻塞调用，要的是【秒级】反应。
# 重档推理模型先消耗 reasoning token 再出正文，单次可能几十秒~1min+，会拖住
# 下一轮抓取。故走地单独用轻量模型 + 最低推理档 + 短超时 + 小输出（研判仅 3~5 句）。
# 赛前 7 步精算继续使用上面的重档模型。
# LLM_LIVE_MODEL 是【轻档默认模型】兼容常量（=LLM_TIER_MODELS["light"]["default"]）；走地用。
# 运行时实际模型由 db.llm_runtime_state 决定，按档位和角色路由。
LLM_LIVE_MODEL = llm_tier_default("light")  # 与 CPA 轻档默认模型保持一致
LLM_LIVE_EFFORT = "low"           # 走地推理强度（最低档，求快）
LLM_LIVE_TIMEOUT = 30             # 走地超时（秒）：超过即跳过研判，不阻塞盘口快报
LLM_LIVE_MAX_TOKENS = 1200        # 走地输出上限：留足 Luna 的少量推理 + 3~5 句正文
# ─── 基本面分析（/analyze 精算前的两阶段预处理）─────────────────────────────
# 用轻量模型先把 build_fundamentals 的原始数据（近况/交锋/赛程/积分榜）依据
# 国家队/赛事情境/大小球方法论规则，分析成一份「基本面研判」，再喂给主 SOP 精算。
# 好处：平衡档专注读数据出研判，重档专注盘口精算，职责分离。
FUND_ANALYZE_MODEL = "gpt-5.6-terra"  # 【平衡档默认模型】兼容常量；基本面/SEO 用（运行时可切）
FUND_ANALYZE_EFFORT = "medium"        # 基本面研判要点判断，比走地 low 略高
FUND_ANALYZE_TIMEOUT = 90             # 秒，比走地 30 长（研判内容多），比主精算 300 短
FUND_ANALYZE_MAX_TOKENS = 4000        # 研判输出上限（走地 1200 太小，主精算 32000 太大）
# ─── 微信公众号发布（/wxpublish 存草稿）──────────────────────────────────────
# 凭据从 .env 读（WECHAT_APPID/WECHAT_APPSECRET），此处仅放每场发布数（分页）。
# 默认封面图路径由 .env 的 WECHAT_DEFAULT_COVER 指定（草稿封面必填，兜底用）。
WXPUBLISH_DATES_PER_PAGE = int(os.getenv("WXPUBLISH_DATES_PER_PAGE", "8"))
# 基本面分析专用规则（只加载基本面相关方法论，不加载全套 SOP，减负提速）
FUND_ANALYZE_RULE_FILES = [
    "rules/方法论/reference_national_team.md",
    "rules/方法论/reference_competition_context.md",
    "rules/方法论/reference_over_under.md",
]

# 基本面预处理属【证据四层的基本面层】，故须加载基本面层主题规则——否则它
# 手上没有方向覆盖要件（碾压级五要素 / 极端动力差异）与近况质量分级标准。
# 按本场条件挑选（同 lesson_topic_files 的判据，仅取基本面层那几个）。
FUND_LAYER_SLUGS = {
    "fundamentals_weight": ("always", None),      # 碾压级五要素/杯赛/战意，每场必读
    "home_away_quality":   ("has_form", None),    # 近况按对手质量分级
    "h2h_weight":          ("has_h2h", None),     # H2H 事实读法
    "csl_fundamentals":    ("league", ("中超", "足协杯", "csl", "chinese super")),
}
FUND_B_LAYER_SLUGS = FUND_LAYER_SLUGS             # 旧名兼容


def fund_topic_files(league_name: str = "", has_h2h: bool = True,
                     has_form: bool = True) -> list[str]:
    """基本面预处理要加载的基本面层主题文件（相对路径）。判据同 lesson_topic_files。"""
    lg = (league_name or "").lower()
    out = []
    for slug, (kind, param) in FUND_LAYER_SLUGS.items():
        keep = (kind == "always"
                or (kind == "has_h2h" and bool(has_h2h))
                or (kind == "has_form" and bool(has_form))
                or (kind == "league"
                    and any(str(k).lower() in lg for k in (param or ()))))
        if keep:
            out.append(f"rules/实战教训/feedback_{slug}.md")
    return out
# ─── 赛前精算规则加载（分层预算）────────────────────────────────────────────
# 分三层：核心层每场必加载；主题层按本场命中的触发条件加载；两层都进同一个
# system prompt。超上下文预算时按 RULE_BUDGET_ORDER 的倒序丢弃（详见 analyzer）。
#
# ⚠️ 核心层不含 rules/实战教训/feedback_*.md —— 那些是【主题层】，
#    由 LESSON_TOPIC_RULES 按赛事/盘型条件动态挑选。旧版只加载总览
#    (reference_case_lessons.md) 的路由摘要，主题正文从未进入 prompt，
#    导致「加载命中的主题文件、执行其检查项」这条指令在机器人环境里无法执行。
ANALYZE_RULE_FILES = [
    "CLAUDE.md",
    "rules/方法论/reference_asian_handicap.md",
    "rules/方法论/reference_dynamic_analysis.md",
    "rules/方法论/reference_over_under.md",
    "rules/方法论/reference_national_team.md",
    "rules/方法论/reference_competition_context.md",
    "rules/风控验证/reference_kelly_index.md",
    "rules/风控验证/reference_staking_kelly.md",
    "rules/实战教训/reference_case_lessons.md",
    "rules/假设登记表.md",
]

# 主题防错文件（rules/实战教训/feedback_*.md）的条件加载规则。
# 每项：slug -> (触发判据 kind, 判据参数, 说明)
#   "always"   —— 每场必读（总览路由表标注「每场必读」的）
#   "league"   —— 联赛名/ID 命中才读
#   "has_h2h"  —— 用户提供了 H2H 交锋数据才读
#   "has_form" —— 提供了近 10 场近况数据才读
#   "always_pattern" —— 盘型类，正文含判定树，无法从元数据预判 → 每场读
# 盘型类（sync_pricing/lure_variants/late_stage_shift/kelly_signals/strong_team_deep）
# 的触发条件要读完 CSV 才知道（升降盘、凯利极值、深盘…），而规则必须在分析前
# 就位，故一律加载；只有联赛类与基本面数据类可真正省掉。
LESSON_TOPIC_RULES: dict[str, tuple[str, object, str]] = {
    "heat_direction":      ("always", None, "判热度/形态前每场必读"),
    "sync_pricing":        ("always_pattern", None, "任一阶段升/降盘"),
    "lure_variants":       ("always_pattern", None, "全程不变盘/开小后升盘/升盘回降"),
    "late_stage_shift":    ("always_pattern", None, "临场③④/即时变盘或跳变"),
    "kelly_signals":       ("always_pattern", None, "凯利极端值/方向反转/浅盘"),
    "strong_team_deep":    ("always_pattern", None, "深盘/热门浅让/强弱对话"),
    "fundamentals_weight": ("always_pattern", None, "基本面与盘口矛盾/碾压/战意"),
    "csl_fundamentals":    ("league", ("中超", "足协杯", "csl", "chinese super"),
                            "中超及状态波动类似的次级联赛"),
    "h2h_weight":          ("has_h2h", None, "有 H2H 交锋数据或积分接近"),
    "home_away_quality":   ("has_form", None, "有近 10 场近况数据"),
}


def lesson_topic_files(league_name: str = "", has_h2h: bool = True,
                       has_form: bool = True) -> list[str]:
    """按本场条件挑选要加载的 feedback 主题文件（相对路径列表）。

    league_name/has_h2h/has_form 取自本场元数据与基本面文本；
    默认 has_* 为 True（宁可多加载，不可漏规则）。
    """
    lg = (league_name or "").lower()
    out = []
    for slug, (kind, param, _desc) in LESSON_TOPIC_RULES.items():
        keep = False
        if kind in ("always", "always_pattern"):
            keep = True
        elif kind == "league":
            keep = any(str(k).lower() in lg for k in (param or ()))
        elif kind == "has_h2h":
            keep = bool(has_h2h)
        elif kind == "has_form":
            keep = bool(has_form)
        if keep:
            out.append(f"rules/实战教训/feedback_{slug}.md")
    return out


# 上下文预算：规则总量上限（字符）。超限时按本顺序【从后往前】丢弃主题层文件，
# 核心层永不丢弃——宁可报「超限」也不静默删必需规则。
RULE_CONTEXT_BUDGET = int(os.getenv("RULE_CONTEXT_BUDGET", "160000"))
RULE_BUDGET_DROP_ORDER = [
    "rules/实战教训/feedback_csl_fundamentals.md",
    "rules/实战教训/feedback_home_away_quality.md",
    "rules/实战教训/feedback_h2h_weight.md",
    "rules/实战教训/feedback_fundamentals_weight.md",
    "rules/实战教训/feedback_strong_team_deep.md",
]
# 走地(滚球)研判规则：独立加载，不混进赛前 SOP 规则缓存
LIVE_RULE_FILES = [
    "rules/方法论/reference_live.md",
]
# 基本面拉取参数
FUND_RECENT_N = 10            # 各队近 N 场
FUND_H2H_N = 10               # 交锋近 N 场
FUND_UPCOMING_N = 5           # 各队未来 N 场赛程（判赛程密度/双线/轮换风险）
# 首发与上一场首发对照：默认关闭，显式 on 才允许额外请求（每场至多 +2 次 /fixtures/lineups，
# 优先复用本库快照里已存的历史首发）。原始首发与伤停采集不受该开关影响。
FUND_COMPARE_PREVIOUS_XI = os.getenv("FUND_COMPARE_PREVIOUS_XI", "off").strip().lower() == "on"

# ─── /add 联赛搜索：中文→英文关键词映射 ──────────────────────────────────────
# API-Football 的 /leagues?search= 只认英文，中文搜不到（如「足协杯」返回空）。
# 这里把常用中文名/简称映射到 API 库里的英文关键词；命中则用英文去搜。
# 搜国家名（如 China）会返回该国全部联赛+杯赛，足够覆盖。
LEAGUE_SEARCH_ALIASES: dict[str, str] = {
    # 杯赛（API 多叫 "FA Cup"/"Cup"，搭配国家名搜更准 → 直接映射到国家名）
    "足协杯": "China", "中国足协杯": "China", "中国杯": "China",
    "英格兰足总杯": "England", "足总杯": "England",
    "国王杯": "Spain", "西班牙国王杯": "Spain",
    "德国杯": "Germany", "意大利杯": "Italy", "法国杯": "France",
    # 国家（搜国家名会列出该国所有赛事）
    "中国": "China", "英格兰": "England", "英国": "England",
    "西班牙": "Spain", "德国": "Germany", "意大利": "Italy",
    "法国": "France", "荷兰": "Netherlands", "葡萄牙": "Portugal",
    "瑞典": "Sweden", "挪威": "Norway", "丹麦": "Denmark",
    "日本": "Japan", "韩国": "South-Korea", "美国": "USA",
    "巴西": "Brazil", "阿根廷": "Argentina", "墨西哥": "Mexico",
    "沙特": "Saudi-Arabia", "土耳其": "Turkey", "俄罗斯": "Russia",
    "比利时": "Belgium", "苏格兰": "Scotland", "瑞士": "Switzerland",
    "奥地利": "Austria", "希腊": "Greece", "波兰": "Poland",
    "冰岛": "Iceland", "澳大利亚": "Australia", "澳洲": "Australia",
    # 联赛常用简称
    "中超": "China", "英超": "England", "西甲": "Spain",
    "德甲": "Germany", "意甲": "Italy", "法甲": "France",
    "日职": "Japan", "韩K联": "South-Korea", "美职联": "USA",
    "世界杯": "World Cup", "欧冠": "UEFA Champions",
    "欧联": "UEFA Europa", "欧国联": "UEFA Nations",
    "非洲杯": "Africa Cup of Nations",
    "非洲杯预选赛": "Africa Cup of Nations - Qualification",
}

# ─── league_id → 中文名：/status、/fixtures 等展示时给英文库名加中文注释 ────────
# 服务器库里 league_name 多为英文（如 "Premier League"、"Super League"），
# 展示时按 league_id 查这张表，渲染成「中文 英文」便于辨认。
# 同名英文联赛（Super League / Premiership / Premier Division）必须靠 id 区分国家。
# 维护：新增启用联赛时把它的 league_id 补进来即可；查不到则原样显示英文。
LEAGUE_ZH_NAMES: dict[int, str] = {
    # 五大联赛
    39:  "英超", 140: "西甲", 78: "德甲", 135: "意甲", 61: "法甲",
    # 其他顶级国内联赛
    88:  "荷甲", 94: "葡超", 144: "比甲", 164: "冰岛超", 244: "芬兰超",
    103: "挪超", 113: "瑞典超", 365: "拉脱超",
    169: "中超", 179: "苏超", 357: "爱尔兰超", 307: "沙特联",
    98:  "日职联", 292: "韩K联", 188: "澳超", 253: "美职联",
    71:  "巴西甲", 262: "墨超",
    # 顶级杯赛
    45:  "英格兰足总杯", 171: "中国足协杯", 143: "西班牙国王杯",
    81:  "德国杯", 137: "意大利杯", 66: "法国杯",
    # 跨国/国家队
    2:   "欧冠", 3: "欧联", 848: "欧协联", 1: "世界杯", 5: "欧国联",
    6:   "非洲杯", 36: "非洲杯预选赛",
}


def league_label(league_id: int | None, league_name: str | None) -> str:
    """把英文库名渲染成「中文 英文」；查不到中文或库名已含中文则原样返回。"""
    name = (league_name or "").strip()
    zh = LEAGUE_ZH_NAMES.get(league_id) if league_id is not None else None
    if not zh:
        return name or (str(league_id) if league_id is not None else "")
    # 库名本身已带中文（如「冰岛超 Úrvalsdeild」）就不重复加
    if any('一' <= c <= '鿿' for c in name):
        return name
    return f"{zh} {name}".strip() if name else zh


# team_id → 中文队名（API-Football 英文名多为旧名/音译，中超球队近年频繁改名，
# 用稳定的 team_id 主键映射，不受英文名改动影响）。中超 16 队 + 足协杯全部 64 队。
# 只覆盖中国球队；查不到的（外国队/未收录）回退英文原名。
TEAM_ZH_NAMES: dict[int, str] = {
    # ── 中超 CSL（16 队）──
    830: "北京国安", 833: "上海申花", 836: "上海海港", 837: "天津津门虎",
    840: "河南队", 844: "山东泰山", 848: "浙江队", 1431: "青岛海牛",
    5648: "成都蓉城", 5684: "辽宁铁人", 5686: "深圳新鹏城", 5695: "武汉三镇",
    17265: "青岛西海岸", 21262: "重庆铜梁龙", 21263: "大连英博", 21265: "云南玉昆",
    # ── 足协杯其余（48 队）──
    834: "长春亚泰", 1439: "梅州客家", 1445: "黑龙江冰城", 2626: "南通支云",
    5647: "北京理工", 5652: "大连鲲城", 5660: "湖北青年星", 5665: "江西庐山",
    5679: "青岛红狮", 5688: "苏州东吴", 16619: "南京城市", 17263: "佛山南狮",
    17264: "石家庄功夫", 17269: "无锡吴钩", 17271: "延边龙鼎", 17272: "宜春威虎",
    19319: "南通海门珂缔缘", 19320: "绍兴上虞翼龙", 19321: "泰安天贶",
    20674: "西安崇德荣海", 21328: "日照宇启", 23132: "长春喜都",
    23135: "泉州青工", 23137: "广东蜀地红", 23145: "宁夏平罗恒利",
    23265: "深圳青年人", 23268: "广西恒宸", 23269: "广东广州豹",
    23270: "廊坊荣耀之城", 23286: "陕西联合", 25773: "广东铭途",
    25774: "广州蒲公英", 25775: "贵州筑城竞技", 25778: "上海泽天",
    25779: "深圳二零二八", 25780: "武汉联镇", 25781: "厦门诚毅",
    27556: "宁波首发", 27619: "上海同济", 27620: "大连科为", 27622: "厦门飞鹭",
    27680: "重庆瀚达", 27681: "贵州筑城栩烽堂", 27682: "聊城传奇",
    27683: "青岛追风少年", 27684: "云南爨合", 27702: "榆林草根矿工",
    27703: "北京鹏瑞",
}


def team_label(team_id: int | None, team_name: str | None) -> str:
    """把队名渲染成中文：team_id 命中 TEAM_ZH_NAMES 则用中文，否则回退英文原名。
    供 /fixtures、精算/复盘 meta、走地播报统一取中文队名。"""
    zh = TEAM_ZH_NAMES.get(team_id) if team_id is not None else None
    return zh or (team_name or "").strip()

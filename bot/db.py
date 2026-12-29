"""
SQLite 数据层 —— 建表、批量插入、连接管理

设计要点（ARM 1核1G 低内存）：
  - WAL 模式：读写不互斥，崩溃安全
  - executemany 批量插入，不经 pandas 中转
  - INSERT OR IGNORE + 唯一索引：重复轮询不会灌库
"""

import os
import json
import logging
import sqlite3
from datetime import datetime, timezone

from . import config, full_model_settings

log = logging.getLogger("odds_bot.db")

# ─── 建表 SQL ────────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS fixtures (
    fixture_id    INTEGER PRIMARY KEY,
    league_id     INTEGER NOT NULL,
    league_name   TEXT,
    season        INTEGER,
    home_team     TEXT NOT NULL,
    away_team     TEXT NOT NULL,
    home_team_id  INTEGER,
    away_team_id  INTEGER,
    commence_utc  TEXT NOT NULL,
    status        TEXT,
    updated_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_fix_commence ON fixtures(commence_utc);
CREATE INDEX IF NOT EXISTS idx_fix_league   ON fixtures(league_id);

CREATE TABLE IF NOT EXISTS odds_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    fixture_id    INTEGER NOT NULL,
    snapshot_utc  TEXT NOT NULL,            -- 我方抓取时间（fetched_at）
    source_updated_utc TEXT,                -- 上游报价更新时间（API entry.update）；
                                            -- 与 snapshot_utc 是两个时点，勿混用。
                                            -- 仅到 fixture 级，同场各庄共用；旧数据为 NULL
    node_label    TEXT,
    bookmaker_id  INTEGER NOT NULL,
    bookmaker     TEXT,
    market        TEXT NOT NULL,            -- h2h(欧赔)|ah(亚盘)|ou(大小球)|ou_home/ou_away(主客队大小球)|btts(双进)
    home_odds     REAL, draw_odds REAL, away_odds REAL,
    kelly_home    REAL, kelly_draw REAL, kelly_away REAL,
    handicap      REAL,
    home_water    REAL, away_water REAL,
    kelly_h_water REAL, kelly_a_water REAL,
    FOREIGN KEY (fixture_id) REFERENCES fixtures(fixture_id)
);
CREATE INDEX IF NOT EXISTS idx_odds_fix_time ON odds_history(fixture_id, snapshot_utc);
CREATE UNIQUE INDEX IF NOT EXISTS idx_odds_dedup
    ON odds_history(fixture_id, snapshot_utc, bookmaker_id, market, handicap);

-- 盘口归档（假设回测用）：cleanup_old 删除原始快照前，按导出精简口径保留
--   kind='node_last'：每节点 × 庄 × 市场 × 盘口线的最后一行
--   kind='first'    ：每庄 × 市场 × 盘口线的最早一行
-- 每场约 2000 行，是原始快照的几十分之一；比分不在此表，回测时按日期调 API 补。
CREATE TABLE IF NOT EXISTS odds_archive (
    fixture_id    INTEGER NOT NULL,
    kind          TEXT NOT NULL,            -- node_last | first
    snapshot_utc  TEXT NOT NULL,
    source_updated_utc TEXT,
    node_label    TEXT,
    bookmaker_id  INTEGER NOT NULL,
    bookmaker     TEXT,
    market        TEXT NOT NULL,
    home_odds     REAL, draw_odds REAL, away_odds REAL,
    kelly_home    REAL, kelly_draw REAL, kelly_away REAL,
    handicap      REAL,
    home_water    REAL, away_water REAL,
    kelly_h_water REAL, kelly_a_water REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_odds_archive_key ON odds_archive(
    fixture_id, kind, COALESCE(node_label, ''), bookmaker_id, market,
    COALESCE(handicap, -999));
-- 被清理比赛的元信息（fixtures 行会被 cleanup_old 删除）
CREATE TABLE IF NOT EXISTS fixtures_archive (
    fixture_id    INTEGER PRIMARY KEY,
    league_id     INTEGER, league_name TEXT, season INTEGER,
    home_team     TEXT, away_team TEXT,
    home_team_id  INTEGER, away_team_id INTEGER,
    commence_utc  TEXT,
    archived_utc  TEXT
);

-- 赛前基本面快照（精算输入原样留存，供赛后按原时点回放；不引用 fixtures，
-- 归档/清理盘口不会删到它）。时间统一 YYYY-MM-DDTHH:MM:SS.ffffffZ，便于字符串比较。
CREATE TABLE IF NOT EXISTS fundamental_snapshots (
    id INTEGER PRIMARY KEY,
    fixture_id INTEGER NOT NULL,
    kickoff_utc TEXT NOT NULL,
    captured_utc TEXT NOT NULL,
    source TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    CHECK (captured_utc < kickoff_utc)
);
CREATE INDEX IF NOT EXISTS idx_fundamental_snapshots_lookup
ON fundamental_snapshots(fixture_id, kickoff_utc, captured_utc DESC, id DESC);

-- 动态配置表：由 TG bot 实时增删/开关，调度器每次抓取时读取
CREATE TABLE IF NOT EXISTS watched_leagues (
    league_id   INTEGER PRIMARY KEY,
    league_name TEXT,
    season      INTEGER,
    enabled     INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS watched_bookmakers (
    bookmaker_id INTEGER PRIMARY KEY,
    name         TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1
);

-- 访客每日 /analyze 用量：按 (chat_id, 北京日期) 计数，持久化以防重启清零
CREATE TABLE IF NOT EXISTS analyze_usage (
    chat_id  INTEGER NOT NULL,
    day      TEXT NOT NULL,            -- 北京时间 YYYY-MM-DD
    used     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, day)
);

-- 访客每日 /parlay(3串1) 用量：与 analyze_usage 同构，但独立计次。
-- 串关「共享双扣」：跑一次串关既扣 3 次 analyze_usage（每腿 1 次），
-- 又扣 1 次本表（串关专属日上限）。见 config.VISITOR_PARLAY_DAILY_LIMIT。
CREATE TABLE IF NOT EXISTS parlay_usage (
    chat_id  INTEGER NOT NULL,
    day      TEXT NOT NULL,            -- 北京时间 YYYY-MM-DD
    used     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, day)
);

-- 每日探索注计数（全局，按报告生成的北京日期）：见 config.EXPLORE_DAILY_MAX。
-- 探索注 = 无正 edge 时的固定平注，用于收集 BCG 执行样本（reference_staking_kelly 3.4）。
CREATE TABLE IF NOT EXISTS explore_usage (
    day      TEXT PRIMARY KEY,         -- 北京时间 YYYY-MM-DD
    used     INTEGER NOT NULL DEFAULT 0
);

-- LLM 故障转移/熔断可调参数：由 TG /llm 面板实时改，llm_client 读取（免重启）。
-- 只存 10 个数值参数（非 secret）；端点密钥仍在 .env、不落库。key 白名单见
-- config.LLM_SETTING_SPECS，seed_config 灌默认值。
CREATE TABLE IF NOT EXISTS llm_settings (
    key        TEXT PRIMARY KEY,
    value      REAL NOT NULL,
    updated_at TEXT
);

-- LLM 端点手动开关：由 TG /llm 面板点开/关，llm_client 选路时跳过被停用的端点。
-- 与熔断(自动隔离故障端点)是两个独立维度：这里是运维「只连哪个」的手动控制。
-- 端点 secret 不落库；新格式按签名(group|label|base_url)记录，旧格式兼容
-- label|base_url；表中只保存「哪些端点被手动停用」，
-- 表中有记录且 disabled=1 即停用，无记录默认启用（新端点默认连通）。
CREATE TABLE IF NOT EXISTS llm_endpoint_state (
    sig        TEXT PRIMARY KEY,             -- 端点签名 label|base_url（不含 key）
    disabled   INTEGER NOT NULL DEFAULT 0,   -- 1=手动停用，0=启用
    updated_at TEXT
);

-- 模型槽位运行时选定：12 个键 = 3 档 × 2 角色 × {主 model_*, 回退 fallback_*}，value=模型名。
-- 数值型 llm_settings 存不了模型名，故独立建表。默认由 config.LLM_TIER_MODELS /
-- LLM_FALLBACK_TIER_MODELS 灌。/llm 面板改主/回退模型都写这里；缺行时 getter 回退 config 默认。
CREATE TABLE IF NOT EXISTS llm_runtime_state (
    key        TEXT PRIMARY KEY,             -- 12 个 model_*/fallback_* 键；另含方案版本标记
    value      TEXT NOT NULL,                -- 选定的模型名或方案版本
    updated_at TEXT
);

-- Only manual overrides; missing rows always use the current code defaults.
CREATE TABLE IF NOT EXISTS full_model_routes (
    profile    TEXT NOT NULL,
    role       TEXT NOT NULL,
    slots_json TEXT NOT NULL,
    updated_at TEXT,
    PRIMARY KEY (profile, role)
);

CREATE TABLE IF NOT EXISTS full_model_rescue (
    profile     TEXT PRIMARY KEY,
    model       TEXT NOT NULL,
    effort      TEXT NOT NULL,
    route_group TEXT NOT NULL,
    updated_at  TEXT
);

-- 走地(滚球)快照：结构与盘前 odds_history 不同(分钟数/比分/封盘)，独立建表，
-- 避免污染赛前 SOP 的 CSV。只存 main:true 主盘口线(走地只看主盘)。
CREATE TABLE IF NOT EXISTS live_odds_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    fixture_id    INTEGER NOT NULL,
    snapshot_utc  TEXT NOT NULL,
    elapsed       INTEGER,                  -- 进行分钟数(走地节点语义)
    home_goals    INTEGER, away_goals INTEGER,  -- 抓取瞬间实时比分
    status_short  TEXT,                     -- fixture.status.short(1H/2H/ET/BT/P…)，判加时/点球阶段
    bookmaker_id  INTEGER, bookmaker TEXT,
    market        TEXT NOT NULL,            -- 'h2h' | 'ah' | 'ou'
    handicap      REAL,                     -- 主盘口线(h2h 为 NULL)
    home_water    REAL, away_water REAL,    -- ah:主/客水位 ou:大/小球水位 h2h:主/客胜赔率
    draw_odds     REAL,                     -- 仅 h2h 用(平局赔率)
    suspended     INTEGER DEFAULT 0
    -- 不设 fixtures 外键：进行中比赛未必在 fixtures 表(联赛未开启时无赛程)，
    -- 外键会让 insert_live_odds 失败。走地表本就独立。
);
CREATE INDEX IF NOT EXISTS idx_live_fix_time ON live_odds_history(fixture_id, snapshot_utc);
CREATE UNIQUE INDEX IF NOT EXISTS idx_live_dedup
    ON live_odds_history(fixture_id, snapshot_utc, bookmaker_id, market);

-- 走地订阅：谁订阅了哪场比赛的实时播报
CREATE TABLE IF NOT EXISTS live_subscriptions (
    chat_id       INTEGER NOT NULL,
    fixture_id    INTEGER NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1,
    last_push_utc TEXT,                     -- 上次推送时间(节流用)
    created_utc   TEXT,
    PRIMARY KEY (chat_id, fixture_id)
);
"""

# odds_history 批量插入用的列顺序（与 parser 产出的行字典对齐）
ODDS_COLS = [
    "fixture_id", "snapshot_utc", "source_updated_utc",
    "node_label", "bookmaker_id", "bookmaker",
    "market", "home_odds", "draw_odds", "away_odds",
    "kelly_home", "kelly_draw", "kelly_away",
    "handicap", "home_water", "away_water", "kelly_h_water", "kelly_a_water",
]

# live_odds_history 批量插入列顺序（与 parser.parse_live_response 产出对齐）
LIVE_ODDS_COLS = [
    "fixture_id", "snapshot_utc", "elapsed", "home_goals", "away_goals",
    "status_short",
    "bookmaker_id", "bookmaker", "market",
    "handicap", "home_water", "away_water", "draw_odds", "suspended",
]


def ah_handicap_sql(alias: str = "") -> str:
    """读库用的「已校正让球」SQL 表达式：修复前（config.AH_SIGN_FIX_UTC 之前）的亚盘行取反。
    凡按 handicap 分组 / 输出的查询都应用它代替裸 handicap 列（含 PARTITION BY），
    否则修复前后两批同一盘口线会被当成两条线。alias 为表别名前缀（如 "h."）。"""
    a = alias
    return (f"(CASE WHEN {a}market = 'ah' AND {a}handicap IS NOT NULL "
            f"AND {a}snapshot_utc < '{config.AH_SIGN_FIX_UTC}' "
            f"THEN -{a}handicap ELSE {a}handicap END)")


def get_conn(db_path: str | None = None) -> sqlite3.Connection:
    """打开连接并启用 WAL 与外键。"""
    path = db_path or config.DB_PATH
    conn = sqlite3.connect(path, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: str | None = None) -> None:
    """建表（幂等）+ 轻量迁移。"""
    conn = get_conn(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
        _migrate(conn)
        seed_config(conn)
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    """对已存在的旧库补加新列（CREATE TABLE IF NOT EXISTS 不会改已有表）。"""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(fixtures)")}
    for col in ("home_team_id", "away_team_id"):
        if col not in cols:
            conn.execute(f"ALTER TABLE fixtures ADD COLUMN {col} INTEGER")
    # 走地表补 status_short（旧库无此列；新增走地阶段标注/终局判定用）
    live_cols = {r[1] for r in conn.execute("PRAGMA table_info(live_odds_history)")}
    if "status_short" not in live_cols:
        conn.execute("ALTER TABLE live_odds_history ADD COLUMN status_short TEXT")
    # 盘前表补 source_updated_utc（上游报价更新时间，来自 API entry.update）。
    # 旧行留 NULL——表示「当时未采集该字段」，不可回填成 snapshot_utc 冒充上游时间。
    odds_cols = {r[1] for r in conn.execute("PRAGMA table_info(odds_history)")}
    if "source_updated_utc" not in odds_cols:
        conn.execute("ALTER TABLE odds_history ADD COLUMN source_updated_utc TEXT")
    conn.commit()


def seed_config(conn: sqlite3.Connection) -> None:
    """首次启动把 config 的联赛/公司灌入配置表。
    INSERT OR IGNORE：已存在的行保留用户在 bot 里改过的开关，不覆盖。
    enabled 初值按 config 的「默认启用」集合决定（核心联赛/12家庄=1，扩充池=0）。
    赛季例外：库里比 config 旧的年份会被推进到 config 的年份（只进不退），否则换季后
    旧库永远停在已完赛的赛季、抓不到新赛程；用户在 bot 里调到更新的年份则保留。
    """
    default_lg = set(config.DEFAULT_ENABLED_LEAGUES)
    league_rows = [
        (lid, name, season, 1 if lid in default_lg else 0)
        for lid, (name, season) in config.WATCH_LEAGUES.items()
    ]
    conn.executemany(
        "INSERT OR IGNORE INTO watched_leagues (league_id, league_name, season, enabled) "
        "VALUES (?,?,?,?)", league_rows)
    conn.executemany(
        "UPDATE watched_leagues SET season=? WHERE league_id=? AND season<?",
        [(season, lid, season) for lid, _, season, _ in league_rows])

    default_bm = config.DEFAULT_ENABLED_BOOKMAKERS
    bm_rows = [(bid, name, 1 if bid in default_bm else 0)
               for bid, name in config.ALL_BOOKMAKERS.items()]
    conn.executemany(
        "INSERT OR IGNORE INTO watched_bookmakers (bookmaker_id, name, enabled) "
        "VALUES (?,?,?)", bm_rows)

    # LLM 熔断/故障转移参数默认值（INSERT OR IGNORE：用户在 /llm 改过的不覆盖）
    now = _now_utc_iso()
    llm_rows = [(k, float(spec["default"]), now)
                for k, spec in config.LLM_SETTING_SPECS.items()]
    conn.executemany(
        "INSERT OR IGNORE INTO llm_settings (key, value, updated_at) "
        "VALUES (?,?,?)", llm_rows)

    # 12 个模型槽位默认值：3 档 × 2 角色 × {主模型, 回退模型}。
    # INSERT OR IGNORE 保留现值；随后版本化迁移只改一次已知旧方案，不碰未知自定义值。
    tier_rows = [(key, value, now)
                 for key, value in _runtime_defaults().items()]
    conn.executemany(
        "INSERT OR IGNORE INTO llm_runtime_state (key, value, updated_at) "
        "VALUES (?,?,?)", tier_rows)
    _migrate_llm_tier_model_profile(conn, now)
    _migrate_cpa_light_models(conn, now)
    _migrate_cpa_gpt_split(conn, now)
    # 版本化迁移之后只【报告】指向未登记模型的槽位，不改值——
    # 用户可能故意把某槽位指到网关上的私有模型（见 set_llm_runtime_state 的
    # allow_any 与「未知自定义值保持不动」契约）。已下线的旧模型名由
    # LLM_TIER_MODEL_UPGRADE_MAP 显式改写，其余交给运行时告警 + /llm 面板标记。
    stale = _unregistered_runtime_models(conn)
    if stale:
        log.warning("llm_runtime_state 有 %d 个槽位指向未登记模型（保留原值，"
                    "请确认上游支持）：%s", len(stale), "、".join(stale))
    # 再把「已登记但档位不对」的值拉回本档默认（模型换档后的自愈）。
    moved = _sanitize_llm_runtime_models(conn, now)
    if moved:
        log.warning("llm_runtime_state 有 %d 个槽位的模型已不属于该档位，"
                    "已重置为本档默认：%s", len(moved), "、".join(moved))
    conn.commit()


_LLM_MODEL_PROFILE_KEY = "_tier_model_profile_version"
_LLM_CPA_LIGHT_PROFILE_KEY = "_cpa_light_model_version"


def _migrate_cpa_light_models(conn: sqlite3.Connection, now: str) -> None:
    """单独迁移旧 Luna 轻档；不重跑旧的全档位迁移，后续保留人工选择。"""
    version = "2026-10-24-luna6"
    row = conn.execute(
        "SELECT value FROM llm_runtime_state WHERE key=?",
        (_LLM_CPA_LIGHT_PROFILE_KEY,)).fetchone()
    if row and row[0] == version:
        return
    light_slots = ("model_light", "model_light_visitor",
                   "fallback_light", "fallback_light_visitor")
    changed = conn.executemany(
        "UPDATE llm_runtime_state SET value=?, updated_at=? WHERE key=? AND value=?",
        [("gpt-6-luna", now, key, "gpt-5.6-luna") for key in light_slots],
    ).rowcount
    conn.execute(
        "INSERT INTO llm_runtime_state (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at",
        (_LLM_CPA_LIGHT_PROFILE_KEY, version, now))
    if changed:
        log.info("CPA 轻档升级：%d 个旧 Luna 槽位已改为 gpt-6-luna", changed)


_LLM_CPA_GPT_SPLIT_KEY = "_cpa_gpt_split_version"


def _migrate_cpa_gpt_split(conn: sqlite3.Connection, now: str) -> int:
    """IK / CPA 的 GPT 按模型名分离：已保存的同名 GPT 一次性改写为 CPA 别名。

    分离前 gpt-6-astra / gpt-6.1-sol 同挂 ik_gpt 与 cpa_gpt、实际只走 CPA；分离后这两个
    名字只代表 IK。为保持原行为，把 12 个档位槽、全模型职责链、全模型兜底里的旧名改成
    config.LLM_CPA_GPT_SPLIT_MAP 的目标；明确钉在 ik_gpt 的兜底不动。
    版本标记保证只执行一次，之后用户在 /llm 面板选回 IK 版不会被再次改写。返回改写条数。
    """
    version = "2026-11-12-split"
    row = conn.execute(
        "SELECT value FROM llm_runtime_state WHERE key=?",
        (_LLM_CPA_GPT_SPLIT_KEY,)).fetchone()
    if row and row[0] == version:
        return 0
    mapping = config.LLM_CPA_GPT_SPLIT_MAP
    changed = 0
    for old, new in mapping.items():
        for key in _runtime_defaults():
            changed += conn.execute(
                "UPDATE llm_runtime_state SET value=?, updated_at=? WHERE key=? AND value=?",
                (new, now, key, old)).rowcount
    for profile, role, raw in conn.execute(
            "SELECT profile, role, slots_json FROM full_model_routes").fetchall():
        try:
            pairs = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(pairs, list):
            continue
        touched = False
        for pair in pairs:
            if isinstance(pair, dict) and pair.get("model") in mapping:
                pair["model"] = mapping[pair["model"]]
                touched = True
        if touched:
            conn.execute(
                "UPDATE full_model_routes SET slots_json=?, updated_at=? "
                "WHERE profile=? AND role=?",
                (json.dumps(pairs, ensure_ascii=False), now, profile, role))
            changed += 1
    for old, new in mapping.items():
        changed += conn.execute(
            "UPDATE full_model_rescue SET model=?, updated_at=? "
            "WHERE model=? AND route_group != 'ik_gpt'", (new, now, old)).rowcount
    conn.execute(
        "INSERT INTO llm_runtime_state (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at",
        (_LLM_CPA_GPT_SPLIT_KEY, version, now))
    if changed:
        log.info("IK / CPA GPT 分离：%d 处已保存的同名 GPT 改写为 CPA 别名", changed)
    return changed


def _migrate_llm_tier_model_profile(conn: sqlite3.Connection, now: str) -> int:
    """把旧六档模型一次性迁移到当前方案，同时保留未知的自定义模型。

    版本标记保证只执行一次：迁移后用户再通过 /llm 切换模型，后续重启不会覆盖。
    返回实际改写的档位数，便于测试和诊断。
    """
    target_version = config.LLM_TIER_MODEL_PROFILE_VERSION
    row = conn.execute(
        "SELECT value FROM llm_runtime_state WHERE key=?",
        (_LLM_MODEL_PROFILE_KEY,)).fetchone()
    if row and row[0] == target_version:
        return 0

    current = dict(conn.execute(
        "SELECT key, value FROM llm_runtime_state").fetchall())
    updates = []
    matched_profile = False
    for old_profile, new_profile in config.LLM_TIER_MODEL_PROFILE_UPGRADES:
        if all(current.get(key) == value
               for key, value in old_profile.items()):
            matched_profile = True
            for key, new_value in new_profile.items():
                if current.get(key) != new_value:
                    updates.append((new_value, now, key))
            break

    # 非完整已知方案（例如用户只手调过一档）按无歧义的单值映射升级；
    # deepseek 的主/回退歧义只由上面的完整方案匹配处理，混合自定义值保持原样。
    if not matched_profile:
        for key, upgrade_map in config.LLM_TIER_MODEL_UPGRADE_MAP.items():
            old_value = current.get(key)
            new_value = upgrade_map.get(old_value)
            if new_value and new_value != old_value:
                updates.append((new_value, now, key))

    # 已退役模型名的全局迁移不受「完整旧方案是否命中」影响。
    # 迁移目标可能刚由完整旧方案写入 updates，因此要同时检查当前值
    # 和待写入值；这样旧方案快照、用户手动选择和 fallback 槽位都能升级。
    pending = {key: value for value, _ts, key in updates}
    for key in set(_runtime_defaults()):
        source = str(pending.get(key, current.get(key, "")))
        new_value = config.LLM_RETIRED_MODEL_UPGRADE_MAP.get(source)
        if not new_value or new_value == source:
            continue
        pending[key] = new_value
    updates = [(value, now, key) for key, value in pending.items()]
    if updates:
        conn.executemany(
            "UPDATE llm_runtime_state SET value=?, updated_at=? WHERE key=?",
            updates)

    conn.execute(
        "INSERT INTO llm_runtime_state (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at",
        (_LLM_MODEL_PROFILE_KEY, target_version, now))
    return len(updates)


def _unregistered_runtime_models(conn: sqlite3.Connection) -> list[str]:
    """只读扫描：哪些槽位当前值不在 config.LLM_MODELS 里，只报告不改写。

    不在清单里分两种可能——已下线的旧名字（前缀推导会误判成「有 key 能用」，
    实际请求 404），或用户故意指向的网关私有模型（合法，不该被抹掉）。
    两者本地都分不清，故只报告、交给 /llm 面板显示 + 用户确认，不静默改值。
    """
    current = dict(conn.execute(
        "SELECT key, value FROM llm_runtime_state").fetchall())
    out = []
    for key, default in _runtime_defaults().items():
        value = str(current.get(key, default))
        if value == "" and (key.startswith("fallback_")
                            or key.endswith("_visitor")):
            continue                    # 留空的回退 / 访客槽合法
        if not config.llm_model_registered(value):
            out.append(f"{key}={value}")
    return out


def _sanitize_llm_runtime_models(conn: sqlite3.Connection,
                                 now: str) -> list[str]:
    """把「已登记但不属于该档位」的槽位值拉回本档默认，返回被改写的键。

    与 _unregistered_runtime_models 的分工（两者缺一不可）：
      · 未登记值 → 只报告不改（可能是用户的网关私有模型，本地无从判断）；
      · 已登记但跨档值 → **必须改**。这类值只可能来自「模型换了档位」的配置演进
        （如 gpt-5.6-sol 从平衡档移入重档），面板本身产生不了这种组合
        （子菜单只列本档池、db 写入也按档校验），所以重置不会覆盖任何有效的
        人工选择，只是补上配置迁移的欠账。

    留空的回退槽合法（= 不做跨组逃生）、留空的访客槽合法（= 不给访客配模型），跳过。
    """
    current = dict(conn.execute(
        "SELECT key, value FROM llm_runtime_state").fetchall())
    fixed, updates = [], []
    for key, default in _runtime_defaults().items():
        parsed = _parse_runtime_key(key)
        if parsed is None:
            continue
        tier, _visitor, kind = parsed
        value = str(current.get(key, default))
        if kind == "fallback" and value == "":
            continue
        if not config.llm_model_registered(value):
            continue                    # 交给 _unregistered_runtime_models 报告
        if value in config.llm_tier_eligible_models(tier):
            continue                    # 档位合法，不动
        fixed.append(f"{key}={value}→{default}")
        updates.append((default, now, key))
    if updates:
        conn.executemany(
            "UPDATE llm_runtime_state SET value=?, updated_at=? WHERE key=?",
            updates)
    return fixed


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_fixtures(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """插入/更新赛程。按 fixture_id 主键 upsert。返回写入行数。"""
    if not rows:
        return 0
    now = _now_utc_iso()
    payload = [
        (r["fixture_id"], r["league_id"], r.get("league_name"), r.get("season"),
         r["home_team"], r["away_team"], r.get("home_team_id"),
         r.get("away_team_id"), r["commence_utc"], r.get("status"), now)
        for r in rows
    ]
    conn.executemany(
        """INSERT INTO fixtures
           (fixture_id, league_id, league_name, season, home_team, away_team,
            home_team_id, away_team_id, commence_utc, status, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(fixture_id) DO UPDATE SET
             league_id=excluded.league_id,
             league_name=excluded.league_name,
             season=excluded.season,
             home_team=excluded.home_team,
             away_team=excluded.away_team,
             home_team_id=excluded.home_team_id,
             away_team_id=excluded.away_team_id,
             commence_utc=excluded.commence_utc,
             status=excluded.status,
             updated_at=excluded.updated_at""",
        payload,
    )
    conn.commit()
    return len(payload)


def update_fixture_status(conn: sqlite3.Connection, fixture_id: int,
                          status: str) -> None:
    """只更新单场比赛的 status（供 /fixtures 实时校正用）。
    赛程 upsert(任务A)一天仅两次，两次之间开球并结束的比赛 status 会滞留旧值
    (如 NS)，导致已结束的比赛错留在「未来可精算」档。这里按 fixture_id 就地改状态。"""
    conn.execute(
        "UPDATE fixtures SET status=?, updated_at=? WHERE fixture_id=?",
        (status, _now_utc_iso(), fixture_id))
    conn.commit()


def insert_odds(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """批量插入盘口快照。重复（唯一索引命中）自动忽略。返回实际新增行数。"""
    if not rows:
        return 0
    placeholders = ",".join("?" * len(ODDS_COLS))
    payload = [tuple(r.get(c) for c in ODDS_COLS) for r in rows]
    before = conn.total_changes
    conn.executemany(
        f"INSERT OR IGNORE INTO odds_history ({','.join(ODDS_COLS)}) "
        f"VALUES ({placeholders})",
        payload,
    )
    conn.commit()
    return conn.total_changes - before


def get_fixtures_between(conn: sqlite3.Connection, start_utc: str,
                         end_utc: str) -> list[tuple]:
    """取开球时间在 [start, end] 区间的比赛，用于任务 B/C 选场。"""
    cur = conn.execute(
        "SELECT fixture_id, commence_utc, home_team, away_team "
        "FROM fixtures WHERE commence_utc BETWEEN ? AND ? "
        "ORDER BY commence_utc",
        (start_utc, end_utc),
    )
    return cur.fetchall()


def checkpoint_wal(conn: sqlite3.Connection) -> None:
    """截断 WAL，避免长跑时文件膨胀。"""
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")


def get_fixture_meta(conn: sqlite3.Connection, fixture_id: int):
    """取单场比赛元信息（供基本面/精算用）。返回行或 None。"""
    return conn.execute(
        "SELECT fixture_id, league_id, league_name, season, home_team, away_team, "
        "home_team_id, away_team_id, commence_utc FROM fixtures WHERE fixture_id=?",
        (fixture_id,)).fetchone()


_ARCHIVE_COLS = (
    "snapshot_utc, source_updated_utc, node_label, bookmaker_id, bookmaker, market, "
    "home_odds, draw_odds, away_odds, kelly_home, kelly_draw, kelly_away, handicap, "
    "home_water, away_water, kelly_h_water, kelly_a_water")


def get_fixture_meta_any(conn: sqlite3.Connection, fixture_id: int):
    """同 get_fixture_meta；fixtures 行已被 cleanup_old 删除时退回 fixtures_archive。"""
    return get_fixture_meta(conn, fixture_id) or conn.execute(
        "SELECT fixture_id, league_id, league_name, season, home_team, away_team, "
        "home_team_id, away_team_id, commence_utc FROM fixtures_archive WHERE fixture_id=?",
        (fixture_id,)).fetchone()


def get_season_team_ids(conn: sqlite3.Connection, league_id: int, season: int) -> set:
    """该联赛该赛季已同步赛程里出现过的球队 ID（含已归档场次）。"""
    rows = conn.execute(
        "SELECT home_team_id, away_team_id FROM fixtures WHERE league_id=? AND season=? "
        "UNION SELECT home_team_id, away_team_id FROM fixtures_archive "
        "WHERE league_id=? AND season=?", (league_id, season, league_id, season)).fetchall()
    return {tid for row in rows for tid in row if tid is not None}


def get_fixture_status(conn: sqlite3.Connection, fixture_id: int) -> str | None:
    """fixtures.status（单独读，不改变 get_fixture_meta 的九元组）。"""
    row = conn.execute("SELECT status FROM fixtures WHERE fixture_id=?",
                       (fixture_id,)).fetchone()
    return row[0] if row else None


# ─── 赛前基本面快照 ──────────────────────────────────────────────────────────
SNAPSHOT_TIME_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"
SNAPSHOT_SOURCES = ("analyze", "consult", "parlay_leg")
SNAPSHOT_SCHEMA = "fundamentals/1"


def snapshot_time(dt: datetime) -> str:
    """快照时间统一格式（UTC，微秒，Z 结尾）；asof 与 kickoff 也用它绑定。"""
    return dt.astimezone(timezone.utc).strftime(SNAPSHOT_TIME_FMT)


def save_fundamental_snapshot(conn: sqlite3.Connection, *, fixture_id: int,
                              kickoff_utc: str, captured_utc: str, source: str,
                              payload: dict) -> int:
    """写入一份赛前基本面快照（一次短事务），返回 id。

    只存业务数据；captured_utc 必须早于 kickoff_utc（表上另有 CHECK）。"""
    if source not in SNAPSHOT_SOURCES:
        raise ValueError(f"unsupported snapshot source: {source}")
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    with conn:
        cur = conn.execute(
            "INSERT INTO fundamental_snapshots"
            "(fixture_id, kickoff_utc, captured_utc, source, payload_json) VALUES (?,?,?,?,?)",
            (fixture_id, kickoff_utc, captured_utc, source, body))
    return cur.lastrowid


def get_fundamental_snapshot(conn: sqlite3.Connection, fixture_id: int, kickoff_utc: str,
                             asof_utc: str, snapshot_id: int | None = None
                             ) -> tuple[dict | None, str | None]:
    """按时点读快照，返回 (快照, None) 或 (None, 原因)。

    未指定 id：取截止 asof 且早于开球的最后一份。指定 id：只找那一份，且仍须满足
    比赛、开球时间与截止时点条件；不符时给出具体原因，不切换到别的采集。"""
    params = {"fid": fixture_id, "kickoff": kickoff_utc, "asof": asof_utc}
    sql = ("SELECT id, captured_utc, source, payload_json FROM fundamental_snapshots "
           "WHERE fixture_id = :fid AND kickoff_utc = :kickoff "
           "AND captured_utc <= :asof AND captured_utc < :kickoff")
    if snapshot_id is not None:
        sql += " AND id = :snapshot_id"
        params["snapshot_id"] = snapshot_id
    row = conn.execute(sql + " ORDER BY captured_utc DESC, id DESC LIMIT 1",
                       params).fetchone()
    if row is None:
        reason = "missing_snapshot"
        if snapshot_id is not None:
            other = conn.execute(
                "SELECT fixture_id, kickoff_utc FROM fundamental_snapshots WHERE id = ?",
                (snapshot_id,)).fetchone()
            reason = ("snapshot_not_found" if other is None else
                      "fixture_mismatch" if other[0] != fixture_id else
                      "kickoff_mismatch" if other[1] != kickoff_utc else "after_asof")
        return None, reason
    payload = json.loads(row[3])
    if not isinstance(payload, dict) or payload.get("schema") != SNAPSHOT_SCHEMA:
        return None, "unsupported_schema"
    return {"id": row[0], "captured_utc": row[1], "source": row[2],
            "payload": payload}, None


# 历史比赛的赛前 1X2：先按「那场比赛自己的开球时间」过滤，再对每家公司取最后一组完整报价。
# 原始库与归档同时刻重复时优先原始库；归档只用 node_last（只有 first 的庄不能冒充末次）；
# julianday 比较兼容 Z / +00:00 两种 UTC 写法。
_PREMATCH_H2H_SQL = """
WITH q AS (
    SELECT bookmaker_id, bookmaker, snapshot_utc, source_updated_utc,
           home_odds, draw_odds, away_odds, 0 AS src, id AS seq
    FROM odds_history
    WHERE fixture_id = :fid AND market = 'h2h' AND julianday(snapshot_utc) < julianday(:kickoff)
    UNION ALL
    SELECT bookmaker_id, bookmaker, snapshot_utc, source_updated_utc,
           home_odds, draw_odds, away_odds, 1 AS src, rowid AS seq
    FROM odds_archive
    WHERE fixture_id = :fid AND market = 'h2h' AND kind = 'node_last'
      AND julianday(snapshot_utc) < julianday(:kickoff)
), ranked AS (
    SELECT *, ROW_NUMBER() OVER (
        PARTITION BY bookmaker_id
        ORDER BY julianday(snapshot_utc) DESC, src ASC, seq DESC
    ) AS rn
    FROM q
    WHERE home_odds > 1 AND draw_odds > 1 AND away_odds > 1
      AND (source_updated_utc IS NULL OR julianday(source_updated_utc) < julianday(:kickoff))
)
SELECT bookmaker_id, bookmaker, snapshot_utc, source_updated_utc,
       home_odds, draw_odds, away_odds
FROM ranked WHERE rn = 1 ORDER BY bookmaker_id
"""


def get_last_prematch_h2h(conn: sqlite3.Connection, fixture_id: int,
                          kickoff_utc: str) -> list[tuple]:
    """某场历史比赛开球前每家公司最后一组完整 1X2（只读，不发请求）。
    返回 (bookmaker_id, bookmaker, snapshot_utc, source_updated_utc, 主, 平, 客) 列表。"""
    return conn.execute(_PREMATCH_H2H_SQL,
                        {"fid": fixture_id, "kickoff": kickoff_utc}).fetchall()


def get_saved_lineups(conn: sqlite3.Connection, fixture_id: int) -> list:
    """本库赛前快照里为某场比赛保存过的首发响应（新到旧，取第一份非空）；没有返回 []。"""
    for (body,) in conn.execute(
            "SELECT payload_json FROM fundamental_snapshots WHERE fixture_id=? "
            "ORDER BY captured_utc DESC, id DESC", (fixture_id,)):
        lineups = ((json.loads(body).get("data") or {}).get("lineups"))
        if lineups:
            return lineups
    return []


def archive_old(conn: sqlite3.Connection, days: int = 30) -> tuple[int, int]:
    """把将被 cleanup_old 删除的比赛按精简口径写入 odds_archive / fixtures_archive。
    返回 (归档场数, 归档行数)。须在 cleanup_old 之前调用；失败时调用方不应继续清理。"""
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    target = "SELECT fixture_id FROM fixtures WHERE commence_utc < ?"
    fx = conn.execute(
        "INSERT OR IGNORE INTO fixtures_archive (fixture_id, league_id, league_name, "
        "season, home_team, away_team, home_team_id, away_team_id, commence_utc, "
        "archived_utc) SELECT fixture_id, league_id, league_name, season, home_team, "
        "away_team, home_team_id, away_team_id, commence_utc, ? FROM fixtures "
        "WHERE commence_utc < ?", (stamp, cutoff))
    rows = 0
    for kind, partition, order in (
        ("node_last", "fixture_id, node_label, bookmaker_id, market, handicap",
         "snapshot_utc DESC, id DESC"),
        ("first", "fixture_id, bookmaker_id, market, handicap",
         "snapshot_utc ASC, id ASC"),
    ):
        cur = conn.execute(
            f"INSERT OR IGNORE INTO odds_archive (fixture_id, kind, {_ARCHIVE_COLS}) "
            f"SELECT fixture_id, ?, {_ARCHIVE_COLS} FROM ("
            f"  SELECT *, ROW_NUMBER() OVER (PARTITION BY {partition} ORDER BY {order}) AS rn"
            f"  FROM odds_history WHERE fixture_id IN ({target})"
            f") WHERE rn = 1", (kind, cutoff))
        rows += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    conn.commit()
    return (fx.rowcount if fx.rowcount and fx.rowcount > 0 else 0), rows


def cleanup_old(conn: sqlite3.Connection, days: int = 30) -> tuple[int, int]:
    """删除开球时间早于 days 天前的比赛及其盘口快照。返回 (删赛程数, 删快照数)。"""
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    od = conn.execute(
        "DELETE FROM odds_history WHERE fixture_id IN "
        "(SELECT fixture_id FROM fixtures WHERE commence_utc < ?)", (cutoff,))
    odds_n = od.rowcount
    fx = conn.execute("DELETE FROM fixtures WHERE commence_utc < ?", (cutoff,))
    fix_n = fx.rowcount
    # 走地快照：无 fixtures 外键，上面按 fixtures 子查询的删除碰不到它
    # （建表注释已说明：进行中比赛未必在 fixtures 表）。按自身 snapshot_utc
    # 独立清理，否则只增不减。走地仅服务实时播报，赛后无复盘价值，保留期更短。
    live_cutoff = (now - timedelta(days=config.CLEANUP_LIVE_DAYS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    conn.execute("DELETE FROM live_odds_history WHERE snapshot_utc < ?",
                 (live_cutoff,))
    conn.commit()
    return fix_n, odds_n


# ─── 访客 /analyze 每日用量（持久化，防重启清零）────────────────────────────
def get_analyze_used(conn: sqlite3.Connection, chat_id: int, day: str) -> int:
    """取某 chat 在某北京日期已用的 /analyze 次数（无记录返回 0）。"""
    row = conn.execute(
        "SELECT used FROM analyze_usage WHERE chat_id=? AND day=?",
        (chat_id, day)).fetchone()
    return row[0] if row else 0


def incr_analyze_used(conn: sqlite3.Connection, chat_id: int, day: str,
                      n: int = 1) -> int:
    """该 chat 当日用量 +n（默认 1），返回自增后的值。UPSERT，跨天自然分行。
    串关一次扣 3（每腿 1）时传 n=3。"""
    conn.execute(
        "INSERT INTO analyze_usage (chat_id, day, used) VALUES (?,?,?) "
        "ON CONFLICT(chat_id, day) DO UPDATE SET used = used + ?",
        (chat_id, day, n, n))
    conn.commit()
    return get_analyze_used(conn, chat_id, day)


def get_explore_used(conn: sqlite3.Connection, day: str) -> int:
    """取某北京日期已写出的探索注数（无记录返回 0）。"""
    row = conn.execute(
        "SELECT used FROM explore_usage WHERE day=?", (day,)).fetchone()
    return row[0] if row else 0


def incr_explore_used(conn: sqlite3.Connection, day: str, n: int = 1) -> int:
    """当日探索注计数 +n，返回自增后的值。"""
    conn.execute(
        "INSERT INTO explore_usage (day, used) VALUES (?,?) "
        "ON CONFLICT(day) DO UPDATE SET used = used + ?",
        (day, n, n))
    conn.commit()
    return get_explore_used(conn, day)


_USAGE_TABLES = {"analyze": "analyze_usage", "parlay": "parlay_usage"}


def reserve_usage(conn: sqlite3.Connection, chat_id: int, day: str, *,
                  analyze_need: int = 0, analyze_limit: int = 0,
                  parlay_need: int = 0, parlay_limit: int = 0) -> tuple[bool, dict[str, int]]:
    """一次性占用访客当日额度（原子）：同一连接、同一北京日期、一个短 BEGIN IMMEDIATE 事务。

    只看受限桶（need>0 且 limit>0；上限 ≤0 的桶跳过）：先读全部受限桶，任一
    used + need > limit 则整笔不写、回滚；都允许才逐桶 UPSERT，一次提交。
    事务内不做任何网络或模型调用。返回 (是否成功, {桶名: 占用后剩余}；失败时为当前剩余)。
    不能复用 incr_*_used：它们内部会 commit()，会把事务提前提交。"""
    buckets = [(name, need, limit) for name, need, limit in (
        ("analyze", int(analyze_need), int(analyze_limit)),
        ("parlay", int(parlay_need), int(parlay_limit))) if need > 0 and limit > 0]
    if not buckets:
        return True, {}
    conn.execute("BEGIN IMMEDIATE")
    try:
        used = {}
        for name, _need, _limit in buckets:
            row = conn.execute(
                f"SELECT used FROM {_USAGE_TABLES[name]} WHERE chat_id=? AND day=?",
                (chat_id, day)).fetchone()
            used[name] = row[0] if row else 0
        if any(used[name] + need > limit for name, need, limit in buckets):
            conn.rollback()
            return False, {name: max(0, limit - used[name]) for name, _n, limit in buckets}
        for name, need, _limit in buckets:
            conn.execute(
                f"INSERT INTO {_USAGE_TABLES[name]} (chat_id, day, used) VALUES (?,?,?) "
                "ON CONFLICT(chat_id, day) DO UPDATE SET used = used + ?",
                (chat_id, day, need, need))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return True, {name: max(0, limit - used[name] - need) for name, need, limit in buckets}


def reserve_explore(conn: sqlite3.Connection, day: str, limit: int) -> bool:
    """当日探索注原子占用一次：limit>0 时只有 used < limit 才 +1 并返回 True；
    limit ≤0（不限）沿用原计数语义，照常 +1。短 BEGIN IMMEDIATE 事务内检查并写入。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT used FROM explore_usage WHERE day=?", (day,)).fetchone()
        if limit > 0 and (row[0] if row else 0) >= limit:
            conn.rollback()
            return False
        conn.execute(
            "INSERT INTO explore_usage (day, used) VALUES (?,1) "
            "ON CONFLICT(day) DO UPDATE SET used = used + 1", (day,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return True


def get_parlay_used(conn: sqlite3.Connection, chat_id: int, day: str) -> int:
    """取某 chat 在某北京日期已用的 /parlay 次数（无记录返回 0）。"""
    row = conn.execute(
        "SELECT used FROM parlay_usage WHERE chat_id=? AND day=?",
        (chat_id, day)).fetchone()
    return row[0] if row else 0


def incr_parlay_used(conn: sqlite3.Connection, chat_id: int, day: str) -> int:
    """该 chat 当日串关用量 +1，返回自增后的值。UPSERT，跨天自然分行。"""
    conn.execute(
        "INSERT INTO parlay_usage (chat_id, day, used) VALUES (?,?,1) "
        "ON CONFLICT(chat_id, day) DO UPDATE SET used = used + 1",
        (chat_id, day))
    conn.commit()
    return get_parlay_used(conn, chat_id, day)


# ─── LLM 熔断/故障转移参数（TG /llm 面板读写，llm_client 读取）──────────────
def get_llm_settings(conn: sqlite3.Connection) -> dict[str, float]:
    """读全部 LLM 参数为 {key: value}。以 config.LLM_SETTING_SPECS 为准补齐缺失键
    （旧库首次加表、或新增参数时未 seed 到的键，回退该键的默认值），确保调用方
    永远拿得到 10 个键的完整字典。"""
    rows = dict(conn.execute("SELECT key, value FROM llm_settings").fetchall())
    return {k: float(rows.get(k, spec["default"]))
            for k, spec in config.LLM_SETTING_SPECS.items()}


def set_llm_setting(conn: sqlite3.Connection, key: str, value: float) -> bool:
    """写单个 LLM 参数（UPSERT）。仅接受 LLM_SETTING_SPECS 白名单里的 key，
    非法 key 返回 False（防伪造回调写入任意键）。范围校验由调用方(tgbot)据
    spec 的 min/max 负责，这里只做键白名单守卫。"""
    if key not in config.LLM_SETTING_SPECS:
        return False
    conn.execute(
        "INSERT INTO llm_settings (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at",
        (key, float(value), _now_utc_iso()))
    conn.commit()
    return True


def reset_llm_settings(conn: sqlite3.Connection) -> None:
    """把全部 LLM 参数恢复为 config.LLM_SETTING_SPECS 的默认值。"""
    now = _now_utc_iso()
    rows = [(k, float(spec["default"]), now)
            for k, spec in config.LLM_SETTING_SPECS.items()]
    conn.executemany(
        "INSERT INTO llm_settings (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at", rows)
    conn.commit()


# ─── 三档模型运行时选定（TG /llm 面板读写，llm_client 按档位×角色读取）──────────
# 12 个键 = 3 档 × 2 角色 × {主模型, 回退模型}：
#   model_<tier>[_visitor]     —— 该槽位的主模型
#   fallback_<tier>[_visitor]  —— 该槽位的回退模型（空串 = 不设回退）
# 主模型那组密钥全挂（熔断/停用/未配）时，llm_client 自动落到回退模型那组密钥。
def _parse_runtime_key(key: str) -> tuple[str, bool, str] | None:
    """解析 runtime-state key → (tier, visitor, kind)。非法返回 None。
    model_heavy → ("heavy", False, "model")；
    fallback_heavy_visitor → ("heavy", True, "fallback")。"""
    for prefix, kind in (("model_", "model"), ("fallback_", "fallback")):
        if not key.startswith(prefix):
            continue
        rest = key[len(prefix):]
        visitor = rest.endswith("_visitor")
        tier = rest[:-len("_visitor")] if visitor else rest
        if tier in config.LLM_TIER_MODELS:
            return (tier, visitor, kind)
        return None
    return None


def _runtime_defaults() -> dict[str, str]:
    """12 个槽位的 config 默认值（主模型 + 回退模型）。"""
    out: dict[str, str] = {}
    for tier in config.LLM_TIER_MODELS:
        out[f"model_{tier}"] = config.llm_tier_default(tier, False)
        out[f"model_{tier}_visitor"] = config.llm_tier_default(tier, True)
        out[f"fallback_{tier}"] = config.llm_tier_fallback(tier, False)
        out[f"fallback_{tier}_visitor"] = config.llm_tier_fallback(tier, True)
    return out


def get_llm_runtime_state(conn: sqlite3.Connection) -> dict[str, str]:
    """读 12 个槽位 {model_/fallback_<tier>[_visitor]: 模型名}。
    以 config 为准补齐缺失键（旧库首次加表未 seed 到的），回退各自默认，
    确保调用方永远拿得到 12 个键。"""
    rows = dict(conn.execute("SELECT key, value FROM llm_runtime_state").fetchall())
    return {key: str(rows.get(key, default))
            for key, default in _runtime_defaults().items()}


def set_llm_runtime_state(conn: sqlite3.Connection, key: str, value: str,
                          allow_any: bool = False) -> bool:
    """写单个槽位（UPSERT）。key ∈ model_/fallback_<tier>[_visitor] 白名单；
    默认校验 value ∈ 该档可选池（config.llm_tier_eligible_models），
    allow_any=True 时豁免（一键回退等内部调用）。非法返回 False。

    回退槽与访客主模型槽额外允许空串（= 清空回退 / 不给访客配模型）。
    ⚠️ 这里【不】校验「该模型的组有没有配密钥」——那是 .env 决定的运行时状态，
    db 层不能 import llm_client（会与 llm_client → db 成环）。该校验在
    llm_client / tgbot 调用前完成。
    """
    parsed = _parse_runtime_key(key)
    if parsed is None:
        return False
    tier, visitor, kind = parsed
    value = str(value).strip()
    if not allow_any:
        if value == "" and (kind == "fallback" or visitor):
            pass                      # 清空回退 / 访客不配模型，合法
        elif value not in config.llm_tier_eligible_models(tier):
            return False
    conn.execute(
        "INSERT INTO llm_runtime_state (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at",
        (key, value, _now_utc_iso()))
    conn.commit()
    return True


def reset_llm_runtime_state(conn: sqlite3.Connection) -> None:
    """把 12 个槽位（6 主 + 6 回退）全部恢复为 config 默认。"""
    now = _now_utc_iso()
    rows = [(key, value, now) for key, value in _runtime_defaults().items()]
    conn.executemany(
        "INSERT INTO llm_runtime_state (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at", rows)
    conn.commit()


# ─── 全模型交叉精算/复盘的独立模型与强度覆盖 ────────────────────────────
def get_full_model_profile(conn: sqlite3.Connection, profile: str) -> dict[str, dict]:
    """Read independent full-model overrides, without rewriting saved choices."""
    roles = full_model_settings.defaults(profile)
    rows = conn.execute(
        "SELECT role, slots_json FROM full_model_routes WHERE profile=?", (profile,))
    for role, raw in rows:
        if role not in roles:
            continue
        try:
            pairs = json.loads(raw)
            roles[role] = full_model_settings.stored_route(roles[role], pairs)
            if pairs != full_model_settings.slots(roles[role]):
                log.warning("全模型配置 %s/%s 已修正禁用模型或旧格式；原始存档不覆盖", profile, role)
        except (ValueError, TypeError, AttributeError) as exc:
            log.warning("全模型配置 %s/%s 无效，使用代码默认但保留存档：%s", profile, role, exc)
    return roles


def set_full_model_slot(conn: sqlite3.Connection, profile: str, role: str,
                        position: int, model: str, effort: str) -> tuple[bool, str]:
    """Validate and atomically save a model/effort pair; ordinary tiers are untouched."""
    with conn:
        # Serialize read/modify/write so edits to different slots cannot erase
        # one another when two admin callbacks arrive concurrently.
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        try:
            roles = get_full_model_profile(conn, profile)
            if role not in roles:
                return False, "职责不存在"
            spec = full_model_settings.replace_slot(roles[role], position, model, effort)
        except (ValueError, TypeError) as exc:
            return False, str(exc)
        conn.execute(
            "INSERT INTO full_model_routes (profile, role, slots_json, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(profile, role) DO UPDATE SET slots_json=excluded.slots_json, "
            "updated_at=excluded.updated_at",
            (profile, role, json.dumps(full_model_settings.slots(spec), ensure_ascii=False),
             _now_utc_iso()))
    return True, ""


def reset_full_model_profile(conn: sqlite3.Connection, profile: str,
                             role: str | None = None) -> None:
    roles = full_model_settings.defaults(profile)
    if role is not None and role not in roles:
        raise ValueError("职责不存在")
    if role is None:
        conn.execute("DELETE FROM full_model_routes WHERE profile=?", (profile,))
        conn.execute("DELETE FROM full_model_rescue WHERE profile=?", (profile,))
    else:
        conn.execute("DELETE FROM full_model_routes WHERE profile=? AND role=?", (profile, role))
    conn.commit()


def get_full_model_rescue(conn: sqlite3.Connection, profile: str) -> dict:
    default = full_model_settings.rescue_defaults(profile)
    row = conn.execute(
        "SELECT model,effort,route_group FROM full_model_rescue WHERE profile=?", (profile,)).fetchone()
    if row is None:
        return default
    try:
        return full_model_settings.rescue_pair(dict(zip(("model", "effort", "route_group"), row)))
    except ValueError as exc:
        log.warning("公共兜底配置 %s 无效，使用代码默认但保留存档：%s", profile, exc)
        return default


def set_full_model_rescue(conn: sqlite3.Connection, profile: str, model: str,
                          effort: str, route_group: str) -> tuple[bool, str]:
    try:
        full_model_settings.rescue_defaults(profile)
        pair = full_model_settings.rescue_pair(
            {"model": model, "effort": effort, "route_group": route_group})
    except ValueError as exc:
        return False, str(exc)
    conn.execute(
        "INSERT INTO full_model_rescue (profile,model,effort,route_group,updated_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(profile) DO UPDATE SET model=excluded.model,effort=excluded.effort,"
        "route_group=excluded.route_group,updated_at=excluded.updated_at",
        (profile, pair["model"], pair["effort"], pair["route_group"], _now_utc_iso()))
    conn.commit()
    return True, ""


def reset_full_model_rescue(conn: sqlite3.Connection, profile: str) -> None:
    full_model_settings.rescue_defaults(profile)
    conn.execute("DELETE FROM full_model_rescue WHERE profile=?", (profile,))
    conn.commit()


# ─── LLM 端点手动开关（TG /llm 面板读写，llm_client 选路时读取）──────────────
def get_disabled_endpoints(conn: sqlite3.Connection) -> set[str]:
    """返回被手动停用的端点签名集合。表中无记录的端点默认启用。"""
    return {r[0] for r in conn.execute(
        "SELECT sig FROM llm_endpoint_state WHERE disabled=1").fetchall()}


def set_endpoint_disabled(conn: sqlite3.Connection, sig: str,
                          disabled: bool) -> None:
    """UPSERT 单个端点的停用状态（sig=label|base_url，不含 key）。"""
    conn.execute(
        "INSERT INTO llm_endpoint_state (sig, disabled, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(sig) DO UPDATE SET disabled=excluded.disabled, "
        "updated_at=excluded.updated_at",
        (sig, 1 if disabled else 0, _now_utc_iso()))
    conn.commit()


# ─── 动态配置读写（供调度器读、TG bot 写）──────────────────────────────────
def get_enabled_leagues(conn: sqlite3.Connection) -> dict[int, tuple[str, int]]:
    """返回启用的联赛 {league_id: (name, season)}，供调度器抓取。"""
    cur = conn.execute(
        "SELECT league_id, league_name, season FROM watched_leagues "
        "WHERE enabled=1")
    return {r[0]: (r[1], r[2]) for r in cur.fetchall()}


def get_enabled_bookmaker_ids(conn: sqlite3.Connection) -> set[int]:
    """返回启用的庄家 ID 集合，供解析时过滤与凯利池。"""
    cur = conn.execute(
        "SELECT bookmaker_id FROM watched_bookmakers WHERE enabled=1")
    return {r[0] for r in cur.fetchall()}


def list_leagues(conn: sqlite3.Connection) -> list[tuple]:
    """全部联赛 (league_id, name, season, enabled)，供 bot 展示。"""
    return conn.execute(
        "SELECT league_id, league_name, season, enabled FROM watched_leagues "
        "ORDER BY league_id").fetchall()


def list_bookmakers(conn: sqlite3.Connection) -> list[tuple]:
    """全部庄家 (bookmaker_id, name, enabled)，供 bot 展示。"""
    return conn.execute(
        "SELECT bookmaker_id, name, enabled FROM watched_bookmakers "
        "ORDER BY bookmaker_id").fetchall()


def toggle_league(conn: sqlite3.Connection, league_id: int) -> int | None:
    """翻转某联赛启用状态，返回新状态（1/0）；不存在返回 None。"""
    row = conn.execute("SELECT enabled FROM watched_leagues WHERE league_id=?",
                       (league_id,)).fetchone()
    if row is None:
        return None
    new = 0 if row[0] else 1
    conn.execute("UPDATE watched_leagues SET enabled=? WHERE league_id=?",
                 (new, league_id))
    conn.commit()
    return new


def toggle_bookmaker(conn: sqlite3.Connection, bookmaker_id: int) -> int | None:
    """翻转某庄家启用状态，返回新状态；不存在返回 None。"""
    row = conn.execute(
        "SELECT enabled FROM watched_bookmakers WHERE bookmaker_id=?",
        (bookmaker_id,)).fetchone()
    if row is None:
        return None
    new = 0 if row[0] else 1
    conn.execute("UPDATE watched_bookmakers SET enabled=? WHERE bookmaker_id=?",
                 (new, bookmaker_id))
    conn.commit()
    return new


def set_league_season(conn: sqlite3.Connection, league_id: int,
                      season: int) -> bool:
    """把某关注联赛的抓取赛季切到 season（覆盖旧值）。返回是否命中已有行。
    league_id 是主键、每个联赛只持有一个 season，故这里只改 season 不动开关，
    供 /leagues 面板「改赛季」按钮用。不存在该联赛返回 False。"""
    cur = conn.execute(
        "UPDATE watched_leagues SET season=? WHERE league_id=?",
        (season, league_id))
    conn.commit()
    return cur.rowcount > 0


def add_league(conn: sqlite3.Connection, league_id: int, name: str,
               season: int) -> None:
    """新增/更新一个关注联赛（默认启用）。"""
    conn.execute(
        "INSERT INTO watched_leagues (league_id, league_name, season, enabled) "
        "VALUES (?,?,?,1) ON CONFLICT(league_id) DO UPDATE SET "
        "league_name=excluded.league_name, season=excluded.season, enabled=1",
        (league_id, name, season))
    conn.commit()


def remove_league(conn: sqlite3.Connection, league_id: int) -> bool:
    """删除一个关注联赛。返回是否删除了行。"""
    cur = conn.execute("DELETE FROM watched_leagues WHERE league_id=?",
                       (league_id,))
    conn.commit()
    return cur.rowcount > 0


# ─── 走地(滚球)快照与订阅 ──────────────────────────────────────────────────
def insert_live_odds(conn: sqlite3.Connection, rows: list[dict]) -> int:
    """批量插入走地快照。重复（唯一索引命中）自动忽略。返回实际新增行数。"""
    if not rows:
        return 0
    placeholders = ",".join("?" * len(LIVE_ODDS_COLS))
    payload = [tuple(r.get(c) for c in LIVE_ODDS_COLS) for r in rows]
    before = conn.total_changes
    conn.executemany(
        f"INSERT OR IGNORE INTO live_odds_history ({','.join(LIVE_ODDS_COLS)}) "
        f"VALUES ({placeholders})",
        payload,
    )
    conn.commit()
    return conn.total_changes - before


def get_latest_live_snapshot(conn: sqlite3.Connection, fixture_id: int,
                             bookmaker_id: int) -> list[tuple]:
    """取某场某庄最近一次走地快照的全部 market 行（异动对比用）。
    返回 [(market, handicap, home_water, away_water, draw_odds, suspended,
           elapsed, home_goals, away_goals, status_short), ...]；无则空列表。"""
    row = conn.execute(
        "SELECT snapshot_utc FROM live_odds_history "
        "WHERE fixture_id=? AND bookmaker_id=? "
        "ORDER BY snapshot_utc DESC LIMIT 1", (fixture_id, bookmaker_id)).fetchone()
    if not row:
        return []
    return conn.execute(
        "SELECT market, handicap, home_water, away_water, draw_odds, suspended, "
        "elapsed, home_goals, away_goals, status_short FROM live_odds_history "
        "WHERE fixture_id=? AND bookmaker_id=? AND snapshot_utc=?",
        (fixture_id, bookmaker_id, row[0])).fetchall()


def add_live_sub(conn: sqlite3.Connection, chat_id: int, fixture_id: int) -> None:
    """新增/重新启用一条走地订阅。"""
    now = _now_utc_iso()
    conn.execute(
        "INSERT INTO live_subscriptions (chat_id, fixture_id, enabled, created_utc) "
        "VALUES (?,?,1,?) ON CONFLICT(chat_id, fixture_id) DO UPDATE SET enabled=1",
        (chat_id, fixture_id, now))
    conn.commit()


def disable_live_sub(conn: sqlite3.Connection, chat_id: int,
                     fixture_id: int) -> bool:
    """停用一条走地订阅。返回是否有匹配行。"""
    cur = conn.execute(
        "UPDATE live_subscriptions SET enabled=0 "
        "WHERE chat_id=? AND fixture_id=? AND enabled=1", (chat_id, fixture_id))
    conn.commit()
    return cur.rowcount > 0


def disable_live_sub_all(conn: sqlite3.Connection, fixture_id: int) -> list[int]:
    """停用某场比赛的全部订阅（比赛结束自动退订用）。返回受影响的 chat_id 列表。"""
    chats = [r[0] for r in conn.execute(
        "SELECT chat_id FROM live_subscriptions "
        "WHERE fixture_id=? AND enabled=1", (fixture_id,)).fetchall()]
    if chats:
        conn.execute("UPDATE live_subscriptions SET enabled=0 WHERE fixture_id=?",
                     (fixture_id,))
        conn.commit()
    return chats


def get_active_live_subs(conn: sqlite3.Connection) -> list[tuple]:
    """取全部启用的走地订阅，返回 [(chat_id, fixture_id), ...]。"""
    return conn.execute(
        "SELECT chat_id, fixture_id FROM live_subscriptions WHERE enabled=1"
    ).fetchall()


def list_live_subs_for_chat(conn: sqlite3.Connection, chat_id: int) -> list[tuple]:
    """列出某 chat 的启用订阅，含比赛信息。供 /lives 展示。
    返回 [(fixture_id, home_team, away_team, league_name, commence_utc), ...]。"""
    return conn.execute(
        "SELECT s.fixture_id, f.home_team, f.away_team, f.league_name, f.commence_utc "
        "FROM live_subscriptions s LEFT JOIN fixtures f ON s.fixture_id=f.fixture_id "
        "WHERE s.chat_id=? AND s.enabled=1 ORDER BY f.commence_utc",
        (chat_id,)).fetchall()


def count_live_subs_for_chat(conn: sqlite3.Connection, chat_id: int) -> int:
    """某 chat 当前启用的订阅数（防滥用上限校验用）。"""
    return conn.execute(
        "SELECT COUNT(*) FROM live_subscriptions WHERE chat_id=? AND enabled=1",
        (chat_id,)).fetchone()[0]

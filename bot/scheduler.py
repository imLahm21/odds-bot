"""
调度层 —— 五档定时任务 A/B/C/D/E

  任务 A（每日 02:00 / 14:00）：先检查换季，再拉关注联赛未来赛程，upsert fixtures
  任务 B（每 1 小时）：拉未来 N 天比赛的最新赔率，存 odds_history
  任务 C（每 15 分钟）：仅对"开球前 2h 内"的比赛高频抓取
  任务 D（每 5 分钟）：仅对"开球前 30min 内"的比赛冲刺抓取（知情资金窗口）
  任务 E（每 3 分钟）：走地实时播报——Bulk 抓进行中比赛，按订阅推送异动

任务函数都设计成可独立调用（便于手动测试与调度器注册）。
"""

import time
import logging
from datetime import datetime, timezone, timedelta

from . import config, db, api_client, parser

log = logging.getLogger("odds_bot.scheduler")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ─── 自动换季（任务 A 的第一步）──────────────────────────────────────────────
# 不会再踢的状态：正常完赛，或取消/放弃/判负/弃权
_CLOSED_STATUSES = config.LIVE_STATUS_FINISHED | {"CANC", "ABD", "AWD", "WO"}


def _open_kickoffs(fixtures: list, now: datetime) -> list[datetime]:
    """还会踢（或正在踢）的场次开球时间，升序。早于宽限期仍未完赛的视为永久延期，不计。"""
    since = now - timedelta(days=config.SEASON_ROLL_GRACE_DAYS)
    kickoffs = []
    for item in fixtures:
        fx = item["fixture"]
        if fx["status"]["short"] in _CLOSED_STATUSES or not fx.get("date"):
            continue
        kickoff = datetime.fromisoformat(fx["date"])
        if kickoff >= since:
            kickoffs.append(kickoff)
    return sorted(kickoffs)


def _notify_admins(text: str, dedup_key: str | None = None) -> None:
    try:
        from . import tgbot
        tgbot.alert_admins(text, dedup_key=dedup_key)
    except Exception as e:  # 通知失败不能拖垮抓取
        log.warning("管理员通知推送失败：%s", e)


def roll_seasons(conn) -> list[tuple[int, int, int]]:
    """把已踢完的联赛推进到上游的当前赛季，返回 [(league_id, 旧赛季, 新赛季)]。

    平时只花 1 次请求；仅对年份落后的联赛再各查新旧两季赛程。切换须同时满足：
    新赛季已有待赛场次、旧赛季没有待赛场次、两次请求都成功。只进不退，不改启用开关。
    停用的联赛和用户自加的联赛一并处理，日后启用时年份就是对的。
    """
    leagues = db.list_leagues(conn)
    current = api_client.fetch_current_seasons() if leagues else {}
    now = _utc_now()
    cst = timezone(timedelta(hours=8))
    rolled, lines = [], []
    for league_id, name, season, enabled in leagues:
        target = current.get(league_id)
        if target is None or target <= season:
            continue
        time.sleep(config.REQUEST_THROTTLE_SEC)
        new = api_client.fetch_season_fixtures(league_id, target)
        time.sleep(config.REQUEST_THROTTLE_SEC)
        old = api_client.fetch_season_fixtures(league_id, season)
        label = config.league_label(league_id, name)
        if new is None or old is None:
            log.warning("  换季检查：%s 赛程请求失败，保持 %d，下轮再试", label, season)
            continue
        upcoming, remaining = _open_kickoffs(new, now), _open_kickoffs(old, now)
        if not upcoming:
            log.info("  换季检查：%s 的 %d 赛季还没有赛程，保持 %d", label, target, season)
            continue
        first = upcoming[0].astimezone(cst).strftime("%Y-%m-%d")
        if remaining:
            log.info("  换季检查：%s 的 %d 赛季还有 %d 场未踢完，暂不切到 %d",
                     label, season, len(remaining), target)
            if enabled and upcoming[0] <= now + timedelta(days=config.SEASON_BLOCKED_ALERT_DAYS):
                _notify_admins(
                    f"⚠️ {label} 的 {target} 赛季 {first} 开赛，但 {season} 赛季还有 "
                    f"{len(remaining)} 场未踢完，暂未自动切换。\n"
                    f"要先抓新赛季，请到 /leagues 点 📅 改成 {target}。",
                    dedup_key=f"season_blocked_{league_id}")
            continue
        db.set_league_season(conn, league_id, target)
        rolled.append((league_id, season, target))
        lines.append(f"• {label}：{season} → {target}，下一场 {first}"
                     + ("" if enabled else "（抓取未启用）"))
        log.info("  自动换季：%s %d → %d", label, season, target)
    if lines:
        _notify_admins("🔄 赛季已自动更新\n" + "\n".join(lines))
    return rolled


# ─── 任务 A：赛程更新 ────────────────────────────────────────────────────────
def task_a_update_fixtures() -> int:
    """拉所有启用联赛的完整赛季赛程，写入 fixtures。返回写入场次。

    不能只查未来 14 天：杯赛/欧战首次发布时可能把大量比赛挂在同一个占位日期，
    随后再改到数月之后。若新日期已移出查询窗口，本地就永远收不到该 fixture_id
    的更新，旧占位时间会持续污染 /fixtures 和盘口采样窗口。
    """
    log.info("【任务A】开始更新赛程")
    conn = db.get_conn()
    total = 0
    try:
        try:
            roll_seasons(conn)
        except Exception:
            log.exception("  自动换季检查失败，本轮按原赛季更新赛程")
        leagues = db.get_enabled_leagues(conn)
        for league_id, (name, season) in leagues.items():
            # 请求数仍是每个联赛 1 次；只扩大单次响应范围，确保日期被大幅调整的
            # 既有 fixture_id 也能再次进入 upsert，修正本地时间与队名。
            fixtures = api_client.fetch_fixtures(league_id, season)
            rows = parser.parse_fixtures_response(fixtures, league_id, name, season)
            n = db.upsert_fixtures(conn, rows)
            total += n
            if n:
                log.info("  %s: %d 场", name, n)
            time.sleep(config.REQUEST_THROTTLE_SEC)
        # 清理结束很久的旧比赛，防表膨胀。先按精简口径归档（假设回测要用这些历史），
        # 归档失败则本轮不清理——宁可库多涨一天，也不丢数据。
        try:
            arc_fix, arc_rows = db.archive_old(conn, config.CLEANUP_DAYS)
            if arc_fix or arc_rows:
                log.info("  归档旧盘口：%d 场 / %d 行 → odds_archive", arc_fix, arc_rows)
        except Exception as exc:
            log.warning("  归档旧盘口失败（%s），本轮跳过清理", exc)
        else:
            fix_n, odds_n = db.cleanup_old(conn, config.CLEANUP_DAYS)
            if fix_n or odds_n:
                log.info("  清理旧数据：删 %d 场 / %d 行快照", fix_n, odds_n)
        db.checkpoint_wal(conn)
    finally:
        conn.close()
    log.info("【任务A】完成，共 %d 场", total)
    return total


# ─── 共用：抓一批比赛的赔率 ──────────────────────────────────────────────────
def _fetch_odds_for(conn, fixtures: list[tuple], task: str = "B",
                    floor: int | None = None) -> int:
    """对给定 (fixture_id, commence_utc, home, away) 列表抓盘存库。返回新增行数。
    额度护栏：每场抓取前检查当日剩余额度，低于 floor 则提前中止本轮
    （不再无意义地撞 429），并给管理员推一条当日去重的 TG 告警。
    floor 默认取 config.ODDS_QUOTA_FLOOR；分级护栏让 B 先停、C/D 后停，
    优先保住临场高频抓取。task 仅用于日志/告警文案。
    """
    if floor is None:
        floor = config.ODDS_QUOTA_FLOOR
    snapshot = _iso(_utc_now())
    pool_ids = db.get_enabled_bookmaker_ids(conn)   # 动态庄家池
    total_rows = 0
    done = 0
    for fid, commence, home, away in fixtures:
        remaining = api_client.last_remaining()
        if remaining is not None and remaining < floor:
            log.warning("【任务%s】当日剩余额度 %d < 护栏 %d，本轮提前中止"
                        "（已抓 %d/%d 场）",
                        task, remaining, floor, done, len(fixtures))
            try:
                from . import tgbot
                tgbot.alert_admins(
                    f"⚠️ API 额度护栏触发：当日剩余 {remaining} < {floor}，"
                    f"赛前抓取(任务{task})本轮提前中止，已抓 {done}/{len(fixtures)} 场。"
                    f"高频临场/走地优先保留。",
                    dedup_key=f"odds_quota_floor_{task}")
            except Exception as e:  # 告警失败不能拖垮抓取
                log.warning("额度告警推送失败：%s", e)
            break
        resp = api_client.fetch_odds(fid)
        if resp:
            rows = parser.parse_odds_response(resp[0], snapshot, commence,
                                              pool_ids=pool_ids)
            n = db.insert_odds(conn, rows)
            total_rows += n
        done += 1
        time.sleep(config.REQUEST_THROTTLE_SEC)
    return total_rows


# ─── 任务 B：常规赔率 ────────────────────────────────────────────────────────
def task_b_regular_odds() -> int:
    """抓未来 N 天内全部关注比赛的当前赔率。"""
    log.info("【任务B】开始抓取常规赔率")
    conn = db.get_conn()
    try:
        now = _utc_now()
        start = _iso(now)
        end = _iso(now + timedelta(days=config.ODDS_DAYS_AHEAD))
        fixtures = db.get_fixtures_between(conn, start, end)
        log.info("  未来 %d 天共 %d 场待抓", config.ODDS_DAYS_AHEAD, len(fixtures))
        n = _fetch_odds_for(conn, fixtures, task="B")
        db.checkpoint_wal(conn)
    finally:
        conn.close()
    log.info("【任务B】完成，新增 %d 行快照", n)
    return n


# ─── 任务 C：临场高频 ────────────────────────────────────────────────────────
def task_c_near_kickoff() -> int:
    """仅抓开球前 NEAR_KICKOFF_HOURS 小时内的比赛。"""
    conn = db.get_conn()
    try:
        now = _utc_now()
        start = _iso(now)
        end = _iso(now + timedelta(hours=config.NEAR_KICKOFF_HOURS))
        fixtures = db.get_fixtures_between(conn, start, end)
        if not fixtures:
            log.debug("【任务C】当前无临场比赛")
            return 0
        log.info("【任务C】%d 场临场比赛", len(fixtures))
        n = _fetch_odds_for(conn, fixtures, task="C",
                            floor=config.ODDS_QUOTA_FLOOR_NEAR)
        db.checkpoint_wal(conn)
    finally:
        conn.close()
    if n:
        log.info("【任务C】完成，新增 %d 行快照", n)
    return n


# ─── 任务 D：临场冲刺（开球前 30min 加密）──────────────────────────────────
def task_d_sprint() -> int:
    """开球前 SPRINT_KICKOFF_MINUTES 分钟内的比赛，每 TASK_D_MINUTES 分钟抓一次，
    专采临场④→即时的知情资金窗口。"""
    conn = db.get_conn()
    try:
        now = _utc_now()
        start = _iso(now)
        end = _iso(now + timedelta(minutes=config.SPRINT_KICKOFF_MINUTES))
        fixtures = db.get_fixtures_between(conn, start, end)
        if not fixtures:
            log.debug("【任务D】当前无冲刺窗口比赛")
            return 0
        log.info("【任务D】%d 场冲刺窗口比赛", len(fixtures))
        n = _fetch_odds_for(conn, fixtures, task="D",
                            floor=config.ODDS_QUOTA_FLOOR_NEAR)
        db.checkpoint_wal(conn)
    finally:
        conn.close()
    if n:
        log.info("【任务D】完成，新增 %d 行快照", n)
    return n


# ─── 任务 E：走地(滚球)实时播报 ──────────────────────────────────────────────
def _cur_from(rows: list[dict]) -> dict:
    """把 parse_live_response 的行列表转成按 market 索引的 dict，供异动对比。"""
    cur = {}
    for r in rows:
        cur[r["market"]] = r
    return cur


def _prev_from(snapshot_rows: list[tuple]) -> dict:
    """把 db.get_latest_live_snapshot 的行(元组)转成按 market 索引的 dict。
    元组列序: (market, handicap, home_water, away_water, draw_odds, suspended,
               elapsed, home_goals, away_goals, status_short)
    """
    prev = {}
    for (market, hc, hw, aw, draw, susp, el, hg, ag, st) in snapshot_rows:
        prev[market] = {
            "market": market, "handicap": hc, "home_water": hw, "away_water": aw,
            "draw_odds": draw, "suspended": susp,
            "elapsed": el, "home_goals": hg, "away_goals": ag, "status_short": st,
        }
    return prev


def _detect_live_delta(prev: dict, cur: dict) -> list[str]:
    """对比上次与本次走地快照，返回显著异动描述列表(空=无异动，不推送)。
    触发条件(任一即推送)：
      - 进球(比分变化) —— 最重要的走地信号，必推
      - 主盘口线变化(大小球线 2.5→2.75、亚盘 -0.5→-0.75)
      - 主水位跳变 ≥ config.LIVE_WATER_DELTA
      - suspended 状态翻转(封盘/开盘)
    """
    deltas: list[str] = []
    if not prev:
        return deltas   # 首次抓取无对比基准，不推送(避免开局刷屏)

    # 比分变化(任一 market 的比分字段都行，取 cur 里第一条)
    any_cur = next(iter(cur.values()), None)
    any_prev = next(iter(prev.values()), None)
    if any_cur and any_prev:
        pc = (any_prev.get("home_goals"), any_prev.get("away_goals"))
        cc = (any_cur.get("home_goals"), any_cur.get("away_goals"))
        if None not in cc and None not in pc and cc != pc:
            deltas.append(f"⚽ 进球！比分 {pc[0]}-{pc[1]} → {cc[0]}-{cc[1]}")
        # 阶段切换：进入加时/加时中场/点球大战时必推（这些是赛果走向的关键节点，
        # 此前完全没标注——常规时间结束进加时、加时平进点球，用户最需要知道）。
        ps = (any_prev.get("status_short") or "")
        cs = (any_cur.get("status_short") or "")
        if ps != cs and cs in ("ET", "BT", "P"):
            phase = config.LIVE_PHASE_ZH.get(cs, cs)
            tip = {"ET": "常规时间战平/未分胜负，进入加时赛",
                   "BT": "加时上下半场之间",
                   "P": "加时仍未分胜负，进入点球大战"}.get(cs, "")
            deltas.append(f"⏱ 进入{phase}" + (f"（{tip}）" if tip else ""))

    market_zh = {"ah": "亚盘", "ou": "大小球", "h2h": "欧赔"}
    for mk in ("ah", "ou", "h2h"):
        p, c = prev.get(mk), cur.get(mk)
        if not p or not c:
            continue
        zh = market_zh[mk]
        # 盘口线变化(h2h 无线)
        if mk in ("ah", "ou") and p.get("handicap") != c.get("handicap"):
            deltas.append(f"📊 {zh}盘口线 {p.get('handicap')} → {c.get('handicap')}")
        # 主水位跳变
        for side, label in (("home_water", "主/大"), ("away_water", "客/小")):
            pv, cv = p.get(side), c.get(side)
            if pv and cv and abs(cv - pv) >= config.LIVE_WATER_DELTA:
                deltas.append(f"💧 {zh}{label}水位 {pv} → {cv}")
        # 封盘状态翻转
        ps, cs = bool(p.get("suspended")), bool(c.get("suspended"))
        if ps != cs:
            deltas.append(f"🔒 {zh}{'封盘' if cs else '重新开盘'}")
    return deltas


def _fmt_final_score(result: dict) -> str:
    """据 fixture 结果拼终场比分文本，正确反映加时/点球：
      - 常规/加时：用 goals(全场总比分，含加时)
      - 点球(PEN)：在总比分后补「(点球 X-Y)」，避免只显示 1-1 看不出谁赢
    """
    goals = (result or {}).get("goals", {}) or {}
    score = (result or {}).get("score", {}) or {}
    short = (result or {}).get("fixture", {}).get("status", {}).get("short", "")
    hg, ag = goals.get("home", "?"), goals.get("away", "?")
    txt = f"{hg}-{ag}"
    pen = score.get("penalty", {}) or {}
    if short == "PEN" and pen.get("home") is not None:
        txt += f"（点球 {pen.get('home')}-{pen.get('away')}）"
    elif short == "AET":
        txt += "（加时）"
    return txt


def _maybe_autounsub(conn, fid: int) -> None:
    """订阅的比赛不在进行中列表里 → 查 fixture 状态，已结束/异常终止则自动退订并通知。"""
    meta = db.get_fixture_meta(conn, fid)
    home = config.team_label(meta[6], meta[4]) if meta else "主队"
    away = config.team_label(meta[7], meta[5]) if meta else "客队"
    result = api_client.fetch_fixture_result(fid)
    short = (result or {}).get("fixture", {}).get("status", {}).get("short", "")
    if short in config.LIVE_STATUS_FINISHED:        # 正常结束（FT/AET/PEN）
        score = _fmt_final_score(result)
        chats = db.disable_live_sub_all(conn, fid)
        if chats:
            from . import tgbot
            for cid in chats:
                tgbot.send(cid, f"🏁 {home} vs {away} 已结束(终场 {score})，"
                                f"走地播报自动退订。", plain=True)
        log.info("【任务E】fixture %d 已结束(%s)，自动退订 %d 人", fid, short, len(chats))
    elif short in config.LIVE_STATUS_ABNORMAL_END:  # 中断/延期/取消等异常
        chats = db.disable_live_sub_all(conn, fid)
        if chats:
            from . import tgbot
            zh = {"SUSP": "中断", "INT": "中断", "PST": "延期", "CANC": "取消",
                  "ABD": "放弃", "AWD": "判负", "WO": "弃权"}.get(short, short)
            for cid in chats:
                tgbot.send(cid, f"⚠️ {home} vs {away} 已{zh}({short})，"
                                f"走地播报自动退订。", plain=True)
        log.info("【任务E】fixture %d 异常终止(%s)，自动退订 %d 人", fid, short, len(chats))


def task_e_live_broadcast() -> int:
    """每 LIVE_MINUTES 分钟：护栏检查 → Bulk 抓全部进行中比赛 → 按订阅 fid 过滤
    → 存库 → 检测异动 → 推送。返回处理的订阅场次数。"""
    conn = db.get_conn()
    try:
        subs = db.get_active_live_subs(conn)         # [(chat_id, fid), ...]
        if not subs:
            return 0                                  # 无人订阅，连请求都不发
        # ── 额度护栏 ──
        remaining = api_client.last_remaining()
        if remaining is not None and remaining < config.LIVE_QUOTA_FLOOR:
            log.warning("【任务E】当日剩余额度 %d < 护栏 %d，暂停走地抓取",
                        remaining, config.LIVE_QUOTA_FLOOR)
            return 0
        # ── Bulk 抓取：一次拿全部进行中比赛 ──
        all_live = api_client.fetch_live_odds()
        live_by_fid = {e["fixture"]["id"]: e for e in all_live
                       if e.get("fixture", {}).get("id")}
        subbed_fids = {fid for _, fid in subs}
        snapshot = _iso(_utc_now())
        log.info("【任务E】%d 场订阅，进行中 %d 场", len(subbed_fids), len(all_live))
        for fid in subbed_fids:
            entry = live_by_fid.get(fid)
            if entry is None:
                _maybe_autounsub(conn, fid)
                continue
            rows = parser.parse_live_response(entry, snapshot)
            if not rows:
                continue
            prev = _prev_from(db.get_latest_live_snapshot(
                conn, fid, config.LIVE_ANCHOR_BM))
            db.insert_live_odds(conn, rows)
            deltas = _detect_live_delta(prev, _cur_from(rows))
            if deltas:
                from . import tgbot
                for chat_id, sfid in subs:
                    if sfid == fid:
                        tgbot.push_live_update(chat_id, fid, entry, rows, deltas)
        db.checkpoint_wal(conn)
        return len(subbed_fids)
    finally:
        conn.close()


# ─── 注册到调度器 ────────────────────────────────────────────────────────────
def build_scheduler(blocking: bool = True):
    """构建并返回调度器（未启动）。
    blocking=True → BlockingScheduler（仅跑调度，无 bot）
    blocking=False → BackgroundScheduler（与 TG bot 主循环共存）
    """
    if blocking:
        from apscheduler.schedulers.blocking import BlockingScheduler
        sched = BlockingScheduler(timezone="Asia/Shanghai")
    else:
        from apscheduler.schedulers.background import BackgroundScheduler
        sched = BackgroundScheduler(timezone="Asia/Shanghai")
    sched.add_job(task_a_update_fixtures, "cron",
                  hour=config.TASK_A_HOURS, minute=config.TASK_A_MINUTE,
                  id="task_a", misfire_grace_time=3600)
    sched.add_job(task_b_regular_odds, "interval",
                  hours=config.TASK_B_HOURS, id="task_b",
                  misfire_grace_time=600)
    sched.add_job(task_c_near_kickoff, "interval",
                  minutes=config.TASK_C_MINUTES, id="task_c",
                  misfire_grace_time=300)
    sched.add_job(task_d_sprint, "interval",
                  minutes=config.TASK_D_MINUTES, id="task_d",
                  misfire_grace_time=120)
    sched.add_job(task_e_live_broadcast, "interval",
                  minutes=config.LIVE_MINUTES, id="task_e",
                  misfire_grace_time=60)
    return sched

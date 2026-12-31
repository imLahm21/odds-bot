"""
Telegram bot —— 实时操控关注的联赛/庄家 + 查询数据

设计：
  - 裸 requests 做 long polling，无 asyncio，可与 apscheduler 后台线程共存
  - 安全：只响应 .env 白名单 TELEGRAM_ALLOWED_CHAT_IDS 里的 chat_id
  - 内联按钮：点击在 启用✅ / 停用⬜ 间切换，直接改数据库
  - 调度器每次抓取时读数据库的启用项，所以点完即时生效

命令：
  /start /help        帮助
  /leagues            联赛开关面板（内联按钮）
  /bookmakers         庄家开关面板（内联按钮）
  /add <关键词>|<id> <season>   搜索或按编号新增关注联赛
  /remove <id>        删除关注联赛
  /status             当前启用了哪些联赛/庄家
  /fixtures           过去 3 天 ~ 未来 3 天赛程
  /coverage <fixture_id>  某场数据采集进度（10 节点缺漏一览）
  /export <fixture_id>    导出某场全部盘口为 CSV
"""

import os
import re
import json
import time
import uuid
import logging
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from html import escape as _html_escape, unescape as _html_unescape

import requests
from dotenv import load_dotenv

from . import (config, db, api_client, analyzer, llm_client, multi_analyzer,
               ghost_publish, wechat_publish, lesson_archive, report_paths,
               full_model_ui, focus, confidence)

load_dotenv()
log = logging.getLogger("odds_bot.tgbot")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()

# 走地研判后台线程池：抓取循环(task_e)只管发盘口快报，LLM 研判丢这里异步跑，
# 研判完成再追发一条 💡 消息。这样 1min 一轮的抓取永远不被 LLM(最坏 30s)拖慢。
# daemon 线程，进程退出不阻塞；max_workers 限并发，避免研判堆积压垮网关。
# 2核12G 下取 4：走地要秒级响应，多订阅时少排队；仍留余量不冲爆 LLM 网关并发。
_live_brief_pool = ThreadPoolExecutor(max_workers=4,
                                      thread_name_prefix="live-brief")


# ─── 多用户并发：每个 chat 一个单线程执行器 ─────────────────────────────────
# 轮询主循环只负责拉 update、分发、推进 offset，绝不亲自跑命令——否则一个用户
# 的 /analyze（LLM 最坏 1~3 分钟）会把整条轮询线程占死，其它用户的命令全部被
# 串行阻塞（这正是“多用户同时用就卡死”的根因）。
#
# 设计：按 chat_id 分桶，每桶一个 max_workers=1 的执行器。
#   - 跨用户并行：不同 chat 的命令在各自线程同时跑。
#   - 同一用户串行保序：同一 chat 的命令排队执行，保护 _pending_custom 两步流程
#     （选侧重→发文字依赖顺序），也避免单人连点触发多个并发精算。
# 执行器随用随建并缓存；数量受白名单人数天然限制。LLM 是网络 I/O，等待时释放
# GIL，故即便 1C1G 也能多人并行而不抢单核 CPU。
_chat_pools: dict[int, ThreadPoolExecutor] = {}
_chat_pools_lock = threading.Lock()


def _submit_for_chat(chat_id: int, fn, *args) -> None:
    """把某 chat 的一个 update 处理任务提交到它专属的单线程执行器。"""
    with _chat_pools_lock:
        pool = _chat_pools.get(chat_id)
        if pool is None:
            pool = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=f"chat-{chat_id}")
            _chat_pools[chat_id] = pool

    def _run() -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("处理 chat=%s 的 update 出错", chat_id)

    pool.submit(_run)


# ─── 通用后台池：给「重但无需中断」的内联操作用（命令最高优先级的关键）──────────
# 命令/停止键走 per-chat 单线程执行器（秒回）。但若在那里直接跑耗时的内联 LLM/网络
# 活（/llm 连通性测试、教训归档的重档模型路由/编排、/publish 的 SEO+Ghost 发文、
# 群广播），会占死该 chat 的唯一工作线程——分析期间用户发的命令、点的停止键全排在
# 后面，这正是「推算时命令无响应」的根因之一。故把这些重内联活丢到本多线程池异步跑，
# per-chat 工作线程点完即回，命令与停止/新建始终即时响应，且能与正在跑的分析并行。
# daemon 线程随进程退出；max_workers 限并发，避免多人同时触发把网关/额度打满。
# 2核12G 下取 6：归档/发布/教训路由等重内联活不再互相排队。
_bg_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="bg")


def _submit_bg(fn, *args) -> None:
    """把一个重内联操作丢到通用后台池异步执行（不阻塞 per-chat 工作线程）。"""
    def _run() -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("后台任务出错: %s", getattr(fn, "__name__", fn))

    _bg_pool.submit(_run)


# ─── 精算/复盘：独立分析线程池 + 可中断任务注册表 ────────────────────────────
# 关键：/analyze、/review 是最耗时的操作（LLM 1~3 分钟，复盘两遍可达 6 分钟）。
# 若它们跑在 per-chat 执行器里，会占死该 chat 的唯一工作线程——同一用户在分析
# 期间发的任何命令（含「停止」按钮）都排在它后面，永远轮不到，停止键反被它卡死。
# 故把精算/复盘搬到这个独立池：per-chat 执行器只留给快命令 + 停止键，秒回；
# 停止键点击能立即处理并去中断正在跑的分析。max_workers 限总并发。
# 容量依据（服务器 2核12G）：分析线程 99% 时间阻塞在等 LLM 网络响应（期间释放 GIL），
# 本地只做流式解析，几乎不吃 CPU；规则库 system prompt 进程内缓存共享一份（_rules_cache），
# 每线程仅额外持累积报告与请求缓冲，约 0.5~1MB → 10 路并行也仅约 10MB，内存非瓶颈。
# 真正的天花板是【LLM 网关并发限流】——由 llm_client 按授权组的重档并发上限把关
# （config.LLM_GROUP_MAX_CONCURRENT），超出的请求在那里排队，这里只限任务总数。
_ANALYSIS_MAX_CONCURRENT = 10     # 全局同时在跑的分析上限（超出则排队）
_ANALYSIS_MAX_PER_CHAT = 6        # 单个 chat 同时在跑的精算上限（常见用法：27 分钟内 4~6 场）
# 错峰分两种，按该 chat 重档主模型所在的授权组决定：
#   CPA / OpenRouter 组（config.LLM_CACHE_WARMUP_GROUP_PREFIXES）：缓存预热——第一场立即发，
#     其余各场只等到「第一场发出后 config.LLM_CACHE_WARMUP_SECONDS 秒」一起发，吃第一场的前缀缓存。
#   其它组（IK，多 key 按分钟限流）：递增错峰——第 N 场延迟 (N-1)×间隔，把下行 token
#     错开到不同 TPM 计费窗口，配合 llm_client 的端点轮转。
# 封顶存在的意义：用户在开赛前 27 分钟才开始推算、开赛前必须下注，延迟不能无限累加。
_ANALYSIS_STAGGER_SECONDS = 30    # 递增错峰的每场间隔（秒）
_ANALYSIS_STAGGER_MAX = 120       # 递增错峰的单场延迟上限（秒），保护下注时间窗
_ANALYSIS_WARMUP_WINDOW = 240     # 一批的领头场发出后多久内算同一批（秒，约等于缓存存活期）
_analysis_pool = ThreadPoolExecutor(max_workers=_ANALYSIS_MAX_CONCURRENT,
                                    thread_name_prefix="analysis")

# 复盘不赶时效：全部进单线程队列一场一场跑，不占精算的并行名额；
# 有精算在跑或在排队时，下一场复盘先让路（已经开跑的那场不打断）。
_REVIEW_KINDS = frozenset({"复盘", "全模型复盘"})
# 提交时错峰只剩普通精算：全模型专家按各自实际端点限流，不再按普通面板的重档主模型
# 推断整组专家的预热分组；CPA GPT 的已验证模型改在发包层按实际发出时刻错峰（见 _stagger_delay）。
_STAGGER_KINDS = frozenset({"精算"})
_REVIEW_MAX_QUEUED_PER_CHAT = 20
_REVIEW_YIELD_POLL_SECONDS = 5
_review_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review")
# 全模型精算：全局同时推进 config.FULL_CONSULT_MAX_ACTIVE 场，其余在进分析池之前排队
# （等待中的全模型任务不占分析线程，也不占普通精算的模型名额）。
_FULL_CONSULT_KIND = "全模型精算"

# 进行中的分析任务：task_id -> 任务记录（字段见 _submit_analysis）。
# 按 task_id（非 chat_id）做键，故【同一 chat 可并行多个】分析；每个任务的
# 停止按钮带自己的 task_id（stopan:<task_id>），点哪个停哪个、互不影响。
# 停止键置位对应 Event，分析循环每收到一块流式数据就检查、置位则收尾退出。
# 任务身份 identity（chat、类型、场次、强度、规范化侧重、复盘子模式）只用于查重；
# task_id 每次执行唯一，不作查重键。
# state：queued（等线程池）/ waiting（全模型等名额）/ running / stopping（已请求停止、尚未退出）
#        / delivering（已进入不可撤销的正式交付）。
_analysis_tasks: dict[str, dict] = {}
_analysis_lock = threading.Lock()
# 全模型精算等待队列：按（已知开球时间升序，到达序号）补位；由 _analysis_lock 保护
_full_waiting: list[str] = []
_task_seq = [0]
# 缓存预热（旧路径，非发包层错峰的组/模型）：授权组 -> 本批领头场发出的 monotonic 时刻
_warmup_leader_at: dict[str, float] = {}

# 清空内联键盘的常量（收尾时移除「停止」按钮）
_NO_KB = {"inline_keyboard": []}

_TASK_STATE_ZH = {"queued": "排队中", "waiting": "等待全模型名额", "running": "运行中",
                  "stopping": "停止中", "delivering": "正在送达"}


@dataclass(frozen=True)
class SubmitResult:
    """_submit_analysis 的结果。status：accepted（新建）/ duplicate（同参任务已在排队或运行）
    / full（名额已满）/ failed（提交线程池失败）。accepted 与 duplicate 带 task_id。
    禁止按真假值判断（会把重复误当成功新建），一律按 status 判断。"""
    status: str
    task_id: str | None = None
    state: str = ""

    def __bool__(self) -> bool:
        raise TypeError("SubmitResult 须按 .status 判断（accepted/duplicate/full/failed）")


def _normalize_focus(text: str) -> str:
    """侧重规范化（查重用）：复用 focus.parse 与 focus.encode 的固定模式顺序，自由文字原样保留。"""
    parsed = focus.parse(text or "")
    return focus.encode(parsed.modes, parsed.text)


def _task_identity(chat_id: int, kind: str, params: dict) -> tuple:
    """任务身份：同 chat、同类型、同场次（串关为有序三腿）、同强度、同规范化侧重、同复盘子模式。"""
    return (chat_id, kind, params.get("fid"), tuple(params.get("fids") or ()),
            params.get("effort") or "",
            _normalize_focus(params.get("extra_instruction") or ""),
            params.get("sub_mode") or "")


def _submit_reply(result: SubmitResult, accepted: str, kind: str = "") -> str:
    """提交结果对应的用户提示：满额与重复分开说明。"""
    if result.status == "accepted":
        return accepted
    if result.status == "duplicate":
        state = _TASK_STATE_ZH.get(result.state, result.state or "进行中")
        return f"该场相同任务已在排队或运行（{state}），未重复提交。"
    if result.status == "full":
        limit = (_REVIEW_MAX_QUEUED_PER_CHAT if kind in _REVIEW_KINDS
                 else _ANALYSIS_MAX_PER_CHAT)
        return f"并行分析已达上限（{limit}），请先停止一个或等待"
    return "提交失败，请稍后重试"


def _analysis_count_for_chat(chat_id: int, review: bool = False) -> int:
    """该 chat 当前登记中（排队、等名额、运行、停止中、送达中）的任务数（调用方须持 _analysis_lock）。
    review=True 只数复盘，否则只数非复盘——两类名额互不占用。"""
    return sum(1 for t in _analysis_tasks.values()
               if t["chat_id"] == chat_id
               and (t["kind"] in _REVIEW_KINDS) == review)


def _find_duplicate(identity: tuple) -> tuple[str, dict] | None:
    """同身份且未在停止中的已登记任务（调用方须持 _analysis_lock）。
    已请求停止的任务不挡重新提交（它仍占名额，直到真正退出）。"""
    for tid, t in _analysis_tasks.items():
        if t["identity"] == identity and t["state"] != "stopping":
            return tid, t
    return None


def _full_active_count_locked() -> int:
    """正在推进（非等待）的全模型精算场数（调用方须持 _analysis_lock）。"""
    return sum(1 for t in _analysis_tasks.values()
               if t["kind"] == _FULL_CONSULT_KIND and t["state"] != "waiting")


def _full_admit_locked() -> list[str]:
    """全模型名额空出时按（已知开球时间升序、未知排后，再按到达序号）补入等待任务，
    返回需要提交分析池的 task_id（调用方须持 _analysis_lock，并在锁外提交）。"""
    limit = max(1, int(config.FULL_CONSULT_MAX_ACTIVE))
    _full_waiting.sort(key=lambda tid: _analysis_tasks[tid]["order"]
                       if tid in _analysis_tasks else (float("inf"), 0))
    admitted = []
    while _full_waiting and _full_active_count_locked() < limit:
        tid = _full_waiting.pop(0)
        rec = _analysis_tasks.get(tid)
        if rec is None or rec["cancel"].is_set():
            continue
        rec["state"] = "queued"
        admitted.append(tid)
    return admitted


def _release_task(task_id: str, rec: dict | None = None) -> None:
    """按 task_id 清理登记；rec 给定时只删同一条记录（不误删重开的任务）。
    全模型精算退出后补入下一场等待任务。"""
    with _analysis_lock:
        cur = _analysis_tasks.get(task_id)
        if cur is None or (rec is not None and cur is not rec):
            return
        _analysis_tasks.pop(task_id, None)
        if task_id in _full_waiting:
            _full_waiting.remove(task_id)
        admitted = _full_admit_locked() if cur["kind"] == _FULL_CONSULT_KIND else []
    for tid in admitted:
        _start_task(tid)


def _start_task(task_id: str) -> None:
    """把已登记任务提交到它的线程池（锁外调用）。受理消息发出前不提交（由受理方补提），
    同一任务只提交一次；提交失败按 task_id 清理并告知用户。"""
    with _analysis_lock:
        rec = _analysis_tasks.get(task_id)
        if rec is None or not rec["ready"] or rec["dispatched"]:
            return
        rec["dispatched"] = True
        pool, runner = rec["pool"], rec["runner"]
    try:
        future = pool.submit(runner)
    except Exception:  # noqa: BLE001 — 线程池已关闭等
        log.exception("提交分析任务失败 task=%s kind=%s", task_id, rec["kind"])
        _release_task(task_id, rec)
        _notify_task(rec, f"❌ {rec['kind']}提交失败，请稍后重试。")
        return
    with _analysis_lock:
        if _analysis_tasks.get(task_id) is rec:
            rec["future"] = future


def _analysis_cancel(task_id: str, chat_id: int | None = None) -> str | None:
    """请求中断指定 task_id 的分析任务，返回任务类型；无此任务（或不属于该 chat）返回 None。
    - 等全模型名额 / 尚未开跑的排队任务：直接撤销并移除登记，不会发出任何模型请求；
    - 已开跑：置位 cancel 并标为停止中，退出后才释放登记（仍占名额，避免重复补发）；
    - 已进入正式送达：不再停止（返回类型但不置位）。
    Future.cancel() 可能同步执行完成回调，故在锁外调用。"""
    future = None
    with _analysis_lock:
        t = _analysis_tasks.get(task_id)
        if not t or (chat_id is not None and t["chat_id"] != chat_id):
            return None
        kind = t["kind"]
        if t["state"] == "delivering":
            return kind
        t["cancel"].set()
        if t["state"] == "waiting":
            if task_id in _full_waiting:
                _full_waiting.remove(task_id)
            _analysis_tasks.pop(task_id, None)
            return kind
        if t["state"] == "queued":
            future = t.get("future")
        t["state"] = "stopping"
    if future is not None and future.cancel():
        _release_task(task_id, t)
    return kind


def _task_state(task_id: str, chat_id: int | None = None) -> str | None:
    with _analysis_lock:
        t = _analysis_tasks.get(task_id)
        if not t or (chat_id is not None and t["chat_id"] != chat_id):
            return None
        return t["state"]


def _task_msg_id(task_id: str) -> int | None:
    """受理时发出的那条带停止键的消息号；运行函数复用它显示进度。"""
    if not task_id:
        return None
    with _analysis_lock:
        t = _analysis_tasks.get(task_id)
        return t["message_id"] if t else None


def _task_begin_delivery(task_id: str, cancel: "threading.Event | None") -> bool:
    """进入不可撤销的正式交付阶段（定稿已完成、即将归档与发送）。
    已请求停止则返回 False，调用方按停止收尾、不归档不发送；否则标为送达中，之后停止键不再生效。"""
    if cancel is not None and cancel.is_set():
        return False
    if not task_id:
        return True
    with _analysis_lock:
        t = _analysis_tasks.get(task_id)
        if t is None:
            return not (cancel is not None and cancel.is_set())
        if t["cancel"].is_set():
            return False
        t["state"] = "delivering"
    return True


def _task_mark(task_id: str, event: str, **fields) -> None:
    """任务时序日志（单调时钟，相对受理时刻）。只记标识、状态与计数，不记提示词与正文。"""
    if not task_id:
        return
    with _analysis_lock:
        t = _analysis_tasks.get(task_id)
        base = t["submitted"] if t else None
    offset = "-" if base is None else f"{time.monotonic() - base:.1f}s"
    extra = " ".join(f"{k}={v}" for k, v in fields.items() if v not in (None, ""))
    log.info("分析任务时序 task=%s event=%s t=%s%s", task_id, event, offset,
             f" {extra}" if extra else "")


def _notify_task(rec: dict, text: str) -> None:
    """把一句收尾说明写到该任务的受理消息上（无消息则新发），并移除停止键。"""
    if rec.get("message_id"):
        edit_text(rec["chat_id"], rec["message_id"], text, _NO_KB)
    else:
        send(rec["chat_id"], text)


def _stop_keyboard(task_id: str, kind: str) -> dict:
    return {"inline_keyboard": [[
        {"text": f"🛑 停止{kind}", "callback_data": f"stopan:{task_id}"}]]}


def _stopping_keyboard(task_id: str) -> dict:
    return {"inline_keyboard": [[
        {"text": "⏳ 已请求停止，正在收尾…", "callback_data": f"stopan:{task_id}"}]]}


def _heavy_route_group(chat_id: int) -> str:
    """该 chat 重档主模型所在的首个授权组（决定错峰方式）；取不到返回空串。"""
    try:
        model = llm_client.get_tier_model("heavy", visitor=not _is_admin(chat_id))
        groups = config.llm_route_groups_for_model(model)
        return groups[0] if groups else ""
    except Exception:
        log.exception("取重档授权组失败，按递增错峰处理")
        return ""


def _uses_network_warmup(chat_id: int) -> bool:
    """该 chat 的普通精算是否改由发包层按「领头场实际发出时刻」错峰（CPA GPT 已验证模型）。
    是则提交时不再等待，避免两层叠加；实际是否带键、是否等待仍由发包时的真实端点决定。"""
    try:
        model = llm_client.get_tier_model("heavy", visitor=not _is_admin(chat_id))
    except Exception:
        log.exception("取重档模型失败，按旧错峰处理")
        return False
    return any(config.llm_prompt_cache_key_enabled(model, group)
               for group in config.llm_route_groups_for_model(model)[:1])


def _stagger_delay(group: str, kind: str, running: int, *,
                   network_warmup: bool = False) -> float:
    """本场发起前要等的秒数（调用方须持 _analysis_lock；group 须在锁外取好）。
    只对普通精算错峰；发包层已接管的目标路径返回 0。"""
    if kind not in _STAGGER_KINDS or network_warmup:
        return 0
    if config.llm_group_uses_cache_warmup(group):
        warmup = config.LLM_CACHE_WARMUP_SECONDS
        if warmup <= 0:
            return 0
        now = time.monotonic()
        leader_at = _warmup_leader_at.get(group)
        if leader_at is None or now - leader_at > _ANALYSIS_WARMUP_WINDOW:
            _warmup_leader_at[group] = now      # 本场是这一批的领头场，立即发
            return 0
        return max(0.0, leader_at + warmup - now)
    return min(running * _ANALYSIS_STAGGER_SECONDS, _ANALYSIS_STAGGER_MAX)


def _other_analysis_active(exclude: str = "") -> bool:
    """是否有非复盘的分析任务在跑或在排队（复盘据此让路）。"""
    with _analysis_lock:
        return any(t["kind"] not in _REVIEW_KINDS
                   for tid, t in _analysis_tasks.items() if tid != exclude)


def _kickoff_order(fid) -> float | None:
    """全模型补位排序用的开球时间（UTC 时间戳）；无确定开球时间返回 None（排在已知之后）。"""
    if fid is None:
        return None
    try:
        from datetime import datetime
        conn = db.get_conn()
        try:
            row = db.get_fixture_meta(conn, int(fid))
        finally:
            conn.close()
        raw = row[8] if row else None
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp() if raw else None
    except Exception:  # noqa: BLE001 — 排序信息缺失不影响受理
        return None


def _task_intro(kind: str, params: dict, *, note: str, delay: float, group: str,
                reviews_ahead: int, busy: bool, waiting_ahead: int) -> str:
    """受理消息：带场次、强度、侧重与排队说明（停止键随消息一起发出）。"""
    fids = params.get("fids")
    if fids:
        target = " / ".join(f"fixture {f}" for f in fids)
    elif params.get("fid") is not None:
        target = f"fixture {params['fid']}"
    else:
        target = ""
    lines = [f"⏳ 已受理{kind}" + (f"：{target}" if target else "")]
    effort_label = config.LLM_EFFORT_LABELS.get(params.get("effort") or "", "")
    if effort_label:
        lines.append(f"推理强度：{effort_label}")
    if note:
        lines.append(note)
    if waiting_ahead:
        lines.append(f"全模型精算同时最多推进 {config.FULL_CONSULT_MAX_ACTIVE} 场，"
                     f"本场排在第 {waiting_ahead} 位，轮到后自动开始。")
    if kind in _REVIEW_KINDS and (reviews_ahead or busy):
        ahead = f"前面还有 {reviews_ahead} 场复盘" if reviews_ahead else "有精算在跑"
        lines.append(f"复盘已排队：{ahead}。复盘一场一场做，精算优先。")
    elif delay >= 1:
        why = ("等第一场写入缓存后一起发，省输入额度"
               if config.llm_group_uses_cache_warmup(group)
               else "错峰发起，避免多场同时打满单个 key 的限流")
        lines.append(f"本场约 {delay:.0f}s 后开始（{why}）")
    lines.append("准备数据与排队期间可随时停止。")
    return "\n".join(lines)


def _submit_analysis(chat_id: int, kind: str, fn, *, note: str = "",
                     **params) -> SubmitResult:
    """把一个分析任务提交到后台池并登记到中断注册表。

    params 为明确的业务参数（fid / fids / effort / extra_instruction / sub_mode），
    以关键字传给 fn(chat_id, **params, task_id=..., cancel=...)，后台不按位置猜参数。
    在同一次 _analysis_lock 临界区内按「查重复 → 查上限 → 登记」执行；锁内不发 TG、
    不查库、不调模型。重复返回已有任务（不再提交、不计费、不发第二条进度）。
    受理后立即发一条带场次与 stopan:<task_id> 的消息：等线程池、准备数据、缓存预热、
    模型排队期间都可停止，运行函数复用这条消息显示进度。

    精算类：进并行分析池，按 _stagger_delay 错峰（cancel.wait 实现，停止立即生效）。
    复盘类：进单线程复盘队列，一场一场跑；轮到时若有精算在跑/排队则先让路。
    全模型精算：已有 FULL_CONSULT_MAX_ACTIVE 场在推进时，在进分析池之前排队。
    """
    is_review = kind in _REVIEW_KINDS
    identity = _task_identity(chat_id, kind, params)
    # 锁外取数：错峰分组要查运行时模型（可能读库）；全模型补位顺序要读开球时间
    group = _heavy_route_group(chat_id) if kind in _STAGGER_KINDS else ""
    network_warmup = kind in _STAGGER_KINDS and _uses_network_warmup(chat_id)
    kickoff = _kickoff_order(params.get("fid")) if kind == _FULL_CONSULT_KIND else None
    task_id = uuid.uuid4().hex[:10]
    cancel = threading.Event()

    def _run() -> None:
        with _analysis_lock:
            rec = _analysis_tasks.get(task_id)
            if rec is None:                     # 已在排队期被撤销
                return
            if rec["state"] == "queued":
                rec["state"] = "running"
        try:
            _task_mark(task_id, "started")
            if rec["delay"] > 0 and cancel.wait(rec["delay"]):
                log.info("分析任务在错峰等待期被停止 chat=%s kind=%s", chat_id, kind)
                _notify_task(rec, f"🛑 已停止{kind}（尚未发出模型请求）。")
                return
            if is_review:
                while _other_analysis_active(exclude=task_id):
                    if cancel.wait(_REVIEW_YIELD_POLL_SECONDS):
                        break
            if cancel.is_set():
                log.info("分析任务在排队期被停止 chat=%s kind=%s", chat_id, kind)
                _notify_task(rec, f"🛑 已停止{kind}（尚未发出模型请求）。")
                return
            fn(chat_id, **params, task_id=task_id, cancel=cancel)
        except Exception:
            log.exception("分析任务出错 chat=%s kind=%s task=%s", chat_id, kind, task_id)
            _notify_task(rec, f"❌ {kind}异常中止（详见日志），本次未产出报告。")
        finally:
            _task_mark(task_id, "finished")
            _release_task(task_id, rec)

    waiting_ahead = 0
    with _analysis_lock:
        dup = _find_duplicate(identity)
        if dup is not None:
            return SubmitResult("duplicate", dup[0], dup[1]["state"])
        running = _analysis_count_for_chat(chat_id, review=is_review)
        limit = _REVIEW_MAX_QUEUED_PER_CHAT if is_review else _ANALYSIS_MAX_PER_CHAT
        if running >= limit:
            return SubmitResult("full")
        reviews_ahead = sum(1 for t in _analysis_tasks.values()
                            if t["kind"] in _REVIEW_KINDS)
        delay = _stagger_delay(group, kind, running, network_warmup=network_warmup)
        _task_seq[0] += 1
        rec = {"chat_id": chat_id, "kind": kind, "cancel": cancel, "identity": identity,
               "state": "queued", "future": None, "message_id": None,
               "submitted": time.monotonic(), "fid": params.get("fid"), "delay": delay,
               "order": (kickoff if kickoff is not None else float("inf"), _task_seq[0]),
               "pool": _review_pool if is_review else _analysis_pool, "runner": _run,
               "ready": False, "dispatched": False}
        if kind == _FULL_CONSULT_KIND and (
                _full_waiting
                or _full_active_count_locked() >= max(1, int(config.FULL_CONSULT_MAX_ACTIVE))):
            rec["state"] = "waiting"
            _full_waiting.append(task_id)
            waiting_ahead = len(_full_waiting)
        _analysis_tasks[task_id] = rec
    busy = is_review and _other_analysis_active(exclude=task_id)
    msg_id = send(chat_id, _task_intro(
        kind, params, note=note, delay=delay, group=group, reviews_ahead=reviews_ahead,
        busy=busy, waiting_ahead=waiting_ahead), _stop_keyboard(task_id, kind))
    with _analysis_lock:
        rec["message_id"] = msg_id
        rec["ready"] = True
        waiting = rec["state"] == "waiting"
    _task_mark(task_id, "submitted", kind=kind, fixture=params.get("fid"),
               delay=f"{delay:.0f}s" if delay else "", waiting=waiting_ahead or "")
    if not waiting:          # 含受理消息发出期间已被补位转为 queued 的全模型任务
        _start_task(task_id)
    with _analysis_lock:
        state = rec["state"]
    return SubmitResult("accepted", task_id, state)


def _parse_ids(raw: str) -> set[int]:
    return {int(x) for x in raw.replace(" ", "").split(",")
            if x.lstrip("-").isdigit()}


# 两级权限：
#   ADMIN  —— 管理员，全部命令（含改联赛/庄家配置）。即 TELEGRAM_ADMIN_CHAT_IDS。
#   ALLOWED —— 能用 bot 的全体（管理员 + 访客）。访客只能查询/精算/复盘，
#             不能改配置。为向后兼容：管理员自动并入 ALLOWED，老配置不写
#             ADMIN 时退化为「ALLOWED 全员皆管理员」（与旧行为一致）。
ADMIN_CHAT_IDS = _parse_ids(os.getenv("TELEGRAM_ADMIN_CHAT_IDS", ""))
ALLOWED_CHAT_IDS = _parse_ids(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "")) \
    | ADMIN_CHAT_IDS

# 仅管理员可用的配置类命令（访客调用会被拒绝）
_ADMIN_ONLY_CMDS = {"leagues", "bookmakers", "add", "remove", "publish", "llm",
                    "lesson", "wxpublish", "progress"}

API_BASE = f"{config.TELEGRAM_API}/bot{TOKEN}"

# 自定义侧重面板：(chat_id, panel_id) -> {"fid", "effort", "modes": set[str], "message_id", "created"}
# 每个面板一个独立短 ID，按钮回调 fo:<panel_id>:t:<mode>（切换）/ fo:<panel_id>:x（补充文字）
# / fo:<panel_id>:go（开始）都带它；回调核对所属 chat 与面板消息号，绝不取该 chat 最新面板。
# 开始或转入补充文字后清除；旧格式（fo:t:/fo:x/fo:go）与过期面板一律提示重新打开。
_pending_focus: dict[tuple[int, str], dict] = {}

# 等待用户回复文字的分析请求：chat_id -> {req_id: {"kind", "fid", "effort", "modes",
#   "message_id", "created"}}。kind：custom（普通自定义补充文字）/ multi（全模型精算侧重）
#   / multi_review（全模型复盘侧重）。message_id 是 force_reply 提示消息号：用户回复时先按
#   reply_to_message 找到具体请求；无引用且只有一个等待项时保留直发体验；有多个时提示回复
#   对应消息（不猜、不提交、不丢状态）；引用未知消息时不回落到别场。消费、取消、过期都清理。
_pending_texts: dict[int, dict[str, dict]] = {}
_PENDING_TTL_SECONDS = 6 * 3600
_PENDING_TEXT_KINDS = {"custom": "自定义精算", "multi": "全模型精算", "multi_review": "全模型复盘"}

# 等待管理员回复「LLM 参数新值」的会话状态：chat_id -> 参数 key（LLM_SETTING_SPECS 键）。
# 点 /llm 面板某参数按钮(ls:<key>)后置位，下一条纯数字文本被当作新值消费、校验范围后写库。
_pending_llm_set: dict[int, str] = {}

# 等待用户回复「场次号」的会话状态：chat_id -> 命令名（如 "review"/"analyze"）。
# 用户点菜单/直接发不带参数的命令后置位（force_reply 追问），下一条纯数字回复
# 被拼成 "<cmd> <fid>" 重新走命令分发后清除。免去手打命令+空格+号。
_pending_fixarg: dict[int, str] = {}
# 接受 force_reply 追问场次号的命令白名单（都吃单个 fixture_id 参数）
_FIXARG_CMDS = {"review", "analyze", "coverage", "export", "live", "unlive"}

# ─── /publish 发布到 Ghost 博客的会话状态（仅管理员）──────────────────────────
# 浏览态：chat_id -> {"date": 日期, "dir": 实际目录, "files": [文件名列表]}。
# /publish 选日期后置位，
# 供 pf:<idx> 把短索引映射回文件名（避免长文件名塞进 callback_data 64 字节）。
_publish_browse: dict[int, dict] = {}
# 待发布态：token -> {"path", "is_review", "title"}。选定报告后生成短 token，
# 后续 gt:/gv: 回调据 token 取回（避免路径塞进 callback_data）。
_publish_pending: dict[str, dict] = {}
# 等待管理员输入自定义标题：chat_id -> token。点「✍️ 自定义标题」后置位，
# 下一条文本被当作标题消费后清除。
_pending_pub_title: dict[int, str] = {}
_publish_lock = threading.Lock()

# ─── /wxpublish 存微信公众号草稿的会话状态（仅管理员）─────────────────────────
# 复用 /publish 的选日期→选报告流程，但回调前缀独立（wd:/wf:）避免与 Ghost 冲突。
# 浏览态：chat_id -> {"date", "dir", "files"}；wf:<idx> 映射回文件名后直接存草稿。
_wxpublish_browse: dict[int, dict] = {}

# ─── /review 复盘后「可选归档为实战教训」的会话状态（仅管理员）──────────────────
# 待归档态：token -> 承载「三写一改」向导的多步上下文，避免整篇报告塞进 callback_data：
#   {"report", "meta",              # 第0步装载
#    "route",                       # 第1步 route_lesson 结果
#    "slug", "is_new", "letter",    # 选定主题后
#    "plan", "changeset"}           # 第2步 compose 后
# 向导：ls:<token>:go 触发第1步(路由)→ la:<token>:<slug> 选主题+产方案预览
#      → lc:<token>:go 确认原子落盘 / lc:<token>:no 取消。
_lesson_pending: dict[str, dict] = {}
_lesson_lock = threading.Lock()
# /lesson 独立命令的浏览态：chat_id -> {"date", "dir", "files"}。选日期(ld:)后置位，
# lf:<idx> 把短索引映射回复盘报告文件名（避免长文件名塞进 callback_data）。
_lesson_browse: dict[int, dict] = {}

# 访客每日 /analyze 计数：持久化在 odds.db 的 analyze_usage 表（重启不清零，
# 跨北京日期自然分行）。管理员不计数、不受限。
def _today_cst() -> str:
    """北京时间的日期字符串（跨天判定用，与抓取时区一致）。"""
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def _analyze_quota_left(chat_id: int) -> int:
    """返回该 chat 今日 /analyze 剩余次数。管理员或未设限时返回一个大数（视为无限）。"""
    limit = config.VISITOR_ANALYZE_DAILY_LIMIT
    if _is_admin(chat_id) or limit <= 0:
        return 1 << 30
    conn = db.get_conn()
    try:
        used = db.get_analyze_used(conn, chat_id, _today_cst())
    finally:
        conn.close()
    return max(0, limit - used)


def _reserve_quota(chat_id: int, *, analyze: int = 0,
                   parlay: int = 0) -> tuple[bool, dict[str, int]]:
    """访客额度原子占用（管理员免扣；某项上限 ≤0 时只跳过该项）。
    普通精算 analyze=1；串关 analyze=PARLAY_LEGS、parlay=1，两桶要么都扣要么都不扣。
    预览里的剩余次数只作提示，实际能否执行以这里的占用结果为准。
    额度库读写失败按「不足」处理（不放行未计费的访客请求）。
    返回 (是否成功, 剩余量)；剩余量为空 dict 表示不受限。"""
    if _is_admin(chat_id):
        return True, {}
    try:
        conn = db.get_conn()
        try:
            return db.reserve_usage(
                conn, chat_id, _today_cst(),
                analyze_need=analyze, analyze_limit=config.VISITOR_ANALYZE_DAILY_LIMIT,
                parlay_need=parlay, parlay_limit=config.VISITOR_PARLAY_DAILY_LIMIT)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        log.warning("访客额度占用失败（%s），本次不执行", type(exc).__name__)
        return False, {"error": 1}


# ─── Telegram HTTP 封装 ──────────────────────────────────────────────────────
def _post(method: str, payload: dict) -> dict | None:
    try:
        r = requests.post(f"{API_BASE}/{method}", json=payload, timeout=60)
        data = r.json()
        # Telegram 业务错误（HTTP 200 但 ok=false，如 HTML 解析失败 400）以前被
        # 静默吞掉，导致“归档了但消息没发出”。这里记日志便于排查。
        if isinstance(data, dict) and not data.get("ok", True):
            log.warning("Telegram %s 失败: %s", method,
                        data.get("description", data))
        return data
    except requests.exceptions.RequestException as e:
        log.warning("Telegram %s 失败: %s", method, e)
        return None


def send(chat_id: int, text: str, reply_markup: dict | None = None,
         plain: bool = False) -> int | None:
    """发消息，返回新消息的 message_id（失败返回 None）。
    plain=True 时不带 parse_mode（纯文本），适合含 <>&| 的 LLM 报告，
    避免被当 HTML 解析导致 400 整条发送失败。
    """
    payload = {"chat_id": chat_id, "text": text}
    if not plain:
        payload["parse_mode"] = "HTML"
    if reply_markup:
        payload["reply_markup"] = reply_markup
    resp = _post("sendMessage", payload)
    try:
        return resp["result"]["message_id"]
    except (TypeError, KeyError):
        return None


def edit_markup(chat_id: int, message_id: int, reply_markup: dict) -> None:
    _post("editMessageReplyMarkup", {
        "chat_id": chat_id, "message_id": message_id,
        "reply_markup": reply_markup})


def edit_text(chat_id: int, message_id: int, text: str,
              reply_markup: dict | None = None) -> bool:
    """编辑已发消息的文字（用于原地更新进度）。
    reply_markup 给定时一并替换内联键盘（用于多步流程的原地推进）。
    返回是否提交成功（供进度消息判断「上次成功提交的内容」）。"""
    payload = {
        "chat_id": chat_id, "message_id": message_id,
        "text": text, "parse_mode": "HTML"}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    resp = _post("editMessageText", payload)
    return bool(isinstance(resp, dict) and resp.get("ok"))


def answer_callback(callback_id: str, text: str = "") -> None:
    _post("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


class _Progress:
    """一个任务的进度消息：优先复用受理时发出的那条带停止键的消息（无则新发），
    保存上次成功提交的可见文字与键盘，内容和键盘都没变就跳过编辑。
    任务已请求停止时，带停止键的键盘换成「已请求停止」，真正退出后由调用方写「已停止」。"""

    def __init__(self, chat_id: int, task_id: str, text: str, keyboard: dict | None,
                 cancel: "threading.Event | None" = None) -> None:
        self.chat_id = chat_id
        self.task_id = task_id
        self.cancel = cancel
        self._last: tuple | None = None
        self.msg_id = _task_msg_id(task_id)
        if self.msg_id:
            self.update(text, keyboard)
        else:
            self.msg_id = send(chat_id, text, keyboard)
            if self.msg_id:
                self._last = self._key(text, self._keyboard(keyboard))

    def __bool__(self) -> bool:
        return bool(self.msg_id)

    @staticmethod
    def _key(text: str, keyboard: dict | None) -> tuple:
        return text, (json.dumps(keyboard, ensure_ascii=False, sort_keys=True)
                      if keyboard is not None else None)

    def _keyboard(self, keyboard: dict | None) -> dict | None:
        if (keyboard and self.task_id and self.cancel is not None and self.cancel.is_set()
                and "stopan:" in json.dumps(keyboard)):
            return _stopping_keyboard(self.task_id)
        return keyboard

    def update(self, text: str, keyboard: dict | None = None) -> None:
        keyboard = self._keyboard(keyboard)
        key = self._key(text, keyboard)
        if not self.msg_id or key == self._last:
            return
        if edit_text(self.chat_id, self.msg_id, text, keyboard):
            self._last = key


_delivery_locks: dict[int, threading.Lock] = {}
_delivery_locks_guard = threading.Lock()


@contextmanager
def _delivery(chat_id: int):
    """同一 chat 以「整份报告」为单位串行发送（完成提示、审计提醒、全部正文分段、附注、
    归档回执），保证不同任务的报告分段不交错；不同 chat 互不阻塞。
    只包发送：模型请求、归档写入、停止回调都不持此锁；_send_long 内部不再取锁。"""
    with _delivery_locks_guard:
        lock = _delivery_locks.setdefault(chat_id, threading.Lock())
    with lock:
        yield


# ─── 管理员告警（额度等运维信号）────────────────────────────────────────────
# 记录"已告警的日期"做去重，避免一天内反复推送同一类告警刷屏。
# key = 告警类别字符串, value = 已告警的北京日期（YYYY-MM-DD）
_alerted_on: dict[str, str] = {}


def alert_admins(text: str, dedup_key: str | None = None) -> None:
    """给所有管理员推一条运维告警。
    dedup_key 给定时，同一 key 当日只推一次（跨北京日期自然重置）。
    无管理员配置时退化为推给全体 ALLOWED，避免告警彻底没人收到。
    """
    if dedup_key is not None:
        today = _today_cst()
        if _alerted_on.get(dedup_key) == today:
            return
        _alerted_on[dedup_key] = today
    targets = ADMIN_CHAT_IDS or ALLOWED_CHAT_IDS
    for cid in targets:
        send(cid, text, plain=True)


def clear_alert_dedup(dedup_key: str) -> None:
    """清掉某告警去重键，使同类告警当日可再次推送（如手动重置端点后）。"""
    _alerted_on.pop(dedup_key, None)


def send_document(chat_id: int, filename: str, content: bytes,
                  caption: str = "", mime_type: str = "text/csv") -> None:
    """以文件形式发送（multipart 上传）。content 为文件字节。"""
    try:
        requests.post(
            f"{API_BASE}/sendDocument",
            data={"chat_id": chat_id, "caption": caption},
            files={"document": (filename, content, mime_type)},
            timeout=60)
    except requests.exceptions.RequestException as e:
        log.warning("sendDocument 失败: %s", e)


def setup_commands() -> None:
    """注册命令菜单（setMyCommands）：用户在输入框打 / 会弹出命令列表，
    左下角菜单按钮也会展示这些命令。启动时调一次即可，Telegram 端持久保存。
    command 必须是全小写、不含 /；description 是右侧灰字说明。
    """
    commands = [
        {"command": "help", "description": "查看全部命令用法"},
        {"command": "fixtures", "description": "过去3天~未来3天赛程（含 fixture_id）"},
        {"command": "coverage", "description": "看某场数据采集进度（10节点缺漏）"},
        {"command": "analyze", "description": "对某场跑 SOP 精算预测"},
        {"command": "parlay", "description": "3串1串关分析（Beta，实验中）：/parlay id1 id2 id3"},
        {"command": "review", "description": "对已结束的比赛做盘口复盘"},
        {"command": "export", "description": "导出某场全部盘口为 CSV"},
        {"command": "live", "description": "订阅某场走地实时播报：/live fixture_id"},
        {"command": "unlive", "description": "退订某场走地播报：/unlive fixture_id"},
        {"command": "lives", "description": "查看我当前订阅的走地比赛"},
        {"command": "leagues", "description": "联赛抓取开关面板"},
        {"command": "bookmakers", "description": "庄家抓取开关面板"},
        {"command": "status", "description": "当前启用了哪些联赛/庄家"},
        {"command": "add", "description": "加联赛：/add 关键词 搜了点 或 /add id season"},
        {"command": "remove", "description": "删除关注联赛"},
        {"command": "publish", "description": "把历史归档报告发布到 Ghost 博客（管理员）"},
        {"command": "wxpublish", "description": "把报告改写成合规基本面文章存微信公众号草稿（管理员）"},
        {"command": "lesson", "description": "把历史复盘归档为实战教训（管理员）"},
        {"command": "llm", "description": "LLM 端点测试/故障转移/熔断参数面板（管理员）"},
        {"command": "progress", "description": "盘路假设·模型置信度·正式选项可靠性 收集进度（Beta，管理员）"},
    ]
    resp = _post("setMyCommands", {"commands": commands})
    if resp and resp.get("ok"):
        log.info("命令菜单已注册（%d 条）", len(commands))
    else:
        log.warning("命令菜单注册失败: %s", resp)


def _authorized(chat_id: int) -> bool:
    """白名单校验：未配置白名单时拒绝所有（防误开放）。"""
    if not ALLOWED_CHAT_IDS:
        log.warning("未配置 TELEGRAM_ALLOWED_CHAT_IDS，拒绝 chat_id=%s", chat_id)
        return False
    return chat_id in ALLOWED_CHAT_IDS


def _is_admin(chat_id: int) -> bool:
    """管理员判定。未单独配 TELEGRAM_ADMIN_CHAT_IDS 时，退化为
    「ALLOWED 全员皆管理员」——与未引入访客概念前的旧行为一致，
    避免老部署升级后突然没人能改配置。"""
    if not ADMIN_CHAT_IDS:
        return chat_id in ALLOWED_CHAT_IDS
    return chat_id in ADMIN_CHAT_IDS


def _llm_audit(chat_id: int, action: str, tier: str, *,
               fid=None, effort: str = "", extra: str = "") -> None:
    """记录一次【用户触发】的 LLM 调用，供事后查用量/来源（落 daemon.log INFO，可 grep）。
    格式：LLM调用 who=<chat_id> role=管理员/访客 action=<动作> tier=<档> model=<实际模型> [fixture= effort=]
    action 例：analyze/review/fundamentals/parlay-leg/parlay-extract/live/lesson-route/lesson-compose。
    纯 log.info、不抛异常、不影响主流程；查询：grep "LLM调用" daemon.log。"""
    try:
        visitor = not _is_admin(chat_id)
        role = "访客" if visitor else "管理员"
        chain = llm_client.resolve_model_chain(tier, visitor=visitor)
        # 记整条链（主>回退）而非单个模型——故障转移后能对上账。
        chain_s = ">".join(chain) or "无可用模型"
        groups = "/".join(g for m in chain
                          for g in llm_client.route_groups_for_model(m)) or "未登记"
        parts = [f"LLM调用 who={chat_id}", f"role={role}", f"action={action}",
                 f"tier={tier}", f"model_chain={chain_s}",
                 f"route_groups={groups}"]
        if fid is not None:
            parts.append(f"fixture={fid}")
        if effort:
            parts.append(f"effort={effort}")
        if extra:
            parts.append(extra)
        log.info(" ".join(parts))
    except Exception:
        log.exception("LLM 审计日志记录失败（忽略，不影响调用）")


# ─── 内联键盘构建 ────────────────────────────────────────────────────────────
LEAGUES_PER_PAGE = 10          # /leagues 每页联赛数（5 行 × 2）


def _leagues_keyboard(page: int = 0) -> dict:
    """联赛开关面板（分页）。每个联赛占一行：
      [✅/⬜ 中文名 英文名]（tl:<id>:<page> 翻转开关，停在本页）
      [📅 <season>]（sea:<id>:<page> 打开该联赛的赛季选择）
    底部一行翻页按钮 lp:<page>。"""
    conn = db.get_conn()
    try:
        rows = db.list_leagues(conn)
    finally:
        conn.close()
    total = len(rows)
    pages = max(1, (total + LEAGUES_PER_PAGE - 1) // LEAGUES_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * LEAGUES_PER_PAGE:(page + 1) * LEAGUES_PER_PAGE]

    buttons = []
    for lid, name, season, enabled in chunk:
        mark = "✅" if enabled else "⬜"
        label = config.league_label(lid, name)   # 带中文对照，与 /fixtures 一致
        # 每个联赛一行：左开关、右赛季。赛季按钮带当前值，点开进赛季选择面板。
        buttons.append([
            {"text": f"{mark} {label}", "callback_data": f"tl:{lid}:{page}"},
            {"text": f"📅 {season}", "callback_data": f"sea:{lid}:{page}"},
        ])

    # 翻页行：‹ 上一页 | 页码 | 下一页 ›（首/末页对应按钮换成占位）
    nav = []
    nav.append({"text": "‹ 上一页", "callback_data": f"lp:{page - 1}"}
               if page > 0 else {"text": " ", "callback_data": "lp:noop"})
    nav.append({"text": f"{page + 1}/{pages}", "callback_data": "lp:noop"})
    nav.append({"text": "下一页 ›", "callback_data": f"lp:{page + 1}"}
               if page < pages - 1 else {"text": " ", "callback_data": "lp:noop"})
    buttons.append(nav)
    return {"inline_keyboard": buttons}


def _season_keyboard(league_id: int, page: int, cur_season: int) -> dict:
    """某联赛的赛季选择面板。每个年份一个按钮（当前赛季标 ✅），
    回调 sey:<id>:<page>:<season> 选定后切库并回到 /leagues 第 page 页；
    末行「↩︎ 返回」回联赛面板不改赛季。"""
    row = []
    for yr in config.LEAGUE_SEASON_CHOICES:
        mark = "✅ " if yr == cur_season else ""
        row.append({"text": f"{mark}{yr}",
                    "callback_data": f"sey:{league_id}:{page}:{yr}"})
    # 每行放 3 个年份，避免一行过长
    grid = [row[i:i + 3] for i in range(0, len(row), 3)]
    grid.append([{"text": "↩︎ 返回联赛面板", "callback_data": f"lp:{page}"}])
    return {"inline_keyboard": grid}


def _search_leagues_keyboard(results: list[tuple]) -> dict:
    """/add 关键词搜索结果键盘。results=[(league_id, 显示名, season)]，
    每个按钮 callback=ag:<id>:<season>，点击即添加并启用。"""
    buttons = []
    for lid, label, season in results:
        buttons.append([{"text": label,
                         "callback_data": f"ag:{lid}:{season}"}])
    return {"inline_keyboard": buttons}


def _bookmakers_keyboard() -> dict:
    conn = db.get_conn()
    try:
        rows = db.list_bookmakers(conn)
    finally:
        conn.close()
    buttons, line = [], []
    for bid, name, enabled in rows:
        mark = "✅" if enabled else "⬜"
        line.append({"text": f"{mark} {name}",
                     "callback_data": f"tb:{bid}"})
        if len(line) >= config.TG_BOOKMAKERS_PER_ROW:
            buttons.append(line)
            line = []
    if line:
        buttons.append(line)
    return {"inline_keyboard": buttons}


# ─── 命令处理 ────────────────────────────────────────────────────────────────
# 访客可见命令（查询 + 精算/复盘）
_HELP_VISITOR = (
    "<b>赔率轮询 bot</b>\n"
    "👋 你已通过授权，直接在这个私聊里发命令即可使用（无需在群里 @ 我）。\n\n"
    "/fixtures — 过去 3 天 ~ 未来 3 天赛程（✅已开赛可复盘 / 🔵未来可精算）\n"
    "/coverage &lt;fixture_id&gt; — 看某场数据采集进度（10 节点抓了几个、缺哪些）\n"
    "/export &lt;fixture_id&gt; — 导出某场全部盘口为 CSV 文件\n"
    "/live &lt;fixture_id&gt; — 订阅走地实时播报（进行中有异动自动推送）\n"
    "/unlive &lt;fixture_id&gt; — 退订走地播报；/lives — 看我的订阅\n"
    "/analyze &lt;fixture_id&gt; — 先看基本面+盘口走势，再按钮选预设/自定义侧重跑SOP预测\n"
    "/parlay &lt;id1&gt; &lt;id2&gt; &lt;id3&gt; — 3串1串关分析（Beta）：现场跑3场精算再串；"
    "实验功能、判定仅供参考，后续完善\n"
    "/review &lt;fixture_id&gt; — 对已结束的比赛做盘口复盘（盘口走势+实际比分）\n"
    "/status — 当前启用项\n"
)
# 管理员附加的配置类命令
_HELP_ADMIN_EXTRA = (
    "\n<b>管理员命令</b>\n"
    "/leagues — 联赛开关面板（分页，点 ✅/⬜ 切换，‹ › 翻页）\n"
    "/bookmakers — 庄家开关面板\n"
    "/add &lt;关键词&gt; — 搜联赛点按钮加（如 /add 瑞典）；或 /add &lt;id&gt; &lt;season&gt;\n"
    "/remove &lt;id&gt; — 删联赛\n"
    "/publish — 把 report/ 历史归档报告发布到 Ghost 博客（选日期→选报告→标题→可见性）\n"
    "/wxpublish — 把报告改写成合规基本面文章（纯基本面+结尾猜测，不涉博彩）存微信公众号草稿"
    "（选日期→选报告，自动生成+合规提示+存草稿，人工后台确认后发）\n"
    "/lesson — 把 report/ 历史复盘（_review）蒸馏归档为实战教训（选日期→选报告）\n"
    "/llm — LLM 端点连通性测试 + 故障转移/熔断参数面板（测试延迟、改重试/超时/熔断阈值）\n"
    "/progress — 盘路假设、模型置信度（A）、正式选项可靠性（B）的收集进度（Beta）；"
    "可再点按钮看盘路假设明细\n"
)
HELP = _HELP_VISITOR + _HELP_ADMIN_EXTRA   # 兼容旧引用：完整版


def _help_for(chat_id: int) -> str:
    """按身份返回帮助：管理员看全部，访客只看查询/分析命令。"""
    return HELP if _is_admin(chat_id) else _HELP_VISITOR


def _cmd_status(chat_id: int) -> None:
    conn = db.get_conn()
    try:
        leagues = [config.league_label(lid, n)
                   for lid, n, _, e in db.list_leagues(conn) if e]
        bms = [n for _, n, e in db.list_bookmakers(conn) if e]
    finally:
        conn.close()
    v2 = config.DECISION_V2_MODE
    v2_line = ("关闭" if v2 == "off" else
               (v2 if config.decision_v2_mode() == v2 else
                f"{v2}（未生效：需 TYPESAFE_DECISION_MODE=active，当前 {config.TYPESAFE_DECISION_MODE}）"))
    send(chat_id,
         f"<b>启用联赛（{len(leagues)}）</b>\n" + "、".join(leagues) +
         f"\n\n<b>启用庄家（{len(bms)}）</b>\n" + "、".join(bms) +
         f"\n\n<b>投注决策分层</b>：{v2_line}")


def _cmd_add(chat_id: int, args: list[str]) -> None:
    """三种用法：
      /add                      → 提示用法
      /add <关键词>             → 调 API 搜全球联赛，列按钮点选添加（推荐，不用记编号）
      /add <id> <season> [名称] → 已知编号时直接添加（旧用法保留）
    """
    if not args:
        send(chat_id, "用法：\n"
                      "① <b>/add 关键词</b> — 搜联赛点按钮添加（不用记编号）\n"
                      "　 例：/add 足协杯　/add 瑞典　/add China　/add FA Cup\n"
                      "　 （中文常用名会自动转英文搜；API 搜索本身只认英文）\n"
                      "② <b>/add &lt;id&gt; &lt;season&gt; [名称]</b> — 已知编号直接加\n"
                      "　 例：/add 207 2026 瑞超\n\n"
                      "（常用联赛也可直接 /leagues 翻页点开，无需 /add）")
        return

    # 旧用法：纯数字 id + season
    if args[0].isdigit() and len(args) >= 2 and args[1].isdigit():
        lid, season = int(args[0]), int(args[1])
        name = " ".join(args[2:]) if len(args) > 2 else None
        if not name:
            data = api_client.api_get("/leagues", {"id": lid})
            resp = (data or {}).get("response", [])
            name = resp[0]["league"]["name"] if resp else f"League {lid}"
        conn = db.get_conn()
        try:
            db.add_league(conn, lid, name, season)
        finally:
            conn.close()
        send(chat_id, f"已添加并启用：<b>{name}</b> (id={lid}, season={season})\n"
                      f"下次抓取生效。")
        return

    # 关键词搜索：/add 瑞典 / /add sweden / /add 足协杯
    raw_kw = " ".join(args)
    # API search 只认英文：先查中文别名映射；命中则用英文词搜，并告知实际搜的词
    mapped = config.LEAGUE_SEARCH_ALIASES.get(raw_kw.strip())
    keyword = mapped or raw_kw
    note = f"（中文「{raw_kw}」→ 按英文「{keyword}」搜）\n" if mapped else ""
    send(chat_id, f"🔍 {note}正在搜索联赛「{keyword}」…")
    data = api_client.api_get("/leagues", {"search": keyword})
    resp = (data or {}).get("response", []) if data else []
    if not resp:
        has_cjk = any('一' <= c <= '鿿' for c in raw_kw)
        tip = ("\n⚠️ API 搜索只认<b>英文</b>，中文词常搜不到。"
               "试试国家英文名（China / Sweden / Japan）或联赛英文名（FA Cup）。"
               if has_cjk else
               "换个关键词试试（如 China / Sweden / FA Cup）。")
        send(chat_id, f"没搜到「{raw_kw}」。{tip}\n"
                      "若已知数字编号：/add &lt;id&gt; &lt;season&gt;")
        return

    # 整理结果：每项取 league_id、国家+名称、当前赛季（current=true，没有则取最大年份）
    results = []
    for item in resp[:24]:                      # 上限 24 个，避免按钮过多
        lg = item.get("league", {})
        country = item.get("country", {}).get("name", "")
        lid = lg.get("id")
        lname = lg.get("name", "")
        seasons = item.get("seasons", []) or []
        cur = next((s for s in seasons if s.get("current")), None)
        season = (cur or (seasons[-1] if seasons else {})).get("year")
        if lid and season:
            label = f"{lname}" + (f"（{country}）" if country else "")
            results.append((lid, label[:60], season))
    if not results:
        send(chat_id, f"搜到「{keyword}」但无可用赛季信息，请用 /add &lt;id&gt; &lt;season&gt; 手动添加。")
        return

    send(chat_id, f"搜到 {len(results)} 个联赛，点击即添加并启用：",
         _search_leagues_keyboard(results))


def _cmd_remove(chat_id: int, args: list[str]) -> None:
    if not args or not args[0].lstrip("-").isdigit():
        send(chat_id, "用法：/remove &lt;league_id&gt;")
        return
    lid = int(args[0])
    conn = db.get_conn()
    try:
        ok = db.remove_league(conn, lid)
    finally:
        conn.close()
    send(chat_id, f"已删除联赛 id={lid}" if ok else f"未找到 id={lid}")


# /fixtures 实时校正状态时，单次最多重查多少场（护栏：防一次点按打爆 API 额度）
_REFRESH_CAP = 15


def _refresh_stale_statuses(fixtures, now, aggressive: bool = False) -> dict:
    """自动模式轻量状态校正：对「开球时间已过、但库里状态仍是 NS/TBD/空」的可疑场，
    实时按 id 查一次真实状态并写回库。返回 {fixture_id: 最新status}，供本次渲染即时用。

    根因：赛程状态由任务A一天两次(2/14点)刷新，两次之间开球并结束的比赛，库里
    status 滞留旧值(常为 NS)，被 has_kicked 规则判为「未踢」→ 错留在未来精算档。
    这里只修 status（不改开球时间——时间校正靠手动🔄重拉赛程）。
    aggressive 参数保留以兼容签名，当前仅按 NS/TBD/空 筛。上限 _REFRESH_CAP 场护栏。"""
    from datetime import datetime
    finished = config.LIVE_STATUS_FINISHED
    suspects = []
    for f in fixtures:
        commence, status = f[1], (f[6] or "").strip()
        try:
            passed = datetime.fromisoformat(
                commence.replace("Z", "+00:00")) <= now
        except (ValueError, AttributeError):
            passed = False
        if not passed:
            continue
        if status in finished:
            continue                       # 已是终局，无需再查
        if status in ("NS", "TBD", ""):
            suspects.append(f[0])
    if not suspects:
        return {}
    suspects = suspects[:_REFRESH_CAP]
    fresh = {}
    conn = db.get_conn()
    try:
        for fid in suspects:
            try:
                result = api_client.fetch_fixture_result(fid)
            except Exception:
                log.exception("刷新 fixture %d 状态失败", fid)
                continue
            short = (result or {}).get("fixture", {}).get(
                "status", {}).get("short", "")
            if short:
                db.update_fixture_status(conn, fid, short)
                fresh[fid] = short
    finally:
        conn.close()
    if fresh:
        log.info("【/fixtures】实时校正 %d 场状态：%s", len(fresh), fresh)
    return fresh


def _render_fixtures(view: str = "future", page: int = 0, refresh: bool = False):
    """生成 /fixtures 的文本 + 内联键盘。view='future' 看未来可精算的比赛，
    view='past' 看已开赛可复盘的比赛。已开赛降序、未来升序，超过 PAGE 分页。
    refresh=True（点🔄刷新）重拉全部启用联赛赛程，权威覆盖开球时间+状态。返回 (text, keyboard)。"""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    # 手动🔄：即时重跑一次任务A（按启用联赛重抓赛程），把 commence_utc 与 status
    # 一并刷成 API 最新值——这是唯一能修正「开球时间被占位/后改」的路径（状态级
    # 校正修不了时间）。是刻意的重操作，仅手动触发，自动渲染不走这里。
    if refresh:
        try:
            from . import scheduler
            n = scheduler.task_a_update_fixtures()
            log.info("【/fixtures】手动刷新重拉赛程，upsert %s 场", n)
        except Exception:
            log.exception("手动刷新重拉赛程失败")
    # 过去 3 天 ~ 未来 3 天：过去的可 /review 复盘，未来的可 /analyze 精算
    start = (now - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (now + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = db.get_conn()
    try:
        # 直接查，多带一列 league_name（不动 db.get_fixtures_between 的 4 列结构，
        # 那个被调度器解包复用）
        # 只显示当前启用(enabled=1)联赛的比赛：停用/删除联赛后，库里存量 fixtures
        # 仍在，不加此过滤会把已停用联赛(如拉脱超)的旧赛程也列出来。
        fixtures = conn.execute(
            "SELECT fixture_id, commence_utc, home_team, away_team, league_name, "
            "league_id, status, home_team_id, away_team_id "
            "FROM fixtures WHERE commence_utc BETWEEN ? AND ? "
            "AND league_id IN (SELECT league_id FROM watched_leagues WHERE enabled=1) "
            "ORDER BY commence_utc", (start, end)).fetchall()
    finally:
        conn.close()

    # 自动模式（refresh=False）：只对已过开球却仍标 NS 的可疑场做轻量状态校正
    # （不重拉赛程，省额度）。手动🔄 上面已重拉全部赛程、status 已是最新，跳过此步。
    if not refresh:
        fresh = _refresh_stale_statuses(fixtures, now, aggressive=False)
        if fresh:
            # 用最新状态覆盖本次查询结果的 status 列（元组不可变，重建行）
            fixtures = [(f if f[0] not in fresh
                         else (f[0], f[1], f[2], f[3], f[4], f[5], fresh[f[0]],
                               f[7], f[8]))
                        for f in fixtures]

    tz_cst = timezone(timedelta(hours=8))

    def to_cst(iso_str):
        try:
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            return dt.astimezone(tz_cst).strftime("%m-%d %H:%M")
        except (ValueError, AttributeError):
            return iso_str.replace("T", " ")[:16]

    def kicked_off(iso_str):
        try:
            return datetime.fromisoformat(iso_str.replace("Z", "+00:00")) <= now
        except (ValueError, AttributeError):
            return False

    # 是否「真正开踢过」——决定归 已开赛(可复盘) 还是 未来(可精算)。
    # 只按开球时间会误判：推迟(PST)/取消(CANC)的比赛开球时间已过却没真踢，
    # 应留在「未来(可精算)」而非「已开赛」。故优先看比赛状态，状态缺失才退回时间判。
    _KICKED = config.LIVE_STATUS_IN_PROGRESS | config.LIVE_STATUS_FINISHED
    _NOT_KICKED = config.LIVE_STATUS_ABNORMAL_END | {"NS", "TBD"}

    def has_kicked(iso_str, status):
        s = (status or "").strip()
        if s in _KICKED:
            return True
        if s in _NOT_KICKED:
            return False
        return kicked_off(iso_str)   # 状态未知：退回时间判据（旧行为，避免回归）

    past = [f for f in fixtures if has_kicked(f[1], f[6])]
    future = [f for f in fixtures if not has_kicked(f[1], f[6])]

    # 切换按钮：高亮当前视图，点另一个切过去（切视图回到第 0 页）。
    # 🔄刷新居中：带 r 标记回调，触发对可疑场次的更大范围实时校正（推迟补赛等）。
    toggle_row = [
        {"text": ("🔵 未来(可精算)" if view == "future" else "🔵 未来"),
         "callback_data": "fx:future:0"},
        {"text": "🔄 刷新", "callback_data": f"fx:{view}:{page}:r"},
        {"text": ("✅ 已开赛(可复盘)" if view == "past" else "✅ 已开赛"),
         "callback_data": "fx:past:0"},
    ]

    if not fixtures:
        return ("过去/未来 3 天暂无赛程（可能休赛期或赛程未拉取）",
                {"inline_keyboard": [toggle_row]})

    # 已开赛视图按开球时间降序：最新结束的在最前、落第 1 页（便于复盘刚结束的）。
    # 未来视图按开球时间升序：距现在最近的未来比赛在最前、落第 1 页（fixtures 查询本就升序）。
    if view == "past":
        all_rows = past[::-1]
        title = "已开赛（可 /review 复盘）"
    else:
        all_rows = future
        title = "未来（可 /analyze 精算）"

    # 不再硬性截断：超过 PAGE 场就分页
    PAGE = 20
    total = len(all_rows)
    pages = max(1, (total + PAGE - 1) // PAGE)
    page = max(0, min(page, pages - 1))
    rows = all_rows[page * PAGE:(page + 1) * PAGE]

    header = f"<b>{title}</b>　共 {total} 场"
    if pages > 1:
        header += f"（第 {page + 1}/{pages} 页）"

    lines = [header, "✅=已开赛可 /review 复盘　🔵=未来可 /analyze 精算",
             "👇 点下方按钮直接复盘/精算该场，无需输号"
             "（时间/状态不对？点 🔄 刷新重拉赛程）"]
    keyboard = [toggle_row]
    if not rows:
        lines.append("（本视图暂无比赛，点下方按钮切换）")

    def _short(s: str, n: int = 12) -> str:
        s = s or "?"
        return s if len(s) <= n else s[:n - 1] + "…"

    for fid, commence, home, away, league, league_id, status, home_id, away_id in rows:
        kicked = has_kicked(commence, status)
        mark = "✅" if kicked else "🔵"
        label = config.league_label(league_id, league)
        lg = f"（{label}）" if label else ""
        # 队名统一中文（中超/足协杯按 team_id 映射；非中国队回退英文）
        home = config.team_label(home_id, home)
        away = config.team_label(away_id, away)
        # 推迟/取消/中断：开球时间已过却没真踢，会留在未来档，标注让用户知道原因
        tag = {"PST": " ⚠️推迟", "CANC": " ⚠️取消", "SUSP": " ⚠️中断",
               "INT": " ⚠️中断", "ABD": " ⚠️放弃", "AWD": " ⚠️判负",
               "WO": " ⚠️弃权"}.get((status or "").strip(), "")
        lines.append(f"{mark} <code>{fid}</code> {to_cst(commence)}  "
                     f"{home} vs {away}{lg}{tag}")
        # 每场一行操作按钮：已开赛→复盘，未来→精算。带队名便于在按钮区分辨。
        vs = f"{_short(home)} vs {_short(away)}"
        if kicked:
            keyboard.append([{"text": f"🔬 复盘 {vs}",
                              "callback_data": f"fr:{fid}"}])
        else:
            keyboard.append([{"text": f"🎯 精算 {vs}",
                              "callback_data": f"fa:{fid}"}])

    if pages > 1:
        nav = []
        if page > 0:
            nav.append({"text": "⬅️ 上一页",
                        "callback_data": f"fx:{view}:{page - 1}"})
        if page < pages - 1:
            nav.append({"text": "下一页 ➡️",
                        "callback_data": f"fx:{view}:{page + 1}"})
        if nav:
            keyboard.append(nav)
    return "\n".join(lines), {"inline_keyboard": keyboard}


def _cmd_fixtures(chat_id: int) -> None:
    text, kb = _render_fixtures("future")
    send(chat_id, text, kb)


def _cmd_coverage(chat_id: int, args: list[str]) -> None:
    """查某场比赛的数据采集进度：10 节点哪些已抓/缺失、各节点快照数与庄家数、
    距开球时长。用于跑 SOP 前判断数据是否够用。"""
    from datetime import datetime, timezone, timedelta
    if not args or not args[0].isdigit():
        send(chat_id, "用法：/coverage &lt;fixture_id&gt;（看某场数据采集到哪了）")
        return
    fid = int(args[0])
    conn = db.get_conn()
    try:
        fx = conn.execute(
            "SELECT home_team, away_team, league_name, commence_utc, "
            "home_team_id, away_team_id "
            "FROM fixtures WHERE fixture_id=?", (fid,)).fetchone()
        # 各节点：快照次数、去重庄家数、最近一次抓取时间
        rows = conn.execute(
            "SELECT node_label, COUNT(DISTINCT snapshot_utc) AS snaps, "
            "COUNT(DISTINCT bookmaker_id) AS bms, MAX(snapshot_utc) AS last_snap "
            "FROM odds_history WHERE fixture_id=? GROUP BY node_label",
            (fid,)).fetchall()
    finally:
        conn.close()
    if not fx:
        send(chat_id, f"未找到 fixture {fid}（先 /fixtures 看可用 id）")
        return

    home = config.team_label(fx[4], fx[0])
    away = config.team_label(fx[5], fx[1])
    league, commence = fx[2], fx[3]
    now = datetime.now(timezone.utc)
    tz_cst = timezone(timedelta(hours=8))

    def to_cst(iso_str):
        if not iso_str:
            return ""
        try:
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            return dt.astimezone(tz_cst).strftime("%m-%d %H:%M")
        except (ValueError, AttributeError):
            return iso_str

    # 距开球时长（正=未开赛剩余，负=已开赛）
    kick_line = to_cst(commence)
    try:
        kt = datetime.fromisoformat(commence.replace("Z", "+00:00"))
        delta_h = (kt - now).total_seconds() / 3600
        if delta_h >= 0:
            till = f"距开球 {delta_h:.1f}h"
        else:
            till = f"已开赛 {-delta_h:.1f}h"
    except (ValueError, AttributeError):
        delta_h, till = None, "开球时间未知"

    by_node = {r[0]: (r[1], r[2], r[3]) for r in rows if r[0]}
    got = sum(1 for _, lbl in config.NODE_THRESHOLDS if lbl in by_node)
    total = len(config.NODE_THRESHOLDS)

    lines = [f"📡 <b>{home} vs {away}</b> 数据采集进度",
             f"{league}  开球 {kick_line}（{till}）",
             f"已采集 <b>{got}/{total}</b> 个节点：",
             "<pre>节点    状态  快照×庄家  最近抓取"]
    # 按 SOP 时间线顺序（初盘→即时）逐节点列出
    for thresh, lbl in config.NODE_THRESHOLDS:
        if lbl in by_node:
            snaps, bms, last_snap = by_node[lbl]
            lines.append(f"{lbl:<6} ✅    {snaps}×{bms:<6} {to_cst(last_snap)}")
        else:
            # 该节点是否「本该已过」：开球前 thresh 小时这个时点已到却没抓到
            missed = delta_h is not None and delta_h < thresh
            mark = "❌" if missed else "⬜"
            lines.append(f"{lbl:<6} {mark}")
    lines.append("</pre>")
    lines.append("✅=已抓　❌=该时点已过却缺数据　⬜=尚未到该节点")
    if got < total:
        lines.append("\n数据越全 SOP 定性越准；缺初盘段会影响开盘深浅判断。")
    send(chat_id, "\n".join(lines))


def _build_csv(fid: int):
    """查某场盘口快照，生成对齐旧 main.py 的 19 列 CSV 字符串。
    返回 (csv_str, meta)；无数据返回 (None, None)。meta 含 home/away/league/rows。

    ⚠️ 按 SOP「10 节点」去重：任务 C 每 15 分钟抓一次，同一节点会被重复采
    （曾见单场 3855 行 / 50 次快照），全量喂 LLM 会撑爆上下文窗（实测 prompt
    达 39 万 token → completion_tokens=0、finish_reason=stop 空内容）。故每个
    (节点 × 庄家 × market × 让球) 只取该节点最新一条，行数压到约 1/10，恰合 SOP 语义。
    """
    import csv
    import io
    from datetime import datetime, timezone, timedelta
    conn = db.get_conn()
    try:
        fx = conn.execute(
            "SELECT home_team, away_team, league_name, commence_utc, "
            "home_team_id, away_team_id, league_id, season FROM fixtures "
            "WHERE fixture_id=?", (fid,)).fetchone()
        rows = conn.execute(
            "SELECT snapshot_utc, node_label, bookmaker, market, "
            "home_odds, draw_odds, away_odds, kelly_home, kelly_draw, kelly_away, "
            "hc, home_water, away_water, kelly_h_water, kelly_a_water, "
            "source_updated_utc "
            "FROM ("
            f"  SELECT *, {db.ah_handicap_sql()} AS hc, ROW_NUMBER() OVER ("
            f"    PARTITION BY node_label, bookmaker_id, market, {db.ah_handicap_sql()} "
            "    ORDER BY snapshot_utc DESC) AS rn "
            "  FROM odds_history WHERE fixture_id=?"
            ") WHERE rn=1 "
            "ORDER BY snapshot_utc, bookmaker, market, hc", (fid,)).fetchall()
    finally:
        conn.close()
    if not rows:
        return None, None

    tz_cst = timezone(timedelta(hours=8))

    def to_cst(iso_str: str) -> str:
        if not iso_str:
            return ""
        try:
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            return dt.astimezone(tz_cst).strftime("%Y-%m-%d %H:%M")
        except (ValueError, AttributeError):
            return iso_str

    # 队名统一取中文（中超/足协杯改名，按 team_id 映射；非中国队回退英文）。
    # 在此源头替换，中文名即随 meta 流入 CSV → LLM prompt → 精算/复盘报告，全局一致。
    home = config.team_label(fx[4] if fx else None, fx[0] if fx else "")
    away = config.team_label(fx[5] if fx else None, fx[1] if fx else "")
    league = fx[2] if fx else ""
    kick_cst = to_cst(fx[3]) if fx else ""
    market_zh = {"h2h": "欧指", "ah": "亚盘", "ou": "大小球",
                 "ou_home": "主队大小球", "ou_away": "客队大小球",
                 "btts": "双进"}

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["快照时间(CST)", "联赛", "开球时间(CST)", "主队", "客队",
                "博彩公司", "盘口类型", "主胜赔率", "平局赔率", "客胜赔率",
                "凯利(主胜)", "凯利(平局)", "凯利(客胜)",
                "让球", "主队水位", "客队水位", "凯利(主)", "凯利(客)",
                "数据更新(CST)"])
    for (snap, node, bm, market, ho, do, ao, kh, kd, ka,
         hc, hw, aw, khw, kaw, src_upd) in rows:
        snap_cst = to_cst(snap)
        snap_label = f"{snap_cst}（{node}）" if node else snap_cst
        # 「数据更新」= 上游报价更新时间（API entry.update）；旧数据未采集该字段
        # 时留空并标注，绝不用抓取时间冒充上游时间（两者语义不同）。
        src_cst = to_cst(src_upd) if src_upd else "（上游未提供）"
        is_h2h = market == "h2h"
        w.writerow([
            snap_label, league, kick_cst, home, away, bm,
            market_zh.get(market, market),
            ho if is_h2h else "", do if is_h2h else "", ao if is_h2h else "",
            kh if is_h2h else "", kd if is_h2h else "", ka if is_h2h else "",
            "" if is_h2h else hc, "" if is_h2h else hw, "" if is_h2h else aw,
            "" if is_h2h else khw, "" if is_h2h else kaw,
            src_cst,
        ])
    meta = {"home": home, "away": away, "league": league,
            "kick_cst": kick_cst, "rows": len(rows)}
    if (config.DECISION_V2_MODE != "off" or config.CONFIDENCE_MODE != "off") and fx:
        # 新版定价输入 / 置信度研究记录：比赛 ID、联赛、赛季与开球 UTC（只补 meta，CSV 仍保持 19 列；
        # 是否计算新版定价仍只看 _pricing_kwargs 里的 config.decision_v2_mode()）
        meta.update({"fid": fid, "commence_utc": fx[3], "league_id": fx[6], "season": fx[7]})
    # 同节点时间一致性（审查第 7 项）：SQL 按 (节点,公司,市场,盘口) 各取最新行，
    # 并非为整个节点选共同快照。某公司/某条线较早停更时，其旧报价会与其他分组的
    # 新报价并列在同一节点里——若当成同一时刻的市场，会制造跨庄分歧/同步变盘的假象。
    # 实测 1077 个节点跨度均 ≤1h（整批轮询所致），故不改去重逻辑，只做度量与标注。
    spans: dict[str, list] = {}
    for r in rows:
        if r[1] and r[0]:
            spans.setdefault(r[1], []).append(r[0])
    stale = []
    for node, ts in spans.items():
        if len(ts) < 2:
            continue
        try:
            lo = min(datetime.fromisoformat(t.replace("Z", "+00:00")) for t in ts)
            hi = max(datetime.fromisoformat(t.replace("Z", "+00:00")) for t in ts)
        except (ValueError, AttributeError):
            continue
        mins = (hi - lo).total_seconds() / 60
        if mins > 60:
            stale.append(f"{node}（跨度 {mins:.0f} 分钟）")
    meta["node_span_warning"] = stale
    return buf.getvalue(), meta


def _cmd_export(chat_id: int, args: list[str]) -> None:
    """导出某场全部盘口快照为 CSV，对齐旧 main.py 格式（可直接喂精算 SOP）。"""
    if not args or not args[0].isdigit():
        send(chat_id, "用法：/export &lt;fixture_id&gt;（id 见 /fixtures）")
        return
    fid = int(args[0])
    csv_str, meta = _build_csv(fid)
    if not csv_str:
        send(chat_id, f"fixture {fid} 暂无盘口数据")
        return
    content = ("﻿" + csv_str).encode("utf-8")
    teams = f"{meta['home']}_vs_{meta['away']}".replace(" ", "_")
    caption = f"{meta['league']} {meta['home']} vs {meta['away']}\n共 {meta['rows']} 行快照"
    if meta.get("node_span_warning"):
        caption += ("\n⚠️ 同节点报价时间不同步："
                    + "、".join(meta["node_span_warning"])
                    + "\n（该节点内含较早停更的旧报价，勿据此判跨庄分歧/同步变盘）")
    send_document(chat_id, f"{teams}_stages.csv", content, caption)


# ─── 走地实时播报：订阅 / 退订 / 列表 / 推送 ─────────────────────────────────
_LIVE_MARKET_ZH = {"ah": "亚盘", "ou": "大小球", "h2h": "欧赔"}


def _cmd_live(chat_id: int, args: list[str]) -> None:
    """订阅某场走地实时播报。/live <fixture_id>"""
    if not args or not args[0].isdigit():
        send(chat_id, "用法：/live &lt;fixture_id&gt;（id 见 /fixtures）。"
                      "订阅后比赛进行中有显著异动会自动推送。")
        return
    fid = int(args[0])
    conn = db.get_conn()
    try:
        meta = db.get_fixture_meta(conn, fid)
        if not meta:
            send(chat_id, f"未找到 fixture {fid}，请先 /fixtures 查 id。")
            return
        # 限额校验（已订阅同一场不占新增名额）
        already = db.count_live_subs_for_chat(conn, chat_id)
        existing = {r[0] for r in db.list_live_subs_for_chat(conn, chat_id)}
        if fid not in existing and already >= config.LIVE_MAX_SUBS_PER_CHAT:
            send(chat_id, f"⚠️ 最多同时订阅 {config.LIVE_MAX_SUBS_PER_CHAT} 场走地，"
                          f"请先 /unlive 退订一些。")
            return
        home = config.team_label(meta[6], meta[4])
        away = config.team_label(meta[7], meta[5])
        db.add_live_sub(conn, chat_id, fid)
    finally:
        conn.close()
    send(chat_id, f"✅ 已订阅走地播报：{home} vs {away}\n"
                  f"比赛进行中每 {config.LIVE_MINUTES} 分钟检测一次，"
                  f"有进球/盘口线/水位/封盘异动才推送。结束自动退订。", plain=True)


def _cmd_unlive(chat_id: int, args: list[str]) -> None:
    """退订某场走地播报。/unlive <fixture_id>"""
    if not args or not args[0].isdigit():
        send(chat_id, "用法：/unlive &lt;fixture_id&gt;（看 /lives 查当前订阅）")
        return
    fid = int(args[0])
    conn = db.get_conn()
    try:
        ok = db.disable_live_sub(conn, chat_id, fid)
    finally:
        conn.close()
    send(chat_id, f"已退订 fixture {fid}。" if ok else f"你没有订阅 fixture {fid}。")


def _cmd_lives(chat_id: int) -> None:
    """列出本人当前订阅的走地比赛，每场带退订按钮。"""
    conn = db.get_conn()
    try:
        subs = db.list_live_subs_for_chat(conn, chat_id)
    finally:
        conn.close()
    if not subs:
        send(chat_id, "你当前没有订阅任何走地比赛。用 /live &lt;fixture_id&gt; 订阅。")
        return
    lines = ["你订阅的走地比赛（点按钮退订）："]
    buttons = []
    for (fid, home, away, league, commence) in subs:
        lg = f"（{league}）" if league else ""
        lines.append(f"<code>{fid}</code> {home or '?'} vs {away or '?'}{lg}")
        buttons.append([{"text": f"❌ 退订 {home or fid} vs {away or ''}".strip(),
                         "callback_data": f"ul:{fid}"}])
    send(chat_id, "\n".join(lines), {"inline_keyboard": buttons})


def _fmt_live_lines(rows: list[dict]) -> str:
    """把走地快照行格式化成简短盘口快报文本。"""
    out = []
    for r in rows:
        zh = _LIVE_MARKET_ZH.get(r["market"], r["market"])
        susp = "（封盘）" if r.get("suspended") else ""
        if r["market"] == "h2h":
            out.append(f"{zh}: 主 {r['home_water']} / 平 {r.get('draw_odds')} "
                       f"/ 客 {r['away_water']}{susp}")
        elif r["market"] == "ah":
            out.append(f"{zh}(让 {r['handicap']}): 主 {r['home_water']} "
                       f"/ 客 {r['away_water']}{susp}")
        else:  # ou
            out.append(f"{zh}({r['handicap']}): 大 {r['home_water']} "
                       f"/ 小 {r['away_water']}{susp}")
    return "\n".join(out)


def push_live_update(chat_id: int, fid: int, entry: dict,
                     rows: list[dict], deltas: list[str]) -> None:
    """走地异动推送：立即发【盘口快报】，LLM 一句话研判丢后台线程异步追发。
    供 scheduler.task_e_live_broadcast 后台调用。

    解耦要点：盘口快报(进球/水位/封盘)是确定性数据，必须秒级到达；LLM 研判最坏
    要 30s，绝不能卡住 1min 一轮的抓取循环。故本函数同步只做发快报，研判提交到
    _live_brief_pool 后立即返回；研判线程跑完再单独 send 一条 💡 消息。"""
    status = entry.get("fixture", {}).get("status", {})
    elapsed = status.get("elapsed")
    short = status.get("short") or ""
    teams = entry.get("teams", {})
    hg = teams.get("home", {}).get("goals")
    ag = teams.get("away", {}).get("goals")
    conn = db.get_conn()
    try:
        meta = db.get_fixture_meta(conn, fid)
    finally:
        conn.close()
    home = config.team_label(meta[6], meta[4]) if meta else "主队"
    away = config.team_label(meta[7], meta[5]) if meta else "客队"
    score = f"{hg}-{ag}"

    # 阶段标注：加时/点球阶段明确写出，不再只有「第 N′」（点球阶段 elapsed 常为空）
    phase = config.LIVE_PHASE_ZH.get(short, "")
    if short == "P":
        time_line = f"🥅 点球大战  比分 {score}"
    elif short in ("ET", "BT"):
        mins = f"第 {elapsed}′" if elapsed is not None else ""
        time_line = f"⏱ {phase} {mins}  比分 {score}".replace("  ", " ").strip()
    else:
        mins = f"第 {elapsed}′" if elapsed is not None else (phase or "进行中")
        time_line = f"{mins}  比分 {score}"

    live_lines = _fmt_live_lines(rows)
    parts = [f"🔴 走地 | {home} vs {away}",
             time_line, "",
             "异动："]
    parts += [f"  {d}" for d in deltas]
    parts.append("")
    parts.append(live_lines)
    # ① 盘口快报：立即发，不等 LLM
    send(chat_id, "\n".join(parts), plain=True)

    # ② LLM 研判：丢后台线程，跑完再追发 💡。绝不阻塞抓取循环。
    _live_brief_pool.submit(_async_live_brief, chat_id, fid,
                            live_lines, deltas, home, away, elapsed, score)


def _async_live_brief(chat_id: int, fid: int, live_lines: str,
                       deltas: list[str], home: str, away: str,
                       elapsed, score: str) -> None:
    """后台线程：跑走地 LLM 研判，成功则单独追发一条 💡 消息。
    失败/未配置/超时静默跳过——盘口快报已先行送达，不影响主信息。"""
    _llm_audit(chat_id, "live", "light", fid=fid)
    try:
        brief = analyzer.live_brief(live_lines, deltas, home, away,
                                    elapsed, score)
    except Exception as e:
        log.warning("走地研判失败 fixture %d: %s", fid, e)
        return
    if brief and not brief.startswith(("LLM", "未配置")):
        send(chat_id, f"💡 {home} vs {away} 第 {elapsed}′：{brief}", plain=True)


# 复盘主盘口取盘优先级：Pinnacle > Bet365（与凯利锚一致）
_DIGEST_BM_IDS = (4, 8)


def _odds_digest(fid: int) -> tuple[str, dict] | tuple[None, None]:
    """读库生成盘口走势预览（给人看的概览，非完整 CSV）。

    取 Pinnacle（缺则 Bet365）各节点的欧赔 + 主盘口亚盘水位，按节点时间线
    列成走势表。返回 (digest_text, meta)；无数据返回 (None, None)。
    """
    conn = db.get_conn()
    try:
        fx = conn.execute(
            "SELECT home_team, away_team, league_name, commence_utc, "
            "home_team_id, away_team_id FROM fixtures "
            "WHERE fixture_id=?", (fid,)).fetchone()
        rows = conn.execute(
            "SELECT snapshot_utc, node_label, bookmaker_id, market, "
            f"home_odds, draw_odds, away_odds, {db.ah_handicap_sql()}, home_water, away_water "
            "FROM odds_history WHERE fixture_id=? AND bookmaker_id IN (4,8) "
            "ORDER BY snapshot_utc", (fid,)).fetchall()
    finally:
        conn.close()
    if not rows:
        return None, None

    from datetime import datetime, timezone, timedelta
    tz_cst = timezone(timedelta(hours=8))

    def to_cst(iso_str):
        if not iso_str:
            return ""
        try:
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            return dt.astimezone(tz_cst).strftime("%Y-%m-%d %H:%M")
        except (ValueError, AttributeError):
            return iso_str

    home = config.team_label(fx[4] if fx else None, fx[0] if fx else "")
    away = config.team_label(fx[5] if fx else None, fx[1] if fx else "")
    league = fx[2] if fx else ""
    kick_cst = to_cst(fx[3]) if fx else ""

    # 按 (snapshot, node) 聚合：选优先级最高的庄家的欧赔 + 主盘口亚盘
    # 主盘口 = 该快照下 |让球| 最小的那条线（最接近平手的主流盘）
    snaps: dict[tuple, dict] = {}
    for (snap, node, bid, market, ho, do, ao, hc, hw, aw) in rows:
        key = (snap, node)
        slot = snaps.setdefault(key, {"h2h": None, "h2h_bid": None,
                                      "ah": None, "ah_bid": None})
        if market == "h2h" and ho:
            # Pinnacle(4) 优先于 Bet365(8)
            if slot["h2h_bid"] is None or bid < slot["h2h_bid"]:
                slot["h2h"] = (ho, do, ao)
                slot["h2h_bid"] = bid
        elif market == "ah" and hc is not None and hw and aw:
            better_bm = slot["ah_bid"] is None or bid < slot["ah_bid"]
            closer = (slot["ah"] is not None
                      and abs(hc) < abs(slot["ah"][0]))
            if better_bm or (bid == slot["ah_bid"] and closer):
                if better_bm:
                    slot["ah"] = (hc, hw, aw)
                    slot["ah_bid"] = bid
                elif closer:
                    slot["ah"] = (hc, hw, aw)

    header = f"📊 <b>{home} vs {away}</b>\n{league}  开球 {kick_cst}"
    table = ["节点     欧赔H/D/A         让球  主水/客水"]
    n_nodes = 0
    for (snap, node) in sorted(snaps.keys()):
        slot = snaps[(snap, node)]
        if not slot["h2h"] and not slot["ah"]:
            continue
        n_nodes += 1
        label = (node or to_cst(snap)[-5:]).ljust(7)
        if slot["h2h"]:
            ho, do, ao = slot["h2h"]
            eu = f"{ho:.2f}/{do:.2f}/{ao:.2f}"
        else:
            eu = "—"
        if slot["ah"]:
            hc, hw, aw = slot["ah"]
            ah = f"{hc:+g}  {hw:.2f}/{aw:.2f}"
        else:
            ah = "—"
        table.append(f"{label} {eu:<16} {ah}")

    # header 单独返回供对话框展示（不再逐节点罗列 <pre> 表格，太冗长）；
    # digest 仍拼出完整表格以备他用，但 /analyze 展示只用 header。
    digest = header + "\n<pre>" + "\n".join(table) + "</pre>"
    meta = {"home": home, "away": away, "league": league,
            "kick_cst": kick_cst, "nodes": n_nodes, "header": header}
    return digest, meta


def _fmt_result(entry: dict) -> tuple[str, str] | tuple[None, None]:
    """把 /fixtures?id= 的 response[0] 格式化为结果文本。
    返回 (result_text, status_short)；无法解析返回 (None, None)。
    未结束的比赛 status_short 非 FT/AET/PEN，调用方据此拒绝复盘。
    """
    fx = entry.get("fixture", {})
    status = fx.get("status", {})
    short = status.get("short", "")
    teams = entry.get("teams", {})
    goals = entry.get("goals", {})
    score = entry.get("score", {})
    home = teams.get("home", {}).get("name", "")
    away = teams.get("away", {}).get("name", "")
    hg, ag = goals.get("home"), goals.get("away")
    if hg is None or ag is None:
        return None, short

    ht = score.get("halftime", {}) or {}
    et = score.get("extratime", {}) or {}
    pen = score.get("penalty", {}) or {}
    res = "主胜" if hg > ag else ("平局" if hg == ag else "客胜")
    parts = [f"{home} {hg}-{ag} {away}（{res}）",
             f"全场比分：{hg}-{ag}",
             f"总进球：{hg + ag}"]
    if ht.get("home") is not None:
        parts.append(f"半场：{ht.get('home')}-{ht.get('away')}")
    if et.get("home") is not None:
        parts.append(f"加时（含）：{et.get('home')}-{et.get('away')}")
    if pen.get("home") is not None:
        parts.append(f"点球：{pen.get('home')}-{pen.get('away')}")
    parts.append(f"赛事状态：{status.get('long', short)}")
    return "\n".join(parts), short


def _md_to_tg(text: str) -> str:
    """把 Markdown 报告转成 TG 易读的纯文本（仅用于 TG 显示，不影响归档/发布）。
    - 去掉标题井号：'### 7. 最终精算结论' → '7. 最终精算结论'
    - 去掉加粗/斜体标记：'**亚盘判定**' → '亚盘判定'
    - 列表符号 '- ' / '* ' → '• '（保留缩进层级）
    - 去掉引用符号 '> '
    - 剥掉末尾规则指纹区块（TG 是纯文本，HTML 注释会原样露出给用户）
    候选表隐藏内部资格列；其他表格行（含 |）保持原样。
    """
    import re
    text = analyzer.prepare_report_for_display(text)
    out = []
    for line in text.split("\n"):
        # 标题：行首 1~6 个 # + 空格 → 去掉
        line = re.sub(r"^\s{0,3}#{1,6}\s*", "", line)
        # 引用：行首 > → 去掉
        line = re.sub(r"^(\s*)>\s?", r"\1", line)
        # 列表符号：行首（可带缩进）- / * / + + 空格 → •
        m = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        if m and "|" not in line:
            line = f"{m.group(1)}• {m.group(2)}"
        # 加粗 **x** / __x__ → x
        line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        line = re.sub(r"__(.+?)__", r"\1", line)
        # 斜体 *x* / _x_ → x（避开已处理的列表符；表格行不动）
        if "|" not in line:
            line = re.sub(r"(?<!\*)\*(?!\*)([^*\n]+?)\*(?!\*)", r"\1", line)
        # 残留的成对 ** 清掉
        line = line.replace("**", "")
        out.append(line)
    return "\n".join(out)


def _send_long(chat_id: int, text: str, plain: bool = True, reply_markup: dict | None = None) -> bool:
    """长文本按 TG_MSG_MAX 拆段发送，优先在换行处断开。
    默认 plain=True（纯文本）：LLM 报告/基本面含 <>&| 等字符，HTML 模式会
    400 整条失败。需要 HTML 渲染（如含 <pre> 表格的盘口走势）时传 plain=False。
    返回是否每一段都发送成功（单段失败不重跑模型，由调用方如实提示）。
    reply_markup 只挂在最后一段。
    本函数不取发送锁：整份报告的串行由调用方的 _delivery 负责。
    """
    limit = config.TG_MSG_MAX
    ok = True
    while text:
        if len(text) <= limit:
            extra = {"reply_markup": reply_markup} if reply_markup else {}
            ok = send(chat_id, text, plain=plain, **extra) is not None and ok
            break
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        ok = send(chat_id, text[:cut], plain=plain) is not None and ok
        text = text[cut:].lstrip("\n")
    return ok


_REPORT_ROOT = "report"


def _report_base(chat_id: int | None = None) -> str:
    """管理员与访客各自的报告根目录。"""
    if chat_id is not None and not _is_admin(chat_id):
        return os.path.join(_REPORT_ROOT, "visitors", str(chat_id))
    return _REPORT_ROOT


def _report_date_dir(value: str, chat_id: int | None = None, *,
                     existing: bool = False) -> str:
    """取年月日期目录；existing=True 时兼容读取旧的 report/<日期>/。"""
    base = _report_base(chat_id)
    if existing:
        return report_paths.resolve_date_dir(base, value)
    return report_paths.canonical_date_dir(base, value)


def _report_path(meta: dict, suffix: str = "report",
                 chat_id: int | None = None, *,
                 existing: bool = False) -> str:
    """拼归档报告路径（纯路径，不建目录、不写文件），供归档与读取共用，
    避免路径规则两处漂移。
    - 管理员：report/<年>/<月>/<开球日期>/<主队>_vs_<客队>_<suffix>.md
    - 访客：report/visitors/<chat_id>/<年>/<月>/<开球日期>/<...>.md
    existing=True 仅用于读取，会逐文件回退兼容旧扁平目录。
    """
    value = (meta.get("kick_cst") or "")[:10] or "未知日期"
    teams = f"{meta['home']}_vs_{meta['away']}".replace(" ", "_")
    filename = f"{teams}_{suffix}.md"
    base = _report_base(chat_id)
    if existing:
        for directory in report_paths.date_dir_candidates(base, value):
            candidate = os.path.join(directory, filename)
            if os.path.isfile(candidate):
                return candidate
    return os.path.join(report_paths.canonical_date_dir(base, value), filename)


class _ArchivePath(str):
    """归档标准路径（仍是 str，旧调用方照常使用）；.version 为本次另存的独立版本路径。"""
    version: str | None = None


_VERSIONS_DIR = ".versions"
_archive_locks: dict[str, threading.Lock] = {}
_archive_locks_guard = threading.Lock()


def _archive_lock(path: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _archive_locks_guard:
        return _archive_locks.setdefault(key, threading.Lock())


def _version_ident(meta: dict) -> str:
    """版本目录标识：单场用 fid；串关合并用有序三腿组成的 version_id；都没有退回队名。"""
    ident = meta.get("fid") or meta.get("version_id")
    if ident is None or ident == "":
        ident = f"{meta.get('home', '')}_vs_{meta.get('away', '')}".replace(" ", "_")
    return str(ident)


def _version_dirs(meta: dict, suffix: str, chat_id: int | None, *,
                  existing: bool = False) -> list[str]:
    """该场该类报告的版本目录：report/.../<开球日期>/.versions/<fid>/<suffix>/。
    existing=True 时按读取顺序列出新旧日期目录下的候选。"""
    value = (meta.get("kick_cst") or "")[:10] or "未知日期"
    base = _report_base(chat_id)
    dirs = (report_paths.date_dir_candidates(base, value) if existing
            else [report_paths.canonical_date_dir(base, value)])
    return [os.path.join(d, _VERSIONS_DIR, _version_ident(meta), suffix) for d in dirs]


def _atomic_write(path: str, data: bytes, *, exclusive: bool = False) -> None:
    """目标同目录临时文件写完、关闭后再 os.replace；exclusive=True 时目标已存在即报错（版本不覆盖）。"""
    import tempfile
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".archive-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if exclusive and os.path.exists(path):
            raise FileExistsError(path)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _version_name(stamp: str, tag: str) -> str:
    # 不以 _report.md / _consult.md 结尾，避免被批量审计与置信度导入重复计入
    return f"{stamp}-{tag}.md"


def _preserve_unversioned(path: str, vdir: str) -> None:
    """标准稿已存在却没有任何版本与之逐字相同（历史标准稿）时，先把原稿另存一版再覆盖。"""
    if not os.path.isfile(path):
        return
    with open(path, "rb") as f:
        current = f.read()
    for name in os.listdir(vdir):
        candidate = os.path.join(vdir, name)
        if (name.endswith(".md") and os.path.getsize(candidate) == len(current)):
            with open(candidate, "rb") as f:
                if f.read() == current:
                    return
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).strftime(
        "%Y%m%dT%H%M%S%fZ")
    _atomic_write(os.path.join(vdir, _version_name(stamp, "legacy-" + uuid.uuid4().hex[:6])),
                  current, exclusive=True)


def _archive_report(meta: dict, report: str, suffix: str = "report",
                    chat_id: int | None = None, *, task_id: str = "") -> str | None:
    """把报告存一份 md。路径规则见 _report_path。
    suffix: 'report'（精算）/ 'consult' / 'review'（复盘）/ 'review_blind'（只盲推）/ 'parlay' 等。

    标准路径继续表示最近一次成功落盘的版本；每次另存一份不覆盖的独立版本
    （.versions/<fid>/<suffix>/<完成时间戳>-<task_id>.md），回执附带该路径。
    同一标准路径的并发落盘用短锁串行；临时文件在目标同目录，写完关闭再 os.replace；
    历史标准稿尚未留版时先另存原稿。写入失败返回 None，旧标准稿保持不变。
    返回 _ArchivePath（str 子类，.version 为本次版本路径）。
    """
    from datetime import datetime, timezone
    try:
        path = _report_path(meta, suffix, chat_id)
        vdir = _version_dirs(meta, suffix, chat_id)[0]
        data = report.encode("utf-8")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        version = os.path.join(vdir, _version_name(stamp, task_id or uuid.uuid4().hex[:10]))
        with _archive_lock(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            os.makedirs(vdir, exist_ok=True)
            _preserve_unversioned(path, vdir)
            _atomic_write(version, data, exclusive=True)
            _atomic_write(path, data)
        out = _ArchivePath(path)
        out.version = version
        return out
    except Exception as e:
        log.warning("报告归档失败: %s", e)
        return None


def _archive_receipt(label: str, path: str | None) -> str:
    """归档回执：标准路径 + 本次可取回的独立版本路径；失败如实提示。"""
    if not path:
        return f"⚠️ {label}归档失败（已保留原有标准稿），本次报告请以上方消息为准。"
    version = getattr(path, "version", None)
    return f"📁 {label}已归档：{path}" + (f"\n本次版本：{version}" if version else "")


def _report_read_candidates(meta: dict, suffix: str, chat_id: int | None) -> list[str]:
    """读取顺序：本 chat 目录下该 fid、该 suffix 的最新成功版本 → 标准稿 → 历史扁平档。"""
    out = []
    for vdir in _version_dirs(meta, suffix, chat_id, existing=True):
        try:
            names = sorted((n for n in os.listdir(vdir) if n.endswith(".md")), reverse=True)
        except OSError:
            continue
        if names:
            out.append(os.path.join(vdir, names[0]))
            break
    out.append(_report_path(meta, suffix, chat_id, existing=True))
    return out


def _pricing_kwargs(meta: dict, fund_flags: dict | None) -> dict:
    """新版定价输入：只在 DECISION_V2_MODE 实际生效时传（off 模式不多传空关键字）。
    复用本次正式精算已取得的基本面快照，不为同一场再请求 API。"""
    if config.decision_v2_mode() == "off" or not meta.get("fid"):
        return {}
    return {"pricing_input": analyzer.pricing_input_for(meta, fund_flags)}


def _formal_fundamentals(chat_id: int | None, fid: int,
                         purpose: str) -> tuple[str, dict]:
    """正式精算入口取基本面：一次拿 text 与 flags，赛前存快照（F03）。
    失败不阻断精算；快照未归档时提示用户赛后无法按本次输入回放。"""
    from . import fundamentals
    try:
        conn = db.get_conn()
        try:
            funds, flags = fundamentals.build_fundamentals_ex(conn, fid, purpose=purpose)
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — 基本面失败不阻断精算
        log.warning("基本面拉取失败（%s，fixture %s）: %s", purpose, fid, e)
        return "（基本面拉取失败）", {}
    if chat_id is not None and (flags.get("snapshot") or {}).get("status") == "not_saved":
        send(chat_id, "⚠️ 本次赛前基本面数据未归档，赛后无法按本次输入回放。")
    return funds, flags


def _bound_snapshot_id(meta: dict, fid: int, chat_id: int | None,
                       suffixes: tuple[str, ...]) -> int | None:
    """从已归档的精算报告读快照引用（报告绑定的那一份）；没有则返回 None。"""
    from . import fundamentals
    for suffix in suffixes:
        for path in _report_read_candidates(meta, suffix, chat_id):
            if not os.path.isfile(path):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    # 引用不属于本场 fid 时返回 None，不会拿别场快照
                    sid = fundamentals.parse_snapshot_ref(f.read(), fid)
            except OSError as e:
                log.warning("读取归档报告失败 %s: %s", path, e)
                continue
            if sid is not None:
                return sid
    return None


def _review_fundamentals(meta: dict, fid: int, chat_id: int | None,
                         suffixes: tuple[str, ...]) -> tuple[str, dict]:
    """复盘第二遍的基本面：只读赛前快照，不发任何基本面 API（F03）。"""
    from . import fundamentals
    try:
        conn = db.get_conn()
        try:
            return fundamentals.build_fundamentals_ex(
                conn, fid, purpose="review",
                snapshot_id=_bound_snapshot_id(meta, fid, chat_id, suffixes))
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        log.warning("复盘读取基本面快照失败（fixture %s）: %s", fid, e)
        return "（基本面快照缺失：读取失败）", {"snapshot": {"status": "missing_snapshot"}}


def _load_blind_forecast(meta: dict, chat_id: int | None = None) -> str | None:
    """只跑第二步（对照）时，从已有归档读出第一步盲推预判。
    优先 <主>_vs_<客>_review_blind.md（整篇即预判）；
    其次 _review.md（合并档，切出「# 第二步·对照复盘」之前的第一步部分）。
    都没有则返回 None（调用方提示先跑盲推）。
    """
    for suffix, path in ((s, p) for s in ("review_blind", "review")
                         for p in _report_read_candidates(meta, s, chat_id)):
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            log.warning("读取盲推归档失败 %s: %s", path, e)
            continue
        if suffix == "review":
            # 合并档：切出对照之前的第一步；去掉「# 第一步·盲推预判…」标题行
            head = text.split("# 第二步·对照复盘", 1)[0]
            head = head.replace("---", "").strip()
            if head.startswith("# 第一步"):
                head = head.split("\n", 1)[1] if "\n" in head else ""
            text = head.strip()
        text = text.strip()
        if text:
            return text
    return None


# ─── 复盘 → 实战教训归档（三写一改向导）──────────────────────────────────────
_LESSONS_DIR = os.path.join("rules", "实战教训")


def _next_case_path(meta: dict) -> str:
    """降级用：只落一张孤立数据卡时的路径（三写一改失败时的回退）。
    rules/实战教训/<日期YYYYMMDD>_case_<编号>_<主>_vs_<客>.md，case_NN 取目录最大 +1。"""
    import os
    import re
    date = (meta.get("kick_cst") or "")[:10].replace("-", "") or "00000000"
    teams = f"{meta['home']}_vs_{meta['away']}".replace(" ", "_")
    teams = re.sub(r"[\\/:*?\"<>|]", "", teams)
    no = lesson_archive.next_data_card_no(_LESSONS_DIR)
    return os.path.join(_LESSONS_DIR, f"{date}_case_{no:02d}_{teams}.md")


def _archive_degrade_card(chat_id: int, message_id: int, meta: dict,
                          report: str, reason: str) -> None:
    """降级路径：三写一改的 LLM 步骤失败时，仅蒸馏并落一张孤立数据卡，
    明确提示未做联动，请手动补。绝不半套落盘 feedback/索引。"""
    import os
    card, ok = analyzer.distill_lesson(report, meta["home"], meta["away"],
                                       meta.get("league", ""))
    if not ok:
        edit_text(chat_id, message_id,
                  f"❌ 归档失败：{reason}；且教训卡蒸馏也失败：{card[:150]}")
        return
    try:
        path = _next_case_path(meta)
        os.makedirs(_LESSONS_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(card)
    except OSError as e:
        edit_text(chat_id, message_id, f"❌ 教训写入失败：{e}")
        return
    _send_long(chat_id, "📚 实战教训卡（仅数据卡，未联动规则库）：\n\n" + card)
    edit_text(chat_id, message_id,
              f"⚠️ {reason}\n已降级为仅存数据卡：{path}\n"
              "未追加规则节/检查项/索引，请按 ARCHIVING_PROTOCOL 手动补三写一改。")


def _lesson_topic_keyboard(token: str, route: dict) -> dict:
    """第1步：据路由结果列候选主题按钮（推荐项标 ⭐），末行「➕ 新建主题」。
    回调 la:<token>:<slug>；新建为 la:<token>:__new__。"""
    rec = route.get("recommended", "")
    rows = []
    for slug in route.get("candidates", []):
        label = ("⭐ " if slug == rec else "") + slug
        rows.append([{"text": label, "callback_data": f"la:{token}:{slug}"}])
    if route.get("need_new_topic") and route.get("new_topic_slug"):
        rows.append([{"text": f"➕ 新建主题：{route['new_topic_slug']}",
                      "callback_data": f"la:{token}:__new__"}])
    else:
        rows.append([{"text": "➕ 新建主题", "callback_data": f"la:{token}:__new__"}])
    rows.append([{"text": "❌ 取消", "callback_data": f"lc:{token}:no"}])
    return {"inline_keyboard": rows}


def _lesson_step_route(chat_id: int, message_id: int, token: str) -> None:
    """跑既有路由并列候选按钮；analyzer 的 shadow 影子结果不改按钮数据。"""
    with _lesson_lock:
        info = _lesson_pending.get(token)
    if not info:
        edit_text(chat_id, message_id, "⏳ 会话已过期，请重新发起归档。")
        return
    meta, report = info["meta"], info["report"]
    edit_text(chat_id, message_id,
              f"🧭 正在判断归入哪个教训主题（{_tier_model_label(chat_id)}）…")
    _llm_audit(chat_id, "lesson-route", "heavy")
    route, err = analyzer.route_lesson(report, meta["home"], meta["away"],
                                       meta.get("league", ""))
    if not route:
        _archive_degrade_card(chat_id, message_id, meta, report,
                              f"路由判断失败（{err}）")
        with _lesson_lock:
            _lesson_pending.pop(token, None)
        return
    with _lesson_lock:
        if token in _lesson_pending:
            _lesson_pending[token]["route"] = route
    rec = route.get("recommended") or route.get("new_topic_slug") or "（无）"
    edit_text(chat_id, message_id,
              f"🧭 推荐归入：<b>{rec}</b>\n理由：{route.get('reason','')}\n\n"
              "请选择最终归入的主题（或新建）：",
              _lesson_topic_keyboard(token, route))


def _lesson_step_compose(chat_id: int, message_id: int, token: str,
                         slug_choice: str) -> None:
    """第2步：管理员选定主题 → compose_archive_plan（重档模型）+ 采番 → 发预览。"""
    import os
    with _lesson_lock:
        info = _lesson_pending.get(token)
    if not info:
        edit_text(chat_id, message_id, "⏳ 会话已过期，请重新发起归档。")
        return
    meta, report = info["meta"], info["report"]
    route = info.get("route", {})
    is_new = (slug_choice == "__new__")
    if is_new:
        slug = route.get("new_topic_slug") or "new_topic"
        topic_text = ""
        letter = "A"
    else:
        slug = slug_choice
        try:
            with open(os.path.join(_LESSONS_DIR,
                                   lesson_archive.slug_to_filename(slug)),
                      encoding="utf-8") as f:
                topic_text = f.read()
        except OSError:
            _archive_degrade_card(chat_id, message_id, meta, report,
                                  f"主题文件不存在：{slug}")
            with _lesson_lock:
                _lesson_pending.pop(token, None)
            return
        letter = lesson_archive.next_section_letter(topic_text)
    edit_text(chat_id, message_id,
              f"🧠 正在为主题 <b>{slug}</b> 生成 {letter} 节归档方案"
              f"（{_tier_model_label(chat_id)}）…")
    _llm_audit(chat_id, "lesson-compose", "heavy", extra=f"slug={slug}")
    plan, err = analyzer.compose_archive_plan(
        report, meta, slug, topic_text,
        section_letter=letter, is_new_topic=is_new)
    if not plan:
        _archive_degrade_card(chat_id, message_id, meta, report,
                              f"归档方案生成失败（{err}）")
        with _lesson_lock:
            _lesson_pending.pop(token, None)
        return
    plan["_section_letter"] = letter
    try:
        cs = lesson_archive.build_changeset(plan, meta, slug,
                                            is_new_topic=is_new)
    except Exception as e:            # noqa: BLE001 采番/组装异常也降级
        log.warning("changeset 组装失败: %s", e)
        _archive_degrade_card(chat_id, message_id, meta, report,
                              f"归档方案组装失败（{e}）")
        with _lesson_lock:
            _lesson_pending.pop(token, None)
        return
    with _lesson_lock:
        if token in _lesson_pending:
            _lesson_pending[token].update(
                {"slug": slug, "is_new": is_new, "letter": letter,
                 "plan": plan, "changeset": cs})
    # 预览：改动摘要 + 数据卡全文 + 规则节
    summary = "\n".join(cs["summary"])
    _send_long(chat_id,
               f"📋 归档预览（案例 #{cs['case_no']}，主题 {slug} {letter} 节）\n\n"
               f"【改动清单】\n{summary}\n\n"
               f"【数据卡】\n{plan['card_md']}\n\n"
               f"【新增规则节】\n{plan['rule_section_md']}")
    edit_text(chat_id, message_id,
              "以上为将写入的内容预览。确认后原子落盘 4 处文件（不自动 git 提交，"
              "你可事后 git diff 审阅再提交）。",
              {"inline_keyboard": [[
                  {"text": "✅ 确认落盘", "callback_data": f"lc:{token}:go"},
                  {"text": "❌ 取消", "callback_data": f"lc:{token}:no"},
              ]]})


def _lesson_step_apply(chat_id: int, message_id: int, token: str) -> None:
    """第3步：原子落盘 + 自检。"""
    with _lesson_lock:
        info = _lesson_pending.pop(token, None)
    if not info or "changeset" not in info:
        edit_text(chat_id, message_id, "⏳ 会话已过期，请重新发起归档。")
        return
    cs, slug = info["changeset"], info["slug"]
    edit_text(chat_id, message_id, "💾 正在原子落盘…")
    try:
        lesson_archive.apply_changeset(cs)
    except Exception as e:            # noqa: BLE001
        log.warning("原子落盘失败: %s", e)
        edit_text(chat_id, message_id,
                  f"❌ 落盘失败（原文件未改动）：{e}")
        return
    problems = lesson_archive.run_self_check(cs, slug)
    files = "\n".join(f"  • {p}" for p in cs["files"])
    chk = ("✅ 自检通过" if not problems
           else "⚠️ 自检发现问题：\n" + "\n".join(f"  • {p}" for p in problems))
    # 自动 commit（不 push）——推送由人工审阅后执行，见 ARCHIVING_PROTOCOL 第五节
    ok, detail = lesson_archive.commit_changeset(cs, slug)
    git_line = (f"📝 已自动 commit（{detail}）\n"
                "提示：<b>未 push</b>。请 <code>git show HEAD</code> 审阅后"
                " <code>git push origin HEAD</code>。"
                if ok else
                f"⚠️ 未自动提交：{detail}\n"
                "提示：请 <code>git diff rules/实战教训/</code> 审阅后手动 commit。")
    edit_text(chat_id, message_id,
              f"✅ 已归档实战教训（案例 #{cs['case_no']}）\n\n"
              f"落盘文件：\n{files}\n\n{chk}\n\n{git_line}")


def _lesson_date_keyboard() -> dict | None:
    """扫 report/<年>/<月>/<日期>/ 下的复盘报告，构造日期选择键盘。
    只有对照复盘(_review.md)才有比分归因可提炼教训，纯精算(_report.md)不列。
    无则返回 None。回调 ld:<date>。"""
    import os
    dates = []
    for value, directory in report_paths.iter_date_dirs(_REPORT_ROOT):
        n = len([f for f in os.listdir(directory) if f.endswith("_review.md")])
        if n:
            dates.append((value, n))
    if not dates:
        return None
    rows = [[{"text": f"{date}（{n}）", "callback_data": f"ld:{date}"}]
            for date, n in dates]
    return {"inline_keyboard": rows}


def _lesson_report_keyboard(chat_id: int, date: str) -> dict | None:
    """列某日期下所有复盘报告(_review.md)，构造选择键盘。回调 lf:<idx>。
    文件名列表暂存 _lesson_browse[chat_id]，idx 映射回文件名。"""
    import os
    d = _report_date_dir(date, existing=True)
    if not os.path.isdir(d):
        return None
    files = sorted(f for f in os.listdir(d) if f.endswith("_review.md"))
    if not files:
        return None
    with _lesson_lock:
        _lesson_browse[chat_id] = {"date": date, "dir": d, "files": files}
    rows = []
    for idx, fname in enumerate(files):
        label = fname[:-len("_review.md")].replace("_", " ") + "（复盘）"
        rows.append([{"text": label, "callback_data": f"lf:{idx}"}])
    return {"inline_keyboard": rows}


DATA_PROGRESS_FOOTER = "状态不会自动变更；确认后请在本地改 rules/假设登记表.md 并提交。"


DATA_PROGRESS_KB = {"inline_keyboard": [[
    {"text": "📄 盘路假设明细", "callback_data": "hs:detail"}]]}


def _import_hypothesis_scripts():
    """scripts/ 不是包：临时把它加进 sys.path 再 import（同 build_hypothesis_stats.py 文件头）。
    返回 (比分与回测, 假设登记后统计, 三项进度汇总)。"""
    import sys
    scripts_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "scripts")
    added = scripts_dir not in sys.path
    if added:
        sys.path.insert(0, scripts_dir)
    try:
        import backtest_hypotheses
        import build_hypothesis_stats
        import data_progress
    finally:
        if added and scripts_dir in sys.path:
            sys.path.remove(scripts_dir)
    return backtest_hypotheses, build_hypothesis_stats, data_progress


def _cmd_data_progress(chat_id: int) -> None:
    """/progress（仅管理员）：补取比分 → 发回盘路假设、置信度（A）、正式选项（B）的收集进度。
    后台执行；不写登记表、不改假设状态（规则文件由 git 管理，服务器上不改），也不登记或揭晓 A、B。"""
    send(chat_id, "⏳ 正在补取比分并统计三项数据的收集进度…（首次要几分钟，之后很快）")
    _submit_bg(_run_data_progress, chat_id)


def _online_db_path() -> str:
    return config.DB_PATH if os.path.isabs(config.DB_PATH) else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), config.DB_PATH)


def _run_data_progress(chat_id: int) -> None:
    """三项进度汇总。补取比分失败时照常用已有比分统计，并在开头写明。"""
    from pathlib import Path
    try:
        bt, stats, progress = _import_hypothesis_scripts()
    except Exception as exc:  # noqa: BLE001
        log.exception("/progress 加载统计脚本失败")
        send(chat_id, f"❌ 加载统计脚本失败：{exc}", plain=True)
        return
    db_path = _online_db_path()
    note = ""
    try:
        bt.fetch_scores([db_path])
    except Exception as exc:  # noqa: BLE001
        log.exception("/progress 取比分失败")
        note = f"⚠️ 本次补取比分失败（{type(exc).__name__}），以下按已有比分统计\n\n"
    try:
        text = progress.build_progress(Path(db_path), cache=stats.FACTS_CACHE, as_html=True)
    except Exception as exc:  # noqa: BLE001
        log.exception("/progress 统计失败")
        send(chat_id, f"❌ 统计失败：{exc}", plain=True)
        return
    # 正文已逐行转义，加粗标签不跨行；太长时按段分条，按钮只挂最后一条
    parts = progress.split_messages(_html_escape(note) + text, config.TG_MSG_MAX)
    for i, part in enumerate(parts, 1):
        _send_long(chat_id, part, plain=False, reply_markup=DATA_PROGRESS_KB if i == len(parts) else None)


def _run_data_progress_detail(chat_id: int) -> None:
    """「盘路假设明细」按钮：逐编号的完整统计表与状态建议。"""
    try:
        bt, stats, _progress = _import_hypothesis_scripts()
    except Exception as exc:  # noqa: BLE001
        log.exception("/progress 加载统计脚本失败")
        send(chat_id, f"❌ 加载统计脚本失败：{exc}", plain=True)
        return
    # 登记日期未填写时先返回脚本的报错原文，不白白调 API 取比分
    if not stats.registration_date(stats.REGISTRY.read_text(encoding="utf-8")):
        send(chat_id, stats.NO_REGISTRATION_DATE, plain=True)
        return
    db_path = _online_db_path()
    try:
        fetched = bt.fetch_scores([db_path])
    except Exception as exc:  # noqa: BLE001
        log.exception("/progress 取比分失败")
        send(chat_id, f"❌ 取比分失败：{exc}", plain=True)
        return
    try:
        from pathlib import Path
        md, _ = stats.build_report([(Path(db_path), "odds_history")], cache=stats.FACTS_CACHE)
    except ValueError as exc:
        send(chat_id, str(exc), plain=True)
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("/progress 统计失败")
        send(chat_id, f"❌ 统计失败：{exc}", plain=True)
        return
    _send_long(chat_id, f"📊 本次补取比分 {fetched} 个比赛日\n\n{md.rstrip()}\n\n{DATA_PROGRESS_FOOTER}")


def _cmd_lesson(chat_id: int) -> None:
    """独立命令：从 report/ 历史复盘报告里选一份，蒸馏归档为实战教训（仅管理员）。
    补足「错过 /review 后那个按钮」或「给历史复盘补归教训」的入口。"""
    if not analyzer.available():
        send(chat_id, "未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），无法提炼教训。")
        return
    kb = _lesson_date_keyboard()
    if kb is None:
        send(chat_id, "report/ 下暂无复盘报告（_review.md）。先用 /review 生成对照复盘。")
        return
    send(chat_id, "📚 归档实战教训 —— 选择复盘报告日期：", kb)


def _lesson_archive_from_file(chat_id: int, message_id: int, path: str) -> None:
    """独立 /lesson 入口：读一份历史复盘报告 → 装载上下文 → 进三写一改向导第1步。
    （与 /review 后按钮汇流到同一向导。）"""
    import os
    import re
    try:
        with open(path, encoding="utf-8") as f:
            report = f.read()
    except OSError as e:
        edit_text(chat_id, message_id, f"❌ 读取复盘报告失败：{e}")
        return
    # 从文件名与日期目录反推 meta（队名、开球日期），供教训卡命名/表头
    fname = os.path.basename(path)
    stem = fname[:-len("_review.md")] if fname.endswith("_review.md") else fname
    home, _, away = stem.partition("_vs_")
    date_dir = os.path.basename(os.path.dirname(path))   # report/<年>/<月>/<date>/
    m = re.match(r"\d{4}-\d{2}-\d{2}", date_dir)
    meta = {"home": home.replace("_", " ") or "主队",
            "away": away.replace("_", " ") or "客队",
            "league": "", "kick_cst": date_dir if m else ""}
    token = uuid.uuid4().hex[:12]
    with _lesson_lock:
        _lesson_pending[token] = {"report": report, "meta": meta}
    _lesson_step_route(chat_id, message_id, token)


def _publish_date_keyboard(page: int = 0) -> dict | None:
    """扫描 report/<年>/<月>/<日期>/，构造日期选择键盘（倒序、计数、分页）。
    每个日期一行 pd:<date>；底部一行翻页 pdp:<page>。无任何报告时返回 None。
    日期会随天数累积变长，故分页——与 /leagues 面板同一套翻页约定。"""
    import os
    dates = []
    for value, directory in report_paths.iter_date_dirs(_REPORT_ROOT):
        n = len([f for f in os.listdir(directory) if f.endswith(".md")])
        if n:
            dates.append((value, n))
    if not dates:
        return None

    per_page = config.PUBLISH_DATES_PER_PAGE
    pages = max(1, (len(dates) + per_page - 1) // per_page)
    page = max(0, min(page, pages - 1))
    chunk = dates[page * per_page:(page + 1) * per_page]
    rows = [[{"text": f"{date}（{n}）", "callback_data": f"pd:{date}"}]
            for date, n in chunk]

    # 翻页行：‹ 上一页 | 页码 | 下一页 ›（仅多页时显示；首/末页对应按钮占位）
    if pages > 1:
        nav = []
        nav.append({"text": "‹ 上一页", "callback_data": f"pdp:{page - 1}"}
                   if page > 0 else {"text": " ", "callback_data": "pdp:noop"})
        nav.append({"text": f"{page + 1}/{pages}", "callback_data": "pdp:noop"})
        nav.append({"text": "下一页 ›", "callback_data": f"pdp:{page + 1}"}
                   if page < pages - 1 else {"text": " ", "callback_data": "pdp:noop"})
        rows.append(nav)
    return {"inline_keyboard": rows}


def _publish_report_keyboard(chat_id: int, date: str) -> dict | None:
    """列某日期目录下所有 *.md，构造报告选择键盘。回调 pf:<idx>。
    把文件名列表暂存 _publish_browse[chat_id]，idx 映射回文件名。"""
    import os
    d = _report_date_dir(date, existing=True)
    if not os.path.isdir(d):
        return None
    files = sorted(f for f in os.listdir(d) if f.endswith(".md"))
    if not files:
        return None
    with _publish_lock:
        _publish_browse[chat_id] = {"date": date, "dir": d, "files": files}
    rows = []
    for idx, fname in enumerate(files):
        # Mexico_vs_South_Africa_report.md → Mexico vs South Africa（复盘）
        is_review = fname.endswith("_review.md")
        stem = fname[:-len("_review.md")] if is_review else fname[:-len("_report.md")]
        label = stem.replace("_", " ")
        if is_review:
            label += "（复盘）"
        rows.append([{"text": label, "callback_data": f"pf:{idx}"}])
    return {"inline_keyboard": rows}


def _publish_title_keyboard(token: str) -> dict:
    """标题模式选择键盘。回调 gt:<token>:preset|custom|cancel。"""
    return {"inline_keyboard": [[
        {"text": "📋 预设标题", "callback_data": f"gt:{token}:preset"},
        {"text": "✍️ 自定义", "callback_data": f"gt:{token}:custom"},
        {"text": "❌ 取消", "callback_data": f"gt:{token}:cancel"},
    ]]}


def _publish_visibility_keyboard(token: str) -> dict:
    """可见性选择键盘。回调 gv:<token>:public|members|cancel。
    无 Stripe 方案：付费内容用 members 级（手动白名单），不提供 paid（paid 需 Stripe）。"""
    return {"inline_keyboard": [[
        {"text": "🌐 公开（全文免费）", "callback_data": f"gv:{token}:public"},
        {"text": "🔒 会员（付费解锁）", "callback_data": f"gv:{token}:members"},
    ], [
        {"text": "❌ 取消", "callback_data": f"gv:{token}:cancel"},
    ]]}


def _cmd_publish(chat_id: int, args: list[str]) -> None:
    """从 report/ 历史归档里选一份报告发布到 Ghost 博客（仅管理员，权限已在分发处校验）。"""
    if not ghost_publish.available():
        send(chat_id, "未配置 Ghost 发布（.env 缺 GHOST_ADMIN_API_KEY / "
                      "GHOST_ADMIN_API_URL）。配好后重启 bot 即可用 /publish。")
        return
    kb = _publish_date_keyboard()
    if kb is None:
        send(chat_id, "report/ 下暂无归档报告。先用 /analyze 或 /review 生成。")
        return
    send(chat_id, "📤 发布到博客 —— 选择报告日期：", kb)


# ─── /wxpublish：报告 → 合规基本面文章 → 微信公众号草稿 ──────────────────────
def _wxpublish_date_keyboard(page: int = 0) -> dict | None:
    """扫描 report/<年>/<月>/<日期>/（回调 wd:/wdp:，与 Ghost 独立）。
    仿 _publish_date_keyboard，仅前缀不同以隔离两条发布流程。无报告返回 None。"""
    import os
    dates = []
    for value, directory in report_paths.iter_date_dirs(_REPORT_ROOT):
        n = len([f for f in os.listdir(directory) if f.endswith(".md")])
        if n:
            dates.append((value, n))
    if not dates:
        return None
    per_page = config.WXPUBLISH_DATES_PER_PAGE
    pages = max(1, (len(dates) + per_page - 1) // per_page)
    page = max(0, min(page, pages - 1))
    chunk = dates[page * per_page:(page + 1) * per_page]
    rows = [[{"text": f"{date}（{n}）", "callback_data": f"wd:{date}"}]
            for date, n in chunk]
    if pages > 1:
        nav = []
        nav.append({"text": "‹ 上一页", "callback_data": f"wdp:{page - 1}"}
                   if page > 0 else {"text": " ", "callback_data": "wdp:noop"})
        nav.append({"text": f"{page + 1}/{pages}", "callback_data": "wdp:noop"})
        nav.append({"text": "下一页 ›", "callback_data": f"wdp:{page + 1}"}
                   if page < pages - 1 else {"text": " ", "callback_data": "wdp:noop"})
        rows.append(nav)
    return {"inline_keyboard": rows}


def _wxpublish_report_keyboard(chat_id: int, date: str) -> dict | None:
    """列某日期目录下所有 *.md，构造报告选择键盘（回调 wf:<idx>）。
    文件名列表暂存 _wxpublish_browse[chat_id]。"""
    import os
    d = _report_date_dir(date, existing=True)
    if not os.path.isdir(d):
        return None
    files = sorted(f for f in os.listdir(d) if f.endswith(".md"))
    if not files:
        return None
    with _publish_lock:
        _wxpublish_browse[chat_id] = {"date": date, "dir": d, "files": files}
    rows = []
    for idx, fname in enumerate(files):
        is_review = fname.endswith("_review.md")
        stem = fname[:-len("_review.md")] if is_review else fname[:-len("_report.md")]
        label = stem.replace("_", " ")
        if is_review:
            label += "（复盘）"
        rows.append([{"text": label, "callback_data": f"wf:{idx}"}])
    return {"inline_keyboard": rows}


def _cmd_wxpublish(chat_id: int, args: list[str]) -> None:
    """从 report/ 选一份报告，改写成合规基本面文章存微信公众号草稿（仅管理员）。"""
    if not wechat_publish.available():
        send(chat_id, "未配置微信公众号（.env 缺 WECHAT_APPID / WECHAT_APPSECRET）。"
                      "配好后重启 bot 即可用 /wxpublish。")
        return
    if not analyzer.available():
        send(chat_id, "未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），"
                      "无法生成合规文章。")
        return
    kb = _wxpublish_date_keyboard()
    if kb is None:
        send(chat_id, "report/ 下暂无归档报告。先用 /analyze 生成。")
        return
    send(chat_id, "📮 存公众号草稿 —— 选择报告日期：", kb)


def _preserve_wx_source(report_path: str, title: str,
                        content_html: str) -> dict | None:
    """保存可编辑微信 HTML；本地保存失败时仍返回字节，供 Telegram 下载。"""
    if not content_html:
        return None
    try:
        saved_path, payload = wechat_publish.save_editable_source(
            report_path, title, content_html)
        filename = os.path.basename(saved_path)
    except Exception as e:
        log.warning("微信可编辑源稿保存失败: %s", e)
        saved_path = ""
        stem = os.path.splitext(os.path.basename(report_path))[0]
        filename = f"{stem}_wechat_draft.html"
        payload = wechat_publish.editable_source_document(
            title, content_html).encode("utf-8")
    return {"path": saved_path, "filename": filename, "content": payload}


def _send_wx_source(chat_id: int, source: dict | None, caption: str) -> None:
    """把已生成的可编辑 HTML 发回 Telegram；服务器路径放在纯文本 caption。"""
    if not source:
        return
    full_caption = caption
    if source["path"]:
        full_caption += f"\n服务器备份：{source['path']}"
    send_document(chat_id, source["filename"], source["content"],
                  full_caption, mime_type="text/html; charset=utf-8")


def _wxpublish_do(chat_id: int, message_id: int, path: str) -> None:
    """读报告 → LLM 改写 → 合规提示 → 存草稿 → 回执。全程只存草稿不直发。"""
    try:
        with open(path, encoding="utf-8") as f:
            md = f.read()
    except OSError as e:
        edit_text(chat_id, message_id, f"❌ 读取报告失败：{e}")
        return
    edit_text(chat_id, message_id, "⏳ 正在生成合规文章并存入公众号草稿…")
    title = ""
    html = ""
    source = None
    compliance_findings: list[dict[str, str | int]] = []
    try:
        home, away, league = wechat_publish.parse_meta(md)
        title, html = wechat_publish.report_to_wx_article(
            md, home, away, league,
            compliance_findings=compliance_findings)
        # 微信网络请求之前先落一份版本化源稿：后续任何接口错误都不会丢文案。
        source = _preserve_wx_source(path, title, html)
        digest = f"{home} vs {away} 赛前基本面导读" if home and away else ""
        media_id = wechat_publish.add_draft(title, html, digest=digest)
    except wechat_publish.WechatError as e:
        compliance_warning = wechat_publish.compliance_warning_text(
            compliance_findings, draft_saved=False)
        warning_suffix = (f"\n\n{_html_escape(compliance_warning)}"
                          if compliance_warning else "")
        edit_text(chat_id, message_id,
                  f"❌ 存草稿失败：{_html_escape(str(e))}{warning_suffix}")
        _send_wx_source(
            chat_id, source,
            "微信存草稿失败，但生成内容已保留；这是可编辑源稿。")
        return
    except Exception as e:
        log.exception("wxpublish 异常")
        compliance_warning = wechat_publish.compliance_warning_text(
            compliance_findings, draft_saved=False)
        warning_suffix = (f"\n\n{_html_escape(compliance_warning)}"
                          if compliance_warning else "")
        edit_text(chat_id, message_id,
                  f"❌ 存草稿异常：{_html_escape(str(e))}{warning_suffix}")
        _send_wx_source(
            chat_id, source,
            "存草稿发生异常，但生成内容已保留；这是可编辑源稿。")
        return
    compliance_warning = wechat_publish.compliance_warning_text(
        compliance_findings)
    success_text = (
        f"✅ 已存入公众号草稿箱：《{_html_escape(title)}》\n"
        f"（草稿 id: {media_id[:16]}…）\n"
        "去 mp.weixin.qq.com 后台「草稿箱」核对内容后手动发布。\n"
        "可编辑 HTML 源稿也已另存并发送。")
    if compliance_warning:
        success_text += f"\n\n{_html_escape(compliance_warning)}"
    edit_text(chat_id, message_id, success_text)
    _send_wx_source(chat_id, source, "微信公众号草稿的可编辑 HTML 源稿备份。")


def _handle_wxpublish_callback(cb_id: str, data: str, chat_id: int,
                               message_id: int) -> None:
    """处理 /wxpublish 系列回调：wdp:翻页 / wd:选日期 / wf:选报告并存草稿。"""
    import os
    answer_callback(cb_id)

    if data.startswith("wdp:"):
        arg = data[4:]
        if arg == "noop":
            return
        try:
            page = int(arg)
        except ValueError:
            return
        kb = _wxpublish_date_keyboard(page)
        if kb is not None:
            edit_markup(chat_id, message_id, kb)
        return

    if data.startswith("wd:"):
        date = data[3:]
        kb = _wxpublish_report_keyboard(chat_id, date)
        if kb is None:
            edit_text(chat_id, message_id, f"{date} 下无报告。")
        else:
            edit_text(chat_id, message_id, f"📅 {date} —— 选择要发的报告：", kb)
        return

    # wf:<idx> —— 选定报告，直接后台生成合规文章 + 存草稿（无标题/可见性步骤）
    if data.startswith("wf:"):
        try:
            idx = int(data[3:])
        except ValueError:
            return
        with _publish_lock:
            browse = _wxpublish_browse.get(chat_id)
        if not browse or idx >= len(browse["files"]):
            edit_text(chat_id, message_id, "⏳ 会话已过期，请重新 /wxpublish。")
            return
        directory = browse.get("dir") or _report_date_dir(
            browse["date"], existing=True)
        path = os.path.join(directory, browse["files"][idx])
        # LLM 改写 + 微信 HTTP 较慢，丢后台池，不占死该 chat 工作线程
        _submit_bg(_wxpublish_do, chat_id, message_id, path)
        return


def _publish_do(chat_id: int, message_id: int, token: str, visibility: str) -> None:
    """取缓存 → 转换 → 调 Ghost 发文 → 回链接/错误。消费后清缓存。"""
    with _publish_lock:
        info = _publish_pending.get(token)
    if not info:
        edit_text(chat_id, message_id, "⏳ 会话已过期，请重新 /publish。")
        return
    import os
    try:
        with open(info["path"], encoding="utf-8") as f:
            md = f.read()
    except OSError as e:
        edit_text(chat_id, message_id, f"❌ 读取报告失败：{e}")
        with _publish_lock:
            _publish_pending.pop(token, None)
        return

    edit_text(chat_id, message_id, "⏳ 正在发布到 Ghost…")
    try:
        title, html, excerpt, slug, meta_title, meta_description, seo_err = \
            ghost_publish.report_to_post(
                md, title=info.get("title"), is_review=info["is_review"])
        # LLM 概括 SEO 文案失败：先告知原因（已自动回退到固定模板，发布不中断）
        if seo_err:
            send(chat_id, f"⚠️ SEO 文案 LLM 概括失败，已回退默认模板：\n{seo_err}",
                 plain=True)
        post = ghost_publish.create_post(
            title, html, status="published", visibility=visibility,
            custom_excerpt=excerpt, slug=slug,
            meta_title=meta_title, meta_description=meta_description)
    except ghost_publish.GhostError as e:
        edit_text(chat_id, message_id, f"❌ 发布失败：{e}")
        return
    finally:
        with _publish_lock:
            _publish_pending.pop(token, None)

    url = post.get("url", "")
    vis_label = {"public": "公开全文", "members": "会员付费解锁"}.get(
        visibility, visibility)
    tip = ""
    if visibility == "members":
        tip = "\n\n💡 付费读者付款后，到 Ghost 后台 Members → New member 加他邮箱即可解锁。"
    edit_text(chat_id, message_id,
              f"✅ 已发布（{vis_label}）：{title}\n{url}{tip}")

    # 发布成功后：若配置了广播目标（群/频道），弹勾选键盘让管理员决定是否通知、通知谁。
    targets = config.TELEGRAM_BROADCAST_TARGETS
    if targets and url:
        bc_token = uuid.uuid4().hex[:12]
        with _publish_lock:
            _broadcast_pending[bc_token] = {
                "title": title, "url": url, "vis_label": vis_label,
                "selected": set(),
            }
        send(chat_id,
             "📢 是否把这篇通知到群聊/频道？勾选目标后点「发送通知」：",
             _broadcast_keyboard(bc_token))


# ─── /publish 成功后广播到群/频道 ───────────────────────────────────────────
# 待广播态：token -> {"title","url","vis_label","selected": set(目标索引)}。
# 选定目标的勾选状态存在 selected 里，bx: 回调切换、发送时据此推送。
_broadcast_pending: dict[str, dict] = {}


def _broadcast_keyboard(token: str) -> dict:
    """构造广播目标勾选键盘。每个目标一行可切换（✅/⬜），底部发送/取消。
    回调：bx:<token>:<idx> 切换某目标；bx:<token>:send 发送；bx:<token>:cancel 取消。"""
    with _publish_lock:
        info = _broadcast_pending.get(token)
    selected = info["selected"] if info else set()
    rows = []
    for idx, (label, _cid) in enumerate(config.TELEGRAM_BROADCAST_TARGETS):
        mark = "✅" if idx in selected else "⬜"
        rows.append([{"text": f"{mark} {label}",
                      "callback_data": f"bx:{token}:{idx}"}])
    rows.append([
        {"text": "📤 发送通知", "callback_data": f"bx:{token}:send"},
        {"text": "🚫 不通知", "callback_data": f"bx:{token}:cancel"},
    ])
    return {"inline_keyboard": rows}


def _broadcast_do(chat_id: int, message_id: int, token: str) -> None:
    """按勾选的目标推送文章链接。汇总成功/失败回报给管理员。"""
    with _publish_lock:
        info = _broadcast_pending.pop(token, None)
    if not info:
        edit_text(chat_id, message_id, "⏳ 广播会话已过期。")
        return
    selected = info["selected"]
    if not selected:
        edit_text(chat_id, message_id, "（未勾选任何目标，已取消通知。）")
        return
    text = (f"📰 新文章发布\n<b>{info['title']}</b>\n{info['url']}")
    ok, fail = [], []
    for idx in sorted(selected):
        if idx >= len(config.TELEGRAM_BROADCAST_TARGETS):
            continue
        label, cid = config.TELEGRAM_BROADCAST_TARGETS[idx]
        mid = send(cid, text)
        (ok if mid is not None else fail).append(label)
    summary = f"✅ 已通知：{'、'.join(ok)}" if ok else ""
    if fail:
        summary += (("\n" if summary else "")
                    + f"❌ 失败：{'、'.join(fail)}（确认机器人已加入该群/频道并有发言权）")
    edit_text(chat_id, message_id, summary or "未发送。")


def _tier_model_label(chat_id: int, tier: str = "heavy") -> str:
    """该 chat 身份下某档【当前选定模型名】，供进度提示动态显示。
    显示的是档位选定模型（主力端点跟随面板即用它）；若某次故障转移落到端点映射钉死的
    兜底端点，实际模型可能不同，但对跟随面板的主力端点这就是准确值。"""
    return (llm_client.get_tier_model(tier, visitor=not _is_admin(chat_id))
            or "未配置模型")


def _effort_keyboard(chat_id: int, mode: str, fid: int) -> dict:
    """按当前重档主模型能力构造推理强度键盘。mode='p'(预设)/'c'(自定义)。

    管理员可见该模型声明的全部档位；访客再与 LLM_EFFORT_VISITOR_ALLOWED 取交集。
    回调格式 ae:<mode>:<fid>:<effort>。
    """
    admin = _is_admin(chat_id)
    model = llm_client.get_tier_model("heavy", visitor=not admin)
    model_efforts = set(config.llm_model_efforts(model))
    buttons = []
    for eff, label in config.LLM_EFFORT_LABELS.items():
        if eff not in model_efforts:
            continue
        if not admin and eff not in config.LLM_EFFORT_VISITOR_ALLOWED:
            continue
        buttons.append({"text": label,
                        "callback_data": f"ae:{mode}:{fid}:{eff}"})
    # 每行最多三个，Sol 的七档和 Astra 的六档都不会挤成超宽按钮。
    return {"inline_keyboard": [buttons[i:i + 3]
                                for i in range(0, len(buttons), 3)]}


_FOCUS_PROMPT = ("✍️ 选择本场侧重（可多选）：\n"
                 "· 大小球 / 波胆：报告新增第 9 节专题\n"
                 "· 激进：凯利分数 ×2；保守：减半且不下探索注\n"
                 "· 补充文字：伤停消息、想深挖的节点、情景假设")


def _focus_keyboard(state: dict, panel_id: str) -> dict:
    """自定义侧重键盘：四个模式按钮（已选加 ✅）+ 补充文字 + 开始精算。
    回调格式 fo:<panel_id>:t:<mode>（切换）/ fo:<panel_id>:x（补充文字）/ fo:<panel_id>:go（开始）；
    UTF-8 长度不超过 Telegram 的 64 字节上限。"""
    chosen = state.get("modes") or set()

    def button(mode: str) -> dict:
        text = focus.MODES[mode]["label"]
        return {"text": ("✅ " + text) if mode in chosen else text,
                "callback_data": f"fo:{panel_id}:t:{mode}"}

    return {"inline_keyboard": [
        [button("ou"), button("score")],
        [button("aggressive"), button("conservative")],
        [{"text": "✍️ 补充文字", "callback_data": f"fo:{panel_id}:x"},
         {"text": "▶️ 开始精算", "callback_data": f"fo:{panel_id}:go"}],
    ]}


def _pending_expired(state: dict) -> bool:
    return time.monotonic() - state.get("created", time.monotonic()) > _PENDING_TTL_SECONDS


def _open_focus_panel(chat_id: int, fid: int, effort: str, text: str) -> str:
    """登记一个新的侧重面板并发出键盘；同一 chat 可同时开多个面板，互不覆盖。"""
    for key in [k for k, st in _pending_focus.items() if _pending_expired(st)]:
        _pending_focus.pop(key, None)
    panel_id = uuid.uuid4().hex[:8]
    state = {"fid": fid, "effort": effort, "modes": set(), "message_id": None,
             "created": time.monotonic()}
    _pending_focus[(chat_id, panel_id)] = state
    state["message_id"] = send(chat_id, text, _focus_keyboard(state, panel_id))
    return panel_id


def _handle_focus_callback(cb_id: str, chat_id: int, message_id: int,
                           data: str) -> None:
    """侧重键盘回调（访客可用，与自定义侧重入口权限一致）。
    按 (chat_id, panel_id) 取面板并核对面板消息号；旧格式、过期或不匹配的按钮不触发任务。"""
    parts = data.split(":")
    expired = "已失效，请重新 /analyze"
    if len(parts) < 3 or parts[1] in ("t", "x", "go") or not parts[1]:
        answer_callback(cb_id, expired)          # 旧格式按钮：不再按 chat 取最新面板
        return
    panel_id, action = parts[1], parts[2]
    key = (chat_id, panel_id)
    state = _pending_focus.get(key)
    if state is None or _pending_expired(state) or (
            state.get("message_id") is not None and message_id != state["message_id"]):
        if state is not None and _pending_expired(state):
            _pending_focus.pop(key, None)
        answer_callback(cb_id, expired)
        return
    modes: set[str] = state["modes"]
    if action == "t":
        mode = parts[3] if len(parts) > 3 else ""
        if mode not in focus.MODES:
            answer_callback(cb_id, "未知侧重")
            return
        if mode in modes:
            modes.discard(mode)
            answer_callback(cb_id, f"已取消 {focus.MODES[mode]['label']}")
        else:
            if mode in focus.EXCLUSIVE:          # 激进与保守互斥：后选的覆盖先选的
                modes.difference_update(focus.EXCLUSIVE)
            modes.add(mode)
            answer_callback(cb_id, f"已选 {focus.MODES[mode]['label']}")
        edit_markup(chat_id, message_id, _focus_keyboard(state, panel_id))
        return
    ordered = tuple(k for k in focus.MODES if k in modes)
    fid, eff = state["fid"], state["effort"]
    if action == "go":
        if not ordered:
            answer_callback(cb_id, "请至少选一个侧重，或点补充文字")
            return
        extra = focus.encode(ordered)
        result = _submit_analysis(
            chat_id, "精算", _run_sop, fid=fid, extra_instruction=extra, effort=eff,
            note=f"侧重：{focus.label(focus.parse(extra))}")
        answer_callback(cb_id, _submit_reply(result, "已开始精算…", "精算"))
        if result.status == "accepted":
            _pending_focus.pop(key, None)
            edit_markup(chat_id, message_id, {"inline_keyboard": []})
        return
    if action == "x":
        _pending_focus.pop(key, None)
        answer_callback(cb_id, "请回复补充文字")
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        chosen = ("已选侧重：" + " + ".join(focus.MODES[k]["label"] for k in ordered) + "\n"
                  if ordered else "")
        _add_pending_text(
            chat_id, "custom", fid, effort=eff, modes=ordered,
            prompt=(f"{chosen}✍️ 请回复本条消息，补充对 fixture {fid} 的信息或关注点\n"
                    "例：「主队主力前锋确认缺阵」「重点看临场④的异动」「如果临场再升盘怎么办」\n"
                    "（同时有多场待补充时请务必「回复」对应提示；发 /cancel 取消）"),
            placeholder="输入补充信息…")
        return
    answer_callback(cb_id, "未知操作")


def _add_pending_text(chat_id: int, kind: str, fid: int, *, effort: str = "",
                      modes: tuple[str, ...] = (), prompt: str, placeholder: str) -> str:
    """登记一个等待回复文字的分析请求，并保存 force_reply 提示的消息号。"""
    bucket = _pending_texts.setdefault(chat_id, {})
    for rid in [r for r, st in bucket.items() if _pending_expired(st)]:
        bucket.pop(rid, None)
    req_id = uuid.uuid4().hex[:8]
    rec = {"kind": kind, "fid": fid, "effort": effort, "modes": tuple(modes),
           "message_id": None, "created": time.monotonic()}
    bucket[req_id] = rec
    rec["message_id"] = send(chat_id, prompt,
                             {"force_reply": True, "input_field_placeholder": placeholder})
    return req_id


def _live_pending_texts(chat_id: int) -> dict[str, dict]:
    """该 chat 未过期的等待项（顺手清理过期项）。"""
    bucket = _pending_texts.get(chat_id)
    if not bucket:
        return {}
    for rid in [r for r, st in bucket.items() if _pending_expired(st)]:
        bucket.pop(rid, None)
    if not bucket:
        _pending_texts.pop(chat_id, None)
        return {}
    return bucket


def _pop_pending_text(chat_id: int, req_id: str) -> dict | None:
    bucket = _pending_texts.get(chat_id) or {}
    rec = bucket.pop(req_id, None)
    if not bucket:
        _pending_texts.pop(chat_id, None)
    return rec


def _consume_pending_text(chat_id: int, rec: dict, text: str) -> bool:
    """消费一条等待项（调用方已把它移出登记）。返回 True 表示本条消息已处理完；
    False 表示这是一条新命令，该等待项已取消、需落到下方按命令处理。"""
    label = _PENDING_TEXT_KINDS.get(rec["kind"], "分析")
    fid = rec["fid"]
    if text.lstrip("/").lower() in ("cancel", "取消"):
        send(chat_id, f"已取消 fixture {fid} 的{label}。")
        return True
    if text.startswith("/"):
        send(chat_id, f"（已取消 fixture {fid} 的{label}输入，改为执行新命令）")
        return False
    if rec["kind"] == "custom":
        extra = focus.encode(rec["modes"], text[:config.FOCUS_TEXT_MAX_CHARS])
        result = _submit_analysis(chat_id, "精算", _run_sop, fid=fid,
                                  extra_instruction=extra, effort=rec["effort"],
                                  note=f"侧重：{focus.label(focus.parse(extra))[:120]}")
        send(chat_id, _submit_reply(result, f"收到自定义侧重，开始精算 fixture {fid} …", "精算"))
        return True
    if not text.strip():
        send(chat_id, f"自定义侧重不能为空，已取消 fixture {fid} 的{label}。")
        return True
    if rec["kind"] == "multi":
        result = _submit_analysis(chat_id, "全模型精算", _run_multi_sop, fid=fid,
                                  extra_instruction=text.strip()[:2000],
                                  note=f"侧重：{text.strip()[:120]}")
        send(chat_id, _submit_reply(
            result, f"收到全模型自定义侧重，开始精算 fixture {fid} …", "全模型精算"))
        return True
    result = _submit_analysis(chat_id, "全模型复盘", _run_multi_review, fid=fid,
                              extra_instruction=text.strip()[:2000],
                              note=f"侧重：{text.strip()[:120]}")
    send(chat_id, _submit_reply(
        result, f"收到自定义侧重，开始全模型复盘 fixture {fid} …", "全模型复盘"))
    return True


def _effort_prompt(chat_id: int) -> str:
    """当前身份重档主模型及其可选强度，供三个入口统一展示。"""
    visitor = not _is_admin(chat_id)
    model = llm_client.get_tier_model("heavy", visitor=visitor)
    if not model:
        return "当前模型：未配置（管理员尚未开放，精算会失败）"
    labels = [config.LLM_EFFORT_LABELS[eff]
              for eff in config.llm_model_efforts(model)
              if not visitor or eff in config.LLM_EFFORT_VISITOR_ALLOWED]
    return f"当前模型：{config.llm_model_label(model)}\n可选强度：{'、'.join(labels)}"


def _cmd_analyze(chat_id: int, args: list[str]) -> None:
    """第一步：展示盘口走势预览，附【基本面预分析 / 预设精算 / 自定义侧重】按钮。

    只读库做展示（秒回），不拉基本面、不跑任何 LLM——否则会占死该 chat 的
    per-chat 工作线程，导致分析期间其它命令与停止键无响应。基本面预分析改为
    「可选」：用户点 🧠 按钮才拉基本面 + 轻量模型预处理（提交到分析池、带停止键、
    可与精算并行）；直接点 🎯/✍️ 则跳过预分析进入 SOP（主 SOP 本就会自行读原始
    基本面，跳过预分析不影响精算质量，只是少一份给人看的预览）。
    """
    if not args or not args[0].isdigit():
        send(chat_id, "用法：/analyze &lt;fixture_id&gt;（id 见 /fixtures）")
        return
    # 访客每日 /analyze 限额（管理员不限）。无额度则提前拒绝，不浪费 API 拉基本面。
    if _analyze_quota_left(chat_id) <= 0:
        send(chat_id, f"⛔ 你今日的精算次数已用完（每日上限 "
                      f"{config.VISITOR_ANALYZE_DAILY_LIMIT} 次），请明天再试。")
        return
    fid = int(args[0])
    digest, meta = _odds_digest(fid)
    if not digest:
        send(chat_id, f"fixture {fid} 暂无盘口数据")
        return

    # 只发头部说明（队名/联赛/开球），不再逐节点罗列盘口大表——太冗长；
    # 完整盘口数据仍照常喂给 SOP 精算，展示精简不影响预测。
    send(chat_id, f"{meta['header']}\n"
                  f"已获取 {meta['nodes']} 个节点的盘口走势。", plain=False)

    if not analyzer.available():
        send(chat_id, "⚠️ 未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），"
                      "无法进行 SOP 精算预测，仅能查看上方数据。")
        return
    # 三个按钮：基本面预分析（可选、轻量模型）/ 预设精算 / 自定义侧重
    kb = {"inline_keyboard": [
        [{"text": "🧠 基本面预分析（可选）", "callback_data": f"afund:{fid}"}],
        [{"text": "🎯 预设精算", "callback_data": f"az:{fid}"},
         {"text": "✍️ 自定义侧重", "callback_data": f"ac:{fid}"}],
    ]}
    if _is_admin(chat_id):
        kb["inline_keyboard"].append(
            [{"text": "🧪 全模型交叉精算", "callback_data": f"am:{fid}"}])
    send(chat_id, "请选择下一步：\n"
                  "🧠 基本面预分析 = 先用轻量模型把两队近况/交锋/赛程/积分榜"
                  "分析成一份可读概述（可选、较慢，可随时停止；跑基本面时仍可发其它命令）；\n"
                  "🎯 预设精算 = 跳过预分析，直接按标准 SOP 跑结果预测；\n"
                  "✍️ 自定义侧重 = 选大小球 / 波胆 / 激进 / 保守，或补充一句信息。\n"
                  "🧪 全模型交叉精算 = 按职责调用所选模型分别分析，再合并并独立审计"
                  "（管理员功能；耗时约 10~20 分钟）。\n"
                  "🎯/✍️ 选完后再按当前重档模型选择可用的中英双语推理强度。\n"
                  "（预分析不影响精算质量——主 SOP 本就会自行研判原始基本面）", kb)


def _queue_hint(meta: dict | None, phase: str = "final") -> dict:
    """llm_client 同组排队的排序提示：已知开球时间（UTC 时间戳，未知排后）+ 阶段
    （final=出稿 / 合稿 / 审计 / 修复，优先于 module=专家模块）。不影响请求内容。"""
    from datetime import datetime
    raw = (meta or {}).get("commence_utc")
    try:
        kickoff = (datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
                   if raw else None)
    except ValueError:
        kickoff = None
    return {"kickoff": kickoff, "phase": phase}


def _run_fundamentals(chat_id: int, fid: int,
                      task_id: str = "",
                      cancel: "threading.Event | None" = None) -> None:
    """可选的【基本面预分析】：拉基本面 + 轻量模型流式预处理成可读概述。
    提交到分析池执行——期间该 chat 仍可发命令、点停止键，也可与精算并行。
    task_id/cancel：停止按钮（stopan:<task_id>）置位 cancel 后，在下一块流式数据收尾。
    失败/未配置/无数据则回退展示原始基本面数据（不阻断后续精算）。
    """
    from . import fundamentals
    stop_kb = {"inline_keyboard": [[
        {"text": "🛑 停止基本面预分析", "callback_data": f"stopan:{task_id}"}]]}
    progress = _Progress(chat_id, task_id, "🧠 正在拉取基本面数据…", stop_kb, cancel)

    # 基本面（读库 + 调 API，失败不阻断）。拉取前后各查一次中断。
    if cancel is not None and cancel.is_set():
        progress.update("🛑 已停止基本面预分析。", _NO_KB)
        return
    try:
        conn = db.get_conn()
        try:
            funds = fundamentals.build_fundamentals(conn, fid)
            meta = db.get_fixture_meta(conn, fid)
        finally:
            conn.close()
    except Exception as e:
        log.warning("基本面拉取失败: %s", e)
        funds = "（基本面拉取失败）"
        meta = None
    home = config.team_label(meta[6], meta[4]) if meta else "主队"
    away = config.team_label(meta[7], meta[5]) if meta else "客队"
    league = meta[2] if meta else ""

    if cancel is not None and cancel.is_set():
        progress.update("🛑 已停止基本面预分析。", _NO_KB)
        return

    # 无数据/拉取失败：直接回退展示原始文本，不跑轻量模型
    if not funds or funds.startswith("（基本面"):
        with _delivery(chat_id):
            progress.update("🧩 基本面（原始数据）", _NO_KB)
            _send_long(chat_id, _md_to_tg("🧩 基本面\n" + funds))
        return

    # 轻量模型流式预处理：每块检查中断，令停止键低延迟生效
    progress.update("🧠 正在分析基本面（轻量模型预处理，可停止）…", stop_kb)
    brief = None
    _visitor = not _is_admin(chat_id)
    _llm_audit(chat_id, "fundamentals", "balanced", fid=fid)
    for ev in analyzer.analyze_fundamentals_stream(funds, home, away, league,
                                                   visitor=_visitor):
        if cancel is not None and cancel.is_set():
            progress.update("🛑 已停止基本面预分析。", _NO_KB)
            return
        if ev[0] == "done":
            brief = ev[1]
        elif ev[0] == "error":
            # 轻量模型失败：回退展示原始基本面数据（仍有参考价值，不阻断精算）
            log.warning("基本面预分析失败，回退原始数据: %s", ev[1][:120])
            with _delivery(chat_id):
                progress.update("🧩 基本面（轻量模型预处理失败，展示原始数据）", _NO_KB)
                _send_long(chat_id, _md_to_tg("🧩 基本面\n" + funds))
            return

    with _delivery(chat_id):
        progress.update("🧩 基本面预分析完成：", _NO_KB)
        # 轻量模型输出常带 ### / ** 等 markdown 符号，TG 纯文本展示会露出，剥成干净文字
        _send_long(chat_id, _md_to_tg("🧩 基本面\n" + (brief or funds)))


_SEND_PARTIAL = "⚠️ 报告有分段未能发出（未重跑模型）；完整报告以归档为准。"


def _run_sop(chat_id: int, fid: int, extra_instruction: str = "",
             effort: str = "", task_id: str = "",
             cancel: "threading.Event | None" = None) -> None:
    """第二步：真正跑 SOP 精算。
    extra_instruction 非空时为用户自定义侧重（由 ✍️ 自定义触发，focus.encode 编码的
    模式 + 补充文字）。
    effort 为推理强度；具体可选值按当前模型能力表过滤后透传给 analyzer。
    task_id/cancel：本任务的中断句柄——停止按钮带 task_id，置位 cancel 后循环收尾。
    进度复用受理时那条带停止键的消息；定稿完成后先归档、再在本 chat 的发送锁内整份发出。
    """
    from . import fundamentals
    stop_kb = {"inline_keyboard": [[
        {"text": "🛑 停止精算", "callback_data": f"stopan:{task_id}"}]]}
    progress = _Progress(chat_id, task_id, f"⏳ 正在准备精算 fixture {fid} 的数据…",
                         stop_kb, cancel)
    if not analyzer.available():
        progress.update("未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），无法精算。", _NO_KB)
        return
    csv_str, meta = _build_csv(fid)
    if not csv_str:
        progress.update(f"fixture {fid} 暂无盘口数据，无法分析（未计入次数）", _NO_KB)
        return
    if cancel is not None and cancel.is_set():
        progress.update(f"🛑 已停止精算 fixture {fid}（尚未计次、未发出模型请求）。", _NO_KB)
        return

    # 访客每日限额权威卡点：确认有数据、真正发起 LLM 前原子占用一次
    ok, left = _reserve_quota(chat_id, analyze=1)
    if not ok:
        progress.update(
            "⛔ 额度记录失败，请稍后再试。" if left.get("error") else
            f"⛔ 你今日的精算次数已用完（每日上限 "
            f"{config.VISITOR_ANALYZE_DAILY_LIMIT} 次），请明天再试。", _NO_KB)
        return
    if "analyze" in left:
        send(chat_id, f"（本次精算已计入，今日剩余 {left['analyze']} 次）")

    # 重新拉基本面（与展示步独立，确保用最新数据）；赛前采集一次并存快照，
    # 精算收到的文本与快照里保存的是同一份
    funds, fund_flags = _formal_fundamentals(chat_id, fid, "analyze")
    _task_mark(task_id, "ready", fixture=fid)

    # 精算阶段不再用轻量模型预处理基本面：主 SOP 重档模型的 system prompt 已
    # 加载国家队/赛事情境/大小球等全套规则，有能力直接分析原始基本面并并入推算。
    # 故把原始基本面数据直接喂主 SOP，由重模型一次性完成基本面研判 + 盘口精算，
    # 省去一次轻量调用与等待。（第一步展示的轻量概述仅供用户预览，与此独立。）

    # 流式精算 + 原地进度播报
    focus_obj = focus.parse(extra_instruction)
    tag = "🎯预设" if focus_obj.empty else "✍️自定义"
    eff_label = config.LLM_EFFORT_LABELS.get(effort, "")
    if eff_label:
        tag += f"·{eff_label}"
    title = (f"⏳ 正在精算 {meta['home']} vs {meta['away']}"
             f"（{tag}，{_tier_model_label(chat_id)}，重档约 2~8 分钟）")
    if not focus_obj.empty:
        title += f"\n侧重：{focus.label(focus_obj)[:120]}"
    total = analyzer._TOTAL_STAGES
    done_stages: list[str] = []

    def progress_text(cur_n: int | None, cur_name: str | None) -> str:
        lines = [title, ""]
        for n in range(1, total + 1):
            name = analyzer._STAGE_NAMES[n]
            if n < (cur_n or 0) or name in done_stages:
                lines.append(f"✅ {n}. {name}")
            elif n == cur_n:
                lines.append(f"🔄 {n}. {name} …")
            else:
                lines.append(f"⬜ {n}. {name}")
        return "\n".join(lines)

    progress.update(progress_text(1, "数据提取"), stop_kb)
    report = None
    queued_shown = False
    _visitor = not _is_admin(chat_id)
    _llm_audit(chat_id, "analyze", "heavy", fid=fid, effort=effort)
    for ev in analyzer.analyze_stream(csv_str, funds, meta["home"],
                                      meta["away"], meta["league"],
                                      extra_instruction, effort,
                                      visitor=_visitor, purpose="prematch",
                                      task_id=task_id, cancel=cancel,
                                      queue_hint=_queue_hint(meta),
                                      **_pricing_kwargs(meta, fund_flags)):
        # 每块数据都检查中断：用户点了停止按钮就立即收尾（不再等 LLM 跑完）
        if cancel is not None and cancel.is_set():
            if progress:
                progress.update(title + "\n\n🛑 已按你的要求停止精算。", _NO_KB)
            else:
                send(chat_id, "🛑 已停止精算。")
            return
        if ev[0] == "stage":
            _, n, name = ev
            done_stages = [analyzer._STAGE_NAMES[i] for i in range(1, n)]
            progress.update(progress_text(n, name), stop_kb)
        elif ev[0] == "queued":
            # 重档并发已满：首次进入排队时提示一次（之后每 2s 的事件只用于检查停止键）
            if not queued_shown:
                queued_shown = True
                progress.update(title + "\n\n⏳ 排队中：该供应商的重档并发已满，"
                                        "前面的场次出完就开始。", stop_kb)
        elif ev[0] == "done":
            report = ev[1]
        elif ev[0] == "warning":
            send(chat_id, ev[1])
        elif ev[0] == "error":
            if progress:
                progress.update(f"❌ 精算失败：{ev[1]}", _NO_KB)
            else:
                send(chat_id, f"❌ 精算失败：{ev[1]}")
            return

    if not report:
        if cancel is not None and cancel.is_set():
            progress.update(title + "\n\n🛑 已按你的要求停止精算。", _NO_KB)
            return
        send(chat_id, "❌ 精算未产出报告，请稍后重试。")
        return
    _task_mark(task_id, "finalized")
    # 已定稿：进入不可撤销的正式交付（此后停止键不再生效；之前已请求停止则不归档不发送）
    if not _task_begin_delivery(task_id, cancel):
        progress.update(title + "\n\n🛑 已按你的要求停止精算（报告未发送、未归档）。", _NO_KB)
        return
    progress.update(title + "\n\n📤 已定稿，正在送达（无法再停止）…", _NO_KB)
    report = fundamentals.attach_snapshot_ref(report, fund_flags)
    # 置信度研究：同一份原稿存档一次；附注只拼在 TG 显示文本后，不写回 report
    research_note = confidence.record_prediction(
        report, kind="analyze", fixture_id=fid, meta=meta, admin=not _visitor,
        extra_instruction=extra_instruction)
    # 归档先于最终发送；归档写入不持发送锁
    path = _archive_report(meta, report, chat_id=chat_id, task_id=task_id)
    _task_mark(task_id, "archived", ok=bool(path))
    with _delivery(chat_id):
        progress.update(title + "\n\n✅ 全部 7 步完成，报告如下：", _NO_KB)
        sent_ok = _send_long(chat_id, _md_to_tg(report) + research_note)   # TG 显示纯文本；归档仍用原始 report
        if not sent_ok:
            send(chat_id, _SEND_PARTIAL)
        send(chat_id, _archive_receipt("报告", path))
    _task_mark(task_id, "delivered", complete=sent_ok)


def _audit_notice(audit: dict | None) -> str:
    """全模型审计未通过时发给用户的一句话（WP-9.4）；通过或无审计返回空串。
    质量分无法按基本面扣分核定时，另附一句「质量分未核实」。"""
    if not audit:
        return ""
    quality = audit.get("quality_unverified")
    quality_note = f"⚠️ 质量分未核实：{quality}" if quality else ""
    if audit.get("ok"):
        return quality_note
    blockers = multi_analyzer._audit_blockers(audit)
    if audit.get("audit_error") and not blockers:
        text = "⚠️ 审计未完成：审计模型链失败（详见报告末尾的执行记录）"
    else:
        text = f"⚠️ 审计未通过：{len(blockers)} 项阻断问题（详见报告末尾的执行记录）"
    if audit.get("repair_rejected"):
        text += "\n修复稿未通过验收，以下为原稿"
    return text + (f"\n{quality_note}" if quality_note else "")


def _send_audit_notice(chat_id: int, audit: dict | None) -> None:
    text = _audit_notice(audit)
    if text:
        send(chat_id, text, plain=True)


def _full_time_score(entry: dict | None) -> tuple[int, int] | None:
    """fetch_fixture_result 的全场比分（与 _fmt_result 同样读 entry["goals"]）；任一缺失返回 None。"""
    goals = (entry or {}).get("goals") or {}
    home, away = goals.get("home"), goals.get("away")
    if home is None or away is None:
        return None
    try:
        return int(home), int(away)
    except (TypeError, ValueError):
        return None


def _run_multi_sop(chat_id: int, fid: int, extra_instruction: str = "",
                   task_id: str = "",
                   cancel: "threading.Event | None" = None) -> None:
    """管理员专用全模型交叉精算。旧版 _run_sop 保持独立不变。
    进度复用受理消息；定稿后先归档，再在本 chat 的发送锁内整份发出。"""
    stop_kb = {"inline_keyboard": [[
        {"text": "🛑 停止全模型精算", "callback_data": f"stopan:{task_id}"}]]}
    progress = _Progress(chat_id, task_id, f"⏳ 正在准备全模型精算 fixture {fid} 的数据…",
                         stop_kb, cancel)
    if not _is_admin(chat_id):
        progress.update("⛔ 全模型交叉精算暂仅管理员可用。", _NO_KB)
        return
    if not analyzer.available():
        progress.update("未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），无法精算。", _NO_KB)
        return
    csv_str, meta = _build_csv(fid)
    if not csv_str:
        progress.update(f"fixture {fid} 暂无盘口数据，无法精算", _NO_KB)
        return
    if cancel is not None and cancel.is_set():
        progress.update("🛑 已停止全模型交叉精算。", _NO_KB)
        return

    snapshot = multi_analyzer.profile_snapshot("analyze")
    tasks = [snapshot[task["id"]] for task in config.FULL_CONSULT_TASKS]
    from . import fundamentals, goals_model
    funds, fund_flags = _formal_fundamentals(chat_id, fid, "consult")

    states = goals_model.states_from_csv(csv_str)
    goals_block = goals_model.format_states_block(states)
    labels = {task["id"]: task["label"] for task in tasks}
    statuses = {task_id: "⬜" for task_id in labels}
    display_models = {task["id"]: task["model"]
                      for task in tasks}
    display_efforts = {task["id"]: task["effort"] for task in tasks}
    display_results = {}
    statuses.update({"synthesis": "⬜", "audit": "⬜"})
    title = (f"⏳ 全模型交叉精算：{meta['home']} vs {meta['away']}\n"
             f"共 {len(tasks) + 2} 个职责，使用已保存的精算模型与推理强度（约 10~20 分钟）")
    repairing = {"on": False}

    def progress_text() -> str:
        lines = [title, ""]
        for task in tasks:
            result = display_results.get(task["id"])
            note = " — " + multi_analyzer.execution_note(result) if result else ""
            last = "最后尝试 " if result and result.get("status") == "error" else ""
            lines.append(f"{statuses[task['id']]} {task['label']} "
                         f"({last}{display_models[task['id']] or '未执行'} / "
                         f"{display_efforts[task['id']] or '模型默认'}){note}")
        lines.append(f"{statuses['synthesis']} 最终合并模型链")
        lines.append(f"{statuses['audit']} 最终审计模型链")
        if repairing["on"]:
            lines.append("🛠 修复中（只改审计指出的阻断问题，验收通过才替换原稿）")
        return "\n".join(lines)

    _task_mark(task_id, "ready", fixture=fid)
    progress.update(progress_text(), stop_kb)
    _llm_audit(chat_id, "full-consult", "heavy", fid=fid)

    def on_progress(kind: str, result: dict | None) -> None:
        if kind == "module" and result:
            display_results[result["id"]] = result
            status = "✅" if result.get("status") == "ok" else "❌"
            statuses[result["id"]] = status
            display_models[result["id"]] = result.get(
                "model", display_models[result["id"]])
            display_efforts[result["id"]] = result.get(
                "effort", display_efforts[result["id"]])
        elif kind == "synthesis_rescue":
            statuses["synthesis"] = "🛟"
        elif kind == "synthesis" and statuses["synthesis"] != "🛟":
            statuses["synthesis"] = "🔄"
        elif kind == "audit":
            statuses["synthesis"] = "✅"
            statuses["audit"] = "🔄"
            repairing["on"] = False
        elif kind == "repair":
            statuses["audit"] = "⚠️"
            repairing["on"] = True
        elif kind == "warning":
            log.warning("全模型精算预警：%s", result)
        progress.update(progress_text(), stop_kb)     # 内容与键盘都没变时不重复编辑

    report, summary = multi_analyzer.run(
        csv_str, funds, meta["home"], meta["away"], meta["league"],
        goals_block=goals_block, extra_instruction=extra_instruction,
        cancel=cancel, progress=on_progress, settings=snapshot,
        queue_hint=_queue_hint(meta),
        **_pricing_kwargs(meta, fund_flags),
    )
    if cancel is not None and cancel.is_set():
        progress.update(title + "\n\n🛑 已按你的要求停止全模型精算。", _NO_KB)
        return
    if not report:
        error = summary.get("error", "未产出报告")
        if progress:
            progress.update(f"❌ 全模型精算失败：{error}", _NO_KB)
        else:
            send(chat_id, f"❌ 全模型精算失败：{error}")
        return
    _task_mark(task_id, "finalized")
    if not _task_begin_delivery(task_id, cancel):
        progress.update(title + "\n\n🛑 已按你的要求停止全模型精算（报告未发送、未归档）。", _NO_KB)
        return
    statuses["synthesis"] = "✅"
    statuses["audit"] = "✅" if (summary.get("audit") or {}).get("ok") else "⚠️"
    done_text = (title + "\n\n" + "\n".join(
                     f"{statuses[t['id']]} {t['label']}"
                     + (" — " + multi_analyzer.execution_note(display_results[t["id"]])
                        if t["id"] in display_results else "")
                     for t in tasks)
                 + f"\n{statuses['synthesis']} 最终合并模型链"
                 + f"\n{statuses['audit']} 最终审计模型链")
    progress.update(done_text + "\n\n📤 已定稿，正在送达（无法再停止）…", _NO_KB)
    report = fundamentals.attach_snapshot_ref(report, fund_flags)
    research_note = confidence.record_prediction(
        report, kind="consult", fixture_id=fid, meta=meta, admin=True,
        extra_instruction=extra_instruction)
    path = _archive_report(meta, report, suffix="consult", chat_id=chat_id, task_id=task_id)
    _task_mark(task_id, "archived", ok=bool(path))
    with _delivery(chat_id):
        progress.update(done_text, _NO_KB)
        _send_audit_notice(chat_id, summary.get("audit"))
        sent_ok = _send_long(chat_id, _md_to_tg(report) + research_note)
        if not sent_ok:
            send(chat_id, _SEND_PARTIAL)
        send(chat_id, _archive_receipt("全模型精算报告", path))
    _task_mark(task_id, "delivered", complete=sent_ok)


# ─── /parlay 3串1串关（Beta）─────────────────────────────────────────────────
def _parlay_quota_left(chat_id: int) -> int:
    """该 chat 今日剩余串关次数。管理员/未设限返回大数。"""
    limit = config.VISITOR_PARLAY_DAILY_LIMIT
    if _is_admin(chat_id) or limit <= 0:
        return 1 << 30
    conn = db.get_conn()
    try:
        used = db.get_parlay_used(conn, chat_id, _today_cst())
    finally:
        conn.close()
    return max(0, limit - used)


def _analyze_leg(chat_id: int, fid: int, effort: str,
                 progress_cb, cancel, task_id: str = "") -> tuple[str | None, dict | None]:
    """跑单腿精算（复用单场链路，但不碰配额——配额由串关统一记）。
    progress_cb(stage_n, stage_name) 用于串关统一进度显示。
    返回 (report, meta)；失败返回 (None, meta_or_None)。可被 cancel 中断。
    串关单腿不带固定缓存键（只对普通赛前预设 / 自定义精算试验）。"""
    from . import fundamentals
    csv_str, meta = _build_csv(fid)
    if not csv_str:
        return None, None
    # 每条腿各存自己 fixture 的快照，引用随该腿报告归档，腿之间不串数据
    funds, fund_flags = _formal_fundamentals(chat_id, fid, "parlay_leg")

    _visitor = not _is_admin(chat_id)
    _llm_audit(chat_id, "parlay-leg", "heavy", fid=fid, effort=effort)
    report = None
    for ev in analyzer.analyze_stream(csv_str, funds, meta["home"],
                                      meta["away"], meta["league"],
                                      "", effort, visitor=_visitor,
                                      task_id=task_id, cancel=cancel,
                                      queue_hint=_queue_hint(meta),
                                      **_pricing_kwargs(meta, fund_flags)):
        if cancel is not None and cancel.is_set():
            return None, meta
        if ev[0] == "stage":
            progress_cb(ev[1], ev[2])
        elif ev[0] == "done":
            report = ev[1]
        elif ev[0] == "warning":
            send(chat_id, f"串关腿 {fid}：{ev[1]}")
        elif ev[0] == "error":
            log.warning("串关腿 %s 精算出错: %s", fid, ev[1])
            return None, meta
    if report and not (cancel is not None and cancel.is_set()):
        report = fundamentals.attach_snapshot_ref(report, fund_flags)
        # 串关单腿只存档，不产生附注，也绝不把研究结果传给串关裁判
        confidence.record_prediction(report, kind="parlay_leg", fixture_id=fid, meta=meta,
                                     admin=not _visitor)
    elif cancel is not None and cancel.is_set():
        return None, meta
    return report, meta


def _cmd_parlay(chat_id: int, args: list[str]) -> None:
    """/parlay <id1> <id2> <id3> —— 现场跑 3 场单场精算再做 3串1 裁判（Beta）。"""
    from . import parlay
    n = config.PARLAY_LEGS
    ids = [a for a in args if a.isdigit()]
    if len(args) != n or len(ids) != n:
        send(chat_id, f"用法：/parlay &lt;id1&gt; &lt;id2&gt; &lt;id3&gt;"
                      f"（{n} 个场次号，空格分隔，id 见 /fixtures）\n"
                      f"{config.PARLAY_BETA_NOTICE}")
        return
    fids = [int(x) for x in ids]
    if len(set(fids)) != n:
        send(chat_id, "⚠️ 三腿必须是不同比赛（同场腿属相关性套利，须另算）。")
        return
    if not analyzer.available():
        send(chat_id, "未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），无法串关。")
        return

    # 配额预检（消费前）：串关专属 ≥1 且共享 analyze 桶 ≥ 腿数
    if _parlay_quota_left(chat_id) <= 0:
        send(chat_id, f"⛔ 你今日的串关次数已用完（每日上限 "
                      f"{config.VISITOR_PARLAY_DAILY_LIMIT} 次），请明天再试。")
        return
    if _analyze_quota_left(chat_id) < n:
        send(chat_id, f"⛔ 串关需 {n} 次精算额度，你今日剩余不足"
                      f"（剩 {_analyze_quota_left(chat_id)} 次）。串关与单场共享每日额度。")
        return

    # 确认三腿都有盘口数据（无数据不消费配额）
    missing = [str(f) for f in fids if not _build_csv(f)[0]]
    if missing:
        send(chat_id, f"以下场次暂无盘口数据，无法串关：{', '.join(missing)}")
        return

    result = _submit_analysis(chat_id, "串关", _run_parlay, fids=fids, effort="")
    if result.status != "accepted":
        send(chat_id, "⚠️ " + _submit_reply(result, "", "串关"))


def _run_parlay(chat_id: int, fids: list[int], effort: str = "",
                task_id: str = "", cancel: "threading.Event | None" = None) -> None:
    """串关执行：顺序跑 3 腿 + 抽取决策 + 确定性裁判。配额在此统一、原子地消费一次
    （精算桶 PARLAY_LEGS + 串关桶 1，要么都扣要么都不扣）。"""
    from . import parlay
    effort = effort or config.LLM_EFFORT_DEFAULT
    n = config.PARLAY_LEGS
    visitor = not _is_admin(chat_id)        # 本次身份：单腿抽取决策时显式传入
    stop_kb = {"inline_keyboard": [[
        {"text": "🛑 停止串关", "callback_data": f"stopan:{task_id}"}]]}
    title = f"⏳ 3串1 串关精算（{_tier_model_label(chat_id)}，约 3~9 分钟）"
    progress = _Progress(chat_id, task_id, f"{config.PARLAY_BETA_NOTICE}\n\n{title}\n\n"
                                           f"准备跑 {n} 场单场精算…", stop_kb, cancel)
    if cancel is not None and cancel.is_set():
        progress.update(title + "\n\n🛑 已停止串关（未计次）。", _NO_KB)
        return

    # 原子占用（提交到真正开跑之间可能已被其它任务扣额；不足则两桶都不变）
    ok, left = _reserve_quota(chat_id, analyze=n, parlay=1)
    if not ok:
        progress.update("⛔ 额度记录失败，请稍后再试。" if left.get("error") else
                        "⛔ 串关额度不足（可能刚被其它任务占用），请稍后再试。", _NO_KB)
        return
    if visitor and left:
        send(chat_id, f"（本次串关已计入：串关剩 {left.get('parlay', '不限')} 次、"
                      f"精算额度剩 {left.get('analyze', '不限')} 次）")

    legs: list[dict] = []
    for i, fid in enumerate(fids):
        if cancel is not None and cancel.is_set():
            progress.update(title + "\n\n🛑 已停止串关。", _NO_KB)
            return
        state = {"n": 1, "name": "数据提取"}

        def progress_cb(sn, name, _i=i, _fid=fid, _st=state):
            _st["n"], _st["name"] = sn, name
            progress.update(f"{title}\n\n腿 {_i+1}/{n}（fixture {_fid}）："
                            f"第 {sn}/{analyzer._TOTAL_STAGES} 步 · {name} …", stop_kb)

        report, meta = _analyze_leg(chat_id, fid, effort, progress_cb, cancel, task_id=task_id)
        if cancel is not None and cancel.is_set():
            progress.update(title + "\n\n🛑 已停止串关。", _NO_KB)
            return
        if not report or not meta:
            if progress:
                progress.update(f"❌ 腿 {i+1}（fixture {fid}）精算失败，串关中止。"
                                f"\n（配额已消费）", _NO_KB)
            else:
                send(chat_id, f"❌ 腿 {i+1}（fixture {fid}）精算失败，串关中止。")
            return
        # 单腿报告照常发 + 归档（访客也拿到 3 份单场报告）；先归档再整份发送
        path = _archive_report(meta, report, chat_id=chat_id, task_id=task_id)
        with _delivery(chat_id):
            if not _send_long(chat_id, _md_to_tg(report)):
                send(chat_id, _SEND_PARTIAL)
            send(chat_id, _archive_receipt(f"腿 {i+1} 报告", path))

        # analyzer 保持串关 dict 契约；shadow 异步且不改输入，LLM fallback 仍传本次身份。
        _llm_audit(chat_id, "parlay-extract", "balanced", fid=fid)
        dec = analyzer.extract_decision(
            report, meta["home"], meta["away"], visitor=visitor)
        if dec is None:
            if progress:
                progress.update(f"❌ 腿 {i+1} 决策抽取失败，串关判定不可用。"
                                f"\n（配额已消费；单场报告见上）", _NO_KB)
            else:
                send(chat_id, f"❌ 腿 {i+1} 决策抽取失败，串关判定不可用。")
            return
        dec.update({"fid": fid, "home": meta["home"], "away": meta["away"]})
        legs.append(dec)

    # 三腿齐 → 确定性裁判
    if not _task_begin_delivery(task_id, cancel):
        progress.update(title + "\n\n🛑 已停止串关（串关结论未发送）。", _NO_KB)
        return
    verdict = parlay.evaluate(legs)
    report_md = parlay.render_report(verdict)
    # 合并结论归档（版本目录用有序三腿组成的标识）
    p_meta = {"home": f"parlay_{fids[0]}", "away": f"{fids[1]}_{fids[2]}",
              "league": "3串1", "kick_cst": _today_cst(),
              "version_id": "parlay_" + "_".join(str(f) for f in fids)}
    path = _archive_report(p_meta, report_md, suffix="parlay", chat_id=chat_id,
                           task_id=task_id)
    with _delivery(chat_id):
        progress.update(title + "\n\n✅ 三腿精算完成，串关裁判如下：", _NO_KB)
        if not _send_long(chat_id, _md_to_tg(report_md)):
            send(chat_id, _SEND_PARTIAL)
        send(chat_id, _archive_receipt("串关结论", path))


def _cmd_review(chat_id: int, args: list[str]) -> None:
    """复盘入口：旧版三种模式继续选 effort；管理员另有全模型复盘。"""
    if not args or not args[0].isdigit():
        send(chat_id, "用法：/review &lt;fixture_id&gt;（对已结束的比赛复盘）")
        return
    if not analyzer.available():
        send(chat_id, "未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），无法复盘。")
        return
    fid = int(args[0])
    # 盘口数据校验（读库，无 API 成本）；是否结束的校验留给 _run_review（它要拉结果）
    csv_str, _ = _build_csv(fid)
    if not csv_str:
        send(chat_id, f"fixture {fid} 暂无盘口数据，无法复盘")
        return
    kb = {"inline_keyboard": [[
        {"text": "🔮 只盲推", "callback_data": f"rm:b:{fid}"},
        {"text": "🎬 只对照", "callback_data": f"rm:c:{fid}"},
        {"text": "🔁 两步全跑", "callback_data": f"rm:a:{fid}"},
    ]]}
    if _is_admin(chat_id):
        kb["inline_keyboard"].append([
            {"text": "🧪 全模型交叉复盘", "callback_data": f"rmx:{fid}"},
        ])
    send(chat_id, "🔬 复盘方式：\n"
                  "🔮 只盲推 = 只凭盘口正向跑 SOP 出预判（不看比分，归档备用）；\n"
                  "🎬 只对照 = 读已归档的盲推预判 + 揭晓比分做归因（需先跑过盲推）；\n"
                  "🔁 两步全跑 = 盲推 + 对照连跑（默认）。\n"
                  "🧪 全模型交叉复盘 = 全模型盲推后再揭晓比分，由各模型分模块归因"
                  "（管理员功能，自动分配强度）。\n"
                  "旧版三种模式选完后再选推理强度；全模型模式自动分配。", kb)


def _run_review(chat_id: int, fid: int, effort: str = "",
                sub_mode: str = "all", task_id: str = "",
                cancel: "threading.Event | None" = None) -> None:
    """对已结束的比赛做复盘。sub_mode 三选一：
      "blind"   只跑第一步盲推（仅凭盘口正向跑 SOP 得预判）→ 归档 _review_blind.md
      "compare" 只跑第二步对照（从归档读盲推预判 + 揭晓比分做归因）→ 归档 _review.md
      "all"     两步全跑（盲推 + 对照，合并归档 _review.md）——默认
    effort 为推理强度，同时用于两遍。
    task_id/cancel：本任务的中断句柄——停止按钮带 task_id，置位后当前流式遍收尾。"""
    stop_kb = {"inline_keyboard": [[
        {"text": "🛑 停止复盘", "callback_data": f"stopan:{task_id}"}]]}
    from . import api_client
    # 受理消息：复用为第一条进度（盲推，或只对照时的对照进度）
    first = _Progress(chat_id, task_id, f"⏳ 正在准备复盘 fixture {fid} …", stop_kb, cancel)
    if not analyzer.available():
        first.update("未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），无法复盘。", _NO_KB)
        return
    _visitor = not _is_admin(chat_id)   # 访客复盘用访客那份模型
    _llm_audit(chat_id, f"review-{sub_mode}", "heavy", fid=fid, effort=effort)
    csv_str, meta = _build_csv(fid)
    if not csv_str:
        first.update(f"fixture {fid} 暂无盘口数据，无法复盘", _NO_KB)
        return

    # 只对照时需要比分与已有盲推预判；只盲推时都不需要。按 sub_mode 分别准备。
    result_text = None
    forecast = None
    score = None
    if sub_mode in ("all", "compare"):
        # 实时拉最终结果（不入库，复盘一次性使用）
        entry = api_client.fetch_fixture_result(fid)
        if not entry:
            first.update(f"无法拉取 fixture {fid} 的结果（API 无返回）", _NO_KB)
            return
        result_text, short = _fmt_result(entry)
        score = _full_time_score(entry)
        finished = {"FT", "AET", "PEN"}
        if result_text is None or short not in finished:
            first.update(f"⚠️ fixture {fid} 尚未结束（状态：{short or '未知'}），"
                         f"无法复盘。请在比赛结束后再试。", _NO_KB)
            return
    if sub_mode == "compare":
        # 跳过盲推，从归档读第一步预判
        forecast = _load_blind_forecast(meta, chat_id)
        if not forecast:
            first.update("⚠️ 未找到该场的盲推预判归档，无法只跑对照。\n"
                         "请先用「只盲推」或「两步全跑」生成预判后再试。", _NO_KB)
            return
        send(chat_id, "📄 已读取归档的盲推预判，直接进入第二步对照…")

    # ── 第一遍：盲推（只喂盘口，不给比分），正向跑 SOP 7 步 ──（compare 跳过）
    if sub_mode in ("all", "blind"):
        send(chat_id, f"🔬 第一步【盲推】：不看比分，仅凭盘口正向跑 SOP "
                      f"得赛前预判（{_tier_model_label(chat_id)}，约 1~3 分钟）…")
        blind_title = f"⏳ 第一步·盲推 {meta['home']} vs {meta['away']}（不看结果）"
        total_a = analyzer._TOTAL_STAGES

        def blind_progress(cur_n: int | None, cur_name: str | None) -> str:
            lines = [blind_title, ""]
            for n in range(1, total_a + 1):
                name = analyzer._STAGE_NAMES[n]
                if cur_n and n < cur_n:
                    lines.append(f"✅ {n}. {name}")
                elif n == cur_n:
                    lines.append(f"🔄 {n}. {name} …")
                else:
                    lines.append(f"⬜ {n}. {name}")
            return "\n".join(lines)

        msg_a = first
        msg_a.update(blind_progress(1, analyzer._STAGE_NAMES[1]), stop_kb)
        for ev in analyzer.review_blind_stream(csv_str, meta["home"],
                                               meta["away"], meta["league"],
                                               effort, visitor=_visitor,
                                               task_id=task_id, cancel=cancel,
                                               queue_hint=_queue_hint(None)):
            if cancel is not None and cancel.is_set():
                if msg_a:
                    msg_a.update(blind_title + "\n\n🛑 已按你的要求停止复盘。", _NO_KB)
                else:
                    send(chat_id, "🛑 已停止复盘。")
                return
            if ev[0] == "stage":
                msg_a.update(blind_progress(ev[1], ev[2]), stop_kb)
            elif ev[0] == "done":
                forecast = ev[1]
            elif ev[0] == "warning":
                send(chat_id, ev[1])
            elif ev[0] == "error":
                if msg_a:
                    msg_a.update(f"❌ 盲推失败：{ev[1]}", _NO_KB)
                else:
                    send(chat_id, f"❌ 盲推失败：{ev[1]}")
                return
        if not forecast:
            if cancel is not None and cancel.is_set():
                msg_a.update(blind_title + "\n\n🛑 已按你的要求停止复盘。", _NO_KB)
                return
            send(chat_id, "❌ 盲推未产出预判，复盘中止。")
            return
        if sub_mode == "blind" and not _task_begin_delivery(task_id, cancel):
            msg_a.update(blind_title + "\n\n🛑 已按你的要求停止复盘（预判未发送、未归档）。", _NO_KB)
            return
        blind_path = (_archive_report(meta, forecast, suffix="review_blind",
                                      chat_id=chat_id, task_id=task_id)
                      if sub_mode == "blind" else None)
        with _delivery(chat_id):
            msg_a.update(blind_title + "\n\n✅ 盲推完成，预判如下：", _NO_KB)
            if not _send_long(chat_id, _md_to_tg("🔮 第一步·盲推预判\n\n" + forecast)):
                send(chat_id, _SEND_PARTIAL)
            if sub_mode == "blind":
                # 只盲推：归档预判后结束，不跑对照
                send(chat_id, _archive_receipt("盲推预判", blind_path)
                     + ("\n（之后可用「只对照」揭晓比分做归因）" if blind_path else ""))
        if sub_mode == "blind":
            return

    # ── 基本面（仅供第二遍对照归因，盲推刻意不看）──
    # 只读赛前快照（不在已知比分后重新拉当前排名/伤停）：有快照 → 轻量模型预处理成研判；
    # 没有快照 → 不调模型，直接把缺失说明交给归因阶段。
    raw_funds, fund_flags = _review_fundamentals(meta, fid, chat_id, ("report", "consult"))
    fund_brief = raw_funds
    if (fund_flags.get("snapshot") or {}).get("status") == "replayed":
        send(chat_id, "🧠 正在分析基本面（供对照归因）…")
        brief, ok = analyzer.analyze_fundamentals(
            raw_funds, meta["home"], meta["away"], meta["league"],
            visitor=_visitor)
        # 成功用研判；失败回退原始数据（仍可供归因，只是未经方法论提炼）
        fund_brief = brief if ok else raw_funds

    # 进第二遍前检查中断（盲推刚跑完、基本面预处理也可能耗时，先给一次退出机会）
    if cancel is not None and cancel.is_set():
        send(chat_id, "🛑 已停止复盘（盲推已完成，未继续对照）。")
        return

    # ── 第二遍：揭晓比分，对照归因（6 步）──
    send(chat_id, "🎬 第二步【对照】：揭晓真实比分，对照盲推预判做归因复盘…")
    title = (f"⏳ 第二步·对照复盘 {meta['home']} vs {meta['away']}\n"
             f"{result_text.splitlines()[0]}\n（{_tier_model_label(chat_id)}，约 1~3 分钟）")
    total = analyzer._REVIEW_TOTAL_STAGES

    def progress_text(cur_n: int | None) -> str:
        lines = [title, ""]
        for n in range(1, total + 1):
            name = analyzer._REVIEW_STAGE_NAMES[n]
            if n < (cur_n or 0):
                lines.append(f"✅ {n}. {name}")
            elif n == cur_n:
                lines.append(f"🔄 {n}. {name} …")
            else:
                lines.append(f"⬜ {n}. {name}")
        return "\n".join(lines)

    if sub_mode == "compare":
        msg_id = first                       # 只对照：受理消息直接显示对照进度
        msg_id.update(progress_text(1), stop_kb)
    else:
        msg_id = _Progress(chat_id, "", progress_text(1), stop_kb, cancel)
    report = None
    for ev in analyzer.review_stream(csv_str, forecast, result_text,
                                     meta["home"], meta["away"], meta["league"],
                                     effort, fund_brief, visitor=_visitor,
                                     score=score, task_id=task_id, cancel=cancel,
                                     queue_hint=_queue_hint(None)):
        if cancel is not None and cancel.is_set():
            if msg_id:
                msg_id.update(title + "\n\n🛑 已按你的要求停止复盘。", _NO_KB)
            else:
                send(chat_id, "🛑 已停止复盘。")
            return
        if ev[0] == "stage":
            msg_id.update(progress_text(ev[1]), stop_kb)
        elif ev[0] == "done":
            report = ev[1]
        elif ev[0] == "warning":
            send(chat_id, ev[1])
        elif ev[0] == "error":
            if msg_id:
                msg_id.update(f"❌ 对照复盘失败：{ev[1]}", _NO_KB)
            else:
                send(chat_id, f"❌ 对照复盘失败：{ev[1]}")
            return

    if not report:
        if cancel is not None and cancel.is_set():
            msg_id.update(title + "\n\n🛑 已按你的要求停止复盘。", _NO_KB)
            return
        send(chat_id, "❌ 对照复盘未产出报告，请稍后重试。")
        return
    if not _task_begin_delivery(task_id, cancel):
        msg_id.update(title + "\n\n🛑 已按你的要求停止复盘（报告未发送、未归档）。", _NO_KB)
        return
    # 归档：盲推预判 + 对照复盘合并存一份（先归档，再整份发送）
    full = ("# 第一步·盲推预判（不看比分）\n\n" + forecast
            + "\n\n---\n\n# 第二步·对照复盘\n\n" + report)
    path = _archive_report(meta, full, suffix="review", chat_id=chat_id, task_id=task_id)
    with _delivery(chat_id):
        msg_id.update(title + "\n\n✅ 全部 6 步完成，复盘如下：", _NO_KB)
        if not _send_long(chat_id, _md_to_tg(report)):   # TG 纯文本；归档 full 仍用原始 md
            send(chat_id, _SEND_PARTIAL)
        send(chat_id, _archive_receipt("复盘", path))

    # 复盘后可选：把教训沉淀进规则库（仅管理员；不自动跑，用户点按钮才归档）。
    # 教训库是核心规则资产，故不开放给访客。用 token 缓存整篇报告避免塞进 callback_data。
    if _is_admin(chat_id):
        token = uuid.uuid4().hex[:12]
        with _lesson_lock:
            _lesson_pending[token] = {"report": report, "meta": meta}
        send(chat_id,
             "是否把本场复盘沉淀为一条【实战教训】归入规则库？\n"
             "（LLM 会把复盘提炼成教训卡，写入 rules/实战教训/，供日后精算防错参考）",
             {"inline_keyboard": [[
                 {"text": "📚 归档为实战教训", "callback_data": f"ls:{token}:go"},
                 {"text": "跳过", "callback_data": f"ls:{token}:no"},
             ]]})


def _run_multi_review(chat_id: int, fid: int, extra_instruction: str = "",
                      task_id: str = "",
                      cancel: "threading.Event | None" = None) -> None:
    """管理员专用全模型复盘：全模型盲推后才把赛果交给全模型对照阶段。"""
    stop_kb = {"inline_keyboard": [[
        {"text": "🛑 停止全模型复盘", "callback_data": f"stopan:{task_id}"}]]}
    progress = _Progress(chat_id, task_id, f"⏳ 正在准备全模型复盘 fixture {fid} …",
                         stop_kb, cancel)
    if not _is_admin(chat_id):
        progress.update("⛔ 全模型交叉复盘暂仅管理员可用。", _NO_KB)
        return
    if not analyzer.available():
        progress.update("未配置 LLM（.env 缺 LLM_ROUTE_ENDPOINTS），无法复盘。", _NO_KB)
        return
    snapshot = multi_analyzer.profile_snapshot("review")
    task_count = len(config.FULL_CONSULT_TASKS)
    csv_str, meta = _build_csv(fid)
    if not csv_str:
        progress.update(f"fixture {fid} 暂无盘口数据，无法复盘", _NO_KB)
        return

    entry = api_client.fetch_fixture_result(fid)
    if not entry:
        progress.update(f"无法拉取 fixture {fid} 的结果（API 无返回）", _NO_KB)
        return
    result_text, short = _fmt_result(entry)
    score = _full_time_score(entry)
    if result_text is None or short not in {"FT", "AET", "PEN"}:
        progress.update(f"⚠️ fixture {fid} 尚未结束（状态：{short or '未知'}），"
                        "无法复盘。请在比赛结束后再试。", _NO_KB)
        return

    from . import fundamentals, goals_model
    states = goals_model.states_from_csv(csv_str)
    goals_block = goals_model.format_states_block(states)
    title = f"⏳ 全模型交叉复盘：{meta['home']} vs {meta['away']}（两步合计约 20~40 分钟）"
    phase = {"name": "第一阶段·全模型盲推", "done": 0}

    def progress_text() -> str:
        return (
            f"{title}\n\n"
            f"🔄 {phase['name']}\n"
            f"已完成专家模块：{phase['done']}/{task_count}\n"
            "赛果只会在第二阶段揭晓。"
        )

    msg_id = progress
    msg_id.update(progress_text(), stop_kb)
    _llm_audit(chat_id, "full-review", "heavy", fid=fid)

    def on_blind_progress(kind: str, result: dict | None) -> None:
        if kind == "module" and result:
            phase["done"] += 1
        elif kind == "synthesis":
            phase["name"] = "第一阶段·最终合并模型链盲推"
        elif kind == "audit":
            phase["name"] = "第一阶段·盲推审计中"
        elif kind == "repair":
            phase["name"] = "第一阶段·🛠 盲推修复中"
        msg_id.update(progress_text(), stop_kb)

    blind_focus = (
        "这是赛后复盘的第一阶段盲推：当前严禁使用或猜测实际比分，"
        "只按赛前盘口正向执行SOP。"
    )
    if extra_instruction.strip():
        blind_focus += "\n用户复盘侧重：" + extra_instruction.strip()
    # 盲推说明不是用户侧重：不解析侧重模式、不要求第 9 节、不改盲推的定稿与注额
    forecast, blind_summary = multi_analyzer.run(
        csv_str, "", meta["home"], meta["away"], meta["league"],
        goals_block=goals_block, extra_instruction=blind_focus,
        cancel=cancel, progress=on_blind_progress, profile="review", settings=snapshot,
        apply_focus_modes=False, count_explore=False, queue_hint=_queue_hint(None),
    )
    if cancel is not None and cancel.is_set():
        msg_id.update(title + "\n\n🛑 已停止全模型复盘。", _NO_KB)
        return
    if not forecast:
        error = blind_summary.get("error", "盲推未产出")
        msg_id.update(f"❌ 全模型盲推失败：{error}", _NO_KB)
        return
    with _delivery(chat_id):
        _send_audit_notice(chat_id, blind_summary.get("audit"))
        if not _send_long(chat_id, _md_to_tg("🔮 第一步·全模型盲推预判\n\n" + forecast)):
            send(chat_id, _SEND_PARTIAL)

    # 盲推完成之后才读赛前基本面快照并进入赛果归因，保持两阶段边界；
    # 不在已知比分后重新拉取当前排名/伤停。
    raw_funds, _ = _review_fundamentals(meta, fid, chat_id, ("consult", "report"))

    phase.update({"name": "第二阶段·全模型对照归因", "done": 0})
    msg_id.update(progress_text(), stop_kb)

    def on_review_progress(kind: str, result: dict | None) -> None:
        if kind == "review_module" and result:
            phase["done"] += 1
        elif kind == "review_synthesis":
            phase["name"] = "第二阶段·最终合并模型链复盘"
        elif kind == "review_audit":
            phase["name"] = "第二阶段·复盘审计中"
        elif kind == "review_repair":
            phase["name"] = "第二阶段·🛠 复盘修复中"
        msg_id.update(progress_text(), stop_kb)

    report, review_summary = multi_analyzer.run_review(
        csv_str, forecast, result_text, raw_funds,
        meta["home"], meta["away"], meta["league"],
        goals_block=goals_block, extra_instruction=extra_instruction,
        cancel=cancel, progress=on_review_progress, settings=snapshot,
        score=score, queue_hint=_queue_hint(None),
    )
    if cancel is not None and cancel.is_set():
        msg_id.update(title + "\n\n🛑 已停止全模型复盘。", _NO_KB)
        return
    if not report:
        error = review_summary.get("error", "对照复盘未产出")
        msg_id.update(f"❌ 全模型对照复盘失败：{error}", _NO_KB)
        return
    if not _task_begin_delivery(task_id, cancel):
        msg_id.update(title + "\n\n🛑 已停止全模型复盘（报告未发送、未归档）。", _NO_KB)
        return

    full = ("# 第一步·全模型盲推预判（不看比分与基本面）\n\n"
            + forecast
            + "\n\n---\n\n# 第二步·全模型对照复盘\n\n"
            + report)
    path = _archive_report(
        meta, full, suffix="review_consult", chat_id=chat_id, task_id=task_id)
    with _delivery(chat_id):
        msg_id.update(title + "\n\n✅ 全模型盲推与对照复盘完成。", _NO_KB)
        _send_audit_notice(chat_id, review_summary.get("audit"))
        if not _send_long(chat_id, _md_to_tg(report)):
            send(chat_id, _SEND_PARTIAL)
        send(chat_id, _archive_receipt("全模型复盘", path))

    token = uuid.uuid4().hex[:12]
    with _lesson_lock:
        _lesson_pending[token] = {"report": report, "meta": meta}
    send(chat_id,
         "是否把本场全模型复盘沉淀为一条【实战教训】归入规则库？",
         {"inline_keyboard": [[
             {"text": "📚 归档为实战教训", "callback_data": f"ls:{token}:go"},
             {"text": "跳过", "callback_data": f"ls:{token}:no"},
         ]]})


# ─── /llm 管理面板（端点池 + 熔断状态 + 可调参数；仅管理员）──────────────────
_BREAKER_ZH = {"CLOSED": "✅正常", "DEGRADED": "🟠降级",
               "OPEN": "🔴熔断", "HALF_OPEN": "🟡半开"}


def _fmt_num(v: float) -> str:
    """参数值展示：整数去掉 .0（阈值/秒数都是整数语义）。"""
    return str(int(v)) if float(v).is_integer() else str(v)


def _ago_zh(ts: float) -> str:
    """epoch 秒 → 「X 秒/分钟/小时前」中文相对时间。"""
    import time as _t
    d = max(0, int(_t.time() - ts))
    if d < 60:
        return f"{d}秒前"
    if d < 3600:
        return f"{d // 60}分钟前"
    if d < 86400:
        return f"{d // 3600}小时前"
    return f"{d // 86400}天前"


def _fmt_last_probe(idx: int) -> str:
    """某端点「上次测试」行。独立于熔断 badge——测过 404 会在这里显 ❗，
    即使熔断状态仍正常（回答用户「404 了却显示正常」的困惑）。没测过标「未测过」。"""
    r = llm_client.last_probe(idx)
    if not r:
        return "　上次测试：未测过（点上方 🧪 测一下）"
    tier = _WHICH_ZH.get(r.get("which", "heavy"), "")
    req = r.get("req_model", "")
    when = _ago_zh(r["ts"]) if r.get("ts") else ""
    if r.get("skipped"):
        return f"　上次测试：⏭️ {tier} {req} · 不支持，未发请求（{when}）"
    if r["ok"]:
        return (f"　上次测试：✅ {tier} {req} · {r['latency_ms']}ms（{when}）").rstrip()
    status = r["http_status"] if r.get("http_status") is not None else "无响应"
    icon = "❗" if r.get("http_status") == 200 else "❌"
    # 错误串可能很长，面板里截断
    err = (r.get("error") or "")[:60]
    return f"　上次测试：{icon} {tier} {req} · {status} · {err}（{when}）"


# Telegram 单条消息上限 4096 字符（按解析 HTML 后的可见文字计）。超长时 sendMessage /
# editMessageText 会直接 400「message is too long」，/llm 面板就打不开。面板留出余量，
# 端点变多时自动改用更短的端点格式；测试结果拼在面板前时也一并控长。
_TG_PANEL_BUDGET = 3800


def _tg_len(text: str) -> int:
    """Telegram 计长口径：去掉 HTML 标签、还原实体后的可见文字，按 UTF-16 码元计。"""
    visible = _html_unescape(re.sub(r"<[^>]+>", "", text or ""))
    return len(visible.encode("utf-16-le")) // 2


def _fit_lines(lines: list[str], budget: int) -> str:
    """按顺序保留能放进 budget 的行，其余折叠成一行说明（不截断单行，避免切坏 HTML 标签）。"""
    kept: list[str] = []
    used = 0
    for index, line in enumerate(lines):
        cost = _tg_len(line) + 1
        if used + cost > budget:
            kept.append(f"…（另有 {len(lines) - index} 行未显示，面板太长）")
            break
        kept.append(line)
        used += cost
    return "\n".join(kept)


def _llm_endpoint_needs_detail(i: int, st: dict) -> bool:
    """端点是否异常：非正常熔断态、有连续失败，或上次测试失败。"""
    last = llm_client.last_probe(i) or {}
    return (st["state"] != "CLOSED" or st["consecutive"] > 0
            or (bool(last) and not last.get("ok") and not last.get("skipped")))


def _llm_endpoint_lines(eps: list[dict], stats: list[dict], mode: str) -> list[str]:
    """端点明细。mode：full = 每端点三行；issues = 正常端点一行、异常端点保留明细；
    brief = 每端点一行。端点多、面板超长时依次降级。"""
    lines = []
    for i, (ep, st) in enumerate(zip(eps, stats)):
        sw = "🟢启用" if llm_client.is_enabled(i) else "⚪停用"
        badge = _BREAKER_ZH.get(st["state"], st["state"])
        group = f"<code>{ep['route_group']}</code>"
        if mode == "brief" or (mode == "issues" and not _llm_endpoint_needs_detail(i, st)):
            lines.append(f"{i}. <b>{ep['label']}</b> {sw} · {badge} · {group}")
            continue
        extra = ""
        if st["state"] == "OPEN":
            extra = f"，{st['open_remain']}s 后半开探活"
        elif st["state"] == "HALF_OPEN":
            extra = f"，已成功 {st['half_ok']}"
        elif st["state"] == "DEGRADED":
            extra = "，选路已降优先"
        rate = f"{st['error_rate']:.0f}%（{st['fails']}/{st['total']}）" \
            if st["total"] else "无样本"
        # 组内模型已在上方「密钥授权组」列出，这里不再逐端点重复
        url = ep["base_url"].split("://", 1)[-1]
        lines.append(
            f"{i}. <b>{ep['label']}</b> {sw} · {badge}{extra} · {group}\n"
            f"　<code>{url}</code> · 连续失败 {st['consecutive']} · 错误率 {rate}\n"
            f"{_fmt_last_probe(i)}")
    return lines


def _llm_panel_text(budget: int = _TG_PANEL_BUDGET) -> str:
    """三段面板文字：端点池 / 熔断状态 / 可调参数。

    budget 是可见字符上限：放不下完整端点明细时依次退到「只展开异常端点」
    「每端点一行」「省略端点明细」。
    """
    if not llm_client.available():
        issues = llm_client.routing_issues()
        detail = "\n".join(f"· {item}" for item in issues)
        return ("⚠️ 未配置可用 LLM 密钥组。\n"
                "请在 .env 配置 LLM_ROUTE_ENDPOINTS 后重启。"
                + (f"\n{detail}" if detail else ""))
    eps = llm_client.endpoints()
    stats = llm_client.breaker_stats()
    settings = llm_client.get_settings()

    lines = [f"<b>🤖 LLM 端点池（{len(eps)} 条，启用 {llm_client.enabled_count()}）</b>",
             "（✅正常=全速派发 / 🟠降级=近期偶发失败·仍用但选路降优先 / "
             "🔴熔断=已摘除等冷却 / 🟡半开=探活中；点 ⬜/✅ 手动开关）"]
    issues = llm_client.routing_issues()
    if issues:
        lines.append("\n<b>⚠️ 路由配置问题</b>\n"
                     + "\n".join(f"· {item}" for item in issues))
    lines.append("\n<b>🔐 密钥授权组</b>（一条 key 只覆盖本组模型）")
    for group, spec in config.LLM_ROUTE_GROUPS.items():
        indices = [i for i, ep in enumerate(eps)
                   if ep["route_group"] == group]
        enabled = sum(1 for i in indices if llm_client.is_enabled(i))
        models = [config.llm_model_display_id(m) for m in config.llm_models_in_group(group)]
        mark = "✅" if indices else "❌"
        lines.append(
            f"· {mark} <code>{group}</code> {spec['label']}："
            f"{enabled}/{len(indices)} 启用\n"
            f"　模型：{', '.join(models) if models else '未绑定'}")
    lines.append("\n<b>🔌 端点明细</b>")
    head = lines

    # 模型槽位段：3 档 × 2 角色，每槽位「主模型 + 回退模型」。
    # ❌ = 该模型的密钥组在 .env 里没配端点（这次故障的病根，必须一眼可见）。
    lines = ["\n<b>🎚️ 模型槽位</b>（主模型那组全挂时自动落到回退模型）\n"
             "✅=密钥组已配 / ❌=缺密钥组 / ⚠️=未登记模型（按前缀路由，"
             "上游不认会 404）/ —=未设"]

    def _slot_mark(ready: bool, retired: bool, model: str) -> str:
        if not model:
            return "—"
        if not ready:
            return "❌"
        return "⚠️" if retired else "✅"

    for slot in llm_client.slot_snapshot():
        role = "访客" if slot["role"] == "visitor" else "管理员"
        fb = config.llm_model_display_id(slot["fallback"]) or "未设"
        p_mark = _slot_mark(slot["primary_ready"], slot["primary_retired"],
                            slot["primary"])
        f_mark = _slot_mark(slot["fallback_ready"], slot["fallback_retired"],
                            slot["fallback"])
        primary = config.llm_model_display_id(slot["primary"]) or "未设"
        lines.append(f"· {slot['label']} · {role}\n"
                     f"　主：{p_mark} <b>{primary}</b>\n"
                     f"　回退：{f_mark} <b>{fb}</b>")

    lines.append("\n<b>⚙️ 可调参数</b>（点按钮改，即时生效免重启）")
    for key, spec in config.LLM_SETTING_SPECS.items():
        cur = _fmt_num(settings.get(key, spec["default"]))
        lines.append(f"· {spec['label']}：<b>{cur}</b>"
                     f"（{spec['min']}~{spec['max']}）")
    tail = lines

    variants = (
        _llm_endpoint_lines(eps, stats, "full"),
        _llm_endpoint_lines(eps, stats, "issues"),
        _llm_endpoint_lines(eps, stats, "brief"),
        ["（端点太多，明细已省略；用下方「端点N」按钮开关、🧪 按钮按组测试）"],
    )
    for endpoint_lines in variants:
        text = "\n".join(head + endpoint_lines + tail)
        if _tg_len(text) <= budget:
            break
    return text


def _llm_panel_with_results(result_lines: list[str]) -> str:
    """测试结果 + 面板，合计控制在 Telegram 单条上限内（结果最多占一半）。"""
    results = _fit_lines(result_lines, _TG_PANEL_BUDGET // 2)
    return results + "\n\n" + _llm_panel_text(_TG_PANEL_BUDGET - _tg_len(results) - 2)


def _llm_panel_keyboard(expand_test: int | None = None) -> dict:
    """面板内联键盘：测试按钮 + 每端点重置 + 10 参数改值 + 刷新/重置全部。
    expand_test=i 时，第 i 条端点的「测试」行展开为 重/平衡/轻 子按钮(仅测该端点)。"""
    full_model_buttons = [
        {"text": "🎛️ 全模型精算配置", "callback_data": "fmc:p:a"},
        {"text": "🎛️ 全模型复盘配置", "callback_data": "fmc:p:r"},
    ]
    if not llm_client.available():
        return {"inline_keyboard": [full_model_buttons]}
    stats = llm_client.breaker_stats()
    rows: list[list[dict]] = []

    # 按授权组测试组内真实模型，不再拿 GPT key 去测 DeepSeek 等（必然 403）。
    group_row: list[dict] = []
    for group in sorted(llm_client.configured_groups()):
        group_row.append({"text": f"🧪 {group}",
                          "callback_data": f"ltg:{group}"})
        if len(group_row) >= 2:
            rows.append(group_row)
            group_row = []
    if group_row:
        rows.append(group_row)
    for i, st in enumerate(stats):
        on = llm_client.is_enabled(i)
        mark = "✅" if on else "⬜"
        ep_row: list[dict] = [
            {"text": f"{mark} 端点{i}",
             "callback_data": f"le:{i}:{0 if on else 1}"},
        ]
        if st["state"] in ("OPEN", "HALF_OPEN"):
            ep_row.append({"text": f"♻️ 重置 {i}",
                           "callback_data": f"lr:{i}"})
        rows.append(ep_row)

    # 参数区：每行两个参数按钮（文案带当前值）
    settings = llm_client.get_settings()
    param_row: list[dict] = []
    for key, spec in config.LLM_SETTING_SPECS.items():
        cur = _fmt_num(settings.get(key, spec["default"]))
        param_row.append({"text": f"{spec['label']}={cur}",
                          "callback_data": f"ls:{key}"})
        if len(param_row) >= 2:
            rows.append(param_row)
            param_row = []
    if param_row:
        rows.append(param_row)

    # 模型槽位区：每槽位两个按钮（主 / 回退），点开子菜单从该档可选池里挑。
    # 回调 lms:<tier>:<a|v>:<p|f> 打开选择器，lmv:<tier>:<a|v>:<p|f>:<i> 写值。
    for tier in config.LLM_TIER_MODELS:
        for vis in (False, True):
            role = "访客" if vis else "管理"
            r = "v" if vis else "a"
            primary = config.llm_model_display_id(
                llm_client.get_tier_model(tier, visitor=vis)) or "未设"
            fallback = config.llm_model_display_id(
                llm_client.get_fallback_model(tier, visitor=vis)) or "未设"
            rows.append([
                {"text": f"🎚️{role}主 {primary}",
                 "callback_data": f"lms:{tier}:{r}:p"},
                {"text": f"🛟{role}退 {fallback}",
                 "callback_data": f"lms:{tier}:{r}:f"},
            ])

    rows.append(full_model_buttons)
    rows.append([{"text": "🔄 刷新", "callback_data": "lm:"},
                 {"text": "↩️ 参数恢复默认", "callback_data": "lx:reset"}])
    # 保留 lmt:legacy 回调值，兼容更新前已经发到 Telegram 的旧面板按钮。
    rows.append([{"text": "🛟 一键切到回退模型", "callback_data": "lmt:legacy"},
                 {"text": "✨ 恢复模型默认", "callback_data": "lmt:reset"}])
    return {"inline_keyboard": rows}


_SLOT_PROVIDER_NAMES = {"ikuncode": "IK", "cpa": "CPA", "openrouter": "OP"}


def _model_provider(model: str) -> str:
    """模型所属供应商（ikuncode / cpa / openrouter），按其密钥组推导；推不出记为 other。"""
    for group in config.llm_route_groups_for_model(model):
        provider = (config.LLM_ROUTE_GROUPS.get(group) or {}).get("provider")
        if provider:
            return provider
    return "other"


def _slot_provider_name(provider: str | None) -> str:
    return _SLOT_PROVIDER_NAMES.get(provider or "", "其他")


def _llm_slot_current(tier: str, r: str, kind: str) -> str:
    visitor = r == "v"
    return (llm_client.get_fallback_model(tier, visitor) if kind == "f"
            else llm_client.get_tier_model(tier, visitor))


def _llm_slot_groups(models: list[str]) -> dict[str, list[int]]:
    """按供应商把可选池分组：{provider: [池内序号...]}，保持登记顺序（IK → CPA → OP）。"""
    groups: dict[str, list[int]] = {}
    for i, model in enumerate(models):
        groups.setdefault(_model_provider(model), []).append(i)
    return groups


def _llm_slot_keyboard(tier: str, r: str, kind: str,
                       provider: str | None = None) -> dict:
    """某槽位的模型选择子菜单，按供应商折叠。

    provider 为空：先列 IK / CPA / OP 分组（可选池只有一家时直接列模型）；
    provider 有值：只列该供应商的模型，标 ✅/❌ 是否已配密钥组。
    回调 lms:<tier>:<a|v>:<p|f>[:<provider>] 开分组；lmv:<tier>:<a|v>:<p|f>:<i> 写值，
    i 仍是整个可选池的序号（i=x 表示清空回退 / 访客主模型留空），旧消息里的按钮照常可用。"""
    models = config.llm_tier_eligible_models(tier)
    cur = _llm_slot_current(tier, r, kind)
    groups = _llm_slot_groups(models)
    folded = len(groups) > 1
    rows: list[list[dict]] = []
    if folded and provider is None:
        for prov, idxs in groups.items():
            ready = sum(1 for i in idxs
                        if llm_client.configured_count_for_model(models[i]))
            here = " · 当前" if any(models[i] == cur for i in idxs) else ""
            rows.append([{
                "text": f"📂 {_slot_provider_name(prov)}（{len(idxs)} 个，已配 {ready}）{here}",
                "callback_data": f"lms:{tier}:{r}:{kind}:{prov}",
            }])
    else:
        idxs = groups.get(provider, []) if folded else range(len(models))
        for i in idxs:
            model = models[i]
            ready = "✅" if llm_client.configured_count_for_model(model) else "❌"
            here = "· 当前" if model == cur else ""
            rows.append([{
                "text": f"{ready} {config.llm_model_label(model)} {here}".strip(),
                "callback_data": f"lmv:{tier}:{r}:{kind}:{i}",
            }])
    if kind == "f" and provider is None:
        rows.append([{"text": "🚫 不设回退",
                      "callback_data": f"lmv:{tier}:{r}:f:x"}])
    elif kind == "p" and r == "v" and provider is None:
        rows.append([{"text": "🚫 访客留空（不开放）",
                      "callback_data": f"lmv:{tier}:v:p:x"}])
    if folded and provider is not None:
        rows.append([{"text": "⬅️ 返回分组",
                      "callback_data": f"lms:{tier}:{r}:{kind}"}])
    rows.append([{"text": "↩️ 返回面板", "callback_data": "lm:"}])
    return {"inline_keyboard": rows}


def _cmd_llm(chat_id: int) -> None:
    """/llm 管理面板入口（仅管理员，权限在分发处已校验）。"""
    send(chat_id, _llm_panel_text(), _llm_panel_keyboard())


def _llm_refresh(chat_id: int, message_id: int,
                 expand_test: int | None = None) -> None:
    """原地重绘面板（测试/改值/重置后调用）。expand_test 透传给键盘展开某端点测试行。"""
    edit_text(chat_id, message_id, _llm_panel_text(),
              _llm_panel_keyboard(expand_test))


_WHICH_ZH = {"heavy": "重", "balanced": "平衡", "light": "轻"}


def _handle_full_model_callback(cb_id: str, data: str, chat_id: int,
                                message_id: int) -> None:
    if not _is_admin(chat_id):
        answer_callback(cb_id, "仅管理员可操作")
        return
    try:
        conn = db.get_conn()
        try:
            text, keyboard, notice = full_model_ui.handle_callback(conn, data)
        finally:
            conn.close()
    except (ValueError, IndexError, KeyError) as exc:
        answer_callback(cb_id, str(exc)[:180])
        return
    except sqlite3.Error as exc:
        log.warning("全模型设置读写失败：%s", exc)
        answer_callback(cb_id, "数据库读写失败，请确认已重启程序完成建表")
        return
    answer_callback(cb_id, notice)
    edit_text(chat_id, message_id, text, keyboard)


def _handle_llm_model_callback(cb_id: str, data: str, chat_id: int,
                               message_id: int) -> None:
    """处理模型槽位回调：
      lms:<tier>:<a|v>:<p|f>        打开该槽位的模型选择子菜单（按供应商分组）
      lms:<tier>:<a|v>:<p|f>:<prov> 展开某供应商（ikuncode / cpa / openrouter）的模型
      lmv:<tier>:<a|v>:<p|f>:<i>    设为该档可选池第 i 个（i=x 清空回退 / 访客主模型留空）
      lmt:legacy                    一键把各槽位的回退模型切成主模型
      lmt:reset                     恢复 12 槽位默认
      lmt:<tier>:<idx>[:v]          旧面板按钮（已发出的消息还在，点了不能报错）
    """
    if data == "lmt:legacy":
        llm_client.apply_fallback_models()
        answer_callback(cb_id, "已把各槽位的回退模型切为主模型")
        _llm_refresh(chat_id, message_id)
        return
    if data == "lmt:reset":
        llm_client.reset_runtime_models()
        answer_callback(cb_id, "已恢复 12 个槽位的默认模型")
        _llm_refresh(chat_id, message_id)
        return

    parts = data.split(":")
    # 打开子菜单：lms:<tier>:<a|v>:<p|f>
    if data.startswith("lms:"):
        if len(parts) < 4 or parts[1] not in config.LLM_TIER_MODELS \
                or parts[2] not in ("a", "v") or parts[3] not in ("p", "f"):
            answer_callback(cb_id, "参数错误")
            return
        tier, r, kind = parts[1], parts[2], parts[3]
        provider = parts[4] if len(parts) > 4 and parts[4] else None
        role = "访客" if r == "v" else "管理员"
        what = "回退模型" if kind == "f" else "主模型"
        label = config.LLM_TIER_MODELS[tier]["label"]
        cur = _llm_slot_current(tier, r, kind)
        cur_text = (_html_escape(config.llm_model_display_id(cur)) if cur else "未设置")
        title = f"{label} · {role} · {what}"
        if provider is not None:
            title += f" · {_slot_provider_name(provider)}"
            hint = "✅=该模型已配密钥组，❌=缺密钥组（选了要先在 .env 补 key）"
        else:
            hint = "按供应商分组，点开再选模型"
        answer_callback(cb_id, f"选 {label}·{role} 的{what}")
        edit_text(chat_id, message_id,
                  f"<b>🎚️ {title}</b>\n当前：{cur_text}\n{hint}",
                  _llm_slot_keyboard(tier, r, kind, provider))
        return

    # 写值：lmv:<tier>:<a|v>:<p|f>:<i>
    if data.startswith("lmv:"):
        if len(parts) < 5 or parts[1] not in config.LLM_TIER_MODELS \
                or parts[2] not in ("a", "v") or parts[3] not in ("p", "f"):
            answer_callback(cb_id, "参数错误")
            return
        tier, r, kind, raw = parts[1], parts[2], parts[3], parts[4]
        visitor = r == "v"
        if raw == "x" and (kind == "f" or visitor):
            model = ""
        else:
            pool = config.llm_tier_eligible_models(tier)
            if not raw.isdigit() or int(raw) >= len(pool):
                answer_callback(cb_id, "候选无效")
                return
            model = pool[int(raw)]
        ok = (llm_client.set_fallback_model(tier, model, visitor=visitor)
              if kind == "f"
              else llm_client.set_tier_model(tier, model, visitor=visitor))
        role = "访客" if visitor else "管理员"
        what = "回退" if kind == "f" else "主"
        label = config.LLM_TIER_MODELS[tier]["label"]
        if not ok:
            answer_callback(cb_id, "切换失败（模型不在该档可选池）")
        elif not model:
            answer_callback(cb_id, f"{label}·{role} 已清空{what}模型")
        elif llm_client.configured_count_for_model(model):
            answer_callback(cb_id, f"{label}·{role}·{what} → "
                                   f"{config.llm_model_display_id(model)}")
        else:
            answer_callback(cb_id, f"⚠️ 已设 {config.llm_model_display_id(model)}，"
                                   "但其密钥组未配置")
        _llm_refresh(chat_id, message_id)
        return

    # 旧面板按钮 lmt:<tier>:<idx>[:v]：按新可选池取第 idx 个，越界则取首个。
    visitor = len(parts) >= 4 and parts[3] == "v"
    tier = parts[1] if len(parts) > 1 else ""
    if tier not in config.LLM_TIER_MODELS:
        answer_callback(cb_id, "档位无效")
        return
    pool = config.llm_tier_eligible_models(tier)
    if not pool:
        answer_callback(cb_id, "该档无可选模型")
        return
    try:
        idx = int(parts[2])
    except (IndexError, ValueError):
        idx = 0
    model = pool[idx % len(pool)]
    ok = llm_client.set_tier_model(tier, model, visitor=visitor)
    role = "访客" if visitor else "管理员"
    label = config.LLM_TIER_MODELS[tier]["label"]
    answer_callback(cb_id, f"{label}·{role} → {config.llm_model_display_id(model)}"
                    if ok else "切换失败")
    _llm_refresh(chat_id, message_id)


def _fmt_probe_line(r: dict) -> str:
    """单条探针结果 → 展示行。含档位(重/轻) + 请求的真实模型名，假通用 ❗ 与 ❌ 区分。"""
    tier = _WHICH_ZH.get(r.get("which", "heavy"), "")
    req = r.get("req_model", "")
    label = f"{r['label']} {tier} {req}".strip()
    if r.get("skipped"):
        return f"⏭️ {label}：端点未声明支持，未发请求"
    if r["ok"]:
        model = f" · 应答 {r['model']}" if r.get("model") else ""
        finish_reason = r.get("finish_reason", "")
        finish = (" · finish=length（端点可用，但本次探针预算耗尽）"
                  if finish_reason == "length" else
                  (f" · finish={finish_reason}" if finish_reason else ""))
        return (f"✅ {label}：HTTP {r['http_status']} · "
                f"{r['latency_ms']}ms{model}{finish}")
    status = r["http_status"] if r["http_status"] is not None else "无响应"
    err = f" · {r['error']}" if r.get("error") else ""
    # HTTP 200 却失败 = 假通（无补全内容），用 ❗ 与「真断」的 ❌ 区分，更醒目
    icon = "❗" if r.get("http_status") == 200 else "❌"
    return f"{icon} {label}：{status} · {r['latency_ms']}ms{err}"


def _llm_run_probe(chat_id: int, message_id: int, target: str,
                   which: str = "heavy") -> None:
    """执行连通性探针（可能数秒，跑在 chat 专属线程池里）。
    target='all' 测全部，否则测单个端点序号。which=heavy/light/both。
    both 对每端点各测重、轻两次；测完把结果拼进面板顶部并重绘。"""
    whiches = ["heavy", "light"] if which == "both" else [which]
    try:
        results: list[dict] = []
        for w in whiches:
            if target == "all":
                results.extend(llm_client.probe_all(w))
            else:
                idx = int(target)
                res = llm_client.probe(idx, w)
                res["label"] = (llm_client.endpoints()[idx]["label"]
                                if 0 <= idx < len(llm_client.endpoints())
                                else f"端点{idx}")
                results.append(res)
    except (ValueError, IndexError):
        send(chat_id, "端点序号错误。")
        return

    title = {"heavy": "重档", "balanced": "平衡档", "light": "轻档",
             "both": "重档+轻档"}.get(which, which)
    lines = [f"<b>🧪 连通性测试结果（{title}）</b>"]
    lines += [_fmt_probe_line(r) for r in results]
    edit_text(chat_id, message_id, _llm_panel_with_results(lines), _llm_panel_keyboard())


def _llm_group_probe_keyboard(group: str) -> dict:
    """授权组探针的模型选择器；一次只测一个模型，避免端点×模型请求爆炸。"""
    rows = []
    for model in config.llm_models_in_group(group):
        rows.append([{
            "text": config.llm_model_label(model),
            "callback_data": f"ltgm:{group}:{model}",
        }])
    rows.append([{"text": "↩️ 返回 LLM 面板", "callback_data": "lm:"}])
    return {"inline_keyboard": rows}


def _llm_run_group_probe(chat_id: int, message_id: int, group: str,
                         model: str) -> None:
    """测试一个授权组的每条 key × 用户选定模型，不向其他组发送请求。"""
    if group not in config.LLM_ROUTE_GROUPS:
        send(chat_id, "密钥组不存在。")
        return
    endpoints = llm_client.endpoints()
    indices = [i for i, ep in enumerate(endpoints)
               if ep["route_group"] == group]
    models = config.llm_models_in_group(group)
    if not indices or model not in models:
        send(chat_id, f"密钥组 {group} 没有可测试的端点或模型。")
        return
    results = []
    for idx in indices:
        result = llm_client.probe_model(idx, model)
        result["label"] = endpoints[idx]["label"]
        results.append(result)
    lines = [f"<b>🧪 密钥组测试：{group} · {config.llm_model_display_id(model)}</b>"]
    lines += [_fmt_probe_line(result) for result in results]
    edit_text(chat_id, message_id, _llm_panel_with_results(lines), _llm_panel_keyboard())


def _prompt_fixarg(chat_id: int, cmd: str) -> None:
    """命令未带场次号时，用 force_reply 追问，并置位 _pending_fixarg。
    用户随后只需回一条纯数字（场次号），免去手打命令+空格+号。"""
    _pending_fixarg[chat_id] = cmd
    label = {
        "review": "复盘", "analyze": "精算", "coverage": "查采集进度",
        "export": "导出CSV", "live": "订阅走地", "unlive": "退订走地",
    }.get(cmd, cmd)
    send(chat_id,
         f"🔢 请回复要{label}的场次号（fixture_id，如 1562344）。\n"
         f"不知道号？发 /fixtures 看赛程列表。（发 /cancel 取消）",
         {"force_reply": True, "input_field_placeholder": "输入场次号…"})


def handle_message(msg: dict) -> None:
    chat_id = msg.get("chat", {}).get("id")
    text = msg.get("text", "").strip()
    if chat_id is None or not text:
        return
    if not _authorized(chat_id):
        send(chat_id, f"⛔ 未授权。你的 chat_id 是 <code>{chat_id}</code>，"
                      f"把它加入服务器 .env 的 TELEGRAM_ALLOWED_CHAT_IDS 即可。")
        return

    # 回复了某条「请补充文字」提示：先按被回复的消息号找到具体请求，再进普通分派，
    # 避免被其他等待态先消费。引用的不是任何等待项时记下，后面不回落到别场。
    reply_id = (msg.get("reply_to_message") or {}).get("message_id")
    unknown_reply = False
    if reply_id is not None:
        hit = next((rid for rid, st in _live_pending_texts(chat_id).items()
                    if st.get("message_id") == reply_id), None)
        if hit is not None:
            rec = _pop_pending_text(chat_id, hit)
            if _consume_pending_text(chat_id, rec, text):
                return
            # 新命令：该等待项已取消，落到下方按命令处理
        else:
            unknown_reply = True

    # 若该 chat 正在等待「自定义博客标题」输入，优先消费这条消息
    if chat_id in _pending_pub_title:
        token = _pending_pub_title.pop(chat_id)
        if text.lstrip("/").lower() in ("cancel", "取消") or text.startswith("/"):
            with _publish_lock:
                _publish_pending.pop(token, None)
            send(chat_id, "已取消发布。")
            if text.startswith("/"):
                pass  # 落到下方按新命令处理
            else:
                return
        else:
            with _publish_lock:
                info = _publish_pending.get(token)
            if not info:
                send(chat_id, "⏳ 会话已过期，请重新 /publish。")
                return
            info["title"] = text.strip()
            send(chat_id, f"标题已设：{text.strip()}\n选择可见性以发布：",
                 _publish_visibility_keyboard(token))
            return

    # 若该 chat 正在等待「LLM 参数新值」输入（点了 /llm 某参数按钮），优先消费
    if chat_id in _pending_llm_set:
        key = _pending_llm_set.pop(chat_id)
        if text.lstrip("/").lower() in ("cancel", "取消") or text.startswith("/"):
            send(chat_id, "已取消改值。")
            if not text.startswith("/"):
                return
            # 改发了别的命令：落到下方按新命令处理
        else:
            spec = config.LLM_SETTING_SPECS.get(key)
            raw = text.strip()
            try:
                val = float(raw)
            except ValueError:
                send(chat_id, f"「{raw}」不是数字。请重新在 /llm 面板点该参数再输入。")
                return
            if spec is None:
                send(chat_id, "未知参数，请重新 /llm。")
                return
            if not (spec["min"] <= val <= spec["max"]):
                send(chat_id, f"⛔ {spec['label']} 需在 {spec['min']}~{spec['max']} 之间"
                              f"（你输入了 {_fmt_num(val)}）。{spec['help']}\n"
                              f"请重新在 /llm 面板点该参数再输入。")
                return
            conn = db.get_conn()
            try:
                db.set_llm_setting(conn, key, val)
            finally:
                conn.close()
            llm_client.reload_settings()   # 令缓存失效，下次调用即用新值
            send(chat_id, f"✅ 已设 {spec['label']} = {_fmt_num(val)}（即时生效）。"
                          f"\n发 /llm 查看面板。")
            return

    # 等待补充文字的分析请求（没按引用匹配到具体请求时）：只有一个等待项保留直发体验；
    # 有多个时不猜、不提交、不丢状态，提示回复对应提示消息；引用了未知消息则不回落到别场。
    pending = {} if unknown_reply else _live_pending_texts(chat_id)
    if len(pending) == 1:
        rec = _pop_pending_text(chat_id, next(iter(pending)))
        # 提交到独立分析池（不占 per-chat 执行器）——期间该 chat 仍可用其它命令、
        # 停止按钮，且可再并行发起新的分析（受每 chat 上限约束）。
        if _consume_pending_text(chat_id, rec, text):
            return
    elif len(pending) > 1 and (not text.startswith("/")
                               or text.lstrip("/").lower() in ("cancel", "取消")):
        items = "、".join(f"fixture {st['fid']}（{_PENDING_TEXT_KINDS.get(st['kind'], '分析')}）"
                         for st in pending.values())
        send(chat_id, f"你有 {len(pending)} 个待补充的请求：{items}。\n"
                      "请「回复」对应的提示消息再发送（取消也请回复对应提示发 /cancel），"
                      "本条未提交。")
        return

    # 若该 chat 正在等待「场次号」输入（点了不带参数的命令后），优先消费这条
    if chat_id in _pending_fixarg:
        pend_cmd = _pending_fixarg.pop(chat_id)
        if text.lstrip("/").lower() in ("cancel", "取消"):
            send(chat_id, "已取消。")
            return
        if text.startswith("/"):
            # 用户改发了别的命令，放弃本次追问、按新命令正常处理（落到下方分发）
            pass
        else:
            fid_str = text.strip().split()[0] if text.strip() else ""
            if not fid_str.isdigit():
                send(chat_id, f"「{text.strip()}」不是有效的场次号（应为纯数字，如 1562344）。"
                              f"请重发命令再试。")
                return
            # 拼成「<cmd> <fid>」重走分发，复用各命令既有逻辑（含权限/限额校验）
            text = f"/{pend_cmd} {fid_str}"

    if unknown_reply and not text.startswith("/") and _live_pending_texts(chat_id):
        send(chat_id, "你回复的不是待补充的提示消息（该请求可能已提交、取消或过期），"
                      "本条未提交。请回复对应的「请回复本条消息」提示。")
        return

    parts = text.split()
    cmd = parts[0].lower().lstrip("/")
    args = parts[1:]

    # 配置类命令仅管理员可用；访客只能查询/精算/复盘
    if cmd in _ADMIN_ONLY_CMDS and not _is_admin(chat_id):
        send(chat_id, "⛔ 该命令仅管理员可用。你可以用 /fixtures 选比赛，"
                      "再用 /analyze 或 /review 分析。发 /help 看可用命令。")
        return

    # 吃场次号的命令若未带参数：用 force_reply 追问，免手打号（点菜单即用）
    if cmd in _FIXARG_CMDS and not args:
        _prompt_fixarg(chat_id, cmd)
        return

    if cmd in ("start", "help"):
        send(chat_id, _help_for(chat_id))
    elif cmd == "leagues":
        send(chat_id, "点击切换联赛抓取开关（✅启用 / ⬜停用）；点 📅 改赛季：",
             _leagues_keyboard())
    elif cmd == "bookmakers":
        send(chat_id, "点击切换庄家抓取开关：", _bookmakers_keyboard())
    elif cmd == "add":
        _cmd_add(chat_id, args)
    elif cmd == "remove":
        _cmd_remove(chat_id, args)
    elif cmd == "status":
        _cmd_status(chat_id)
    elif cmd == "fixtures":
        _cmd_fixtures(chat_id)
    elif cmd == "coverage":
        _cmd_coverage(chat_id, args)
    elif cmd == "export":
        _cmd_export(chat_id, args)
    elif cmd == "live":
        _cmd_live(chat_id, args)
    elif cmd == "unlive":
        _cmd_unlive(chat_id, args)
    elif cmd == "lives":
        _cmd_lives(chat_id)
    elif cmd == "analyze":
        _cmd_analyze(chat_id, args)
    elif cmd == "parlay":
        _cmd_parlay(chat_id, args)
    elif cmd == "review":
        _cmd_review(chat_id, args)
    elif cmd == "publish":
        _cmd_publish(chat_id, args)
    elif cmd == "wxpublish":
        _cmd_wxpublish(chat_id, args)
    elif cmd == "lesson":
        _cmd_lesson(chat_id)
    elif cmd == "llm":
        _cmd_llm(chat_id)
    elif cmd == "progress":
        _cmd_data_progress(chat_id)
    else:
        send(chat_id, "未知命令，发 /help 看用法")


def _handle_publish_callback(cb_id: str, data: str, chat_id: int,
                             message_id: int) -> None:
    """处理 /publish 系列回调：pd: 选日期 / pf: 选报告 / gt: 选标题模式 / gv: 选可见性。"""
    import os

    # 立即先确认回调，清掉 TG 客户端的加载圈（服务器到 Telegram 跨境延迟高，
    # 若等扫目录/调 Ghost 完再确认，客户端会超时显示"点了没反应"，需点第二次）。
    # 同一 cb_id 再次 answer 是无害空操作，故后续分支保留带文案的 answer 不冲突。
    answer_callback(cb_id)

    # pd:<date> —— 列该日期的报告
    # pdp:<page> —— 日期列表翻页（noop 为占位按钮，点了不动）
    if data.startswith("pdp:"):
        arg = data[4:]
        if arg == "noop":
            answer_callback(cb_id)
            return
        try:
            page = int(arg)
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        answer_callback(cb_id)
        kb = _publish_date_keyboard(page)
        if kb is not None:
            edit_markup(chat_id, message_id, kb)
        return

    if data.startswith("pd:"):
        date = data[3:]
        kb = _publish_report_keyboard(chat_id, date)
        answer_callback(cb_id)
        if kb is None:
            edit_text(chat_id, message_id, f"{date} 下无报告。")
        else:
            edit_text(chat_id, message_id, f"📅 {date} —— 选择报告：", kb)
        return

    # pf:<idx> —— 选定报告，弹标题模式
    if data.startswith("pf:"):
        try:
            idx = int(data[3:])
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        with _publish_lock:
            browse = _publish_browse.get(chat_id)
        if not browse or idx >= len(browse["files"]):
            answer_callback(cb_id, "会话已过期，请重新 /publish")
            edit_text(chat_id, message_id, "⏳ 会话已过期，请重新 /publish。")
            return
        fname = browse["files"][idx]
        directory = browse.get("dir") or _report_date_dir(
            browse["date"], existing=True)
        path = os.path.join(directory, fname)
        token = uuid.uuid4().hex[:12]
        with _publish_lock:
            _publish_pending[token] = {
                "path": path,
                "is_review": fname.endswith("_review.md"),
                "title": None,
            }
        answer_callback(cb_id)
        label = fname.replace("_", " ").rsplit(".", 1)[0]
        edit_text(chat_id, message_id,
                  f"已选：{label}\n选择标题方式：",
                  _publish_title_keyboard(token))
        return

    # gt:<token>:preset|custom|cancel
    if data.startswith("gt:"):
        try:
            _, token, mode = data.split(":")
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        with _publish_lock:
            exists = token in _publish_pending
        if not exists:
            answer_callback(cb_id, "会话已过期")
            edit_text(chat_id, message_id, "⏳ 会话已过期，请重新 /publish。")
            return
        if mode == "cancel":
            with _publish_lock:
                _publish_pending.pop(token, None)
            answer_callback(cb_id, "已取消")
            edit_text(chat_id, message_id, "❌ 已取消发布。")
            return
        if mode == "custom":
            _pending_pub_title[chat_id] = token
            answer_callback(cb_id)
            edit_text(chat_id, message_id,
                      "✍️ 请发一条消息作为文章标题（发 /取消 放弃）。")
            return
        # preset
        answer_callback(cb_id)
        edit_text(chat_id, message_id, "选择可见性以发布：",
                  _publish_visibility_keyboard(token))
        return

    # gv:<token>:public|members|cancel
    if data.startswith("gv:"):
        try:
            _, token, vis = data.split(":")
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        if vis == "cancel":
            with _publish_lock:
                _publish_pending.pop(token, None)
            answer_callback(cb_id, "已取消")
            edit_text(chat_id, message_id, "❌ 已取消发布。")
            return
        answer_callback(cb_id, "发布中…")
        # SEO 概括(LLM) + Ghost 发文(HTTP) 较慢，丢后台池，不占死该 chat 工作线程
        _submit_bg(_publish_do, chat_id, message_id, token, vis)
        return


def handle_callback(cb: dict) -> None:
    """处理内联按钮点击：
    tl:<league_id>[:<page>] 联赛开关 / lp:<page> 联赛翻页 /
    ag:<league_id>:<season> 搜索结果添加 / tb:<bookmaker_id> 庄家开关 /
    az:<fixture_id> 预设精算 / ac:<fixture_id> 自定义侧重 /
    ae:<mode>:<fixture_id>:<effort> 选推理强度后执行（mode=p预设/c自定义/r复盘）/
    fo:t:<mode> 切换侧重 / fo:x 补充侧重文字 / fo:go 按所选侧重开始精算
    """
    cb_id = cb.get("id")
    data = cb.get("data", "")
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    if not _authorized(chat_id):
        answer_callback(cb_id, "未授权")
        return

    # ── 停止精算/复盘（stopan:<task_id>）──
    # 该点击走 per-chat 执行器（快命令通道），不会被正在分析池里跑的任务阻塞，
    # 故能即时置位对应任务的 cancel 事件，让该分析循环在下一块数据到达时收尾退出。
    # 带 task_id：同一 chat 并行多个分析时，点哪条进度的按钮就停哪条，互不影响。
    if data.startswith("stopan:"):
        task_id = data[len("stopan:"):]
        if _task_state(task_id, chat_id) == "delivering":
            answer_callback(cb_id, "报告已定稿、正在送达，无法再停止")
            return
        kind = _analysis_cancel(task_id, chat_id)     # 核对 chat 所有权
        if not kind:
            answer_callback(cb_id, "该任务已结束或不存在")
        elif _task_state(task_id, chat_id) is None:
            # 尚未开跑就被撤销：登记已移除，不会发出任何模型请求
            answer_callback(cb_id, f"已取消{kind}（尚未开始）")
            edit_text(chat_id, message_id, f"🛑 已取消{kind}（尚未开始，未发出模型请求）。",
                      _NO_KB)
        else:
            answer_callback(cb_id, f"已请求停止{kind}，正在收尾…")
            edit_markup(chat_id, message_id, _stopping_keyboard(task_id))
        return

    # ── /fixtures 每场的「复盘/精算」直达按钮（访客可点，复用既有命令逻辑）──
    # fr:<fid> 复盘  fa:<fid> 精算。直接喂 fid 给 _cmd_review/_cmd_analyze，
    # 走它们原有的校验→弹强度/预览键盘流程，省去手输场次号。
    if data.startswith(("fr:", "fa:")):
        fid_str = data[3:]
        if not fid_str.isdigit():
            answer_callback(cb_id, "场次号错误")
            return
        answer_callback(cb_id)
        if data.startswith("fr:"):
            _cmd_review(chat_id, [fid_str])
        else:
            _cmd_analyze(chat_id, [fid_str])
        return

    # ── 复盘后归档实战教训（ls:<token>:go|no，仅管理员）──
    # 归档向导的 ls: 是三段式 ls:<token>:go/no；/llm 面板的 ls:<key> 是两段式，
    # 按段数区分，两段式放行给后面的 /llm 面板 handler 处理。
    if data.startswith("ls:") and data.count(":") == 2:
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可归档教训")
            return
        try:
            _, token, action = data.split(":")
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        if action == "no":
            with _lesson_lock:
                _lesson_pending.pop(token, None)
            answer_callback(cb_id, "已跳过")
            edit_text(chat_id, message_id, "已跳过，未归档实战教训。")
            return
        answer_callback(cb_id, "判断归属中…")
        # 重档路由判断较慢，丢后台池，不占死该 chat 工作线程（命令仍即时响应）
        _submit_bg(_lesson_step_route, chat_id, message_id, token)  # 三写一改向导第1步
        return

    # ── 三写一改向导：la:<token>:<slug> 选主题+产方案预览 ──
    if data.startswith("la:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可归档教训")
            return
        try:
            _, token, slug_choice = data.split(":", 2)
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        answer_callback(cb_id, "生成方案中…")
        # 重档编排归档方案较慢，丢后台池，不占死该 chat 工作线程
        _submit_bg(_lesson_step_compose, chat_id, message_id, token, slug_choice)
        return

    # ── 三写一改向导：lc:<token>:go 确认落盘 / :no 取消 ──
    if data.startswith("lc:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可归档教训")
            return
        try:
            _, token, action = data.split(":")
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        if action == "no":
            with _lesson_lock:
                _lesson_pending.pop(token, None)
            answer_callback(cb_id, "已取消")
            edit_text(chat_id, message_id, "已取消，未落盘。")
            return
        answer_callback(cb_id, "落盘中…")
        # 原子落盘 + 自检涉及多文件 IO，丢后台池，不占死该 chat 工作线程
        _submit_bg(_lesson_step_apply, chat_id, message_id, token)
        return

    # ── /lesson 独立命令：选日期(ld:)→选复盘报告(lf:)→蒸馏归档（仅管理员）──
    if data.startswith("ld:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可归档教训")
            return
        date = data[3:]
        kb = _lesson_report_keyboard(chat_id, date)
        answer_callback(cb_id)
        if kb is None:
            edit_text(chat_id, message_id, f"{date} 下无复盘报告。")
        else:
            edit_text(chat_id, message_id, f"📅 {date} —— 选择复盘报告：", kb)
        return
    if data.startswith("lf:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可归档教训")
            return
        try:
            idx = int(data[3:])
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        with _lesson_lock:
            browse = _lesson_browse.get(chat_id)
        if not browse or idx >= len(browse["files"]):
            answer_callback(cb_id, "会话已过期，请重新 /lesson")
            edit_text(chat_id, message_id, "⏳ 会话已过期，请重新 /lesson。")
            return
        directory = browse.get("dir") or _report_date_dir(
            browse["date"], existing=True)
        path = os.path.join(directory, browse["files"][idx])
        answer_callback(cb_id, "归档中…")
        # 读报告 + 重档路由较慢，丢后台池，不占死该 chat 工作线程
        _submit_bg(_lesson_archive_from_file, chat_id, message_id, path)
        return

    # ── /publish 发布到博客的回调（pdp:翻页/pd:选日期/pf:选报告/gt:/gv:，仅管理员）──
    if data.startswith(("pdp:", "pd:", "pf:", "gt:", "gv:")):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可发布")
            return
        _handle_publish_callback(cb_id, data, chat_id, message_id)
        return

    # ── /wxpublish 存微信公众号草稿的回调（wdp:翻页/wd:选日期/wf:选报告，仅管理员）──
    if data.startswith(("wdp:", "wd:", "wf:")):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可发布")
            return
        _handle_wxpublish_callback(cb_id, data, chat_id, message_id)
        return

    # ── /progress 的「盘路假设明细」按钮（hs:detail，仅管理员）──
    if data == "hs:detail":
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可查看")
            return
        answer_callback(cb_id, "正在统计明细，完成后发回…")
        _submit_bg(_run_data_progress_detail, chat_id)
        return

    # ── 发布成功后广播到群/频道（bx:，仅管理员）──
    # 格式 bx:<token>:<idx> 切换目标勾选 / bx:<token>:send 发送 / bx:<token>:cancel 取消
    if data.startswith("bx:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可操作")
            return
        try:
            _, token, action = data.split(":")
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        if action == "cancel":
            with _publish_lock:
                _broadcast_pending.pop(token, None)
            answer_callback(cb_id, "已跳过通知")
            edit_text(chat_id, message_id, "🚫 未通知群聊/频道。")
            return
        if action == "send":
            answer_callback(cb_id, "发送中…")
            # 逐目标推送(多次 HTTP)，丢后台池，不占死该 chat 工作线程
            _submit_bg(_broadcast_do, chat_id, message_id, token)
            return
        # 切换某目标的勾选状态
        with _publish_lock:
            info = _broadcast_pending.get(token)
            if info is None:
                answer_callback(cb_id, "会话已过期")
                edit_text(chat_id, message_id, "⏳ 广播会话已过期。")
                return
            if action.isdigit():
                idx = int(action)
                if idx in info["selected"]:
                    info["selected"].discard(idx)
                else:
                    info["selected"].add(idx)
        answer_callback(cb_id)
        edit_markup(chat_id, message_id, _broadcast_keyboard(token))
        return

    # fmc belongs only to full-model configuration; fx remains /fixtures.
    if data.startswith("fmc:"):
        _handle_full_model_callback(cb_id, data, chat_id, message_id)
        return

    # ── /llm 管理面板回调（ltg:组选模型 / ltgm:执行组测试 / lt:旧测试 / lr:重置 / le:开关 /
    #    ls:改参数 / lm:刷新 / lx:重置参数 /
    #    lms:开模型选择器 / lmv:写模型槽位 / lmt:旧档位按钮，仅管理员）──
    if data.startswith((
            "ltg:", "ltgm:", "lt:", "lte:", "lr:", "le:", "ls:", "lm:", "lx:",
            "lms:", "lmv:", "lmt:")):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可操作")
            return
        if data.startswith(("lms:", "lmv:", "lmt:")):
            _handle_llm_model_callback(cb_id, data, chat_id, message_id)
            return
        if data.startswith("ltgm:"):
            parts = data.split(":", 2)
            if len(parts) != 3 or parts[1] not in config.LLM_ROUTE_GROUPS:
                answer_callback(cb_id, "测试参数无效")
                return
            group, model = parts[1], parts[2]
            models = config.llm_models_in_group(group)
            if model not in models:
                answer_callback(cb_id, "模型候选已变化，请重新选择")
                return
            answer_callback(cb_id, f"正在测试 {config.llm_model_display_id(model)}…")
            _submit_bg(_llm_run_group_probe, chat_id, message_id, group, model)
            return
        if data.startswith("ltg:"):
            group = data[4:]
            if group not in config.LLM_ROUTE_GROUPS:
                answer_callback(cb_id, "密钥组无效")
                return
            models = config.llm_models_in_group(group)
            if not models:
                answer_callback(cb_id, "该组没有已注册模型")
                return
            answer_callback(cb_id, f"请选择 {group} 的测试模型")
            edit_text(chat_id, message_id,
                      f"<b>🧪 {group}：请选择测试模型</b>\n"
                      "将使用该组每条 key 各发送一次最小请求。",
                      _llm_group_probe_keyboard(group))
            return
        if data.startswith("lte:"):
            # lte:<i> 展开该端点测试行为 重/平衡/轻；lte:x 收起。仅重绘键盘，不测。
            arg = data[4:]
            answer_callback(cb_id)
            idx = int(arg) if arg.isdigit() else None
            _llm_refresh(chat_id, message_id, expand_test=idx)
            return
        if data.startswith("lt:"):
            # lt:<target>:<which>，target=all 或端点序号，which=heavy/balanced/light/both。
            # 缺 which 段兼容旧格式（默认 heavy）。连通性测试可能数秒 → 丢该 chat
            # 专属线程池，不阻塞轮询（both 会发 2N 个请求，更该异步）。
            rest = data[3:].split(":")
            target = rest[0]
            which = rest[1] if len(rest) > 1 and rest[1] in (
                "heavy", "balanced", "light", "both") else "heavy"
            answer_callback(cb_id, "测试中…")
            # 丢通用后台池而非 per-chat 池：连通性测试数秒，不占死该 chat 的
            # 唯一工作线程，测试期间命令/停止键仍即时响应。
            _submit_bg(_llm_run_probe, chat_id, message_id, target, which)
            return
        if data.startswith("lr:"):
            try:
                idx = int(data[3:])
            except ValueError:
                answer_callback(cb_id, "序号错误")
                return
            ok = llm_client.reset_breaker(idx)
            answer_callback(cb_id, "已重置该端点熔断" if ok else "序号越界")
            _llm_refresh(chat_id, message_id)
            return
        if data.startswith("le:"):
            # le:<idx>:<1开/0关> 手动开关端点
            try:
                _, sidx, sflag = data.split(":")
                idx, want_on = int(sidx), sflag == "1"
            except ValueError:
                answer_callback(cb_id, "参数错误")
                return
            ok = llm_client.set_enabled(idx, want_on)
            if not ok:
                answer_callback(cb_id, "序号越界")
                return
            # 全部停用时给出显式提醒（此时任何精算都会失败）
            if llm_client.enabled_count() == 0:
                answer_callback(cb_id, "⚠️ 已停用，当前无启用端点！")
            else:
                answer_callback(cb_id, "已启用该端点" if want_on else "已停用该端点")
            _llm_refresh(chat_id, message_id)
            return
        if data.startswith("ls:"):
            key = data[3:]
            spec = config.LLM_SETTING_SPECS.get(key)
            if spec is None:
                answer_callback(cb_id, "未知参数")
                return
            _pending_llm_set[chat_id] = key
            answer_callback(cb_id, f"请回复 {spec['label']} 的新值")
            send(chat_id,
                 f"✏️ 修改 <b>{spec['label']}</b>（当前 "
                 f"{_fmt_num(llm_client.get_settings().get(key, spec['default']))}）\n"
                 f"{spec['help']}\n"
                 f"请回复一个 {spec['min']}~{spec['max']} 的数字（发 /cancel 取消）。",
                 {"force_reply": True,
                  "input_field_placeholder": f"{spec['min']}~{spec['max']}"})
            return
        if data.startswith("lx:"):
            if data == "lx:reset":
                conn = db.get_conn()
                try:
                    db.reset_llm_settings(conn)
                finally:
                    conn.close()
                llm_client.reload_settings()
                answer_callback(cb_id, "参数已恢复默认")
                _llm_refresh(chat_id, message_id)
            else:
                answer_callback(cb_id)
            return
        # lm: 刷新
        answer_callback(cb_id)
        _llm_refresh(chat_id, message_id)
        return

    # /fixtures 过去/未来切换 + 翻页 + 刷新（访客可点）。格式 fx:<view>[:<page>[:r]]
    # 末段为 r → 手动刷新：对可疑场次做更大范围的实时状态校正后重绘。
    if data.startswith("fx:"):
        parts = data.split(":")
        view = parts[1] if len(parts) > 1 and parts[1] in ("past", "future") else "future"
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        refresh = len(parts) > 3 and parts[3] == "r"
        if refresh:
            # 手动刷新会重拉全部启用联赛赛程（十几~几十个请求 + 节流），可能耗时数十秒。
            # 先给即时反馈并把消息改成"刷新中"，避免用户以为卡住重复点。
            answer_callback(cb_id, "正在重拉赛程（约数十秒）…")
            edit_text(chat_id, message_id, "🔄 正在重拉全部联赛赛程、校正开球时间与状态，请稍候…")
        text, kb = _render_fixtures(view, page, refresh=refresh)
        answer_callback(cb_id)
        edit_text(chat_id, message_id, text, kb)
        return

    # 走地退订按钮（访客可点，退自己的订阅）
    if data.startswith("ul:"):
        fid = int(data[3:])
        conn = db.get_conn()
        try:
            ok = db.disable_live_sub(conn, chat_id, fid)
        finally:
            conn.close()
        answer_callback(cb_id, "已退订" if ok else "未找到该订阅")
        # 刷新列表（点完即更新这条消息）
        conn = db.get_conn()
        try:
            subs = db.list_live_subs_for_chat(conn, chat_id)
        finally:
            conn.close()
        if subs:
            lines = ["你订阅的走地比赛（点按钮退订）："]
            buttons = []
            for (sfid, home, away, league, commence) in subs:
                lg = f"（{league}）" if league else ""
                lines.append(f"<code>{sfid}</code> {home or '?'} vs {away or '?'}{lg}")
                buttons.append([{"text": f"❌ 退订 {home or sfid} vs {away or ''}".strip(),
                                 "callback_data": f"ul:{sfid}"}])
            edit_text(chat_id, message_id, "\n".join(lines))
            edit_markup(chat_id, message_id, {"inline_keyboard": buttons})
        else:
            edit_text(chat_id, message_id, "已全部退订，当前无走地订阅。")
            edit_markup(chat_id, message_id, {"inline_keyboard": []})
        return

    # 基本面预分析按钮（可选）：提交到分析池，带停止键、可与精算并行、不阻塞命令。
    if data.startswith("afund:"):
        fid_str = data[len("afund:"):]
        if not fid_str.isdigit():
            answer_callback(cb_id, "场次号错误")
            return
        result = _submit_analysis(chat_id, "基本面预分析", _run_fundamentals,
                                  fid=int(fid_str))
        answer_callback(cb_id, _submit_reply(result, "开始基本面预分析…", "基本面预分析"))
        return

    # 全模型交叉精算：管理员点击后先选择标准或自定义侧重。
    if data.startswith("am:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可用")
            return
        fid_str = data[len("am:"):]
        if not fid_str.isdigit():
            answer_callback(cb_id, "场次号错误")
            return
        fid = int(fid_str)
        answer_callback(cb_id, "请选择精算方式")
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        send(chat_id, "🧪 全模型交叉精算：请选择方式\n"
                      "标准精算使用 /llm 中保存的精算模型分工和推理强度；\n"
                      "自定义精算会把你的侧重同时传给所有专家、合并及审计模型。",
             {"inline_keyboard": [[
                 {"text": "🎯 标准精算", "callback_data": f"amp:{fid}"},
                 {"text": "✍️ 自定义侧重精算", "callback_data": f"amc:{fid}"},
             ]]})
        return

    if data.startswith("amp:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可用")
            return
        fid_str = data[len("amp:"):]
        if not fid_str.isdigit():
            answer_callback(cb_id, "场次号错误")
            return
        result = _submit_analysis(chat_id, "全模型精算", _run_multi_sop,
                                  fid=int(fid_str), extra_instruction="")
        answer_callback(cb_id, _submit_reply(result, "已受理全模型精算…", "全模型精算"))
        return

    if data.startswith("amc:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可用")
            return
        fid_str = data[len("amc:"):]
        if not fid_str.isdigit():
            answer_callback(cb_id, "场次号错误")
            return
        answer_callback(cb_id, "请回复自定义侧重")
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        _add_pending_text(
            chat_id, "multi", int(fid_str),
            prompt=(f"✍️ 请回复本条消息，描述 fixture {fid_str} 的全模型精算侧重。\n"
                    "该侧重会传给所有专家、合并及审计模型；不能违反SOP。\n"
                    "例：「重点分析临场异动和大小球，不要泛泛复述基本面」。\n"
                    "（同时有多场待补充时请务必「回复」对应提示；发 /cancel 取消）"),
            placeholder="输入精算侧重…")
        return

    # 预设精算按钮：不直接跑，先弹推理强度选择（ae:p:<fid>:<effort>）
    if data.startswith("az:"):
        fid = int(data[3:])
        answer_callback(cb_id, "请选择推理强度")
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        send(chat_id, "🎯 预设精算：请选择推理强度\n"
                      f"{_effort_prompt(chat_id)}\n"
                      "低档更快省额度，高档通常更慢更深。",
             _effort_keyboard(chat_id, "p", fid))
        return

    # 自定义侧重按钮：也先选推理强度（ae:c:<fid>:<effort>），选完再要侧重文字
    if data.startswith("ac:"):
        fid = int(data[3:])
        answer_callback(cb_id, "请选择推理强度")
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        send(chat_id, "✍️ 自定义侧重：先选推理强度，下一步再选侧重（大小球 / 波胆 / 激进 / 保守 / 补充文字）。\n"
                      f"{_effort_prompt(chat_id)}",
             _effort_keyboard(chat_id, "c", fid))
        return

    # 自定义侧重键盘：fo:<panel>:t:<mode> 切换 / fo:<panel>:x 补充文字 / fo:<panel>:go 开始精算
    if data.startswith("fo:"):
        _handle_focus_callback(cb_id, chat_id, message_id, data)
        return

    # 全模型交叉复盘：不弹统一强度，分标准/自定义两种入口。
    if data.startswith("rmx:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可用")
            return
        fid_str = data[len("rmx:"):]
        if not fid_str.isdigit():
            answer_callback(cb_id, "场次号错误")
            return
        fid = int(fid_str)
        answer_callback(cb_id, "请选择全模型复盘方式")
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        send(chat_id,
             "🧪 全模型交叉复盘：先让全模型在不知道比分和基本面的情况下盲推，"
             "再揭晓赛果做分模块归因。\n请选择：",
             {"inline_keyboard": [[
                 {"text": "🎯 标准全模型复盘",
                  "callback_data": f"rmxp:{fid}"},
                 {"text": "✍️ 自定义侧重复盘",
                  "callback_data": f"rmxc:{fid}"},
             ]]})
        return

    if data.startswith("rmxp:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可用")
            return
        fid_str = data[len("rmxp:"):]
        if not fid_str.isdigit():
            answer_callback(cb_id, "场次号错误")
            return
        result = _submit_analysis(chat_id, "全模型复盘", _run_multi_review,
                                  fid=int(fid_str), extra_instruction="")
        answer_callback(cb_id, _submit_reply(result, "已受理全模型复盘…", "全模型复盘"))
        return

    if data.startswith("rmxc:"):
        if not _is_admin(chat_id):
            answer_callback(cb_id, "仅管理员可用")
            return
        fid_str = data[len("rmxc:"):]
        if not fid_str.isdigit():
            answer_callback(cb_id, "场次号错误")
            return
        answer_callback(cb_id, "请回复复盘侧重")
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        _add_pending_text(
            chat_id, "multi_review", int(fid_str),
            prompt=(f"✍️ 请回复本条消息，描述 fixture {fid_str} 的全模型复盘侧重。\n"
                    "侧重会传给全部复盘专家、合并及审计模型，但不会泄漏赛果到盲推阶段。\n"
                    "（同时有多场待补充时请务必「回复」对应提示；发 /cancel 取消）"),
            placeholder="输入复盘侧重…")
        return

    # 复盘模式选定：rm:<sub>:<fid>（sub=b 只盲推/c 只对照/a 两步全跑）→ 再弹强度键盘
    if data.startswith("rm:"):
        try:
            _, sub, sfid = data.split(":")
            fid = int(sfid)
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        if sub not in ("b", "c", "a"):
            answer_callback(cb_id, "未知复盘模式")
            return
        label = {"b": "只盲推", "c": "只对照", "a": "两步全跑"}[sub]
        answer_callback(cb_id, f"复盘方式：{label}，请选推理强度")
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        send(chat_id, f"🔬 复盘【{label}】：请选择推理强度\n"
                      f"{_effort_prompt(chat_id)}\n"
                      "低档更快省额度，高档通常更慢更深。",
             _effort_keyboard(chat_id, f"r{sub}", fid))
        return

    # 推理强度选定：ae:<mode>:<fid>:<effort>
    #   mode=p 预设精算→直接跑；c 自定义→置位待输入侧重文字；
    #   rb/rc/ra 复盘（只盲推/只对照/两步全跑）→ 跑对应 sub_mode
    if data.startswith("ae:"):
        try:
            _, mode, sfid, eff = data.split(":")
            fid = int(sfid)
        except ValueError:
            answer_callback(cb_id, "参数错误")
            return
        # 权限校验：访客不能选超出白名单的高强度（防伪造回调）
        current_model = llm_client.get_tier_model(
            "heavy", visitor=not _is_admin(chat_id))
        if eff not in config.LLM_EFFORT_LABELS \
                or not config.llm_model_supports_effort(current_model, eff) or (
                not _is_admin(chat_id)
                and eff not in config.LLM_EFFORT_VISITOR_ALLOWED):
            answer_callback(cb_id, f"当前模型 {current_model} 不支持该强度")
            return
        edit_markup(chat_id, message_id, {"inline_keyboard": []})
        eff_label = config.LLM_EFFORT_LABELS[eff]
        if mode == "c":
            answer_callback(cb_id, f"强度：{eff_label}，请选择侧重")
            _open_focus_panel(chat_id, fid, eff,
                              f"fixture {fid}｜强度已设【{eff_label}】。\n" + _FOCUS_PROMPT)
        elif mode.startswith("r"):
            # 复盘：mode = rb(只盲推)/rc(只对照)/ra(两步全跑)
            sub_map = {"rb": "blind", "rc": "compare", "ra": "all"}
            sub_mode = sub_map.get(mode, "all")
            # 提交到独立分析池：期间该 chat 仍可用其它命令、停止按钮，也可再并行
            result = _submit_analysis(chat_id, "复盘", _run_review, fid=fid,
                                      effort=eff, sub_mode=sub_mode)
            answer_callback(cb_id, _submit_reply(
                result, f"强度：{eff_label}，已受理复盘…", "复盘"))
        else:
            result = _submit_analysis(chat_id, "精算", _run_sop, fid=fid,
                                      extra_instruction="", effort=eff)
            answer_callback(cb_id, _submit_reply(
                result, f"强度：{eff_label}，已受理精算…", "精算"))
        return

    # 配置类按钮（联赛/庄家开关、翻页、搜索添加、改赛季）仅管理员可点
    if data.startswith(("tl:", "tb:", "lp:", "ag:", "sea:", "sey:")) \
            and not _is_admin(chat_id):
        answer_callback(cb_id, "仅管理员可改配置")
        return

    conn = db.get_conn()
    try:
        if data.startswith("tl:"):
            # tl:<id> 或 tl:<id>:<page>（带页码则翻转后停在该页）
            rest = data[3:].split(":")
            lid = int(rest[0])
            page = int(rest[1]) if len(rest) > 1 else 0
            new = db.toggle_league(conn, lid)
            answer_callback(cb_id, "已启用" if new else "已停用")
            edit_markup(chat_id, message_id, _leagues_keyboard(page))
        elif data.startswith("lp:"):
            arg = data[3:]
            if arg == "noop":
                answer_callback(cb_id)
            else:
                answer_callback(cb_id)
                edit_markup(chat_id, message_id, _leagues_keyboard(int(arg)))
        elif data.startswith("sea:"):
            # sea:<id>:<page> 打开某联赛的赛季选择面板（就地替换键盘）
            try:
                _, sid, spage = data.split(":")
                lid, page = int(sid), int(spage)
            except ValueError:
                answer_callback(cb_id, "参数错误")
                return
            row = conn.execute(
                "SELECT league_name, season FROM watched_leagues WHERE league_id=?",
                (lid,)).fetchone()
            if not row:
                answer_callback(cb_id, "联赛不存在")
                edit_markup(chat_id, message_id, _leagues_keyboard(page))
                return
            answer_callback(cb_id, "选择赛季")
            edit_text(chat_id, message_id,
                      f"📅 为 <b>{config.league_label(lid, row[0])}</b> 选择抓取赛季"
                      f"（当前 {row[1]}）：\n跨年联赛（如 2026-27 赛季）按起始年 2026 记；日职联例外，记 2027。",
                      _season_keyboard(lid, page, row[1]))
        elif data.startswith("sey:"):
            # sey:<id>:<page>:<season> 选定赛季 → 切库 → 回联赛面板本页
            try:
                _, sid, spage, sseason = data.split(":")
                lid, page, season = int(sid), int(spage), int(sseason)
            except ValueError:
                answer_callback(cb_id, "参数错误")
                return
            ok = db.set_league_season(conn, lid, season)
            answer_callback(cb_id, f"赛季已设为 {season}" if ok else "联赛不存在")
            edit_text(chat_id, message_id,
                      "点击切换联赛抓取开关（✅启用 / ⬜停用）；点 📅 改赛季：",
                      _leagues_keyboard(page))
        elif data.startswith("ag:"):
            # ag:<league_id>:<season> 搜索结果点选 → 添加并启用
            _, sid, sseason = data.split(":")
            lid, season = int(sid), int(sseason)
            ld = api_client.api_get("/leagues", {"id": lid})
            lresp = (ld or {}).get("response", [])
            name = lresp[0]["league"]["name"] if lresp else f"League {lid}"
            db.add_league(conn, lid, name, season)
            answer_callback(cb_id, f"已添加 {name}")
            send(chat_id, f"✅ 已添加并启用：<b>{name}</b> "
                          f"(id={lid}, season={season})，下次抓取生效。")
        elif data.startswith("tb:"):
            bid = int(data[3:])
            new = db.toggle_bookmaker(conn, bid)
            answer_callback(cb_id, "已启用" if new else "已停用")
            edit_markup(chat_id, message_id, _bookmakers_keyboard())
        else:
            answer_callback(cb_id)
    finally:
        conn.close()


# ─── long polling 主循环 ─────────────────────────────────────────────────────
def run_polling(stop_flag=lambda: False) -> None:
    """阻塞式 long polling。stop_flag() 返回 True 时退出。"""
    if not TOKEN:
        log.error("未配置 TELEGRAM_BOT_TOKEN，bot 不启动")
        return
    log.info("Telegram bot 启动，白名单 %d 人", len(ALLOWED_CHAT_IDS))
    # 注入 LLM 告警钩子：熔断打开/自动恢复时经 alert_admins 只推管理员（访客无感知）。
    # 依赖注入而非 llm_client 直接 import tgbot，避免循环依赖。
    llm_client.set_alert_hook(alert_admins, clear_alert_dedup)
    route_issues = llm_client.routing_issues()
    if route_issues:
        detail = "\n".join(f"· {item}" for item in route_issues)
        log.error("LLM 密钥组配置问题：%s", "；".join(route_issues))
        alert_admins(
            "⚠️ LLM 密钥组配置需要处理：\n" + detail
            + "\n请检查 .env 的 LLM_ROUTE_ENDPOINTS 后重启。",
            dedup_key="llm-route-config")
    # 启动时打印实际读到的广播目标，便于排查 /publish 不弹通知按钮：
    # 若这里是 0 个，说明 .env 的 TELEGRAM_BROADCAST_TARGETS 没被读到（未配/格式错/未重启）。
    bt = config.TELEGRAM_BROADCAST_TARGETS
    log.info("广播目标 %d 个：%s", len(bt),
             "、".join(f"{lbl}({cid})" for lbl, cid in bt) or "（无，/publish 不弹通知按钮）")
    setup_commands()   # 注册 / 命令菜单（输入框打 / 弹出）
    offset = None
    last_processed = -1   # 已处理的最大 update_id，去重水位线（防同一 update 被重复消费）

    # 启动时丢弃积压 update：重启后 offset=None 会拉回 Telegram 保留(最长24h)的
    # 所有未确认旧消息，导致历史命令被重新执行。offset=-1 仅取最后一条并据此
    # 确认掉之前全部积压，避免重启重放。
    try:
        r0 = requests.get(f"{API_BASE}/getUpdates",
                          params={"offset": -1, "timeout": 0}, timeout=15)
        backlog = r0.json().get("result", [])
        if backlog:
            last_uid = backlog[-1]["update_id"]
            offset = last_uid + 1
            last_processed = last_uid   # 这些积压全部视为已处理，不再执行
            log.info("启动丢弃积压 update（截至 update_id=%s）", last_uid)
    except requests.exceptions.RequestException as e:
        log.warning("启动清积压失败（忽略，继续）: %s", e)

    while not stop_flag():
        try:
            params = {"timeout": config.TG_POLL_TIMEOUT}
            if offset is not None:
                params["offset"] = offset
            r = requests.get(f"{API_BASE}/getUpdates", params=params, timeout=70)
            updates = r.json().get("result", [])
            if updates:
                log.info("收到 %d 个 update: %s", len(updates),
                         [(u.get("update_id"),
                           ("msg:" + u["message"].get("text", "")[:20])
                           if "message" in u else
                           ("cb:" + u.get("callback_query", {}).get("data", "")))
                          for u in updates])
            for u in updates:
                uid = u["update_id"]
                offset = uid + 1            # 始终前移 offset 确认，避免重拉
                if uid <= last_processed:   # 已处理过的 update，跳过（去重）
                    log.warning("跳过重复 update_id=%s", uid)
                    continue
                last_processed = uid
                # 不在轮询线程里直接处理——丢给该 chat 的专属执行器，使轮询线程
                # 立刻回到 getUpdates，不被任何用户的耗时命令（LLM 精算）阻塞。
                if "message" in u:
                    m = u["message"]
                    cid = m.get("chat", {}).get("id")
                    if cid is not None:
                        _submit_for_chat(cid, handle_message, m)
                elif "callback_query" in u:
                    cb = u["callback_query"]
                    cid = cb.get("message", {}).get("chat", {}).get("id")
                    if cid is not None:
                        _submit_for_chat(cid, handle_callback, cb)
        except requests.exceptions.RequestException as e:
            log.warning("getUpdates 异常，5s 后重试: %s", e)
            time.sleep(5)
        except Exception:
            log.exception("处理 update 出错，继续")
            time.sleep(1)

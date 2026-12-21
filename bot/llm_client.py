"""
LLM 端点池 —— 多端点故障转移 + 每端点熔断器 + 连通性探针

analyzer.py 只负责构造 prompt，真正的 HTTP 调用、重试、失败隔离全在这里。
设计对标 cc switch 的「多供应商 + 熔断」思路，落到本项目的既有模式：

  - 端点只来自 .env 的 LLM_ROUTE_ENDPOINTS（group|key|url|label），每条 key
    只属于一个授权组（IKuncode / CPA 均按模型家族分别配置 key）。
    多 key 轮换/标记坏点/切换的模式移植自 api_client.py 的 _switch_key/api_get。
  - 每个槽位（档位×角色）有【主模型 + 回退模型】：先按主模型的授权组轮转与故障转移；
    允许的端点全走完仍无成功（全熔断/全停用/无端点）才升级到回退模型的密钥组。
  - 先按角色/档位选模型，再按模型选允许的密钥组，在这些组的端点间轮转和故障转移；每端点一个
    内存态 Breaker（CLOSED→OPEN→HALF_OPEN→CLOSED），10 个可调参数
    来自 db.llm_settings（TG /llm 面板实时改，免重启），缺库/缺键回退 config 默认。
  - chat()：阻塞，按端点顺序故障转移，跳过 OPEN 端点，全挂返回错误串（不抛异常，
    保持 analyzer 既有契约：失败返回以「LLM 请求失败/超时/网络错误…」开头的说明串）。
  - stream_chat()：流式，只在【首字节前】故障转移（此时 UI 未显示任何内容，安全）；
    一旦开始吐正文再断，则不静默重启（会重复可见输出），但失败仍记进 Breaker
    以引导下一次请求避开坏端点。
  - probe()：对单端点发最小 chat 请求，返回 HTTP 状态/真实延迟/model/熔断态；
    纯诊断，不计入 Breaker 统计（健康检查不该污染故障转移的错误率）。
"""

import os
import re
import time
import json
import hashlib
import logging
import threading
import uuid
from time import monotonic
from collections import deque

import requests
from dotenv import load_dotenv

from . import config, db

load_dotenv()
log = logging.getLogger("odds_bot.llm")


# ─── 管理员告警钩子（依赖注入，避免 llm_client → tgbot 循环 import）──────────
# tgbot 已 import llm_client；llm_client 不能反向 import tgbot。故这里留一个可注入
# 的回调，由 tgbot 启动时调 set_alert_hook(alert_admins) 装上。未装（如探针/离线）
# 时静默降级为只写日志。签名对齐 tgbot.alert_admins(text, dedup_key=None)。
_alert_hook = None
_alert_dedup_clear = None


def set_alert_hook(fn, dedup_clear=None) -> None:
    """注入管理员告警回调。
    fn(text: str, dedup_key: str | None) -> None —— 发告警（当日按 dedup_key 去重）。
    dedup_clear(dedup_key: str) -> None —— 可选，清掉某去重键（手动重置端点后调，
    使再次熔断/恢复能重新告警）。"""
    global _alert_hook, _alert_dedup_clear
    _alert_hook = fn
    _alert_dedup_clear = dedup_clear


def _alert(text: str, dedup_key: str | None = None) -> None:
    """向管理员告警（若已注入钩子），否则只记日志。绝不因告警失败影响主流程。"""
    log.warning("LLM 告警: %s", text)
    if _alert_hook is None:
        return
    try:
        _alert_hook(text, dedup_key)
    except Exception:
        log.exception("LLM 告警钩子执行失败（忽略，不影响主流程）")


def _clear_alert_dedup(dedup_key: str) -> None:
    """清掉某告警去重键（若注入了 dedup_clear）。静默失败。"""
    if _alert_dedup_clear is None:
        return
    try:
        _alert_dedup_clear(dedup_key)
    except Exception:
        log.exception("清告警去重键失败（忽略）")


# ─── 请求头清洗（从 analyzer 迁来，analyzer 改为 import 本函数）──────────────
def clean_header_value(raw: str) -> str:
    """清洗将放进 HTTP 头的配置值。

    从聊天/文档复制 key/url 时常混入非 ASCII 不可见字符（全角空格 U+3000、
    零宽空格 U+200B、BOM 等），会导致 requests 编码请求头时
    UnicodeEncodeError('latin-1')。这里去掉首尾常见不可见字符 + 所有非 ASCII，
    并记录告警，避免整条命令崩溃。
    """
    s = raw.strip().strip("　​‌‍﻿\xa0")
    ascii_only = s.encode("ascii", "ignore").decode("ascii")
    if ascii_only != s:
        log.warning("配置值含非 ASCII 字符，已剥离 %d 个（请检查 .env 是否复制带入"
                    "全角符号）", len(s) - len(ascii_only))
    return ascii_only


# ─── 端点池（.env 解析，进程启动一次）───────────────────────────────────────
def _legacy_env_present() -> list[str]:
    """检测 .env 里还留着的旧路由变量名（已不参与路由，仅用于面板提示）。

    这次故障的根因就是「新分组逻辑写好了，但 .env 只有旧变量，于是整套新逻辑被绕过
    且无任何告警」。旧变量现已彻底不参与路由，这里只负责把它们的存在显式报出来。
    """
    return [name for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_ENDPOINTS",
                              "LLM_SUPPORTED_MODELS")
            if os.getenv(name, "").strip()]


def _parse_route_endpoints(raw: str | None = None) -> list[dict]:
    """解析新分组格式：group|key|base_url|label。

    每条凭据只属于一个授权组；同一组可重复多条 key。未知组、缺 key/url、或同一
    key 被分配到多个组时拒绝该条，日志永不输出 key。
    """
    source = os.getenv("LLM_ROUTE_ENDPOINTS", "") if raw is None else raw
    eps: list[dict] = []
    seen: dict[str, str] = {}
    for item in re.split(r"[,\n]", source):
        item = item.strip()
        if not item:
            continue
        parts = [part.strip() for part in item.split("|")]
        if len(parts) < 4:
            log.error("LLM_ROUTE_ENDPOINTS 条目字段不足（需 group|key|url|label）")
            continue
        group = parts[0]
        key = clean_header_value(parts[1])
        url = clean_header_value(parts[2]).rstrip("/")
        label = parts[3] or f"{group}-{len(eps) + 1}"
        if group not in config.LLM_ROUTE_GROUPS:
            log.error("LLM_ROUTE_ENDPOINTS 含未知分组：%s", group)
            continue
        if not (key and url):
            log.error("LLM_ROUTE_ENDPOINTS 分组 %s 缺 key 或 base_url", group)
            continue
        previous_group = seen.get(key)
        if previous_group is not None:
            if previous_group != group:
                log.error("同一 LLM 凭据被分配到多个组：%s / %s",
                          previous_group, group)
            continue
        seen[key] = group
        eps.append({
            "key": key,
            "base_url": url,
            "label": label,
            "route_group": group,
        })
    return eps


_ENDPOINTS: list[dict] = _parse_route_endpoints()


def _sig(ep: dict) -> str:
    """端点签名 group|label|url（不含 key），作 DB 稳定主键——
    不依赖易变的数组下标，增删端点后仍能对上原来的开关记录。"""
    return f"{ep['route_group']}|{ep['label']}|{ep['base_url']}"


def _legacy_sig(ep: dict) -> str:
    """分组改造前的端点签名 label|url。

    只用于【继承 DB 里旧的面板开关记录】（与 .env 解析无关）：老库里停用记录存的是
    label|url，删掉这层继承会让已停用端点在升级后静默复活。
    """
    return f"{ep['label']}|{ep['base_url']}"


# ─── 三档模型运行时选定（DB 懒加载，TG 改后 reload_runtime_models 失效）─────────
# 按【档位 tier】路由，不再靠模型名判定——模型运行时可切（如 astra/grok），
# 名字比较会失效。tier ∈ heavy/balanced/light。
_runtime_models: dict[str, str] | None = None
_runtime_lock = threading.Lock()


def _rt_key(tier: str, visitor: bool, kind: str = "model") -> str:
    """runtime-state 键：kind='model' 取主模型槽、'fallback' 取回退模型槽；
    管理员 <kind>_<tier>，访客 <kind>_<tier>_visitor。"""
    return f"{kind}_{tier}_visitor" if visitor else f"{kind}_{tier}"


def _load_runtime_models() -> dict[str, str]:
    """从 db.llm_runtime_state 读 12 个槽位（6 主 + 6 回退）；
    DB 异常回退 config 默认（管理员+访客各自）。"""
    defaults: dict[str, str] = {}
    for t in config.LLM_TIER_MODELS:
        defaults[f"model_{t}"] = config.llm_tier_default(t, False)
        defaults[f"model_{t}_visitor"] = config.llm_tier_default(t, True)
        defaults[f"fallback_{t}"] = config.llm_tier_fallback(t, False)
        defaults[f"fallback_{t}_visitor"] = config.llm_tier_fallback(t, True)
    try:
        conn = db.get_conn()
        try:
            raw = db.get_llm_runtime_state(conn)
        finally:
            conn.close()
        return {k: raw.get(k, defaults[k]) for k in defaults}
    except Exception as e:
        log.warning("读 llm_runtime_state 失败，回退 config 默认: %s", e)
        return defaults


def get_tier_model(tier: str, visitor: bool = False) -> str:
    """取某档某角色当前选定模型（进程内缓存，懒加载）。
    visitor=True 取访客那份，否则取管理员那份。未知档回退该角色默认。"""
    global _runtime_models
    if _runtime_models is None:
        with _runtime_lock:
            if _runtime_models is None:
                _runtime_models = _load_runtime_models()
    return _runtime_models.get(_rt_key(tier, visitor),
                               config.llm_tier_default(tier, visitor)
                               or config.LLM_MODEL)


def reload_runtime_models() -> None:
    """令模型缓存失效（TG /llm 切换/回退后调用），下次 get_tier_model 重读 DB。"""
    global _runtime_models
    with _runtime_lock:
        _runtime_models = None


def get_fallback_model(tier: str, visitor: bool = False) -> str:
    """取某档某角色当前选定的【回退模型】；空串 = 未设回退（不做跨组逃生）。"""
    global _runtime_models
    if _runtime_models is None:
        with _runtime_lock:
            if _runtime_models is None:
                _runtime_models = _load_runtime_models()
    return _runtime_models.get(_rt_key(tier, visitor, "fallback"),
                               config.llm_tier_fallback(tier, visitor)) or ""


def _set_slot(tier: str, model: str, visitor: bool, kind: str) -> bool:
    """写单个槽位并刷新缓存。校验 tier 合法 + model ∈ 该档可选池（回退槽允许空串）。"""
    if tier not in config.LLM_TIER_MODELS:
        return False
    try:
        conn = db.get_conn()
        try:
            ok = db.set_llm_runtime_state(
                conn, _rt_key(tier, visitor, kind), model)
        finally:
            conn.close()
    except Exception as e:
        log.warning("写 llm_runtime_state 失败 tier=%s visitor=%s kind=%s: %s",
                    tier, visitor, kind, e)
        return False
    if ok:
        reload_runtime_models()
    return ok


def set_tier_model(tier: str, model: str, visitor: bool = False) -> bool:
    """切换某档某角色的【主模型】并落库、刷新缓存。非法返回 False。"""
    return _set_slot(tier, model, visitor, "model")


def set_fallback_model(tier: str, model: str, visitor: bool = False) -> bool:
    """切换某档某角色的【回退模型】并落库；model 传空串 = 清空回退。"""
    return _set_slot(tier, model, visitor, "fallback")


def apply_fallback_models() -> None:
    """一键回退：把每个槽位当前选定的【回退模型】写进【主模型】槽，免重启。

    回退槽本身不动，故可反复点（幂等）。回退值为空或与主模型相同的槽位跳过。
    模型由用户在 /llm 面板自选，这里不读 config 常量。
    """
    # 先失效缓存再读：本函数「读回退值 → 写进主模型槽」，若缓存是旧的（换过 DB
    # 或别处刚改过值），会把过期的回退模型写进主槽。
    reload_runtime_models()
    try:
        conn = db.get_conn()
        try:
            for tier in config.LLM_TIER_MODELS:
                for visitor in (False, True):
                    target = get_fallback_model(tier, visitor)
                    if not target or target == get_tier_model(tier, visitor):
                        continue
                    db.set_llm_runtime_state(
                        conn, _rt_key(tier, visitor, "model"), target,
                        allow_any=True)
        finally:
            conn.close()
    except Exception as e:
        log.warning("一键启用回退模型失败: %s", e)
    reload_runtime_models()


def reset_runtime_models() -> None:
    """把 12 个槽位（6 主 + 6 回退）恢复为 config 默认。"""
    try:
        conn = db.get_conn()
        try:
            db.reset_llm_runtime_state(conn)
        finally:
            conn.close()
    except Exception as e:
        log.warning("恢复默认失败: %s", e)
    reload_runtime_models()


def _supports_model(ep: dict, model: str) -> bool:
    """端点的授权组是否覆盖该模型。"""
    return ep["route_group"] in config.llm_route_groups_for_model(model)


def resolve_model_chain(tier: str, visitor: bool = False) -> list[str]:
    """某槽位的模型尝试顺序：[主模型, 回退模型]。

    去重去空后，丢掉「所在密钥组在 .env 里一条端点都没配」的模型——主模型那组
    没买密钥时，靠回退模型自动兜住。访客槽默认留空，此时链为空。全丢完返回 []，
    由调用方报出缺哪个组（**不静默替换成用户没选的模型**——静默替换正是这次故障
    难以察觉的原因）。

    链长封顶 2：一次请求最多升级一次，额度可预期。
    """
    chain: list[str] = []
    for model in (get_tier_model(tier, visitor),
                  get_fallback_model(tier, visitor)):
        if not model or model in chain:
            continue
        if not configured_count_for_model(model):
            continue
        # 未登记模型照样入链（可能是用户指向网关的私有模型），但记一条告警：
        # 前缀推导对已下线的名字也会推出「有 key」的组（gpt-5.6-terra → ik_gpt），
        # 这类请求会 404 model_not_found，日志里要能一眼看出是模型名的问题。
        if not config.llm_model_registered(model):
            log.warning("槽位 tier=%s visitor=%s 的模型 %s 未登记于 "
                        "config.LLM_MODELS，按前缀路由到 %s；若上游不认该名字会 404",
                        tier, visitor, model,
                        "/".join(config.llm_route_groups_for_model(model)))
        chain.append(model)
    return chain


def chain_error(tier: str, visitor: bool = False) -> str:
    """模型链为空时的精确错误串：点名每个候选模型缺哪个密钥组。"""
    role = "访客" if visitor else "管理员"
    label = (config.LLM_TIER_MODELS.get(tier) or {}).get("label", tier)
    parts = []
    for model in (get_tier_model(tier, visitor),
                  get_fallback_model(tier, visitor)):
        if not model:
            continue
        groups = config.llm_route_groups_for_model(model)
        why = ("缺密钥组 " + "/".join(groups)) if groups else "未登记密钥组"
        parts.append(f"{config.llm_model_display_id(model)}（{why}）")
    if not parts:
        return (f"LLM 请求失败（{label}·{role} 未配置模型："
                "管理员尚未在 /llm 面板为该槽位选择模型）")
    detail = "；".join(parts)
    return (f"LLM 请求失败（{label}·{role} 无可用模型：{detail}。"
            "请在 .env 的 LLM_ROUTE_ENDPOINTS 补该组密钥，或用 /llm 面板改选模型）")


def route_groups_for_model(model: str) -> tuple[str, ...]:
    """公开模型的有序路由组，供面板与审计展示。"""
    return config.llm_route_groups_for_model(model)


def routing_issues() -> list[str]:
    """逐个检查 12 个槽位当前选定的模型有没有已配密钥组；不读取或暴露 key。

    同时把 .env 里残留的旧路由变量报出来——这次故障就是「旧变量在、新变量缺，
    整套分组逻辑被静默绕过」，所以残留必须显式可见。
    """
    issues: list[str] = []
    seen: set[str] = set()
    for tier, spec in config.LLM_TIER_MODELS.items():
        label = spec.get("label", tier)
        for visitor in (False, True):
            role = "访客" if visitor else "管理员"
            for kind, model in (("主", get_tier_model(tier, visitor)),
                                ("回退", get_fallback_model(tier, visitor))):
                if not model:
                    continue        # 回退可以不设，不算问题
                groups = config.llm_route_groups_for_model(model)
                if not groups:
                    reason = f"模型 {model} 未登记密钥组"
                elif not configured_count_for_model(model):
                    reason = (f"模型 {config.llm_model_display_id(model)} "
                              f"缺密钥组：{'/'.join(groups)}")
                elif not config.llm_model_registered(model):
                    # 不算硬故障（可能是网关私有模型），但要提示无法本地校验。
                    reason = (f"模型 {model} 不在 config.LLM_MODELS，"
                              f"已按前缀路由到 {'/'.join(groups)}；"
                              "若上游不认该名字会 404，请确认或改选")
                else:
                    continue
                item = f"{label}·{role}·{kind}：{reason}"
                if item not in seen:
                    seen.add(item)
                    issues.append(item)
            # 回退 == 主模型 → 逃生毫无意义（同模型同组，主组挂了回退必然也挂）。
            # 不静默改值（可能是用户刻意为之），但必须报出来。
            primary = get_tier_model(tier, visitor)
            fallback = get_fallback_model(tier, visitor)
            if fallback and fallback == primary:
                issues.append(f"{label}·{role}：回退模型与主模型同为 "
                              f"{config.llm_model_display_id(primary)}，"
                              "主组挂掉时回退也必然挂，等于没有回退——"
                              "请在 /llm 面板改选同档其它模型")
    leftovers = _legacy_env_present()
    if leftovers:
        issues.append(f"⚠️ .env 仍有旧变量 {'/'.join(leftovers)}，"
                      "它们已不参与路由，可删除以免误判配置生效")
    return issues


def available() -> bool:
    """至少有一个可用端点（key + base_url 齐全）。"""
    return bool(_ENDPOINTS)


def endpoints() -> list[dict]:
    """只读端点列表（含授权组，不含 key）供 TG 面板展示。"""
    return [{"label": e["label"], "base_url": e["base_url"],
             "route_group": e["route_group"]}
            for e in _ENDPOINTS]


def configured_groups() -> set[str]:
    """.env 里实际配了密钥的授权组集合。"""
    return {ep["route_group"] for ep in _ENDPOINTS}


# ─── 端点手动开关（DB 懒加载，TG 改后 reload_endpoint_state 失效）────────────
# 与熔断（自动隔离故障端点）正交：这里是运维「只连哪个」的手动控制。
# 停用集合存被停用的端点签名；表中无记录的端点默认启用。
_disabled_cache: set[str] | None = None
_disabled_lock = threading.Lock()


def _load_disabled() -> set[str]:
    """从 db.llm_endpoint_state 读被停用的端点签名；DB 异常时回退空集（全启用）。"""
    try:
        conn = db.get_conn()
        try:
            disabled = db.get_disabled_endpoints(conn)
            # 新签名加入 group；若旧 label|url 曾被停用，先在内存继承该状态。
            for ep in _ENDPOINTS:
                if _legacy_sig(ep) in disabled:
                    disabled.add(_sig(ep))
            return disabled
        finally:
            conn.close()
    except Exception as e:
        log.warning("读 llm_endpoint_state 失败，默认全部端点启用: %s", e)
        return set()


def _get_disabled() -> set[str]:
    """取停用签名集合（进程内缓存，首次访问懒加载）。"""
    global _disabled_cache
    if _disabled_cache is None:
        with _disabled_lock:
            if _disabled_cache is None:
                _disabled_cache = _load_disabled()
    return _disabled_cache


def reload_endpoint_state() -> None:
    """令开关缓存失效（TG 改开关后调用），下次选路重读 DB。"""
    global _disabled_cache
    with _disabled_lock:
        _disabled_cache = None


def is_enabled(idx: int) -> bool:
    """指定端点当前是否启用（未被手动停用）。越界视为未启用。"""
    if not (0 <= idx < len(_ENDPOINTS)):
        return False
    return _sig(_ENDPOINTS[idx]) not in _get_disabled()


def enabled_count() -> int:
    """当前启用（未被手动停用）的端点数。"""
    return sum(1 for i in range(len(_ENDPOINTS)) if is_enabled(i))


def configured_count_for_model(model: str) -> int:
    """配置中可承载指定模型的端点数（含手动停用的）。"""
    return sum(1 for ep in _ENDPOINTS if _supports_model(ep, model))


def enabled_count_for_model(model: str) -> int:
    """当前启用且可承载指定模型的端点数。"""
    return sum(1 for i, ep in enumerate(_ENDPOINTS)
               if _supports_model(ep, model) and is_enabled(i))


def set_enabled(idx: int, enabled: bool) -> bool:
    """手动开/关指定端点并落库，刷新缓存。越界返回 False。"""
    if not (0 <= idx < len(_ENDPOINTS)):
        return False
    try:
        conn = db.get_conn()
        try:
            db.set_endpoint_disabled(conn, _sig(_ENDPOINTS[idx]), not enabled)
            # 用户重新启用时清掉旧签名，否则下次重启会再次继承为停用。
            if enabled:
                db.set_endpoint_disabled(
                    conn, _legacy_sig(_ENDPOINTS[idx]), False)
        finally:
            conn.close()
    except Exception as e:
        log.warning("写端点开关失败 idx=%d: %s", idx, e)
        return False
    reload_endpoint_state()
    return True


# ─── 10 个可调参数缓存（DB 懒加载，TG 改后 reload_settings 失效）─────────────
_settings_cache: dict[str, float] | None = None
_settings_lock = threading.Lock()


def _load_settings() -> dict[str, float]:
    """从 db.llm_settings 读 10 参数；DB 未初始化/异常时回退 config 默认，
    保证 llm_client 在任何环境（含未 init_db 的探针）都能拿到完整参数。"""
    try:
        conn = db.get_conn()
        try:
            return db.get_llm_settings(conn)
        finally:
            conn.close()
    except Exception as e:
        log.warning("读 llm_settings 失败，回退 config 默认: %s", e)
        return {k: float(s["default"])
                for k, s in config.LLM_SETTING_SPECS.items()}


def get_settings() -> dict[str, float]:
    """取 10 参数（进程内缓存，首次访问懒加载）。走地 1min 循环高频调用，走缓存。"""
    global _settings_cache
    if _settings_cache is None:
        with _settings_lock:
            if _settings_cache is None:
                _settings_cache = _load_settings()
    return _settings_cache


def reload_settings() -> None:
    """令参数缓存失效（TG /llm 改值后调用），下次 get_settings 重读 DB。"""
    global _settings_cache
    with _settings_lock:
        _settings_cache = None


# ─── 熔断器（每端点一个，纯内存态，重启自然重置）────────────────────────────
class Breaker:
    """CLOSED→OPEN→HALF_OPEN→CLOSED 状态机。参数实时读 get_settings()，
    故 TG 改阈值后立即对在途判定生效。用滚动计数窗口(deque)算错误率，
    非精确时间桶——1C1G 够用。计时用 time.monotonic()（不受系统时钟跳变影响）。"""

    def __init__(self, idx: int, label: str = "") -> None:
        self.idx = idx
        self.label = label or f"端点{idx}"
        self._lock = threading.Lock()
        self.state = "CLOSED"
        self.consecutive = 0                 # 连续失败数（成功即清零）
        self.window: deque[bool] = deque(maxlen=200)  # True=成功，滚动错误率窗口
        self.opened_at = 0.0                 # 进 OPEN 的 monotonic 时刻
        self.half_ok = 0                     # 半开态累计成功数

    def allow(self) -> bool:
        """是否放行本次请求。OPEN 且未到恢复时间 → 拒绝(跳过该端点)。"""
        with self._lock:
            if self.state == "CLOSED":
                return True
            if self.state == "OPEN":
                wait = get_settings()["recovery_wait_seconds"]
                if monotonic() - self.opened_at >= wait:
                    self.state = "HALF_OPEN"   # 到点转半开，放一个探测请求过去
                    self.half_ok = 0
                    return True
                return False
            return True   # DEGRADED（仍放行、仅选路降优先）/ HALF_OPEN（放行探测）

    def record(self, ok: bool) -> None:
        """喂一次调用结果，驱动状态迁移。
        状态迁移在锁内决策、锁外发告警（Telegram HTTP 不可持锁调用）。"""
        event = None            # 'open' | 'recover' | 'degrade'，锁外据此告警
        reason = ""
        undegraded = False      # 降级→正常（静默），锁外清降级去重键
        with self._lock:
            self.window.append(bool(ok))
            if ok:
                self.consecutive = 0
                if self.state == "HALF_OPEN":
                    self.half_ok += 1
                    if self.half_ok >= get_settings()["recovery_success_threshold"]:
                        self._close()
                        event = "recover"
                elif self.state == "DEGRADED":
                    # 降级态一次成功即恢复正常（抖动收敛）。静默恢复不告警，
                    # 只清降级去重键，使日后再降级能重新告警；仅 log。
                    self._close()
                    undegraded = True
                    log.info("LLM 端点【%s】降级已自动恢复正常", self.label)
            else:
                self.consecutive += 1
                if self.state == "HALF_OPEN":
                    self._open()               # 半开期任一失败 → 立刻回 OPEN
                    # 半开探测又失败：不算「新打开」，避免与首次 open 告警重复刷屏
                elif self.state in ("CLOSED", "DEGRADED"):
                    st = get_settings()
                    # 降级阈值须 ≤ 失败阈值（config 已约束；运行时再兜底防误配）
                    deg_th = min(int(st["degrade_threshold"]),
                                 int(st["failure_threshold"]))
                    if self.consecutive >= st["failure_threshold"]:
                        self._open()
                        event = "open"
                        reason = f"连续失败 {self.consecutive} 次"
                    elif self._rate_tripped(st):
                        self._open()
                        event = "open"
                        total = len(self.window)
                        fails = sum(1 for x in self.window if not x)
                        reason = f"错误率 {fails / total * 100:.0f}%（{fails}/{total}）"
                    elif self.state == "CLOSED" and self.consecutive >= deg_th:
                        self.state = "DEGRADED"   # 轻度失败 → 降级预警（仍放行）
                        event = "degrade"
                        reason = f"连续失败 {self.consecutive} 次（未达熔断线）"
        if event == "open":
            wait = int(get_settings()["recovery_wait_seconds"])
            _alert(f"🔴 LLM 端点【{self.label}】已熔断（{reason}），暂停派发，"
                   f"{wait}s 后自动半开探活。可在 TG 发 /llm 查看或手动重置。",
                   dedup_key=f"llm_open_{self.idx}")
        elif event == "degrade":
            _alert(f"🟠 LLM 端点【{self.label}】已降级（{reason}），仍在用但选路已降优先，"
                   f"继续失败将熔断。可在 TG 发 /llm 查看。",
                   dedup_key=f"llm_degrade_{self.idx}")
        elif event == "recover":
            _alert(f"✅ LLM 端点【{self.label}】已自动恢复（半开探测成功，熔断关闭），"
                   f"重新纳入派发。", dedup_key=f"llm_recover_{self.idx}")
        # 降级→正常：清降级去重键，使日后再降级能重新告警（自身静默不发）
        if undegraded or event == "recover":
            _clear_alert_dedup(f"llm_degrade_{self.idx}")

    def _rate_tripped(self, st: dict[str, float]) -> bool:
        total = len(self.window)
        if total < st["min_requests"]:
            return False
        fails = sum(1 for x in self.window if not x)
        return (fails / total * 100.0) >= st["error_rate_threshold_pct"]

    def _open(self) -> None:
        self.state = "OPEN"
        self.opened_at = monotonic()
        self.half_ok = 0

    def _close(self) -> None:
        self.state = "CLOSED"
        self.consecutive = 0
        self.half_ok = 0
        self.window.clear()

    def reset(self) -> None:
        """管理员在 /llm 手动重置：强制回 CLOSED、清统计。手动重置不告警
        （是管理员主动操作，无需再通知自己）。同时清 open/recover 的当日去重键，
        使重置后若再次熔断/恢复能重新告警。"""
        with self._lock:
            self._close()
        _clear_alert_dedup(f"llm_open_{self.idx}")
        _clear_alert_dedup(f"llm_degrade_{self.idx}")
        _clear_alert_dedup(f"llm_recover_{self.idx}")

    def stats(self) -> dict:
        """供 /llm 面板展示：状态/连续失败/错误率/距半开剩余秒。"""
        with self._lock:
            total = len(self.window)
            fails = sum(1 for x in self.window if not x)
            rate = (fails / total * 100.0) if total else 0.0
            remain = 0
            if self.state == "OPEN":
                wait = get_settings()["recovery_wait_seconds"]
                remain = max(0, int(wait - (monotonic() - self.opened_at)))
            return {"state": self.state, "consecutive": self.consecutive,
                    "total": total, "fails": fails, "error_rate": rate,
                    "half_ok": self.half_ok, "open_remain": remain}


_breakers: list[Breaker] = [Breaker(i, _ENDPOINTS[i]["label"])
                            for i in range(len(_ENDPOINTS))]


def breaker_stats() -> list[dict]:
    """全部端点的熔断统计（含 label），供 /llm 面板。"""
    return [{"label": _ENDPOINTS[i]["label"], **_breakers[i].stats()}
            for i in range(len(_ENDPOINTS))]


def reset_breaker(idx: int) -> bool:
    """重置指定端点熔断器。越界返回 False。"""
    if 0 <= idx < len(_breakers):
        _breakers[idx].reset()
        return True
    return False


# ─── 载荷与请求头 ────────────────────────────────────────────────────────────
def _token_limit_field(route_group: str) -> str:
    """按供应商选择 Chat Completions 的输出 token 参数名。

    按端点所属 provider 判断；IKuncode / CPA 的兼容载荷使用 max_tokens，
    保留 provider=openai 的 max_completion_tokens 支持供明确登记的官方端点使用。
    """
    provider = (config.LLM_ROUTE_GROUPS.get(route_group) or {}).get("provider")
    return "max_completion_tokens" if provider == "openai" else "max_tokens"


_TOKEN_EXHAUSTED_EVENT = "token_exhausted"
_USAGE_EVENT = "usage"


def _estimate_text_tokens(text: str) -> int:
    """跨供应商的保守近似：非 ASCII 按 1 token，ASCII 按约 3 字符/token。"""
    value = text or ""
    ascii_chars = sum(1 for char in value if ord(char) < 128)
    non_ascii_chars = len(value) - ascii_chars
    return non_ascii_chars + (ascii_chars + 2) // 3


def _input_observation(system: str, user: str, model: str, output_budget: int,
                       details: dict | None = None) -> dict:
    """生成 warn-only 输入观测；只计数，不改写或阻止请求。"""
    observed = {
        "model": model,
        "system_chars": len(system or ""),
        "user_chars": len(user or ""),
        "estimated_input_tokens": (
            _estimate_text_tokens(system) + _estimate_text_tokens(user) + 16),
        "output_budget": int(output_budget),
        "warn_tokens": int(config.llm_input_warn_tokens_for_model(model)),
    }
    for key in ("rule_chars", "csv_chars", "fundamentals_chars",
                "forecast_chars", "result_chars"):
        try:
            observed[key] = max(0, int((details or {}).get(key, 0)))
        except (TypeError, ValueError):
            observed[key] = 0
    observed["warn"] = (
        observed["estimated_input_tokens"] >= observed["warn_tokens"])
    return observed


def _record_actual_model(input_metrics: dict | None, model: str) -> None:
    """成功返回正文时把实际出稿模型写回调用方的 input_metrics["actual_model"]。
    有故障转移，调用方事先不知道最终是哪个模型；只在成功路径调用。
    _input_observation 只读固定的几个计数键，多一个字符串键不影响观测与日志。"""
    if input_metrics is not None and model:
        input_metrics["actual_model"] = model


def _log_input_observation(request_id: str, observation: dict) -> None:
    """把可估算的输入组成写入日志；warn 仅提高日志级别，不改变请求。"""
    logger = log.warning if observation["warn"] else log.info
    logger(
        "LLM输入观测 request=%s model=%s estimate_tokens=%d warn_tokens=%d "
        "output_budget=%d system_chars=%d user_chars=%d rule_chars=%d "
        "csv_chars=%d fundamentals_chars=%d forecast_chars=%d result_chars=%d "
        "action=continue",
        request_id, observation["model"],
        observation["estimated_input_tokens"], observation["warn_tokens"],
        observation["output_budget"], observation["system_chars"],
        observation["user_chars"], observation["rule_chars"],
        observation["csv_chars"], observation["fundamentals_chars"],
        observation["forecast_chars"], observation["result_chars"])


def _input_warning_message(observation: dict) -> str:
    """TG 可读的 warn-only 提示；明确说明请求仍会继续。"""
    return ("⚠️ 输入规模预警："
            f"{observation['model']} 预计约 "
            f"{observation['estimated_input_tokens']:,} tokens，超过预警线 "
            f"{observation['warn_tokens']:,}。仍按原 prompt 继续精算，不删除盘口、"
            "不压缩输入、不降低推理强度；最终以接口 usage 为准。")


def _usage_summary(usage: dict | None) -> dict | None:
    """兼容 Chat/Responses 风格 usage 字段，提取实际与缓存 token。"""
    if not isinstance(usage, dict) or not usage:
        return None
    input_details = (usage.get("prompt_tokens_details")
                     or usage.get("input_tokens_details") or {})
    output_details = (usage.get("completion_tokens_details")
                      or usage.get("output_tokens_details") or {})
    return {
        "input_tokens": usage.get("prompt_tokens", usage.get("input_tokens")),
        "output_tokens": usage.get("completion_tokens", usage.get("output_tokens")),
        "cached_tokens": input_details.get(
            "cached_tokens", usage.get("prompt_cache_hit_tokens",
                                       usage.get("cached_tokens"))),
        "cache_write_tokens": input_details.get(
            "cache_write_tokens", usage.get("cache_creation_input_tokens")),
        "cache_miss_tokens": usage.get("prompt_cache_miss_tokens"),
        "reasoning_tokens": output_details.get(
            "reasoning_tokens", usage.get("reasoning_tokens")),
        "total_tokens": usage.get("total_tokens"),
    }


def _log_usage(request_id: str, model: str, endpoint: str,
               usage: dict | None, task_id: str = "") -> None:
    """记录接口实际 usage；供应商未返回时明确记录 unavailable（不能按零命中统计）。
    缺失的单项（如未返回 cached_tokens）照记 None，不补成 0。task_id 关联到本地场次。"""
    summary = _usage_summary(usage)
    if summary is None:
        log.info("LLM实际用量 request=%s model=%s endpoint=%s usage=unavailable task=%s",
                 request_id, model, endpoint, task_id or "-")
        return
    log.info(
        "LLM实际用量 request=%s model=%s endpoint=%s input_tokens=%s "
        "output_tokens=%s cached_tokens=%s cache_write_tokens=%s cache_miss_tokens=%s "
        "reasoning_tokens=%s total_tokens=%s task=%s",
        request_id, model, endpoint, summary["input_tokens"],
        summary["output_tokens"], summary["cached_tokens"],
        summary["cache_write_tokens"], summary["cache_miss_tokens"],
        summary["reasoning_tokens"], summary["total_tokens"], task_id or "-")


def _payload_token_limit(payload: dict) -> tuple[str, int | None]:
    """取请求实际使用的 token 参数名和值，供错误文案与日志复用。"""
    for field in ("max_completion_tokens", "max_tokens"):
        if field in payload:
            return field, payload.get(field)
    return "output_tokens", None


def _token_exhausted_message(payload: dict, has_content: bool = False) -> str:
    """生成不会把模型预算问题误写成端点故障的统一错误文案。"""
    field, limit = _payload_token_limit(payload)
    budget = f"{field}={limit}" if limit is not None else field
    result = "正文只生成了一部分，不能作为完整报告" if has_content else "正文未产出"
    return (f"LLM 输出 token 耗尽（finish_reason=length，模型="
            f"{payload.get('model', 'unknown')}，{budget}：{result}）。"
            "这是模型/请求预算问题，不计入端点熔断；系统不会自动降低你选择的推理强度。")


def _apply_completion_options(payload: dict, model: str, route_group: str,
                              max_tokens: int, effort: str = "", *,
                              force_effort: bool = False) -> dict:
    """给普通请求与探针统一加入 token 上限，并按模型能力安全附加推理强度。"""
    payload[_token_limit_field(route_group)] = max_tokens
    if effort:
        if force_effort or config.llm_model_supports_effort(model, effort):
            payload["reasoning_effort"] = effort
        else:
            # 主模型切到能力不同的回退模型时，保留请求但让回退模型使用自身默认强度，
            # 避免一个不支持的 reasoning_effort 令整条逃生链再次 400。
            log.warning("模型 %s 不支持 reasoning_effort=%s，已省略并使用模型默认强度",
                        model, effort)
    return payload


def _system_content(system: str, model: str, route_group: str) -> str | list[dict]:
    """system 消息内容。经 OpenRouter 调 Claude 时在规则库末尾打缓存断点：
    5 分钟内同一 system 的后续请求按 0.1 倍输入价读缓存（首次写入为 1.25 倍）。"""
    if system and config.llm_needs_system_cache_breakpoint(model, route_group):
        return [{"type": "text", "text": system,
                 "cache_control": {"type": "ephemeral"}}]
    return system


def _payload(model: str, system: str, user: str, max_tokens: int,
             effort: str, stream: bool, route_group: str) -> dict:
    p = {
        # 本地别名（如 gpt-6-astra-cpa）只用于选路与配置，上游只认真实模型名
        "model": config.llm_upstream_model(model),
        "messages": [
            {"role": "system", "content": _system_content(system, model, route_group)},
            {"role": "user", "content": user},
        ],
    }
    _apply_completion_options(p, model, route_group, max_tokens, effort)
    if stream:
        p["stream"] = True
        # 请求流末尾返回 usage，便于记录实际输入/输出/缓存命中。部分中转不支持时，
        # _stream_one 会在首字节前自动去掉本字段重试一次，不影响正文请求。
        p["stream_options"] = {"include_usage": True}
    return p


# 客户端标识：部分中转商分组做 User-Agent 白名单，只放行特定客户端
# （如 codex / claude-code / gemini-cli / droid / crush），检测到 requests 默认的
# "python-requests/x.y" 会直接 403 channel:client_restricted（探针与精算全被拒）。
# 故统一声明为白名单内的标识；对不校验的端点只是多一个请求头、无副作用。
# 可用 .env 的 LLM_USER_AGENT 覆盖（换中转商/白名单变化时无需改代码）。
LLM_USER_AGENT = clean_header_value(os.getenv("LLM_USER_AGENT", "")) or "codex"


def _headers(ep: dict) -> dict:
    return {"Authorization": f"Bearer {ep['key']}",
            "Content-Type": "application/json",
            "User-Agent": LLM_USER_AGENT}


_CONNECT_TIMEOUT = 10   # 连接超时（秒），与读超时分开


# ─── 重档并发上限（按授权组的有序闸门）──────────────────────────────────────
# 只约束重档/全模型的长请求；轻档与平衡档直接放行（见 config.LLM_GROUP_MAX_CONCURRENT）。
# 名额数沿用原组上限（唯一并发计数依据），阻塞与流式重档都经过同一个入口；名额空出时
# 在排队者中按（已知开球时间升序、未知排后 → 同开球时刻出稿/合稿/审计/修复优先 → 到达序号）
# 选下一位，后来的请求不能绕过排队者，正在执行的请求不被抢占。不同授权组互不持锁。
_QUEUED_EVENT = "queued"
_QUEUE_POLL_SECONDS = 2.0
_STOP_POLL_SECONDS = 0.5
# 内部事件：本次请求已取消或超过职责时限。不计熔断、不在同端点重试、不切端点或回退模型。
_STOPPED_EVENT = "stopped"
_TERMINAL_EVENTS = frozenset({"done", "error", "ratelimit", _TOKEN_EXHAUSTED_EVENT,
                              _STOPPED_EVENT})


def _queue_rank(hint: dict | None, seq: int) -> tuple:
    """同组排队顺序：已知开球时间升序（未知排在已知之后）→ 收尾阶段优先 → 到达序号。"""
    hint = hint or {}
    kickoff = hint.get("kickoff")
    known = isinstance(kickoff, (int, float))
    return (0 if known else 1, float(kickoff) if known else 0.0,
            0 if hint.get("phase") == "final" else 1, seq)


class _GroupGate:
    """一个授权组的重档名额。兼容 BoundedSemaphore 的 acquire()/release()，
    另提供排队票据：enqueue → wait（可分多轮，保持原排队位置）→ cancel（撤回）。"""

    def __init__(self, capacity: int) -> None:
        self.capacity = max(1, int(capacity))
        self._in_use = 0
        self._waiting: list[list] = []          # [rank, granted]
        self._seq = 0
        self._cv = threading.Condition()

    def available(self) -> int:
        with self._cv:
            return self.capacity - self._in_use

    def waiting(self) -> int:
        with self._cv:
            return len(self._waiting)

    def _grant_locked(self) -> None:
        granted = False
        while self._waiting and self._in_use < self.capacity:
            best = min(self._waiting, key=lambda t: t[0])
            self._waiting.remove(best)
            best[1] = True
            self._in_use += 1
            granted = True
        if granted:
            self._cv.notify_all()

    def enqueue(self, hint: dict | None = None) -> list:
        with self._cv:
            self._seq += 1
            ticket = [_queue_rank(hint, self._seq), False]
            self._waiting.append(ticket)
            self._grant_locked()
            return ticket

    def wait(self, ticket: list, timeout: float | None) -> bool:
        """等到该票据被授予名额或超时；超时不丢排队位置。"""
        with self._cv:
            if not ticket[1]:
                self._cv.wait_for(lambda: ticket[1],
                                  None if timeout is None else max(0.0, timeout))
            return ticket[1]

    def cancel(self, ticket: list) -> bool:
        """撤回排队。若撤回前已被授予名额返回 True（调用方持有名额，须 release）。"""
        with self._cv:
            if ticket[1]:
                return True
            if ticket in self._waiting:
                self._waiting.remove(ticket)
                self._cv.notify_all()
            return False

    def acquire(self, blocking: bool = True, timeout: float | None = None,
                priority: dict | None = None) -> bool:
        ticket = self.enqueue(priority)
        if ticket[1]:
            return True
        if blocking and self.wait(ticket, timeout):
            return True
        return self.cancel(ticket)

    def release(self) -> None:
        with self._cv:
            if self._in_use <= 0:
                raise ValueError("Semaphore released too many times")
            self._in_use -= 1
            self._grant_locked()
            self._cv.notify_all()


_group_slots: dict[str, _GroupGate] = {}
_group_slots_lock = threading.Lock()


def group_concurrency_limit(route_group: str) -> int:
    """某授权组的重档并发上限：显式登记 > 每条已配置 key × 每 key 并发。"""
    explicit = config.LLM_GROUP_MAX_CONCURRENT.get(route_group)
    if explicit:
        return max(1, int(explicit))
    keys = sum(1 for ep in _ENDPOINTS if ep["route_group"] == route_group)
    return max(1, keys * int(config.LLM_GROUP_CONCURRENT_PER_KEY))


def _group_slot(route_group: str) -> _GroupGate:
    with _group_slots_lock:
        slot = _group_slots.get(route_group)
        if slot is None:
            slot = _GroupGate(group_concurrency_limit(route_group))
            _group_slots[route_group] = slot
        return slot


# ─── 单次请求控制：停止事件、职责截止、排队提示、任务关联 ───────────────────
class _RequestCtl:
    """一次实际请求尝试的控制与观测。截止时刻与所有持续时间都用单调时钟。
    只保存标识、状态与计数；不保存提示词、缓存键原文、模型正文或凭据。"""

    def __init__(self, *, cancel=None, deadline: float | None = None,
                 queue_hint: dict | None = None, task_id: str = "",
                 request_id: str = "", attempt: int = 0,
                 warmup_key: tuple | None = None, warmup_seconds: float = 0.0,
                 cache_key: bool = False) -> None:
        self.cancel = cancel
        self.deadline = deadline
        self.queue_hint = queue_hint or {}
        self.task_id = task_id
        self.request_id = request_id or "-"
        self.attempt = attempt
        self.cache_key = cache_key
        # 等待秒数为 0 时不进错峰闸门（固定键照常发送）
        self.warmup_key = warmup_key if warmup_key and warmup_seconds > 0 else None
        self.warmup_seconds = float(warmup_seconds)
        self.is_leader = False
        self.warmup_joined = False
        self.created = monotonic()
        self.timing: dict[str, float] = {}

    @property
    def token(self) -> str:
        return f"{self.request_id}:{self.attempt}"

    def remaining(self) -> float:
        return float("inf") if self.deadline is None else self.deadline - monotonic()

    def stop_reason(self) -> str:
        if self.cancel is not None and self.cancel.is_set():
            return "已取消"
        if self.deadline is not None and monotonic() >= self.deadline:
            return "超过职责时限"
        return ""

    def bound(self, seconds: float) -> float:
        """把一次等待或网络超时限制在剩余预算内（至少 1 毫秒，避免 0 超时被当成阻塞）。"""
        rem = self.remaining()
        return seconds if rem == float("inf") else max(0.001, min(seconds, rem))

    def wait(self, seconds: float) -> bool:
        """可被停止打断的等待（退避用）；返回 True 表示等完且未停止。"""
        seconds = max(0.0, min(seconds, self.remaining()))
        if self.cancel is not None:
            self.cancel.wait(seconds)
        elif seconds > 0:
            time.sleep(seconds)
        return not self.stop_reason()

    def before_post(self) -> bool:
        """每次 requests.post 之前调用：已取消或到期返回 False（不发请求）。
        第一次发出时记录发出时刻；若是发包层错峰的领头请求，同时记 t0 并唤醒同键跟随者。"""
        if self.stop_reason():
            return False
        if "sent" not in self.timing:
            self.timing["sent"] = monotonic()
            if self.warmup_key is not None and self.is_leader:
                _warmup_mark_sent(self)
        return True


def _stopped(ctl: _RequestCtl) -> tuple[str, str]:
    return (_STOPPED_EVENT, f"LLM 请求失败（{ctl.stop_reason() or '已取消'}）")


# ─── 发包层短错峰（固定缓存键的目标请求）────────────────────────────────────
# 同一 (授权组, 缓存键) 为一批：第一个就绪的请求当领头，直接进原组名额竞争；跟随者在
# 领头「实际发出」（拿到名额、通过停止检查、即将第一次 requests.post）之后再等 N 秒，
# 到点共同进入原名额竞争。等待期间不占组名额，可被停止打断。领头未发出就退出时由下一个
# 拿到锁的同键请求接替（只选一位）；已发出后不因一次失败把整批重新延迟。
# 批次在全部参与请求结束后空闲 LLM_PROMPT_CACHE_IDLE_SECONDS 秒才清除。
_warmup_cv = threading.Condition()
_warmup_batches: dict[tuple, dict] = {}


def _prompt_cache_key(route_group: str, payload: dict) -> str:
    """固定缓存键：只由授权组、真实上游模型名与最终 system 内容决定。
    比赛、侧重、任务号、日期等都不进键；规则、system 或模型变化时自然换键。"""
    material = json.dumps(
        [route_group, payload["model"], payload["messages"][0]["content"]],
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    return "odds-sop-v1-" + hashlib.sha256(material).hexdigest()[:32]


def _warmup_decide_locked(batch: dict, token: str, seconds: float, now: float) -> float | None:
    """返回还需等待的秒数：0 = 立即进名额竞争；None = 等领头发出（调用方须持 _warmup_cv）。"""
    if batch["t0"] is not None:
        return max(0.0, batch["t0"] + seconds - now)
    if batch["leader"] in (None, token):
        batch["leader"] = token
        return 0.0
    return None


def _warmup_purge_locked(now: float) -> None:
    idle = config.LLM_PROMPT_CACHE_IDLE_SECONDS
    for key in [k for k, b in _warmup_batches.items()
                if not b["active"] and b["idle_since"] is not None
                and now - b["idle_since"] > idle]:
        _warmup_batches.pop(key, None)


def _warmup_gate(ctl: _RequestCtl) -> str:
    """进入同键批次并等到可以竞争组名额；返回停止原因（空串表示可以继续）。"""
    with _warmup_cv:
        _warmup_purge_locked(monotonic())
        batch = _warmup_batches.setdefault(
            ctl.warmup_key, {"leader": None, "t0": None, "active": set(), "idle_since": None})
        batch["active"].add(ctl.token)
        batch["idle_since"] = None
        ctl.warmup_joined = True
        while True:
            wait = _warmup_decide_locked(batch, ctl.token, ctl.warmup_seconds, monotonic())
            if wait == 0:
                ctl.is_leader = batch["leader"] == ctl.token and batch["t0"] is None
                return ""
            reason = ctl.stop_reason()
            if reason:
                return reason
            timeout = _STOP_POLL_SECONDS if wait is None else min(wait, _STOP_POLL_SECONDS)
            _warmup_cv.wait(ctl.bound(timeout))


def _warmup_mark_sent(ctl: _RequestCtl) -> None:
    with _warmup_cv:
        batch = _warmup_batches.get(ctl.warmup_key)
        if batch is not None and batch["leader"] == ctl.token and batch["t0"] is None:
            batch["t0"] = monotonic()
            _warmup_cv.notify_all()
            log.info("LLM缓存错峰 领头已发出 task=%s request=%s attempt=%d wait=%.0fs",
                     ctl.task_id or "-", ctl.request_id, ctl.attempt, ctl.warmup_seconds)


def _warmup_leave(ctl: _RequestCtl) -> None:
    if not ctl.warmup_joined:
        return
    with _warmup_cv:
        batch = _warmup_batches.get(ctl.warmup_key)
        if batch is not None:
            batch["active"].discard(ctl.token)
            if batch["leader"] == ctl.token and batch["t0"] is None:
                batch["leader"] = None          # 领头未发就退出：下一位同键请求接替
            if not batch["active"]:
                batch["idle_since"] = monotonic()
            _warmup_cv.notify_all()
    ctl.warmup_joined = False


def _limited_chat(limited: bool, ep: dict, payload: dict, read_to: int,
                  max_retries: int, request_id: str = "",
                  queue_hint: dict | None = None):
    """_do_chat 外包一层组内并发上限；排队时间不计入读超时。返回前已归还名额。"""
    if not limited:
        return _do_chat(ep, payload, read_to, max_retries, request_id)
    slot = _group_slot(ep["route_group"])
    started = monotonic()
    slot.acquire(priority=queue_hint)
    acquired = monotonic()
    ok = False
    try:
        waited = acquired - started
        if waited >= 1:
            log.info("LLM排队结束 request=%s group=%s waited=%.0fs",
                     request_id or "-", ep["route_group"], waited)
        result = _do_chat(ep, payload, read_to, max_retries, request_id)
        ok = bool(result[1])
        return result
    finally:
        slot.release()
        _log_timing(ep, payload, acquired - started, None, monotonic() - acquired, ok)


_STATUS_BY_EVENT = {"done": "ok", "error": "error", "ratelimit": "ratelimit",
                    _TOKEN_EXHAUSTED_EVENT: "token_exhausted", _STOPPED_EVENT: "stopped"}


def _limited_stream(limited: bool, ep: dict, payload: dict, first_byte_to: int,
                    idle_to: int, max_retries: int = 0, ctl: _RequestCtl | None = None):
    """_stream_one 外包一层组内并发上限。

    - 目标请求（带固定缓存键）先过发包层短错峰（不占组名额），再进原组名额竞争；
    - 排队期间每轮最多等 min(_QUEUE_POLL_SECONDS, 剩余预算) 秒，yield ('queued', 已等秒数)
      让上层检查停止键；拿到名额后再判断是否已取消或到期；
    - 终态事件（done / error / ratelimit / 预算耗尽 / 停止）先暂存：结束当前 HTTP 流、关闭响应、
      记录耗时并在 finally 恰好归还一次名额后，才交给上层——上层拿到 done 去定稿时名额已空出；
    - 消费方提前退出（停止键）时同样由 finally 撤回排队或归还名额。
    """
    ctl = ctl or _RequestCtl()
    if not limited:
        yield from _stream_one(ep, payload, first_byte_to, idle_to, max_retries, ctl)
        return
    slot = _group_slot(ep["route_group"])
    started = monotonic()
    ticket = None
    held = False
    acquired = None
    first = None
    terminal = None
    try:
        reason = ""
        if ctl.warmup_key is not None:
            reason = _warmup_gate(ctl)
            ctl.timing["warmup"] = monotonic() - started
        if not reason:
            ticket = slot.enqueue(ctl.queue_hint)
            while True:
                if slot.wait(ticket, ctl.bound(_QUEUE_POLL_SECONDS)):
                    held = True
                    break
                reason = ctl.stop_reason()
                if reason:
                    held = slot.cancel(ticket)      # 撤回前恰好被授予：持有并在 finally 归还
                    break
                yield (_QUEUED_EVENT, int(monotonic() - started))
            if held:
                acquired = monotonic()
                reason = reason or ctl.stop_reason()
        if reason:
            terminal = (_STOPPED_EVENT, f"LLM 请求失败（{reason}）")
        else:
            waited = acquired - started
            if waited >= 1:
                log.info("LLM排队结束 group=%s endpoint=%s waited=%.0fs task=%s",
                         ep["route_group"], ep["label"], waited, ctl.task_id or "-")
            stream = _stream_one(ep, payload, first_byte_to, idle_to, max_retries, ctl)
            try:
                for ev in stream:
                    if ev[0] in _TERMINAL_EVENTS:
                        terminal = ev
                        break
                    if ev[0] == "delta" and first is None:
                        first = monotonic() - acquired
                    yield ev
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()
    finally:
        if held:
            slot.release()
        elif ticket is not None and slot.cancel(ticket):
            slot.release()
        _warmup_leave(ctl)
        end = monotonic()
        queue = (acquired if acquired is not None else end) - started
        _log_timing(ep, payload, queue, first,
                    end - acquired if acquired is not None else 0.0,
                    bool(terminal and terminal[0] == "done"), ctl=ctl,
                    status=_STATUS_BY_EVENT.get(terminal[0], "") if terminal else "closed")
    if terminal is not None:
        yield terminal


def _log_timing(ep: dict, payload: dict, queue: float, first: float | None,
                total: float, ok: bool, *, ctl: _RequestCtl | None = None,
                status: str = "") -> None:
    """受并发上限约束的请求结束时记一条耗时（queue=等名额（含错峰）；first=拿到名额到首个
    delta；total=拿到名额到结束）。带本地 task_id、request_id 与尝试序号，便于把多次尝试
    关联到同一场；不受上限约束的请求不记（走地每分钟一次，避免刷日志）。"""
    if ctl is None:
        log.info("LLM耗时 group=%s endpoint=%s model=%s queue=%.0fs first=%s total=%.0fs ok=%s",
                 ep.get("route_group", ""), ep.get("label", ""), payload.get("model", ""),
                 queue, "-" if first is None else f"{first:.0f}s", total, ok)
        return
    sent = ctl.timing.get("sent")
    log.info("LLM耗时 group=%s endpoint=%s model=%s queue=%.0fs first=%s total=%.0fs ok=%s "
             "task=%s request=%s attempt=%d warmup_wait=%.1fs sent_at=%s cache_key=%s status=%s",
             ep.get("route_group", ""), ep.get("label", ""), payload.get("model", ""),
             queue, "-" if first is None else f"{first:.0f}s", total, ok,
             ctl.task_id or "-", ctl.request_id, ctl.attempt, ctl.timing.get("warmup", 0.0),
             "-" if sent is None else f"+{sent - ctl.created:.1f}s",
             "yes" if ctl.cache_key else "no", status or ("ok" if ok else "error"))


# ─── 阻塞调用（带端点内重试 + 跨端点故障转移）────────────────────────────────
def _do_chat(ep: dict, payload: dict, read_to: int,
             max_retries: int, request_id: str = "") \
        -> tuple[str | None, bool, str, bool, bool, bool]:
    """对单端点发一次非流式请求（含端点内重试）。
    返回 (正文 or None, 成功?, 错误串, 是否超时类, 是否限流429, 是否输出预算耗尽)。
    错误串沿用 analyzer 旧格式。
    重试仅针对瞬时错误（网络/超时/429/5xx）；4xx / 空内容 / 无 choices 为确定性
    错误，不在同端点重试（重试同请求结果相同），直接判失败交由上层切下一端点。

    末位 rate_limited=True 表示「被限流(429)」——限流 ≠ 端点故障，上层据此
    【不喂熔断器】，避免把健康但暂时超 TPM 的 key 误熔断 90s（详见 chat()）。
    """
    url = f"{ep['base_url']}/chat/completions"
    headers = _headers(ep)
    attempt = 0
    while True:
        try:
            r = requests.post(url, json=payload, headers=headers,
                              timeout=(_CONNECT_TIMEOUT, read_to))
        except requests.exceptions.Timeout:
            attempt += 1
            if attempt > max_retries:
                return (None, False,
                        f"LLM 超时（>{read_to}s）。推理较慢，可稍后重试。",
                        True, False, False)
            time.sleep(min(2 ** attempt, 8))
            continue
        except UnicodeEncodeError as e:
            log.error("请求头编码失败（key/url 含非 ASCII）: %s", e)
            return (None, False,
                    "LLM_API_KEY 或 LLM_BASE_URL 含非 ASCII 字符（可能复制时混入了"
                    "全角符号/空格）。请检查服务器 .env 后重启。",
                    False, False, False)
        except requests.exceptions.RequestException as e:
            attempt += 1
            if attempt > max_retries:
                return None, False, f"LLM 网络错误：{e}", False, False, False
            time.sleep(min(2 ** attempt, 8))
            continue

        if r.status_code != 200:
            body = r.text[:300]
            if r.status_code == 429 or 500 <= r.status_code < 600:
                attempt += 1
                if attempt > max_retries:
                    # 429 标记为限流（上层不喂熔断器）；5xx 是真故障，照旧计入
                    is_429 = r.status_code == 429
                    if is_429:
                        log.warning("端点【%s】被限流 429（重试 %d 次仍限流），"
                                    "换下一端点、不计入熔断", ep["label"], max_retries)
                    return (None, False,
                            f"LLM 请求失败 HTTP {r.status_code}：{body}",
                            False, is_429, False)
                time.sleep(min(2 ** attempt, 8))
                continue
            # 4xx（400/401/403 等）确定性错误：不重试，直接切端点
            return (None, False, f"LLM 请求失败 HTTP {r.status_code}：{body}",
                    False, False, False)

        try:
            data = r.json()
        except ValueError:
            return (None, False,
                    f"LLM 请求失败 HTTP 200：响应非 JSON：{r.text[:200]}",
                    False, False, False)
        _log_usage(request_id or "-", str(payload.get("model", "")),
                   str(ep.get("label", "")), data.get("usage"))
        choices = data.get("choices", [])
        if not choices:
            return (None, False, f"LLM 返回无 choices：{str(data)[:300]}",
                    False, False, False)
        choice = choices[0]
        content = choice.get("message", {}).get("content", "").strip()
        if choice.get("finish_reason") == "length":
            field, limit = _payload_token_limit(payload)
            log.error("LLM 输出 token 耗尽 model=%s endpoint=%s %s=%s usage=%s "
                      "content_len=%d", payload.get("model"), ep.get("label"),
                      field, limit, data.get("usage"), len(content))
            return (None, False,
                    _token_exhausted_message(payload, has_content=bool(content)),
                    False, False, True)
        if not content:
            return None, False, "LLM 返回空内容", False, False, False
        return content, True, "", False, False, False


# 选路优先级：正常/半开端点优先，降级端点次之（仍用但靠后），OPEN 交由 allow() 冷却门控。
# 手动停用端点直接排除。返回按优先级排好序的 [(idx, ep)]，调用方仍需逐个 br.allow()。
_STATE_PRIORITY = {"CLOSED": 0, "HALF_OPEN": 0, "OPEN": 1, "DEGRADED": 2}

# 每个授权组独立轮转：把并发请求的【起始端点】错开，避免全压同一个 key。
# 背景：中转商按令牌分组限流（各 key 129K~285K TPM），单次精算下行 15~28 万 token；
# 几秒内连点多场若都从同一端点起头，瞬时 token 叠加必撞 429（实测 429 集中在容量最小的
# 分组）。轮转让每场落到不同 key，各自远低于自身 TPM。
_rr_counters: dict[str, int] = {}
_rr_lock = threading.Lock()


def _endpoints_by_priority(model: str = "") -> list[tuple[int, dict]]:
    """该模型可用的端点（已排除手动停用）按选路优先级排序：
    正常/半开(0) < OPEN(1) < 降级(2)。降级端点排最后——健康端点先跑，
    降级的只在健康端点都用不上时才轮到。

    先按 model 限定允许的授权组，再在这些组的端点间轮转：GPT 的 key 不会被拿去请求 grok。
    """
    disabled = _get_disabled()
    groups = config.llm_route_groups_for_model(model)
    group_set = set(groups)
    cands = [(i, ep) for i, ep in enumerate(_ENDPOINTS)
             if _sig(ep) not in disabled and ep["route_group"] in group_set]
    route_key = "|".join(groups) or f"unmapped:{model}"
    if len(cands) > 1:
        with _rr_lock:
            current = (_rr_counters.get(route_key, -1) + 1) % len(cands)
            _rr_counters[route_key] = current
            shift = current
        cands = cands[shift:] + cands[:shift]   # 旋转起点
    # 稳定排序：组内保持上面旋转后的相对次序，仅按熔断状态分层
    return sorted(cands, key=lambda t: _STATE_PRIORITY.get(
        _breakers[t[0]].state, 1))


def chat(system: str, user: str, effort: str = "", tier: str = "heavy",
         timeout: int = 0, max_tokens: int = 0, visitor: bool = False,
         input_metrics: dict | None = None) -> str:
    """阻塞式调用，按选路优先级故障转移（正常端点先、降级端点后）。
    失败返回错误说明串（不抛异常）。
    visitor=True 时该档用访客那份选定模型（访客触发的 /analyze /review）。
    tier ∈ heavy/balanced/light：决定用哪档运行时选定模型（每端点再按映射翻译）。
    timeout/max_tokens 非默认时覆盖 config（走地/基本面/SEO 各传自己的短超时）；
    未显式传 timeout 时用 DB 的 non_stream_timeout。
    """
    if not available():
        return "未配置 LLM_ROUTE_ENDPOINTS，无法分析。请在 .env 配置。"
    st = get_settings()
    read_to = int(timeout or st["non_stream_timeout"])
    max_retries = int(st["max_retries"])
    request_id = uuid.uuid4().hex[:12]

    chain = resolve_model_chain(tier, visitor)
    if not chain:
        return chain_error(tier, visitor)

    raw_errs: list[str] = []      # 各端点原始错误串（单端点时原样返回，保持旧文案）
    labeled: list[str] = []       # 带端点标签的错误（多端点聚合展示）
    all_timeout = True            # 是否全部端点都是超时类失败
    budget_errs: list[str] = []   # 模型输出预算耗尽：不算端点故障、不换同模型其他 key
    non_budget_error = False
    exhausted_models: set[str] = set()
    for pos, model in enumerate(chain):
        if pos:
            previous = chain[pos - 1]
            if previous in exhausted_models:
                log.warning("模型 %s 输出 token 预算耗尽，切换到回退模型 %s",
                            previous, model)
            else:
                log.warning("模型 %s 的密钥组全部不可用，升级到回退模型 %s",
                            previous, model)
        tok = int(max_tokens or config.llm_max_tokens_for_model(model))
        observation = _input_observation(
            system, user, model, tok, input_metrics)
        _log_input_observation(request_id, observation)
        for idx, ep in _endpoints_by_priority(model):
            br = _breakers[idx]
            if not br.allow():
                labeled.append(f"{ep['label']}熔断跳过")
                all_timeout = False
                continue
            log.info("LLM路由 role=%s tier=%s model=%s group=%s endpoint=%s",
                     "访客" if visitor else "管理员", tier, model,
                     ep["route_group"], ep["label"])
            payload = _payload(model, system, user, tok, effort, False,
                               ep["route_group"])
            content, ok, err, was_to, rate_limited, token_exhausted = _limited_chat(
                tier == "heavy", ep, payload, read_to, max_retries, request_id)
            if token_exhausted:
                # 换同一模型的另一条 key 不会改变 prompt/effort/token 预算，只会重复
                # 消耗；直接结束该模型并进入已配置的回退模型。不要污染端点熔断状态。
                raw_errs.append(err)
                labeled.append(f"{ep['label']}({model})：{err}")
                budget_errs.append(err)
                exhausted_models.add(model)
                all_timeout = False
                break
            # 限流(429)不喂熔断器：它是「稍后再来」而非「端点坏了」，计入会把健康但
            # 暂时超 TPM 的 key 误熔断 90s，反而加剧其余 key 压力。5xx/超时仍照记。
            if not rate_limited:
                br.record(ok)
            if ok:
                _record_actual_model(input_metrics, model)
                return content
            raw_errs.append(err)
            labeled.append(f"{ep['label']}({model})：{err}")
            non_budget_error = True
            if not was_to:
                all_timeout = False

    if not raw_errs:   # 无任何端点尝试：要么全被手动停用，要么全被熔断跳过
        if enabled_count() == 0:
            return ("LLM 请求失败（所有端点均被手动停用，请用 /llm 面板开启至少"
                    "一个端点）")
        if not any(enabled_count_for_model(m) for m in chain):
            groups = "/".join(sorted(
                g for m in chain
                for g in config.llm_route_groups_for_model(m)))
            return (f"LLM 请求失败（模型 {'、'.join(chain)} 的密钥组 "
                    f"{groups} 已全部手动停用）")
        return ("LLM 请求失败（所有端点均处于熔断中，暂无可用端点，"
                "请稍后重试或用 /llm 重置熔断）")
    if len(_ENDPOINTS) == 1 and len(raw_errs) == 1:
        return raw_errs[0]          # 单端点部署：原样返回，与改造前文案一致
    if budget_errs and not non_budget_error:
        # 全链路只有模型预算问题时，避免误报「全部端点不可用」。
        return budget_errs[-1]
    if all_timeout:
        return "LLM 超时（全部端点无响应）：" + "；".join(labeled)
    return "LLM 请求失败（全部端点不可用）：" + "；".join(labeled)


# ─── 流式调用（仅首字节前故障转移）──────────────────────────────────────────
def _stream_one(ep: dict, payload: dict, first_byte_to: int, idle_to: int,
                max_retries: int = 0, ctl: _RequestCtl | None = None):
    """对单端点发一次流式请求。yield ('delta', 累积全文) / ('done', 全文) /
    ('error', 串) / ('ratelimit', 串)，另有仅供 stream_chat 消费的 usage 与
    token_exhausted 内部事件。首字节超时用 monotonic 手动计时（socket 读超时
    取较大值兜底，避免推理模型正常的长首字节/块间静默被过早掐断）；idle_to=0 时禁用块间超时。

    429/5xx 在【发起阶段】按 max_retries 退避重试（此时还没吐任何内容，重试安全）。
    重试用尽仍 429 → yield ('ratelimit', ...)，上层据此【不喂熔断器】直接换下一端点；
    5xx 等真故障仍走 ('error', ...) 正常计入熔断。

    ctl（_RequestCtl）：每次 requests.post 前检查停止与截止（不发请求）；连接与读取超时
    受剩余预算约束；退避等待可被停止打断；流式读取每一行原始数据（含只有推理内容的心跳）
    都检查一次停止。停止时 yield 内部事件 ('stopped', 说明)：不计熔断、不重试、不回退。
    结束（含消费方提前关闭生成器）时关闭 HTTP 响应。
    """
    ctl = ctl or _RequestCtl()
    url = f"{ep['base_url']}/chat/completions"
    # socket 读超时：取语义上限的较大者兜底；真正的语义判定由下方 monotonic 检查负责。
    sock_read = max(first_byte_to, idle_to) if idle_to > 0 else max(first_byte_to, 300)
    attempt = 0
    request_payload = payload
    usage_option_retried = False
    while True:
        if not ctl.before_post():
            yield _stopped(ctl)
            return
        try:
            r = requests.post(url, json=request_payload, headers=_headers(ep),
                              stream=True, timeout=(ctl.bound(_CONNECT_TIMEOUT),
                                                    ctl.bound(sock_read)))
        except requests.exceptions.Timeout:
            if ctl.stop_reason():
                yield _stopped(ctl)
                return
            yield ("error", f"LLM 超时（连接/读取 >{sock_read}s）。可稍后重试。")
            return
        except UnicodeEncodeError as e:
            log.error("流式请求头编码失败（key/url 含非 ASCII）: %s", e)
            yield ("error", "LLM_API_KEY 或 LLM_BASE_URL 含非 ASCII 字符（可能复制时"
                            "混入了全角符号/空格）。请检查服务器 .env 后重启。")
            return
        except requests.exceptions.RequestException as e:
            if ctl.stop_reason():
                yield _stopped(ctl)
                return
            yield ("error", f"LLM 网络错误：{e}")
            return

        if r.status_code == 200:
            break                       # 进入下方流式读取
        # 非 200：429/5xx 可退避重试（尚未吐内容，安全）
        body = r.text[:300]
        if (r.status_code == 400 and "stream_options" in request_payload
                and not usage_option_retried):
            # 部分 OpenAI 兼容中转未实现 include_usage。400 发生在生成前，去掉观测字段
            # 原样重试一次；不改变 prompt、模型、预算或推理强度。
            log.warning("端点【%s】返回 400，可能不兼容 stream_options；"
                        "已去掉用量观测字段原样重试一次：%s",
                        ep["label"], body)
            request_payload = dict(request_payload)
            request_payload.pop("stream_options", None)
            usage_option_retried = True
            continue
        if r.status_code == 429 or 500 <= r.status_code < 600:
            attempt += 1
            if attempt <= max_retries:
                if not ctl.wait(min(2 ** attempt, 8)):      # 退避期间可停止，到期不再重试
                    yield _stopped(ctl)
                    return
                continue
            if r.status_code == 429:
                log.warning("端点【%s】流式被限流 429（重试 %d 次仍限流），"
                            "换下一端点、不计入熔断", ep["label"], max_retries)
                yield ("ratelimit", f"LLM 限流 HTTP 429：{body}")
                return
        yield ("error", f"LLM 请求失败 HTTP {r.status_code}：{body}")
        return

    # 强制 UTF-8：部分网关流式响应头不声明 charset，默认 latin-1 会中文乱码。
    r.encoding = "utf-8"
    acc = ""
    reasoning_acc = ""
    finish_reason = None
    usage = None
    start = monotonic()
    last = start
    got_first = False
    try:
        for line in r.iter_lines(decode_unicode=True):
            if ctl.stop_reason():               # 每行原始数据（含推理心跳、空行）都检查
                yield _stopped(ctl)
                return
            now = monotonic()
            if not got_first and (now - start) > first_byte_to:
                yield ("error", f"LLM 首字节超时（>{first_byte_to}s 无响应）")
                return
            if got_first and idle_to > 0 and (now - last) > idle_to:
                yield ("error", f"LLM 静默超时（数据块间隔 >{idle_to}s）")
                return
            if not line or not line.startswith("data: "):
                continue
            body = line[6:].strip()
            if body == "[DONE]":
                break
            try:
                d = json.loads(body)
            except json.JSONDecodeError:
                continue
            if d.get("usage"):
                usage = d["usage"]
            choices = d.get("choices") or []
            if not choices:
                continue
            if choices[0].get("finish_reason"):
                finish_reason = choices[0]["finish_reason"]
            delta = choices[0].get("delta") or {}
            # 推理模型的思考过程也算「已开始响应」，用于首字节判定；但不作为正文 yield，
            # 故上层据 delta 事件判定的 produced 仍为 False（空正文可安全故障转移）。
            rc = delta.get("reasoning_content") or delta.get("reasoning") or ""
            if rc:
                reasoning_acc += rc
                if not got_first:
                    got_first = True
                last = now
            content = delta.get("content", "")
            if content:
                got_first = True
                last = now
                acc += content
                yield ("delta", acc)
    except requests.exceptions.Timeout:
        if ctl.stop_reason():
            yield _stopped(ctl)
            return
        yield ("error", "LLM 超时（读取中断）。可稍后重试。")
        return
    except requests.exceptions.RequestException as e:
        if ctl.stop_reason():
            yield _stopped(ctl)
            return
        yield ("error", f"LLM 网络错误：{e}")
        return
    finally:
        close = getattr(r, "close", None)
        if close is not None:
            close()

    # usage 是内部观测事件，由 stream_chat 消费，不暴露给 analyzer/tgbot 的正文契约。
    yield (_USAGE_EVENT, usage)

    if finish_reason == "length":
        field, limit = _payload_token_limit(payload)
        log.error("LLM 输出 token 耗尽 model=%s endpoint=%s %s=%s usage=%s "
                  "reasoning_len=%d content_len=%d", payload.get("model"),
                  ep.get("label"), field, limit, usage, len(reasoning_acc),
                  len(acc))
        yield (_TOKEN_EXHAUSTED_EVENT,
               _token_exhausted_message(payload, has_content=bool(acc.strip())))
        return

    if not acc.strip():
        log.error("LLM 空正文 finish_reason=%s usage=%s reasoning_len=%d",
                  finish_reason, usage, len(reasoning_acc))
        hint = ""
        if finish_reason == "content_filter":
            hint = "（finish_reason=content_filter：被内容审查拦截。）"
        elif reasoning_acc.strip():
            hint = ("（只产出了推理内容、无正文，可能输出 token 上限不足或网关吞了"
                    " content 字段。）")
        elif finish_reason:
            hint = f"（finish_reason={finish_reason}）"
        yield ("error", f"LLM 返回空内容{hint}")
        return
    yield ("done", acc.strip())


def stream_chat(system: str, user: str, effort: str = "", tier: str = "heavy",
                max_tokens: int = 0, visitor: bool = False,
                input_metrics: dict | None = None, *, purpose: str = "",
                task_id: str = "", cancel=None, queue_hint: dict | None = None,
                deadline: float | None = None):
    """流式调用，只在【首字节前】跨端点故障转移。对外 yield：
    ('warning', 输入规模预警) / ('delta', 累积全文) / ('done', 全文) / ('error', 串)。
    visitor=True 时该档用访客那份选定模型。
    tier ∈ heavy/balanced/light：决定用哪档运行时选定模型（主 SOP=heavy、基本面=balanced）。
    max_tokens 非默认时覆盖（基本面预处理传较小预算，使其也能流式跑、停止按钮低延迟生效）。

    purpose="prematch"（只由普通赛前预设 / 自定义精算显式传入）且本次实际端点组与实际模型
    登记在 config.LLM_PROMPT_CACHE_KEY_ROUTES 时，请求体顶层带固定 prompt_cache_key，并按
    领头请求的实际发出时刻短错峰；其他用途、组与模型保持原请求格式。回退到其他组的请求不带键。
    cancel / deadline：已取消或到期时不再发请求、不重试、不计熔断、不切换端点或回退模型。
    task_id / queue_hint：日志关联与同组排队顺序，不进入请求内容。
    """
    if not available():
        yield ("error", "未配置 LLM_ROUTE_ENDPOINTS，无法分析。请在 .env 配置。")
        return
    st = get_settings()
    first_byte_to = int(st["stream_first_byte_timeout"])
    idle_to = int(st["stream_idle_timeout"])
    request_id = uuid.uuid4().hex[:12]

    chain = resolve_model_chain(tier, visitor)
    if not chain:
        yield ("error", chain_error(tier, visitor))
        return

    last_err = None
    exhausted_models: set[str] = set()
    warning_sent = False
    attempt = 0
    for pos, model in enumerate(chain):
        if pos:
            previous = chain[pos - 1]
            if previous in exhausted_models:
                log.warning("模型 %s 输出 token 预算耗尽，流式切换到回退模型 %s",
                            previous, model)
            else:
                log.warning("模型 %s 的密钥组全部不可用，流式升级到回退模型 %s",
                            previous, model)
        tok = int(max_tokens or config.llm_max_tokens_for_model(model))
        observation = _input_observation(
            system, user, model, tok, input_metrics)
        _log_input_observation(request_id, observation)
        if observation["warn"] and not warning_sent:
            warning_sent = True
            yield ("warning", _input_warning_message(observation))
        model_exhausted = False
        for idx, ep in _endpoints_by_priority(model):
            br = _breakers[idx]
            if not br.allow():
                last_err = f"{ep['label']} 熔断中（已跳过）"
                continue
            if cancel is not None and cancel.is_set():
                yield ("error", "LLM 请求失败（已取消）")
                return
            log.info("LLM流式路由 role=%s tier=%s model=%s group=%s endpoint=%s task=%s",
                     "访客" if visitor else "管理员", tier, model,
                     ep["route_group"], ep["label"], task_id or "-")
            payload = _payload(model, system, user, tok, effort, True,
                               ep["route_group"])
            cache_key = None
            if purpose == "prematch" and config.llm_prompt_cache_key_enabled(
                    model, ep["route_group"]):
                # 只用本次实际端点组与实际模型判定；键放在请求体顶层，不进 messages / headers
                cache_key = _prompt_cache_key(ep["route_group"], payload)
                payload["prompt_cache_key"] = cache_key
            attempt += 1
            ctl = _RequestCtl(
                cancel=cancel, deadline=deadline, queue_hint=queue_hint, task_id=task_id,
                request_id=request_id, attempt=attempt, cache_key=bool(cache_key),
                warmup_key=(ep["route_group"], cache_key) if cache_key else None,
                warmup_seconds=config.llm_cpa_gpt_warmup_seconds() if cache_key else 0)
            produced = False        # 是否已向用户吐过正文 delta
            usage_logged = False
            for ev in _limited_stream(tier == "heavy", ep, payload,
                                      first_byte_to, idle_to,
                                      int(st["max_retries"]), ctl):
                if ev[0] == _STOPPED_EVENT:
                    # 已取消或到期：不计熔断、不换端点、不进回退模型
                    if not usage_logged:
                        _log_usage(request_id, model, ep["label"], None, task_id=task_id)
                    yield ("error", ev[1])
                    return
                if ev[0] == _QUEUED_EVENT:
                    yield ev        # 排队中：透传给上层显示并检查停止键
                elif ev[0] == "delta":
                    produced = True
                    yield ev
                elif ev[0] == _USAGE_EVENT:
                    usage_logged = True
                    _log_usage(request_id, model, ep["label"], ev[1], task_id=task_id)
                elif ev[0] == "done":
                    if not usage_logged:
                        _log_usage(request_id, model, ep["label"], None, task_id=task_id)
                    br.record(True)
                    _record_actual_model(input_metrics, model)
                    yield ev
                    return
                elif ev[0] == "ratelimit":
                    # 限流(429)：不喂熔断器（健康 key 只是暂时超 TPM，误熔断会加剧其余
                    # key 压力），直接换下一端点。ratelimit 只在首字节前产生。
                    last_err = ev[1]
                    break
                elif ev[0] == _TOKEN_EXHAUSTED_EVENT:
                    # HTTP/流本身健康，预算耗尽不是端点故障，不喂熔断器。
                    if not usage_logged:
                        _log_usage(request_id, model, ep["label"], None, task_id=task_id)
                    last_err = ev[1]
                    exhausted_models.add(model)
                    if produced:
                        # 已向调用者吐过正文，不能切模型重来，否则会混入重复输出。
                        yield ("error", ev[1])
                        return
                    # 零正文时，同模型换 key 只会重复消费；直接进入回退模型。
                    model_exhausted = True
                    break
                elif ev[0] == "error":
                    br.record(False)
                    if produced:
                        # 已吐正文再断：不能静默换端点/换模型重来（会重复可见输出），
                        # 直接报错返回。
                        yield ev
                        return
                    last_err = ev[1]
                    break
            if model_exhausted:
                break
    if last_err is None and enabled_count() == 0:
        yield ("error", "LLM 全部端点均被手动停用（请用 /llm 面板开启至少一个端点）")
        return
    if last_err is None:
        groups = "/".join(sorted(
            g for m in chain for g in config.llm_route_groups_for_model(m)))
        yield ("error", f"模型 {'、'.join(chain)} 的密钥组 {groups} "
                        "已全部手动停用")
        return
    yield ("error", last_err or "LLM 全部端点不可用（请用 /llm 测试/重置端点）")


def _explicit_endpoints(model: str, route_group: str = ""):
    """A forced group never leaks a rescue request to another provider."""
    if route_group and route_group not in config.llm_route_groups_for_model(model):
        return []
    endpoints = _endpoints_by_priority(model)
    return ([(index, ep) for index, ep in endpoints if ep.get("route_group") == route_group]
            if route_group else endpoints)


def chat_model(system: str, user: str, model: str, effort: str = "",
               timeout: int = 0, max_tokens: int = 0,
               fallback_models: tuple[str, ...] = (),
               input_metrics: dict | None = None, route_group: str = "") -> str:
    """按明确模型调用，不读取 tier 运行时主模型。

    供全模型交叉精算/复盘使用：同一模型仍可在其授权组的多个 endpoint 间故障转移，
    但默认不会静默切换到另一模型。只有调用方显式提供 fallback_models 时，
    才会在首字节/正文前进入指定的模型回退链。
    route_group 非空时严格限定授权组；该组不可用也不会换到其他组。
    """
    if not available():
        return "未配置 LLM_ROUTE_ENDPOINTS，无法分析。请在 .env 配置。"
    if not model:
        return "LLM 请求失败（未指定模型）"
    st = get_settings()
    read_to = int(timeout or st["non_stream_timeout"])
    max_retries = int(st["max_retries"])
    request_id = uuid.uuid4().hex[:12]
    chain = []
    for item in (model, *fallback_models):
        if item and item not in chain:
            chain.append(item)
    raw_errs: list[str] = []
    labeled: list[str] = []
    for position, current_model in enumerate(chain):
        tok = int(max_tokens or config.llm_max_tokens_for_model(current_model))
        observation = _input_observation(
            system, user, current_model, tok, input_metrics)
        _log_input_observation(request_id, observation)
        endpoints = _explicit_endpoints(current_model, route_group)
        if not endpoints:
            labeled.append(f"{current_model}（没有可用授权端点）")
            continue
        for idx, ep in endpoints:
            br = _breakers[idx]
            if not br.allow():
                labeled.append(f"{ep['label']}({current_model})熔断跳过")
                continue
            log.info("LLM显式路由 model=%s group=%s endpoint=%s",
                     current_model, ep["route_group"], ep["label"])
            payload = _payload(current_model, system, user, tok, effort,
                               False, ep["route_group"])
            content, ok, err, was_to, rate_limited, token_exhausted = _limited_chat(
                not config.llm_model_is_light(current_model), ep, payload, read_to, max_retries, request_id)
            if token_exhausted:
                raw_errs.append(err)
                labeled.append(f"{ep['label']}({current_model})：{err}")
                break
            if not rate_limited:
                br.record(ok)
            if ok:
                _record_actual_model(input_metrics, current_model)
                return content
            raw_errs.append(err)
            labeled.append(f"{ep['label']}({current_model})：{err}")
        if position + 1 < len(chain):
            log.warning("显式模型 %s 不可用，切换到调用方指定回退模型 %s",
                        current_model, chain[position + 1])
    if not raw_errs:
        return "LLM 请求失败（指定模型没有可用端点：%s）" % "、".join(chain)
    return "LLM 请求失败（显式模型链全部不可用）：" + "；".join(labeled)


def stream_chat_model(system: str, user: str, model: str, effort: str = "",
                      max_tokens: int = 0,
                      fallback_models: tuple[str, ...] = (),
                      fallback_efforts: tuple[str, ...] = (),
                      input_metrics: dict | None = None,
                      on_model_used=None, route_group: str = "", *,
                      cancel=None, deadline: float | None = None,
                      queue_hint: dict | None = None, task_id: str = ""):
    """按明确模型流式调用；只在首字节前进入调用方指定的模型回退链。

    fallback_efforts 与 fallback_models 按位置对应；未提供时沿用主模型
    effort，旧调用方因此保持兼容。
    on_model_used(model, effort) 只在实际产出正文时报告真实路由模型；
    用于跨模型审计隔离，不改变既有流式事件契约。
    cancel / deadline（单调时钟的绝对截止）：排队、发出前、退避与读流都检查；已取消或到期
    即返回错误，不计熔断、不换端点或回退。全模型职责的主模型、回退、兜底与排队共用一个截止。
    本函数不带固定缓存键（全模型专家、合稿与复盘不在本轮缓存键范围内）。
    """
    if not available():
        yield ("error", "未配置 LLM_ROUTE_ENDPOINTS，无法分析。请在 .env 配置。")
        return
    if not model:
        yield ("error", "LLM 请求失败（未指定模型）")
        return
    st = get_settings()
    first_byte_to = int(st["stream_first_byte_timeout"])
    idle_to = int(st["stream_idle_timeout"])
    request_id = uuid.uuid4().hex[:12]
    chain = []
    chain_efforts = []
    for raw_position, item in enumerate((model, *fallback_models)):
        if item and item not in chain:
            chain.append(item)
            chain_efforts.append(
                effort if raw_position == 0 else (
                    fallback_efforts[raw_position - 1]
                    if raw_position - 1 < len(fallback_efforts) else effort
                )
            )
    last_err = None
    warning_sent = False
    attempt = 0
    for position, current_model in enumerate(chain):
        tok = int(max_tokens or config.llm_max_tokens_for_model(current_model))
        current_effort = chain_efforts[position]
        observation = _input_observation(
            system, user, current_model, tok, input_metrics)
        _log_input_observation(request_id, observation)
        if observation["warn"] and not warning_sent:
            warning_sent = True
            yield ("warning", _input_warning_message(observation))
        endpoints = _explicit_endpoints(current_model, route_group)
        if not endpoints:
            last_err = f"{current_model}（没有可用授权端点）"
            continue
        produced = False
        for idx, ep in endpoints:
            br = _breakers[idx]
            if not br.allow():
                last_err = f"{ep['label']}({current_model})熔断中（已跳过）"
                continue
            if cancel is not None and cancel.is_set():
                yield ("error", "LLM 请求失败（已取消）")
                return
            if deadline is not None and monotonic() >= deadline:
                yield ("error", "LLM 请求失败（超过职责时限）")
                return
            log.info("LLM显式流式路由 model=%s group=%s endpoint=%s task=%s",
                     current_model, ep["route_group"], ep["label"], task_id or "-")
            payload = _payload(current_model, system, user, tok, current_effort,
                               True, ep["route_group"])
            endpoint_produced = False
            usage_logged = False
            attempt += 1
            ctl = _RequestCtl(cancel=cancel, deadline=deadline, queue_hint=queue_hint,
                              task_id=task_id, request_id=request_id, attempt=attempt)
            for ev in _limited_stream(
                    not config.llm_model_is_light(current_model), ep, payload,
                    first_byte_to, idle_to, int(st["max_retries"]), ctl):
                if ev[0] == _STOPPED_EVENT:
                    if not usage_logged:
                        _log_usage(request_id, current_model, ep["label"], None,
                                   task_id=task_id)
                    yield ("error", ev[1])
                    return
                if ev[0] == _QUEUED_EVENT:
                    yield ev
                elif ev[0] == "delta":
                    if not endpoint_produced and on_model_used is not None:
                        on_model_used(current_model, current_effort)
                    endpoint_produced = True
                    produced = True
                    yield ev
                elif ev[0] == _USAGE_EVENT:
                    usage_logged = True
                    _log_usage(request_id, current_model, ep["label"], ev[1], task_id=task_id)
                elif ev[0] == "done":
                    if not endpoint_produced and on_model_used is not None and ev[1]:
                        on_model_used(current_model, current_effort)
                    if not usage_logged:
                        _log_usage(request_id, current_model, ep["label"], None, task_id=task_id)
                    br.record(True)
                    _record_actual_model(input_metrics, current_model)
                    yield ev
                    return
                elif ev[0] == "ratelimit":
                    last_err = ev[1]
                    break
                elif ev[0] == _TOKEN_EXHAUSTED_EVENT:
                    if not usage_logged:
                        _log_usage(request_id, current_model, ep["label"], None, task_id=task_id)
                    last_err = ev[1]
                    if endpoint_produced:
                        yield ("error", ev[1])
                        return
                    break
                elif ev[0] == "error":
                    br.record(False)
                    last_err = ev[1]
                    if endpoint_produced:
                        yield ev
                        return
                    break
            if produced:
                yield ("error", last_err or "LLM 流式请求中断")
                return
        if position + 1 < len(chain):
            log.warning("显式流式模型 %s 不可用，切换到调用方指定回退模型 %s",
                        current_model, chain[position + 1])
    yield ("error", last_err or "LLM 显式模型链全部不可用")


# 与 analyzer._LLM_ERR_PREFIXES 保持一致（llm_client 不能反向 import analyzer）
_ERR_PREFIXES = (
    "LLM 请求失败", "LLM 超时", "LLM 网络错误",
    "LLM 返回无 choices", "LLM 返回空内容", "LLM 输出 token 耗尽", "LLM_API_KEY",
    "未配置 LLM_ROUTE_ENDPOINTS",
)


def collect_model(system: str, user: str, model: str, effort: str = "",
                  max_tokens: int = 0, input_metrics: dict | None = None,
                  route_group: str = "", cancel=None, *, deadline: float | None = None,
                  queue_hint: dict | None = None) -> str:
    """流式调用一个明确模型并收集全文；契约同 chat_model（成功返回正文，失败返回
    以既有错误前缀开头的串，不抛异常）。

    供全模型的模块 / 审计 / 修复使用：流式没有非流式那种「读超时 300 秒后同端点
    再重试」的问题。不做模型间回退（调用方逐个候选负责）；已有部分正文后出错同样
    按失败返回——全模型的中间产物不展示给用户，可以安全换模型重来。
    cancel（threading.Event）每收到一个事件检查一次，置位即关闭流并返回取消错误；
    同时传入底层，排队、发出前、退避与读流也会检查。deadline 为单调时钟的绝对截止
    （全模型职责剩余时间），到期不再发出或继续请求。
    """
    kwargs = {}
    if cancel is not None:
        kwargs["cancel"] = cancel
    if deadline is not None:
        kwargs["deadline"] = deadline
    if queue_hint is not None:
        kwargs["queue_hint"] = queue_hint
    stream = stream_chat_model(system, user, model=model, effort=effort,
                               max_tokens=max_tokens, input_metrics=input_metrics,
                               route_group=route_group, **kwargs)
    try:
        for kind, payload in stream:
            if cancel is not None and cancel.is_set():
                return "LLM 请求失败（已取消）"
            if kind == "done":
                return str(payload or "").strip()
            if kind == "error":
                text = str(payload or "")
                return text if text.startswith(_ERR_PREFIXES) else f"LLM 请求失败（{text or '流式中断'}）"
            # delta / queued / warning：只是进度，继续等 done
        if cancel is not None and cancel.is_set():
            return "LLM 请求失败（已取消）"
        return "LLM 请求失败（流式未返回完成事件）"
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()


# ─── 连通性探针（最小 chat 请求；不计入 Breaker 统计）───────────────────────
# 探针结果留痕：idx → 上次测试结果 dict（含 ts=epoch 秒）。供 /llm 面板显示「上次测试」，
# 让「测过 404 但没进真实流量、熔断状态仍正常」的困惑得到解释。故意与 Breaker 分离——
# 探针是运维主动诊断，不该污染故障转移的错误率统计。
_last_probe: dict[int, dict] = {}
_last_probe_lock = threading.Lock()


def last_probe(idx: int) -> dict | None:
    """取某端点上次探针结果（含 ts epoch 秒）；没测过返回 None。供面板显示。"""
    with _last_probe_lock:
        return _last_probe.get(idx)


def _save_probe(idx: int, res: dict) -> dict:
    """把探针结果留痕（打时间戳），并原样返回 res（便于 return _save_probe(...)）。"""
    import time as _t
    with _last_probe_lock:
        _last_probe[idx] = {**res, "ts": _t.time()}
    return res


def probe(idx: int, which: str = "heavy", *, model: str = "",
          effort: str = "", max_tokens: int = 256,
          timeout_seconds: int | None = None, prompt: str = "ping",
          force_effort: bool = False) -> dict:
    """对指定端点发一个最小 chat 请求，测真实连通 + 延迟。
    which ∈ heavy/balanced/light：测哪档——按该档运行时选定模型 + 端点映射解析真实模型名
    （端点有映射时测映射模型，否则测该角色当前档位模型）。
    effort 非空时按模型能力表发送指定 reasoning_effort；返回安全的 usage 摘要，
    可据 reasoning_tokens 区分“参数被接受”与“确有可观察推理用量”。默认 max_tokens=256：
    16 对默认 max 思考的 GLM-5.3 Flash 会稳定 finish_reason=length，容易被误读为不可用；
    256 仍是小请求，但足以让这类推理模型完成 ping。强度诊断可再显式提高预算和超时。
    纯诊断——不喂 Breaker，避免健康检查污染故障转移的错误率。

    ⚠️ 假通判定：不再「HTTP 200 就算通」。要求 200 且返回体解析出 choices（有正文或
    有效结构）才判 ✅。200 但无 choices（如网关回错误体/无该模型权限/base_url 缺 /v1）
    → ok=False，标「200 但无补全内容」，让 Anyrouter 那种 53ms 假通当场露馅。
    """
    if not model and which not in config.LLM_TIER_MODELS:
        which = "heavy"
    if not (0 <= idx < len(_ENDPOINTS)):
        return {"ok": False, "http_status": None, "latency_ms": 0,
                "model": "", "req_model": "", "which": which,
                "error": "端点序号越界", "breaker_state": "-"}
    ep = _ENDPOINTS[idx]
    req_model = model or get_tier_model(which, False)
    bstate = _breakers[idx].state
    if not _supports_model(ep, req_model):
        return _save_probe(idx, {
            "ok": False, "skipped": True, "http_status": None,
            "latency_ms": 0, "model": "", "req_model": req_model,
            "which": which,
            "error": "端点未声明支持该模型，未发请求",
            "breaker_state": bstate,
        })
    st = get_settings()
    if timeout_seconds is None:
        probe_to = min(30, int(st["non_stream_timeout"]))
    else:
        probe_to = max(1, min(300, int(timeout_seconds)))
    payload = {"model": config.llm_upstream_model(req_model),
               "messages": [{"role": "user", "content": prompt}]}
    _apply_completion_options(payload, req_model, ep["route_group"],
                              max_tokens, effort, force_effort=force_effort)
    t0 = monotonic()
    try:
        r = requests.post(f"{ep['base_url']}/chat/completions",
                          json=payload, headers=_headers(ep),
                          timeout=(_CONNECT_TIMEOUT, probe_to))
    except requests.exceptions.Timeout:
        return _save_probe(idx, {"ok": False, "http_status": None,
                "latency_ms": int((monotonic() - t0) * 1000),
                "model": "", "req_model": req_model, "which": which,
                "error": f"超时（>{probe_to}s）", "breaker_state": bstate})
    except requests.exceptions.RequestException as e:
        return _save_probe(idx, {"ok": False, "http_status": None,
                "latency_ms": int((monotonic() - t0) * 1000),
                "model": "", "req_model": req_model, "which": which,
                "error": str(e)[:120], "breaker_state": bstate})
    latency = int((monotonic() - t0) * 1000)
    model = ""
    err = ""
    ok = False
    try:
        data = r.json()
    except ValueError:
        data = None
    if r.status_code == 200:
        # 假通拆穿：200 必须真有 choices 结构才算通
        choices = (data or {}).get("choices") if isinstance(data, dict) else None
        if choices:
            ok = True
            model = str((data.get("model") or req_model))[:40]  # 回显真实响应模型名
        else:
            body = (str(data)[:150] if data is not None else r.text[:150])
            err = (f"HTTP 200 但无补全内容（疑似假通：检查 base_url 是否缺 /v1、"
                   f"或该端点无 {req_model} 权限）：{body}")
    else:
        if isinstance(data, dict):
            err = str(data.get("error", data))[:150]
        else:
            err = r.text[:150]
    usage = _usage_summary(data.get("usage")) if isinstance(data, dict) else None
    finish_reason = ""
    if isinstance(data, dict) and data.get("choices"):
        finish_reason = str(data["choices"][0].get("finish_reason") or "")
    return _save_probe(idx, {"ok": ok, "http_status": r.status_code,
            "latency_ms": latency, "model": model, "req_model": req_model,
            "which": which, "effort": effort,
            "sent_effort": payload.get("reasoning_effort", ""),
            "usage": usage, "finish_reason": finish_reason,
            "error": err, "breaker_state": bstate})


def probe_all(which: str = "heavy") -> list[dict]:
    """对全部端点依次探针，返回每条结果（含 label）。which 透传给 probe。"""
    out = []
    for i in range(len(_ENDPOINTS)):
        res = probe(i, which)
        res["label"] = _ENDPOINTS[i]["label"]
        out.append(res)
    return out


def probe_model(idx: int, model: str, *, effort: str = "",
                max_tokens: int = 256, timeout_seconds: int | None = None,
                prompt: str = "ping", force_effort: bool = False) -> dict:
    """对指定端点测试明确模型，用于新密钥组面板；不经过当前档位选择。"""
    return probe(idx, "model", model=model, effort=effort,
                 max_tokens=max_tokens, timeout_seconds=timeout_seconds,
                 prompt=prompt, force_effort=force_effort)


def _slot_ready(model: str) -> bool:
    """该模型此刻可派发：其密钥组已配端点。（是否在服役清单另有 *_retired 标记）"""
    return bool(model and configured_count_for_model(model))


def slot_snapshot() -> list[dict]:
    """12 个槽位的模型链快照（不含 key），供面板/探针/测试展示。"""
    out: list[dict] = []
    for tier, spec in config.LLM_TIER_MODELS.items():
        for visitor in (False, True):
            primary = get_tier_model(tier, visitor)
            fallback = get_fallback_model(tier, visitor)
            out.append({
                "tier": tier,
                "label": spec.get("label", tier),
                "role": "visitor" if visitor else "admin",
                "primary": primary,
                "primary_ready": _slot_ready(primary),
                "primary_retired": bool(
                    primary and not config.llm_model_registered(primary)),
                "fallback": fallback,
                "fallback_ready": _slot_ready(fallback),
                "fallback_retired": bool(
                    fallback and not config.llm_model_registered(fallback)),
                "chain": resolve_model_chain(tier, visitor),
            })
    return out


def routing_snapshot() -> dict:
    """返回不含密钥的静态路由快照，供部署前检查和测试。"""
    group_counts = {
        group: sum(1 for ep in _ENDPOINTS if ep["route_group"] == group)
        for group in config.LLM_ROUTE_GROUPS
    }
    model_routes = {
        model: list(config.llm_route_groups_for_model(model))
        for model in config.LLM_MODELS
    }
    return {
        "issues": routing_issues(),
        "group_counts": group_counts,
        "model_routes": model_routes,
        "output_token_budget": {
            "default": config.LLM_MAX_TOKENS,
            "per_model": dict(config.LLM_MODEL_MAX_TOKENS),
        },
        "input_warn_tokens": {
            "default": config.LLM_INPUT_WARN_TOKENS,
            "per_model": dict(config.LLM_MODEL_INPUT_WARN_TOKENS),
            "action": "warn_only",
        },
        "slots": slot_snapshot(),
        "endpoints": endpoints(),
    }


if __name__ == "__main__":
    snapshot = routing_snapshot()
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    raise SystemExit(1 if snapshot["issues"] else 0)

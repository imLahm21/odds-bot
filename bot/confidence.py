"""置信度研究存档（docs/置信度评分与决策可靠性改造计划.md）。

P0：不可变原稿存档与赛果存取，在线（bot）与离线（scripts）共用。
P1：在线定稿后记录一次（record_prediction），B「正式选项可靠性」分级（describe_selection）。
- 每份定稿保存为 records/<record_id>.json，信封 {schema, report_sha256, context, report}；
  record_id = 整个信封规范 JSON 的 SHA-256，文件内容就是这段规范 JSON，可随时复核。
- 先写同目录临时文件，再不覆盖地发布；同名同内容计为重复，同名不同内容报冲突，绝不覆盖。
- 研究数据只记录，不参与任何选项、概率、k 或金额计算。

存档部分只用标准库；分级与在线记录按需导入 bot 内的纯计算模块。不从 bot 导入 scripts。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger("odds_bot.confidence")

RECORD_SCHEMA = "confidence_record/1"
RESULT_SCHEMA = "confidence_result/1"
# 只有改变评分含义、输入规则或 B 分级定义时才分别升版本；旧结论按原版本保留，不被新规则覆盖。
LEAN_VERSION = "lean/1"           # 第 7 节影子倾向评分提示与锚点（CLAUDE.md 4f1d6b68 / d60964b5 / 5026c0f2）
INPUT_VERSION = "fund/2"          # 采集流程版本（F09 基本面改版，CLAUDE.md d60964b5 起），不表示五块齐全
B_VERSION = "robustness/1"        # 本文件 describe_selection 的判断顺序


class StoreError(Exception):
    """研究目录里出现同名不同内容等不可自动处理的情况。"""


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def report_sha256(report: str) -> str:
    """原稿摘要。旧文件按原始字节解码（保留 BOM 与换行），故与原始字节的摘要相同。"""
    return sha256_hex(report.encode("utf-8"))


def envelope(report: str, context: dict) -> dict:
    return {"schema": RECORD_SCHEMA, "report_sha256": report_sha256(report),
            "context": dict(context), "report": report}


def record_bytes(env: dict) -> bytes:
    return canonical_json(env).encode("utf-8")


def _same(path: Path, data: bytes) -> str:
    if path.read_bytes() == data:
        return "duplicate"
    raise StoreError(f"同名文件内容不同，拒绝覆盖：{path.name}")


def write_once(path: Path, data: bytes) -> str:
    """不覆盖写入：返回 new / duplicate；同名不同内容抛 StoreError。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return _same(path, data)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, path)                    # 目标已存在时失败，不会覆盖
        except FileExistsError:
            return _same(path, data)
        except OSError:                           # 文件系统不支持硬链接
            if path.exists():
                return _same(path, data)
            os.replace(tmp, path)
            tmp = ""
        return "new"
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)


def save_record(store: str | Path, *, report: str, context: dict) -> tuple[str, str]:
    """保存一份原稿与上下文，返回 (record_id, new|duplicate)。"""
    if not isinstance(report, str):
        raise TypeError("report 必须是 str")
    data = record_bytes(envelope(report, context))
    record_id = sha256_hex(data)
    status = write_once(Path(store) / "records" / f"{record_id}.json", data)
    return record_id, status


def read_record(path: str | Path) -> tuple[dict | None, str]:
    """读取并核对一条记录：返回 (信封, ok|unreadable|bad_schema|record_id_mismatch|report_sha_mismatch)。"""
    path = Path(path)
    try:
        data = path.read_bytes()
        env = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None, "unreadable"
    if (not isinstance(env, dict) or env.get("schema") != RECORD_SCHEMA
            or not isinstance(env.get("report"), str) or not isinstance(env.get("context"), dict)):
        return None, "bad_schema"
    if sha256_hex(data) != path.stem:
        return None, "record_id_mismatch"
    if report_sha256(env["report"]) != env.get("report_sha256"):
        return None, "report_sha_mismatch"
    return env, "ok"


def iter_records(store: str | Path) -> Iterator[tuple[str, dict | None, str]]:
    """按 record_id 排序逐条读取并核对：(record_id, 信封或 None, 状态)。"""
    folder = Path(store) / "records"
    if not folder.is_dir():
        return
    for path in sorted(folder.glob("*.json")):
        env, status = read_record(path)
        yield path.stem, env, status


# ─── 常规时间赛果（results/<fixture_id>.json）──────────────────────────────────
RESULT_FIELDS = ("id", "status", "home", "away", "ft_home", "ft_away", "source")


def result_path(store: str | Path, fixture_id: int) -> Path:
    return Path(store) / "results" / f"{int(fixture_id)}.json"


def save_result(store: str | Path, rec: dict) -> str:
    """保存一条已核对的赛果（{id,status,home,away,ft_home,ft_away,source}），不覆盖已有文件。"""
    body = {"schema": RESULT_SCHEMA, **{k: rec.get(k) for k in RESULT_FIELDS}}
    return write_once(result_path(store, rec["id"]), (canonical_json(body) + "\n").encode("utf-8"))


def load_result(store: str | Path, fixture_id: int) -> dict | None:
    path = result_path(store, fixture_id)
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(body, dict) or body.get("schema") != RESULT_SCHEMA or body.get("id") != int(fixture_id):
        return None
    return {k: body.get(k) for k in RESULT_FIELDS}


# ─── B：正式选项可靠性（计划第 6 节，b_version = robustness/1）───────────────────
# 评价对象是 decision_final 顶层的正式结果；observation.top 只是观察第一名，不补选、不替代。
# 判断顺序固定，首个命中的状态为主标签；只描述同一选项在 V2 参考定价下对价格的敏感程度，
# 与资金规则完全独立，不改任何选择、概率、k 或金额。
B_STATUSES = ("no_final", "pass", "explore", "not_rated", "insufficient", "not_supported",
              "sensitive", "restricted", "robust")


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def clean_states(states) -> dict | None:
    """读取边界：五态补齐、非负、有限且和与 1 的差不超过 1e-6；否则 None。"""
    if not isinstance(states, dict):
        return None
    from . import goals_model
    out = {}
    for key in goals_model.STATES:
        value = states.get(key, 0.0)
        num = _num(value)
        if num is None or num < 0:
            return None
        out[key] = num
    if any(k not in goals_model.STATES for k in states) or abs(sum(out.values()) - 1.0) > 1e-6:
        return None
    return out


def direction_value(states: dict | None) -> float | None:
    """方向期望 W − L（W = 全赢 + ½半赢，L = 全输 + ½半输），走盘为 0。"""
    if states is None:
        return None
    from . import goals_model
    terms = goals_model.pricing_terms(states)
    return terms.W - terms.L


def _formal(payload) -> dict | None:
    """顶层正式字段；缺失或互相矛盾返回 None（no_final）。"""
    if not isinstance(payload, dict) or payload.get("schema") != "decision_final/1":
        return None
    passed, tier, sid = payload.get("pass"), payload.get("tier"), payload.get("selected_id")
    if not isinstance(passed, bool) or tier not in ("value", "explore", "pass", None):  # 旧定稿可能没写 tier
        return None
    if passed:
        return payload if sid == "PASS" and tier in ("pass", None) else None
    play, odds = payload.get("play"), _num(payload.get("odds"))
    if (sid == "PASS" or tier == "pass" or not isinstance(sid, str) or not sid.startswith("C")
            or not isinstance(play, str) or not play.strip() or odds is None or odds <= 1.0):
        return None
    return payload


def _aligned_row(payload: dict, pricing: dict) -> tuple[dict | None, str]:
    """正式选项在 V2 表里的同一行：observe 用 final_match（仅 matched），active 用同表 selected_id + 玩法。
    old_only、不唯一或冲突都不猜。"""
    from .typesafe_decisions import play_match_key
    rows = [r for r in (pricing.get("rows") or []) if isinstance(r, dict)]
    obs = pricing.get("observation") if isinstance(pricing.get("observation"), dict) else {}
    want = play_match_key(payload["play"])
    if obs.get("strategy") == "v2_active":
        hits = [r for r in rows if r.get("id") == payload.get("selected_id")]
    else:
        match = obs.get("final_match") if isinstance(obs.get("final_match"), dict) else {}
        if match.get("status") != "matched":
            return None, f"final_match_{match.get('status') or 'missing'}"
        hits = [r for r in rows if [r.get("market"), r.get("side"), r.get("line")] == match.get("final_key")]
    if len(hits) != 1:
        return None, "key_not_unique" if hits else "key_not_found"
    if play_match_key(str(hits[0].get("play") or "")) != want:
        return None, "play_mismatch"
    return hits[0], ""


def _fund_status(row: dict, pricing: dict) -> str:
    if row.get("s_fund") is None or _num(row.get("edge_fund")) is None:
        return "missing"
    return "pooled" if row.get("pool_status") == "pooled" else "available_not_pooled"


def describe_selection(payload) -> dict:
    """正式选项复核（纯同步，不访问网络、数据库、当前比分或 bot 设置）。
    返回 status、reasons 与计划 6.2 的各字段，另给一行只用于显示的 text。"""
    from . import goals_model
    from .typesafe_decisions import POOL_MAX_SPREAD_MINUTES, POOL_MIN_BOOKS
    out: dict[str, Any] = {k: None for k in (
        "key", "odds_selected", "odds_ref", "book", "edge_final", "edge_at_median", "edge_stress",
        "edge_loo", "loo_status", "n_books", "spread_minutes", "stale_minutes", "fund_status",
        "edge_fund", "quality", "signal", "stake", "play", "tier", "source", "edge_at_selected_odds")}
    out.update({"b_version": B_VERSION, "status": "no_final", "reasons": []})
    formal = _formal(payload)
    if formal is None:
        return _with_text(out)
    out.update({"quality": formal.get("quality"), "signal": formal.get("signal"),
                "stake": _num(formal.get("stake")), "play": formal.get("play") or "",
                "tier": formal.get("tier"), "source": formal.get("source")})
    if formal["pass"]:
        out["status"] = "pass"
        return _with_text(out)
    out["odds_selected"] = _num(formal.get("odds"))
    tier = out["tier"]                      # 旧定稿可能没写 tier：缺失与显式 null 同样处理，不按金额推断
    if tier == "explore":
        out["status"] = "explore"
        return _with_text(out)
    if tier != "value" or out["stake"] is None or out["stake"] <= 0:
        why = ("zero_or_missing_stake" if tier == "value" else
               "tier_not_recorded" if tier is None else "not_value")
        out["status"], out["reasons"] = "not_rated", [why]
        return _with_text(out)
    pricing = formal.get("pricing_v2")
    if not isinstance(pricing, dict):
        out["status"], out["reasons"] = "insufficient", ["no_pricing_v2"]
        return _with_text(out)
    row, why = _aligned_row(formal, pricing)
    if row is None:
        out["status"], out["reasons"] = "insufficient", ["unaligned", why]
        return _with_text(out)
    obs = pricing.get("observation") if isinstance(pricing.get("observation"), dict) else {}
    out.update({"key": [row.get("market"), row.get("side"), row.get("line")],
                "odds_ref": _num(row.get("odds_ref")), "book": row.get("book"),
                "edge_final": _num(row.get("edge_final")), "edge_at_median": _num(row.get("edge_at_median")),
                "edge_stress": _num(row.get("edge_stress")), "edge_loo": _num(row.get("edge_loo")),
                "loo_status": row.get("loo_status"), "n_books": row.get("n_books"),
                "spread_minutes": _num(row.get("spread_minutes")),
                "stale_minutes": _num(row.get("stale_minutes")),
                "fund_status": _fund_status(row, pricing), "edge_fund": _num(row.get("edge_fund"))})
    flags = [] if obs.get("strategy") == "v2_active" else ["book_unverified"]
    s_final = clean_states(row.get("s_final"))
    if out["odds_ref"] is None or round(out["odds_ref"], 6) != round(out["odds_selected"], 6):
        if s_final is not None:
            out["edge_at_selected_odds"] = goals_model.edge_from_states(s_final, out["odds_selected"])
        out["status"], out["reasons"] = "insufficient", ["quote_mismatch"] + flags
        return _with_text(out)
    if s_final is None or out["edge_final"] is None:
        out["status"] = "insufficient"
        out["reasons"] = (["no_s_final"] if s_final is None else []) + (
            ["no_edge_final"] if out["edge_final"] is None else []) + flags
        return _with_text(out)
    if not row.get("eligible") or row.get("pool_status") == "conflict" or out["edge_final"] <= 0:
        out["status"] = "not_supported"
        out["reasons"] = ([] if row.get("eligible") else ["excluded"]) + (
            ["conflict"] if row.get("pool_status") == "conflict" else []) + (
            ["edge_final_nonpositive"] if out["edge_final"] <= 0 else []) + flags
        return _with_text(out)
    missing = []
    n_books = row.get("n_books")
    if not isinstance(n_books, int) or n_books < POOL_MIN_BOOKS:
        missing.append("few_books")
    if out["spread_minutes"] is None or out["spread_minutes"] > POOL_MAX_SPREAD_MINUTES:
        missing.append("stale_group")
    if row.get("book_role") == "other":
        missing.append("other_book")
    if out["edge_at_median"] is None:
        missing.append("no_median")
    if out["edge_stress"] is None:
        missing.append("no_stress")
    if row.get("loo_status") != "ok":
        missing.append("loo_" + str(row.get("loo_status") or "missing"))
    elif out["edge_loo"] is None:
        missing.append("no_edge_loo")
    if missing:
        out["status"], out["reasons"] = "insufficient", missing + flags
        return _with_text(out)
    weak = [name for name, value in (("median_nonpositive", out["edge_at_median"]),
                                     ("stress_nonpositive", out["edge_stress"]),
                                     ("loo_nonpositive", out["edge_loo"])) if value <= 0]
    if weak:
        out["status"], out["reasons"] = "sensitive", weak + flags
        return _with_text(out)
    blocked = next((b for b in (obs.get("blocked") or []) if isinstance(b, dict) and b.get("id") == row.get("id")),
                   None)
    if row.get("id") not in (obs.get("passed") or []) or blocked:
        out["status"] = "restricted"
        out["reasons"] = [str(r) for r in ((blocked or {}).get("reasons") or ["not_in_pool"])] + flags
        return _with_text(out)
    out["status"], out["reasons"] = "robust", flags
    return _with_text(out)


_SENSITIVE_ZH = {"median_nonpositive": "换成同侧中位价后优势消失",
                 "stress_nonpositive": "赔率下降 2% 后优势消失",
                 "loo_nonpositive": "去掉参考公司重算后优势消失"}
_INSUFFICIENT_ZH = {"no_pricing_v2": "缺新版参考定价", "unaligned": "与新版定价对不上",
                    "no_s_final": "缺结算分布", "no_edge_final": "缺 edge", "few_books": "报价公司不足",
                    "stale_group": "同线报价时间跨度过大或缺失", "other_book": "参考价来自其他公司",
                    "no_median": "缺中位价检查", "no_stress": "缺压力检查", "no_edge_loo": "缺留一检查"}


def _fund_text(out: dict) -> str:
    if out.get("fund_status") in (None, "missing"):
        return "独立基本面缺失"
    edge = out.get("edge_fund")
    return f"独立基本面按参考价 edge {edge * 100:+.1f}%（仅对照）"


def _with_text(out: dict) -> dict:
    """display 文案：只拼与本场实际值对应的一行，明确是 V2 参考口径、仅观察。"""
    status, play = out["status"], out.get("play") or ""
    head = "正式选项复核"
    if status == "no_final":
        text = f"{head}｜无合法定稿，无法核对"
    elif status == "pass":
        text = f"{head}｜空仓，无正式选项可评"
    elif status == "explore":
        text = f"{head}｜{play}｜探索注，单列不评级"
    elif status == "not_rated":
        text = f"{head}｜{play}｜非价值注或注额为 0，不评级"
    elif status == "insufficient" and "quote_mismatch" in out["reasons"]:
        text = f"{head}｜价格不一致，未评级"
    elif status == "insufficient":
        why = "、".join(_INSUFFICIENT_ZH.get(r, r) for r in out["reasons"]
                       if r not in ("book_unverified",) and not r.startswith(("final_match_", "key_")))
        text = f"{head}｜{play}｜资料不足，未评级（{why or '缺口见记录'}）"
    elif status == "not_supported":
        text = f"{head}｜{play}｜本次 V2 参考定价未支持（edge ≤ 0、已排除或盘口冲突）｜仅观察"
    elif status == "sensitive":
        why = "；".join(_SENSITIVE_ZH[r] for r in out["reasons"] if r in _SENSITIVE_ZH)
        text = f"{head}｜{play}｜对报价敏感，{why}｜仅观察"
    elif status == "restricted":
        why = "、".join(r for r in out["reasons"] if r != "book_unverified")
        text = f"{head}｜{play}｜三项价格检查均为正，但未进入当时观察池（{why}）｜{_fund_text(out)}｜仅观察"
    else:
        text = f"{head}｜{play}｜按 V2 参考价，三项价格检查均通过｜{_fund_text(out)}｜仅观察"
    out["text"] = text
    return out


# ─── 在线记录（计划 4.1~4.2）──────────────────────────────────────────────────
ONLINE_KINDS = ("analyze", "consult", "parlay_leg")


def _utc_text(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def live_context(kind: str, fixture_id, meta: dict | None, *, admin: bool, extra_instruction: str,
                 predicted: datetime) -> dict:
    """在线记录的上下文：不存聊天 ID、自由侧重原文或整个 meta。"""
    from . import config, focus
    if kind not in ONLINE_KINDS:
        raise ValueError(f"unknown kind {kind}")
    is_custom = False if kind == "parlay_leg" else not focus.parse(extra_instruction or "").empty
    return {"origin": "live", "kind": kind, "audience": "admin" if admin else "visitor",
            "fixture_id": int(fixture_id) if isinstance(fixture_id, int) and not isinstance(fixture_id, bool)
            else None,
            "kickoff_utc": _utc_text((meta or {}).get("commence_utc")),
            "predicted_utc": predicted.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "decision_mode": config.decision_v2_mode(), "is_custom": is_custom,
            "lean_version": LEAN_VERSION, "input_version": INPUT_VERSION, "b_version": B_VERSION}


def record_prediction(report: str, *, kind: str, fixture_id, meta: dict | None, admin: bool,
                      extra_instruction: str = "", store: str | Path | None = None,
                      now: datetime | None = None) -> str:
    """收到最终稿之后、TG 发送与同名归档之前调用一次。返回只用于 TG 显示的附注：
    off / record / 串关单腿 为空串；display 为一行「正式选项复核」。
    原稿只读不改；任何失败只记日志（原因 + fixture_id，不打正文），不重跑定稿、不阻断原流程。"""
    from . import config
    mode = config.CONFIDENCE_MODE
    if mode == "off":
        return ""
    predicted = now or datetime.now(timezone.utc)
    try:
        context = live_context(kind, fixture_id, meta, admin=admin,
                               extra_instruction=extra_instruction, predicted=predicted)
        save_record(store or config.CONFIDENCE_STORE, report=report, context=context)
    except (OSError, StoreError, TypeError, ValueError) as exc:
        log.warning("置信度研究存档失败（fixture %s）：%s", fixture_id, type(exc).__name__)
    if mode != "display" or kind == "parlay_leg":
        return ""
    try:
        from .typesafe_decisions import read_final_payload
        return "\n\n" + describe_selection(read_final_payload(report))["text"]
    except Exception as exc:  # noqa: BLE001 — 研究展示失败只丢附注
        log.warning("正式选项复核失败（fixture %s）：%s", fixture_id, type(exc).__name__)
        return ""

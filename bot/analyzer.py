"""
LLM 精算 —— 读全量 SOP 规则 + 调多供应商 OpenAI 兼容 chat/completions

- 规则文件进程内缓存（启动读一次）
- 用 requests 直接打 /v1/chat/completions，不依赖 openai SDK
- 重档模型可能是推理模型，不传 temperature（兼容性最稳）
"""

import os
import re
import math
import logging
import threading
from dataclasses import dataclass, replace as _replace

from dotenv import load_dotenv

from . import config, focus, llm_client, goals_model, typesafe_decisions, report_display

load_dotenv()
log = logging.getLogger("odds_bot.analyzer")


def _start_typesafe_shadow(target, *args, name: str) -> None:
    try:
        threading.Thread(
            target=target, args=args, name=name, daemon=True
        ).start()
    except Exception as exc:
        log.warning("无法启动 TypeSafe 影子线程（%s）", type(exc).__name__)


@dataclass(frozen=True)
class PricingBundle:
    """本场新版定价对象（只属于当前调用）：候选表、已验证且可定向的触发、盘口热度。"""
    table: object
    directions: tuple
    heat: dict


def build_pricing(csv_text: str, league: str, home: str, away: str, pricing_input) -> PricingBundle | None:
    """CSV 读一次（market_facts.rows_from_csv）：同一组报价算候选表、市场事实与假设触发。
    数据不足返回 None（新版记录缺失，不改变旧定稿）。"""
    from . import candidates, hypotheses, market_facts
    quotes = market_facts.rows_from_csv(csv_text)
    table = candidates.build_table_from_quotes(quotes, league, home, away, pricing_input=pricing_input)
    if table is None:
        return None
    facts = market_facts.build_facts(table.prematch_quotes, league)
    triggers = hypotheses.evaluate(facts)
    directions = tuple(hypotheses.verified_directions(facts, triggers, hypotheses.registry_status()))
    heat = {"side": facts.heat_side, "pp": facts.heat_pp, "big": facts.big_heat}
    return PricingBundle(table, directions, heat)


def pricing_input_for(meta: dict, fund_flags: dict | None, run_kind: str = "prematch"):
    """赛前正式精算的 PricingInput：比赛元数据 + 基本面快照里的模型输入；权重按模式取试验值。"""
    from datetime import datetime, timezone
    from . import candidates, form_model
    flags = fund_flags or {}
    kickoff = meta.get("commence_utc")
    snap, status = form_model.usable_snapshot(flags.get("form_snapshot"), flags.get("form_status"), kickoff)
    weight = (candidates.ACTIVE_WEIGHT if config.decision_v2_mode() == "active"
              else candidates.OBSERVE_WEIGHT)
    return candidates.PricingInput(
        fixture_id=meta.get("fid"), kickoff_utc=kickoff,
        asof_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        league_id=meta.get("league_id"), season=meta.get("season"), run_kind=run_kind,
        form_snapshot=snap, form_status=status, weight=weight)


def _pricing_for_call(csv_text: str, league: str, home: str, away: str, pricing_input):
    """analyze / analyze_stream / 全模型共用：只在 V2 实际生效且给了输入时构造；失败只记日志。"""
    if pricing_input is None or config.decision_v2_mode() == "off":
        return None
    try:
        return build_pricing(csv_text, league, home, away, pricing_input)
    except Exception as exc:  # noqa: BLE001 — 新版定价失败不能拖垮旧精算
        log.warning("新版定价计算失败（%s），本场不附观察记录", type(exc).__name__)
        return None


def _observe(selection, report: str, pricing: PricingBundle, modes: tuple[str, ...]):
    """observe：旧定稿不变，只在 decision_final 附 pricing_v2 观察记录（不调 Jev、不占额度）。"""
    from . import candidates
    try:
        obs = typesafe_decisions.observe_pricing(
            pricing.table, typesafe_decisions.V2_POLICY, final=selection,
            quality=typesafe_decisions.parse_data_quality(report),
            signal=typesafe_decisions.parse_signal_strength(report),
            directions=pricing.directions, modes=modes)
    except Exception as exc:  # noqa: BLE001 — 观察失败只丢观察，不动旧定稿
        log.warning("新版观察记录失败（%s），保留旧定稿", type(exc).__name__)
        return selection
    obs.update({"strategy": "v2_observe", "heat": pricing.heat})
    return _replace(selection, pricing_v2=candidates.pricing_payload(pricing.table, obs))


def finalize_decision(report: str, home: str = "", away: str = "",
                      league: str = "", *, modes: tuple[str, ...] = (),
                      count_explore: bool = True, writer_model: str = "",
                      pricing: PricingBundle | None = None) -> str:
    """生成时定第 8 节选中项（TYPESAFE_DECISION_MODE）：
      off    —— 原样返回，沿用报告模型自己的选择；
      shadow —— 原样返回，后台跑一遍 Jev 选定并记 TYPESAFE_SHADOW 日志；
      active —— 代码筛 eligible 且 edge>0 的候选 → Jev 在其中 + PASS 选定
                → Jev 失败/低置信度退回 edge 最高 → 改写第 8 节并嵌入 decision_final。
    modes：自定义侧重模式（focus.MODES 的 key），active 时透传给 select_decision；
    conservative 不下探索注。off/shadow 行为不变。
    count_explore=False（复盘盲推）：不查也不占当日探索注额度，只看 EXPLORE_MODE。
    writer_model：实际出稿模型名，active 时只写进 decision_final（统计按模型拆开），
    不参与选择；shadow 不用。
    pricing（DECISION_V2_MODE 生效时由调用方构造）：observe 附观察记录；active 改由新版程序池定稿。
    新版正式定价不可用时空仓。复盘盲推不传定价，沿用原路径。"""
    mode = config.TYPESAFE_DECISION_MODE
    if mode == "off" or not (report or "").strip():
        return report
    v2 = config.decision_v2_mode()
    if v2 == "active" and (pricing is not None or count_explore):
        return _finalize_v2(report, home, away, league, pricing, modes=modes,
                            writer_model=writer_model)
    if mode == "shadow":
        _start_typesafe_shadow(
            typesafe_decisions.log_selection_shadow, report, home, away, league,
            name="typesafe-select-shadow")
        return report
    try:
        selection = typesafe_decisions.select_decision(
            report, home, away, league,
            min_confidence=config.TYPESAFE_DECISION_MIN_CONFIDENCE,
            explore_allowed=("conservative" not in modes) and (
                _explore_budget_left() if count_explore else config.EXPLORE_MODE == "on"),
            modes=modes, writer_model=writer_model)
        if (selection is not None and selection.tier == "explore" and count_explore
                and not _reserve_explore()):
            # 最后一个名额被抢走或额度库写入失败：同一份报告、同一组选项按原规则重选
            # （禁止探索、不调 Jev，只在无正 edge 且候选为探索时进入，不再请求模型）
            log.warning("探索注额度原子占用未成功，按原规则改为无探索结果")
            selection = typesafe_decisions.select_decision(
                report, home, away, league,
                min_confidence=config.TYPESAFE_DECISION_MIN_CONFIDENCE,
                explore_allowed=False, use_jev=False,
                modes=modes, writer_model=writer_model)
        # 先确定最终结果，再记日志、附观察、改写正文，保证正文与 decision_final 一致
        typesafe_decisions.log_selection(report, selection)
        if selection is None:
            log.warning("第 8 节候选表无法解析，保留报告模型的选择")
            return report
        if v2 == "observe" and pricing is not None:
            selection = _observe(selection, report, pricing, tuple(modes or ()))
        return typesafe_decisions.apply_selection(report, selection)
    except Exception as exc:
        log.warning("生成时选定失败（%s），保留原报告", type(exc).__name__)
        return report


def _finalize_v2(report: str, home: str, away: str, league: str, pricing: PricingBundle | None, *,
                 modes: tuple[str, ...], writer_model: str) -> str:
    """active：新版程序池定稿，只定稿一次。表格对不上 → 明确 PASS（table_mismatch）。
    探索只记录在 pricing_v2，不占当日额度、不下真实注。"""
    if pricing is None:
        return typesafe_decisions.pricing_failed_pass(report, writer_model)
    try:
        selection = typesafe_decisions.select_v2(
            report, pricing.table, home, away, league, directions=pricing.directions,
            min_confidence=config.TYPESAFE_DECISION_MIN_CONFIDENCE, modes=tuple(modes or ()),
            writer_model=writer_model)
        selection = _replace(selection, pricing_v2={
            **selection.pricing_v2,
            "observation": {**selection.pricing_v2["observation"], "heat": pricing.heat}})
        typesafe_decisions.log_selection(report, selection)
        return typesafe_decisions.apply_selection_v2(report, selection, pricing.table)
    except Exception as exc:
        log.warning("新版定稿失败（%s），本场空仓", type(exc).__name__)
        return typesafe_decisions.pricing_failed_pass(report, writer_model)


FOCUS_MISSING_SECTION_9_NOTE = "\n\n> ⚠️ 模型未输出「### 9. 侧重专题」，本次侧重可能未被回应。"


def _finalize_with_focus(report: str, home: str, away: str, league: str,
                         extra_instruction: str = "", *, count_explore: bool = True,
                         writer_model: str = "", pricing: PricingBundle | None = None) -> str:
    """finalize_decision + 侧重标记：按侧重模式定稿，在「## 赛事：」行后标注本场侧重；
    有侧重但模型漏写第 9 节时在末尾提示。无侧重时与 finalize_decision 完全一致。
    count_explore=False 透传给 finalize_decision（复盘盲推不占探索注额度）；
    writer_model 非空时透传（只写进 decision_final）。"""
    focus_obj = focus.parse(extra_instruction)
    kwargs = {}
    if focus_obj.modes:
        kwargs["modes"] = focus_obj.modes
    if not count_explore:
        kwargs["count_explore"] = False
    if writer_model:
        kwargs["writer_model"] = writer_model
    if pricing is not None:
        kwargs["pricing"] = pricing
    report = finalize_decision(report, home, away, league, **kwargs)
    report = focus.stamp(report, focus_obj)
    if not focus_obj.empty and not focus.has_section_9(report):
        report += FOCUS_MISSING_SECTION_9_NOTE
    return report


def _cst_day() -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")


def _explore_budget_left() -> bool:
    """当日探索注是否还有额度（EXPLORE_DAILY_MAX ≤0 视为不限）。读库失败按无额度处理。"""
    if config.EXPLORE_MODE != "on":
        return False
    if config.EXPLORE_DAILY_MAX <= 0:
        return True
    try:
        from . import db
        conn = db.get_conn()
        try:
            return db.get_explore_used(conn, _cst_day()) < config.EXPLORE_DAILY_MAX
        finally:
            conn.close()
    except Exception as exc:
        log.warning("探索注额度读取失败（%s），本场不下探索注", type(exc).__name__)
        return False


def _reserve_explore() -> bool:
    """正式出具探索注前原子占用一次当日额度（短写事务内检查并 +1）。
    只有写入成功才可出具探索注；名额已满或额度库读写失败都返回 False（绝不放行）。
    EXPLORE_DAILY_MAX ≤0（不限）时照常计数。"""
    try:
        from . import db
        conn = db.get_conn()
        try:
            return db.reserve_explore(conn, _cst_day(), config.EXPLORE_DAILY_MAX)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — 数据库错误不得变成未经批准的探索建议
        log.warning("探索注额度占用失败（%s），本场不下探索注", type(exc).__name__)
        return False

# 请求头清洗迁至 llm_client.clean_header_value；此处保留别名兼容旧引用。
_clean_header_value = llm_client.clean_header_value

_live_rules_cache: str | None = None
_live_rules_mtimes: dict | None = None
_fund_rules_cache: dict[tuple, tuple[str, dict]] = {}

# 规则缓存：key = 文件列表元组 → (拼接文本, {文件: mtime})。
# 带 mtime 是为了让磁盘上改过的规则【下一次分析即生效】，不必重启进程——
# 归档流程会自己写 feedback_*.md，若不校验 mtime，新归档的教训对本进程无效。
_rules_cache: dict[tuple, tuple[str, dict]] = {}


def _mtimes(rels: list[str]) -> dict:
    """取各文件 mtime；缺失文件记 None（与「存在但未改」区分开）。"""
    out = {}
    for rel in rels:
        try:
            out[rel] = os.path.getmtime(rel)
        except OSError:
            out[rel] = None
    return out


def _read_rule_files(rels: list[str]) -> tuple[str, list[str]]:
    """按序读取规则文件 → (拼接文本, 缺失文件列表)。"""
    parts, missing = [], []
    for rel in rels:
        try:
            with open(rel, encoding="utf-8") as f:
                parts.append(f"\n\n===== {rel} =====\n{f.read()}")
        except FileNotFoundError:
            missing.append(rel)
            log.warning("规则文件缺失，跳过: %s", rel)
    return "".join(parts), missing


def _apply_budget(rels: list[str]) -> tuple[list[str], list[str]]:
    """按 RULE_CONTEXT_BUDGET 裁剪 → (保留列表, 被丢弃列表)。

    只丢 RULE_BUDGET_DROP_ORDER 里的主题层文件，核心层永不丢弃；
    丢完仍超限则如实返回（宁可超限也不静默删必需规则）。
    """
    def total(items):
        """按【字符数】统计（非字节）——UTF-8 中文 3 字节/字，
        用 getsize 会把 9 万字的规则算成 18 万，导致每场都误报超预算。"""
        n = 0
        for r in items:
            try:
                with open(r, encoding="utf-8") as f:
                    n += len(f.read())
            except OSError:
                pass
        return n

    keep, dropped = list(rels), []
    if total(keep) <= config.RULE_CONTEXT_BUDGET:
        return keep, dropped
    for cand in config.RULE_BUDGET_DROP_ORDER:
        if cand in keep:
            keep.remove(cand)
            dropped.append(cand)
            if total(keep) <= config.RULE_CONTEXT_BUDGET:
                break
    if total(keep) > config.RULE_CONTEXT_BUDGET:
        log.warning("规则仍超预算 %d > %d，已保留核心层不再丢弃",
                    total(keep), config.RULE_CONTEXT_BUDGET)
    return keep, dropped


def load_rules(league_name: str = "", has_h2h: bool = True,
               has_form: bool = True) -> str:
    """读取并拼接本场需要的规则：核心层 + 命中的主题层。

    league_name/has_h2h/has_form 决定加载哪些 feedback 主题文件
    （见 config.lesson_topic_files）。缓存按「文件列表 + 各文件 mtime」双重校验，
    磁盘改动后下次调用自动重读，无需重启进程。
    """
    rels = list(config.ANALYZE_RULE_FILES) + config.lesson_topic_files(
        league_name, has_h2h, has_form)
    rels, dropped = _apply_budget(rels)
    key = tuple(rels)
    cur = _mtimes(rels)
    hit = _rules_cache.get(key)
    if hit is not None and hit[1] == cur:
        return hit[0]
    text, missing = _read_rule_files(rels)
    _rules_cache[key] = (text, cur)
    log.info("规则已加载 %d 字符｜核心 %d + 主题 %d 个%s%s",
             len(text), len(config.ANALYZE_RULE_FILES),
             len(rels) - len(config.ANALYZE_RULE_FILES),
             f"｜缺失 {len(missing)}" if missing else "",
             f"｜超预算丢弃 {len(dropped)}" if dropped else "")
    return text


def rules_manifest(league_name: str = "", has_h2h: bool = True,
                   has_form: bool = True) -> dict:
    """本次分析实际加载了哪些规则文件、各自内容指纹与总量。

    供报告记录「规则版本」用（审查第 35 项）：仅有报告日期或 git 历史
    无法证明运行进程当时用的就是哪一版——进程可能持有旧缓存、
    磁盘可能已被后续提交改写。故把**实际读到的内容**算指纹存进报告，
    两份同场报告差异才能归因到规则/输入/模型三者之一。
    """
    import hashlib
    rels = list(config.ANALYZE_RULE_FILES) + config.lesson_topic_files(
        league_name, has_h2h, has_form)
    rels, dropped = _apply_budget(rels)
    items, total = [], 0
    for rel in rels:
        try:
            with open(rel, encoding="utf-8") as f:
                body = f.read()
        except OSError:
            items.append({"file": rel, "sha": "MISSING", "chars": 0})
            continue
        total += len(body)
        items.append({
            "file": rel,
            "sha": hashlib.sha256(body.encode("utf-8")).hexdigest()[:8],
            "chars": len(body),
        })
    return {"files": items, "total_chars": total, "dropped": dropped,
            "budget": config.RULE_CONTEXT_BUDGET}


# 规则指纹注释的起始标记。旧格式（首行注释 + 两行可见引用块）也以它开头，
# 故 strip 正则对新旧两种归档都生效。
_MANIFEST_OPEN = "<!-- rules_manifest 规则版本（可追溯性，审查第 35 项）"

# 剥离规则指纹区块，供人可见的出口用（TG 纯文本、Ghost/微信发布正文）。
# 两种形态都吃掉：
#   新：`<!-- rules_manifest … {json} -->` 单个注释
#   旧：`<!-- 规则版本…-->` 后紧跟若干 `> **规则集**/> 内容指纹/> ⚠️ …` 引用行
# 第 8 节的 `<!-- decision_final {json} -->`（生成时选定的机器可读结果）与报告末尾的
# `<!-- fundamental_snapshot {json} -->`（赛前基本面快照引用）同理剥掉。
_MANIFEST_RE = re.compile(
    r"(?m)^[ \t]*<!--[ \t]*(?:rules_manifest|规则版本|decision_final|fundamental_snapshot)"
    r"[\s\S]*?-->[ \t]*$\n?"
    r"(?:^[ \t]*>.*(?:规则集|内容指纹|超预算丢弃|缺失文件).*$\n?)*")


def strip_rules_manifest(text: str) -> str:
    """去掉报告末尾的规则指纹区块（含历史归档里的旧可见格式）。

    归档文件保留该区块作溯源依据；TG 显示与对外发布都要剥掉——
    TG 是纯文本，HTML 注释会原样露出；发布正文不该带内部规则指纹。
    """
    return _MANIFEST_RE.sub("", text).rstrip() + "\n"


def prepare_report_for_display(text: str) -> str:
    """统一清理用户展示正文；原始报告、资格筛选与机器可读决策保持不变。
    TG 显示用它，故不剥影子倾向行（TG 照常显示）。"""
    return report_display.hide_eligibility_column(strip_rules_manifest(text))


def prepare_report_for_publish(text: str) -> str:
    """对外发布（Ghost / 微信）用：在展示清理之外，再去掉只供内部记录的影子倾向行。"""
    return typesafe_decisions.strip_shadow_lean(prepare_report_for_display(text))


def format_rules_manifest(mf: dict) -> str:
    """把 rules_manifest 渲染成报告末尾的可追溯区块。

    整块包进**单个 HTML 注释**：Markdown 渲染器（归档 md 预览、Ghost 的
    markdown→html）会原样保留但不显示，故「机器可见、人不可见」。
    早先版本只有首行是注释、`> **规则集**…` 两行是可见引用块，会露在报告正文末尾。

    注释体内为单行 JSON（键名 ASCII），便于脚本 `json.loads` 直接取用，
    不必再解析中文标签。`-->` 在 JSON 字符串里转义成 `--\\u003e`，
    避免文件名意外提前闭合注释。
    """
    import json
    payload = {
        "schema": "rules_manifest/1",
        "budget": mf["budget"],
        "total_chars": mf["total_chars"],
        "dropped": mf["dropped"],
        "missing": [i["file"] for i in mf["files"] if i["sha"] == "MISSING"],
        "files": [{"file": i["file"], "sha": i["sha"], "chars": i["chars"]}
                  for i in mf["files"]],
    }
    body = json.dumps(payload, ensure_ascii=False,
                      separators=(",", ":")).replace("-->", "--\\u003e")
    return f"{_MANIFEST_OPEN} {body} -->"


def load_live_rules() -> str:
    """读取走地规则文件，独立缓存(不混进赛前 SOP 规则)。带 mtime 校验。"""
    global _live_rules_cache, _live_rules_mtimes
    cur = _mtimes(config.LIVE_RULE_FILES)
    if _live_rules_cache is not None and _live_rules_mtimes == cur:
        return _live_rules_cache
    text, _ = _read_rule_files(config.LIVE_RULE_FILES)
    _live_rules_cache, _live_rules_mtimes = text, cur
    log.info("走地规则已加载，共 %d 字符", len(text))
    return text


def market_hypotheses_block(csv_text: str, league: str) -> str:
    """【市场事实】+【已触发假设】（代码计算，WP-3.2）。任何异常都返回空串，不阻断精算。"""
    try:
        from . import hypotheses, market_facts
        facts = market_facts.build_facts(market_facts.rows_from_csv(csv_text), league)
        if not facts.lines:
            return ""
        return (market_facts.format_facts(facts) + "\n\n"
                + hypotheses.format_triggers(hypotheses.evaluate(facts)) + "\n\n")
    except Exception as exc:
        log.warning("市场事实/假设计算失败（%s），本场不注入", type(exc).__name__)
        return ""


def candidates_block(csv_text: str, league: str, home: str, away: str) -> str:
    """【代码候选表】（WP-3.3）。异常或数据不足时返回空串，LLM 按 SOP 自行算。"""
    from . import candidates
    return candidates.candidates_block(csv_text, league, home, away)


def fund_has(fundamentals: str | None) -> tuple[bool, bool]:
    """(has_h2h, has_form)：决定是否加载 H2H / 近况主题文件。

    优先读 fundamentals.build_fundamentals 写入的结构化标志行（【基本面数据块】…）；
    近况只有一侧可用时完整度为「无」，但仍按整行锚定的【近况可用侧】标志加载近况规则。
    旧文本或手动粘贴没有标志行时，退回关键词判据——但先剔除固定提示语，
    否则「交锋」「近 10 场」等词恒出现在提示语里，判据永远为真（F5）。"""
    from . import fundamentals as fundamentals_mod
    text = fundamentals or ""
    flags = fundamentals_mod.parse_flags(text)
    if flags is not None:
        has_form = (flags.get("has_form", True)
                    or fundamentals_mod.form_side(text) is not None)
        return flags.get("has_h2h", True), has_form
    body = fundamentals_mod.strip_fixed_hints(text)
    has_h2h = any(k in body for k in ("交锋", "H2H", "h2h"))
    has_form = any(k in body for k in ("近10场", "近 10 场", "近况", "战绩"))
    return has_h2h, has_form


# ─── 基本面扣分锁定（数据质量行由程序回写，不让模型猜）────────────────────────
_NON_FUND_RE = re.compile(
    r"(?m)^[ \t]*[-*]?[ \t]*(?:\*\*)?非基本面扣分合计(?:\*\*)?[ \t]*[：:]"
    r"(.*)$")
_QUALITY_LINE_RE = re.compile(
    r"(?m)^([ \t]*[-*]?[ \t]*(?:\*\*)?数据质量(?:\*\*)?[ \t]*[：:]).*$")
QUALITY_UNVERIFIED = "⚠️ 质量分未核实"


def fund_quality_context(fundamentals: str | None) -> dict | None:
    """只在程序生成了五项标志时锁定基本面扣分：返回缺块与扣分；手动粘贴、
    无标志旧文本、盲推（空基本面）返回 None，沿用原路径。"""
    from . import fundamentals as fundamentals_mod
    flags = fundamentals_mod.parse_flags(fundamentals or "")
    if flags is None:
        return None
    return {"missing": flags["missing"],
            "penalty": fundamentals_mod.fund_penalty(flags["missing"])}


def fund_quality_instruction(fundamentals: str | None) -> str:
    """放在 user 末尾的质量分说明（不进 system，保持 system 可缓存）。"""
    ctx = fund_quality_context(fundamentals)
    if ctx is None:
        return ""
    missing = "、".join(ctx["missing"]) or "无"
    return (
        "\n### 数据质量（基本面部分已由代码核定）\n"
        f"基本面缺块：{missing}，扣 {ctx['penalty']} 分（每块 3 分，上限 15）。"
        "以代码为准，不要重算，也不要把首发、终指、历史报价当作缺块。\n"
        "第 7 节在「数据质量」行之前固定写一行：`- **非基本面扣分合计**：N`，"
        "N 为整数，只含已错过节点、临场附加、时效、报价不同步、临场④变盘五项之和。"
        "「数据质量」行照常写，程序会按 100 − N − 基本面扣分 回写最终分数。\n")


def apply_fund_quality(report: str, fundamentals: str | None) -> tuple[str, str | None]:
    """按「100 − 非基本面扣分 − 基本面缺块扣分」回写第 7 节的数据质量行，返回 (报告, 问题)。

    只在第 7 节内按固定标签找唯一一行，不搜整份报告的数字；重复执行结果不变。
    非基本面扣分行缺失或冲突时不默认为 0：保留原质量行并加一行警示，问题交给调用方。"""
    ctx = fund_quality_context(fundamentals)
    if ctx is None or not report:
        return report, None
    section = typesafe_decisions.extract_conclusion_section(report)
    if not section:
        return report, "缺第 7 节，质量分未核实"
    start = report.find(section)
    quality = list(_QUALITY_LINE_RE.finditer(section))
    deductions = _NON_FUND_RE.findall(section)
    amount = (re.fullmatch(r"(\d{1,3})\s*分?(?:[（(][^）)]*[）)])?",
                           deductions[0].replace("**", "").strip())
              if len(deductions) == 1 else None)
    issue = None
    if len(quality) != 1:
        issue = "第 7 节「数据质量」行缺失或重复"
    elif not amount or int(amount[1]) > 100:
        issue = "第 7 节「非基本面扣分合计」行缺失、重复或不是 0～100 的整数"
    if issue:
        log.warning("基本面质量分未核实：%s", issue)
        warn = f"- {QUALITY_UNVERIFIED}：{issue}；保留原质量行，未按程序扣分核定"
        if warn in section:
            return report, issue
        anchor = quality[0].end() if len(quality) == 1 else len(section)
        section2 = section[:anchor] + "\n" + warn + section[anchor:]
        return report[:start] + section2 + report[start + len(section):], issue
    non_fund = int(amount[1])
    score = max(0, 100 - non_fund - ctx["penalty"])
    line = quality[0]
    new_line = (f"- **数据质量**： {score} / 100（扣分构成：非基本面 {non_fund}；"
                f"基本面缺块 {len(ctx['missing'])} 块，扣 {ctx['penalty']}；程序核定）")
    section2 = section[:line.start()] + new_line + section[line.end():]
    return report[:start] + section2 + report[start + len(section):], None


def load_fund_rules(league_name: str = "", has_h2h: bool = True,
                    has_form: bool = True) -> str:
    """读取基本面分析专用规则（国家队/赛事情境/大小球 + 命中的基本面层主题）。

    基本面预处理属**证据四层的基本面层**，故除方法论外还须加载基本面层主题规则
    （碾压级五要素、极端动力差异、近况质量分级、H2H 读法）——否则它手上没有
    方向覆盖条件的判据。不含全套 SOP 精算规则。缓存按文件列表 + mtime 双重校验。
    """
    rels = list(config.FUND_ANALYZE_RULE_FILES) + config.fund_topic_files(
        league_name, has_h2h, has_form)
    key = tuple(rels)
    cur = _mtimes(rels)
    hit = _fund_rules_cache.get(key)
    if hit is not None and hit[1] == cur:
        return hit[0]
    text, missing = _read_rule_files(rels)
    _fund_rules_cache[key] = (text, cur)
    log.info("基本面规则已加载 %d 字符｜方法论 %d + B层主题 %d 个%s",
             len(text), len(config.FUND_ANALYZE_RULE_FILES),
             len(rels) - len(config.FUND_ANALYZE_RULE_FILES),
             f"｜缺失 {len(missing)}" if missing else "")
    return text


def available() -> bool:
    return llm_client.available()


def _call_llm(system: str, user: str, effort: str = "",
              tier: str = "heavy", timeout: int = 0, max_tokens: int = 0,
              visitor: bool = False, input_metrics: dict | None = None) -> str:
    """薄委托 llm_client.chat（端点池 + 故障转移 + 熔断）。
    effort 非空附带 reasoning_effort；tier 决定用哪档运行时选定模型（heavy/balanced/light）；
    visitor=True 用该档访客那份模型（访客触发的任务）；
    timeout/max_tokens 非默认时覆盖 config（走地/基本面/SEO 各传自己的短超时）。
    失败返回错误说明串（不抛异常），前缀沿用旧格式（见 _LLM_ERR_PREFIXES）。
    """
    return llm_client.chat(system, user, effort=effort, tier=tier,
                           timeout=timeout, max_tokens=max_tokens, visitor=visitor,
                           input_metrics=input_metrics)


def _stream_llm(system: str, user: str, effort: str = "",
                tier: str = "heavy", max_tokens: int = 0, visitor: bool = False,
                input_metrics: dict | None = None, *, purpose: str = "",
                task_id: str = "", cancel=None, queue_hint: dict | None = None):
    """薄委托 llm_client.stream_chat。yield 事件契约：
    ('warning', 输入规模预警) / ('delta', 累积全文) / ('done', 全文) / ('error', 错误串)。
    tier 决定用哪档运行时选定模型（主 SOP=heavy、基本面=balanced）；
    visitor=True 用该档访客那份模型。
    流式超时用 DB 的 stream_first_byte_timeout + stream_idle_timeout；
    仅在首字节前跨端点故障转移（见 llm_client.stream_chat）。
    purpose / task_id / cancel / queue_hint 原样透传（purpose 默认空 = 不启用固定缓存键）。
    """
    kwargs = {}
    if purpose:
        kwargs["purpose"] = purpose
    if task_id:
        kwargs["task_id"] = task_id
    if cancel is not None:
        kwargs["cancel"] = cancel
    if queue_hint is not None:
        kwargs["queue_hint"] = queue_hint
    yield from llm_client.stream_chat(system, user, effort=effort, tier=tier,
                                      max_tokens=max_tokens, visitor=visitor,
                                      input_metrics=input_metrics, **kwargs)


SHADOW_LEAN_INSTRUCTION = (
    "第 7 节另写一行「影子倾向」：无论各判定是否为无倾向，都必须在代码候选表的让球主线两侧"
    "（表下注明的两个 ID）中选一个，并给 50~100 的置信度（50 = 看不出差别，是最常见的正常答案）；"
    "这一行只作记录，不改变任何判定、p_最终 与注额，也不得因为写了它而把判定从「无倾向」改成选边。"
)


def shadow_lean_instruction() -> str:
    """影子倾向提示句（docs/置信度影子倾向计划.md 5a）。只按 SHADOW_LEAN_MODE 开关，
    不随本场情况变化——带/不带侧重的 system 必须逐字相同（输入缓存依赖这一点）。"""
    return SHADOW_LEAN_INSTRUCTION if config.SHADOW_LEAN_MODE == "on" else ""


V2_PRICING_RULE = (
    "第 8 节候选表的 p_最终 与 edge 已由程序计算（市场基线与独立基本面模型按固定权重只融合一次），"
    "照抄，不得另行平移或重算；不得自增候选行；未经验证不得提升信号强度。")


def _analyze_prompts(csv_text: str, fundamentals: str,
                     home: str, away: str, league: str,
                     extra_instruction: str = "",
                     input_metrics: dict | None = None,
                     pricing: PricingBundle | None = None) -> tuple[str, str]:
    """构造精算的 (system, user) prompt，供阻塞版与流式版共用。

    extra_instruction: 用户自定义侧重（focus.encode 编码的模式 + 自由文字）。
    为空时 system/user 与不带侧重的预设精算逐字相同；非空时只在 user 最末尾
    追加代码计算段（大小球/波胆）与「本场侧重任务」段，要求在第 9 节回应。
    """
    focus_obj = focus.parse(extra_instruction)
    # 主题防错规则按本场条件加载：联赛决定是否要中超专项，基本面文本里
    # 有无 H2H/近况决定是否要那两个主题（判据保守——拿不准就加载）。
    fund = fundamentals or ""
    has_h2h, has_form = fund_has(fund)
    rules = load_rules(
        league_name=league, has_h2h=has_h2h, has_form=has_form)
    system = (
        rules
        + "\n\n===== 任务 =====\n"
        "你是拥有20年经验的庄家操盘手和数据精算师。严格按上述 SOP 文档的"
        "步骤 1~8 执行分析（含步骤 7.5 投注决策），按文档「输出格式」章节的结构"
        "输出完整精算报告——**必须包含 `### 8. 投注决策` 段**，串关裁判依赖该段。"
        "\n\n【证据四层】默认无倾向，市场价格就是基准。方向只来自两处："
        "① 假设登记表中状态为「已验证」的假设；② 基本面明文覆盖条件"
        "（碾压级五要素 ≥3 项 / 极端动力差异 ≥3 项）。凯利、返还率是报价的变换，"
        "属市场层事实，不改方向；「假设」「观察中」只在第 4 节记录命中。"
        "**没有已验证假设、也没有基本面明文覆盖时，第 7 节各判定写『无倾向』**，"
        "不得为了给出结论而选边。过渡期第 8 节 p_最终 = p_市场，不做校准平移。"
        "报告第 7 节须先写「四层判断」行，并写出「信号强度」「数据质量」两行。"
        + shadow_lean_instruction()
        + "盘口数据为 CSV，基本面为【原始数据】文本（含代码算好的【事实表】、两队近10场、"
        "历史交锋、未来赛程、积分榜、赛季统计、伤停，来自 API-Football，均截至开球前）。"
        "**统计数字（胜平负、进失球、主客场分拆、休息天数、积分差）直接引用【事实表】，"
        "不要自己数逐场列表**。你需先按 SOP 步骤1的读法分析这份基本面——判赛事情境"
        "（阶段/赛制/赛程密度）、近况按对手质量分级、实力锚（无终指用排名/洲际强弱）、"
        "H2H 读法、攻防——并逐项核对基本面方向覆盖条件。"
        "若提供了【市场事实】与【已触发假设】段落（代码计算），步骤 2~5 的事实与第 4 节"
        "假设表以其为准，你只负责解释与写报告，不自行增删触发的假设。"
        "不要编造数据，缺失部分明确标注「无数据」（计入数据质量的基本面缺块扣分）。"
    )
    # 侧重不进 system：带/不带侧重的 system 完全相同，可命中同一份输入缓存；
    # 侧重任务段放在 user 最末尾（见 focus_task_block），避免被十几万字规则和数据淹没。
    st = goals_model.states_from_csv(csv_text)
    cands = candidates_block(csv_text, league, home, away)
    if pricing is not None and config.decision_v2_mode() == "active":
        # 出稿与审计用同一份新版定价：进球段直接取候选表的 λ，候选表换成程序表
        from . import candidates
        system = system.replace("过渡期第 8 节 p_最终 = p_市场，不做校准平移。", V2_PRICING_RULE)
        st = pricing.table.goals_state or st
        cands = candidates.format_table_v2(pricing.table) + "\n\n"
    user = (
        f"## 比赛：{home} vs {away}\n## 联赛：{league}\n\n"
        f"### 盘口快照（CSV）\n{csv_text}\n\n"
        f"{goals_model.format_states_block(st)}\n"
        f"{market_hypotheses_block(csv_text, league)}"
        f"{cands}"
        f"### 基本面\n{fundamentals}\n"
        f"{fund_quality_instruction(fundamentals)}"
    )
    if not focus_obj.empty:
        if "ou" in focus_obj.modes:
            user += "\n" + goals_model.format_total_goals_block(st)
        if "score" in focus_obj.modes:
            user += "\n" + goals_model.format_score_block(
                st, config.FOCUS_SCORE_TOP_N, config.FOCUS_SCORE_VALUE_MARGIN)
        user += "\n" + focus_task_block(focus_obj)
    if input_metrics is not None:
        input_metrics.update({
            "rule_chars": len(rules),
            "csv_chars": len(csv_text or ""),
            "fundamentals_chars": len(fund),
        })
    return system, user


# 第 9 节各模式的专题模板行（docs/自定义侧重优化计划.md 3.3）
_FOCUS_SECTION_LINES = {
    "ou": (
        "- **大小球专题**：主线与相邻线的去抽水概率与初→终变化；照抄「总进球分布」的数字；\n"
        "  两队近况的进失球（引用事实表）；第 8 节各大小球候选的 edge 排序；"
        "结论 [大 / 小 / 无倾向] 及理由"
    ),
    "score": (
        "- **波胆专题**：照抄「比分概率表」；给出 2~3 个首选比分及理由"
        "（须与大小球、胜平负判定不矛盾）；\n"
        "  固定写「波胆无市场报价，以下为模型公平赔率；BCG 报价 ≥ 表中下限才有价值」"
    ),
    "aggressive": "- **口径**：激进——凯利分数 ×2（上限 1/2），方向与候选不变",
    "conservative": "- **口径**：保守——凯利分数减半，不下探索注",
}


def focus_task_block(focus_obj: "focus.Focus") -> str:
    """「本场侧重任务」段：放在输入最末尾，要求在第 8 节之后新增第 9 节回应侧重。
    空侧重返回 ""。multi_analyzer 的合并提示词也复用本段。"""
    if focus_obj.empty:
        return ""
    lines = [
        "===== 本场侧重任务（最后阅读，必须执行）=====",
        f"本场用户选择的侧重：{focus.label(focus_obj)}",
        "",
        "【权限】侧重不改变证据四层：方向仍只来自「已验证」假设或基本面明文覆盖；",
        "p_最终、候选表数字、选中项与注额由规则和代码决定，"
        "不要为了迎合侧重而改动第 1~8 节的数字。",
    ]
    if "score" in focus_obj.modes:
        lines.append("波胆无市场报价，不进第 8 节候选表、不算 edge。")
    if focus_obj.text:
        lines += [
            "",
            "【用户补充文字的处理】",
            f"用户原文：{focus_obj.text}",
            "· 其中的事实陈述（伤停、首发、天气、战意、消息）记为「用户提供·未核实」，归入基本面层，",
            "  可以参与基本面覆盖条件的判断；凡结论用到它，第 7 节四层判断行、关键依据和第 9 节"
            "都要写明「用户提供·未核实」。",
            "  若方向依赖该信息成立，第 7 节风险提示写「方向依赖未核实信息」。",
            "· 其中的关注点要求（深挖某节点、某玩法）在第 9 节展开。",
            "· 其中的情景假设（如果…怎么办）在第 9 节分情景作答，不改当前结论。",
        ]
    lines += [
        "",
        "【输出】在 `### 8. 投注决策` 之后、归档路径行之前，新增一节：",
        "### 9. 侧重专题",
        "- **侧重复述**：{一句话}",
    ]
    for key in focus_obj.modes:
        if key in _FOCUS_SECTION_LINES:
            lines.append(_FOCUS_SECTION_LINES[key])
    if focus_obj.conflict:
        lines.append("- **口径**：激进与保守同时出现，按常规口径")
    if focus_obj.text:
        lines.append("- **补充信息与关注点**：[逐条回应；用户提供的事实标「用户提供·未核实」"
                     "并说明是否触发基本面覆盖]")
    lines.append("- **对第 7、8 节的影响**：[逐条写改了什么；按四层规则不能改的写明原因]")
    return "\n".join(lines) + "\n"


def analyze(csv_text: str, fundamentals: str,
            home: str, away: str, league: str,
            extra_instruction: str = "", effort: str = "",
            visitor: bool = False, *, count_explore: bool = True,
            pricing_input=None) -> str:
    """调 LLM 跑精算 SOP，返回报告文本；失败返回错误说明串。visitor 透传角色。
    pricing_input：DECISION_V2_MODE 生效时由调用方给出（off 模式不传）。"""
    if not available():
        return "未配置 LLM_ROUTE_ENDPOINTS，无法分析。请在 .env 配置。"
    pricing = _pricing_for_call(csv_text, league, home, away, pricing_input)
    input_metrics: dict[str, int | str] = {}
    system, user = _analyze_prompts(
        csv_text, fundamentals, home, away, league, extra_instruction,
        input_metrics, **({"pricing": pricing} if pricing is not None else {}))
    report = _call_llm(system, user, effort, tier="heavy", visitor=visitor,
                       input_metrics=input_metrics)
    if report and not report.startswith(_LLM_ERR_PREFIXES):
        report, _ = apply_fund_quality(report, fundamentals)   # 定稿前锁定质量分
        report = _finalize_with_focus(report, home, away, league,
                                      extra_instruction, count_explore=count_explore,
                                      writer_model=str(input_metrics.get("actual_model", "")),
                                      **({"pricing": pricing} if pricing is not None else {}))
        has_h2h, has_form = fund_has(fundamentals)
        mf = rules_manifest(
            league_name=league, has_h2h=has_h2h, has_form=has_form)
        report += "\n\n" + format_rules_manifest(mf)
    return report


def live_brief(live_lines: str, deltas: list[str], home: str, away: str,
               elapsed, score: str) -> str:
    """走地实时研判(非流式，要快)。喂走地规则库 + 当前主盘口走势 + 异动 + 比分分钟，
    让 LLM 给一段简短研判(看大/看小/看反超/封盘观望)。失败返回错误串。
    走地不分 7 段(那是赛前)，只要一段结论。"""
    if not available():
        return ""   # 未配置 LLM 时静默(推送仍会带盘口快报)
    system = (
        load_live_rules()
        + "\n\n===== 任务(走地实时研判) =====\n"
        "你是拥有20年经验的走地操盘手。下面是一场【进行中】比赛的实时滚球盘口与"
        "刚检测到的异动。请严格依据上述走地规则，给出一段【简短】研判(3~5句话即可，"
        "不要分段、不要套赛前7步格式)：当前盘口在暗示什么(看大/看小/看反超/看封盘观望)、"
        "异动的操盘含义、以及接下来值得关注的方向。数据缺失不要编造。"
    )
    user = (
        f"## 比赛：{home} vs {away}\n"
        f"## 当前：第 {elapsed} 分钟，比分 {score}\n\n"
        f"### 检测到的异动\n" + "\n".join(f"- {d}" for d in deltas) + "\n\n"
        f"### 当前走地主盘口\n{live_lines}\n"
    )
    return _call_llm(system, user,
                     effort=config.LLM_LIVE_EFFORT,
                     tier="light",
                     timeout=config.LLM_LIVE_TIMEOUT,
                     max_tokens=config.LLM_LIVE_MAX_TOKENS)


# _call_llm 失败时返回的错误串前缀（见 _call_llm 各分支），据此判定基本面预处理失败
_LLM_ERR_PREFIXES = (
    "LLM 请求失败", "LLM 超时", "LLM 网络错误",
    "LLM 返回无 choices", "LLM 返回空内容", "LLM 输出 token 耗尽", "LLM_API_KEY",
)


def _fund_prompts(raw_funds: str, home: str, away: str,
                  league: str) -> tuple[str, str]:
    """构造基本面预处理的 (system, user) prompt，供阻塞版与流式版共用。"""
    has_h2h, has_form = fund_has(raw_funds)
    system = (
        load_fund_rules(
            league_name=league, has_h2h=has_h2h, has_form=has_form)
        + "\n\n===== 任务（基本面分析） =====\n"
        "你是足球赛事基本面分析师。下面是某场比赛的原始基本面数据"
        "（事实表、两队近 10 场、历史交锋、未来赛程、积分榜、赛季统计、伤停，来自 API-Football，"
        "均截至开球前）。**统计数字直接引用【事实表】，不要自己数逐场列表**。"
        "请严格依据上述方法论规则，把原始数据分析成一份结构化【基本面研判】，"
        "供操盘手后续盘口精算参考：\n"
        "1. 先判赛事情境：赛事阶段（小组赛/淘汰赛/联赛轮次）、赛制（单/双循环）、"
        "俱乐部赛程情境（恢复天数/下场对手/多线/留力）；国家队赛事则先分赛制"
        "（赛会制中立场 vs 主客场制有地利）。\n"
        "2. 再逐项研判：近况按赛事性质分层加权、实力锚（无终指时用排名/洲际强弱）、"
        "H2H 权重、出线形势与战意、两队攻防与大小球倾向。\n"
        "3. 产出研判结论（不是复述数据），指出对盘口的参考意义与风险点。\n"
        "数据缺失的部分明确标注「无数据」，不要编造。控制在合理篇幅内。\n"
        "\n【本步骤的定位：证据四层的基本面层】\n"
        "你的产出是**基本面事实与相对市场的偏离（偏主 / 偏客 / 无）**，供后续精算参考。\n"
        "· **不要下最终方向结论**（不写「所以本场推荐客胜/上盘」）。\n"
        "· 逐项核对**方向覆盖条件**：碾压级五要素（≥3 项）、极端动力差异（≥3 项），"
        "写明每项满足/不满足/无数据（无数据不算满足）——只有达到明文要件时，"
        "基本面层才可提出方向；否则只记录事实与偏离。\n"
        "· 不使用权重百分比，不给置信度加减分。基本面与盘口矛盾时如实标注，不互相改写。\n"
        "输出用纯文字，不要使用 Markdown 符号（不要出现 #、*、**、>、--- 等），"
        "分点可用「1. 2. 3.」或「·」，标题直接用文字，方便在纯文本聊天窗展示。"
    )
    user = (
        f"## 比赛：{home} vs {away}\n## 联赛：{league}\n\n"
        f"### 原始基本面数据\n{raw_funds}\n"
    )
    return system, user


def analyze_fundamentals(raw_funds: str, home: str, away: str,
                         league: str, visitor: bool = False) -> tuple[str, bool]:
    """两阶段预处理：用平衡档模型把原始基本面数据分析成一份「基本面研判」。

    返回 (文本, ok)：
      ok=True  → 文本为平衡档产出的研判，供主 SOP 精算用；
      ok=False → 文本回退为原始 raw_funds（未配置/失败/超时/空），调用方据此标注。
    visitor: 访客触发时用平衡档访客那份模型。
    失败绝不抛异常、不阻断精算（沿用 _call_llm 的错误串返回约定）。
    """
    if not available():
        return raw_funds, False
    system, user = _fund_prompts(raw_funds, home, away, league)
    out = _call_llm(system, user,
                    effort=config.FUND_ANALYZE_EFFORT,
                    tier="balanced", visitor=visitor,
                    timeout=config.FUND_ANALYZE_TIMEOUT,
                    max_tokens=config.FUND_ANALYZE_MAX_TOKENS)
    if not out or out.startswith(_LLM_ERR_PREFIXES):
        log.warning("基本面预处理失败，回退原始数据: %s", out[:120])
        return raw_funds, False
    return out, True


def analyze_fundamentals_stream(raw_funds: str, home: str, away: str,
                                league: str, visitor: bool = False):
    """基本面预处理（流式版）。yield 事件供 bot 高频检查中断（停止按钮低延迟）：
      ('progress',)      —— 每收到一块数据，供消费方检查 cancel
      ('done', 研判全文)  —— 平衡档成功产出
      ('error', 错误串)   —— 失败（调用方据此回退展示原始数据）
    走平衡档 + FUND_ANALYZE_MAX_TOKENS 预算流式跑，故每块间隔即可被停止。
    visitor: 访客触发时用平衡档访客那份模型。
    """
    if not available():
        yield ("error", "未配置 LLM_ROUTE_ENDPOINTS")
        return
    system, user = _fund_prompts(raw_funds, home, away, league)
    for kind, payload in llm_client.stream_chat(
            system, user,
            effort=config.FUND_ANALYZE_EFFORT,
            tier="balanced", visitor=visitor,
            max_tokens=config.FUND_ANALYZE_MAX_TOKENS):
        if kind == "delta":
            yield ("progress",)
        elif kind == "done":
            yield ("done", payload)
        elif kind == "error":
            yield ("error", payload)


def distill_lesson(review_report: str, home: str, away: str,
                   league: str) -> tuple[str, bool]:
    """把一份【对照复盘报告】蒸馏成一张「实战教训卡」，对齐 rules/实战教训/case_*.md
    的结构，供归入教训规则库。返回 (markdown文本, ok)。

    只喂已成文的复盘报告（不重拉数据）。失败/未配置/空 → (错误说明或提示, False)，
    调用方据此不落盘。用轻量模型 + 中等超时（这是复盘后的可选增值，不该拖慢）。
    """
    if not available():
        return "未配置 LLM_ROUTE_ENDPOINTS", False
    if not review_report.strip():
        return "复盘报告为空", False
    system = (
        "你是足球赔率复盘教练。用户给你一份【赛后对照复盘报告】，请把其中可复用的"
        "操盘教训提炼成一张精炼的「实战教训卡」（Markdown），供沉淀进教训规则库。"
        "严格按以下结构输出，不要多余前后缀、不要代码块围栏：\n\n"
        "# 案例（数据存档）：[主队] [比分] [客队]（[日期] [联赛][轮次如有]）\n\n"
        "## 结果\n"
        "- **预测**：[盲推的亚盘/胜平负/比分/信号强度与数据质量（旧报告为置信度），命中或偏差；"
        "「无倾向」如实记为无倾向]\n"
        "- **实际**：[真实比分与结算]\n"
        "- **正确结论**：[事后看应得的判断]\n\n"
        "## 关键信号\n"
        "[3~6 条最能解释对/错的盘口/凯利/水位/欧赔/基本面信号，用短句或小表格]\n\n"
        "## 教训与规则\n"
        "[本场命中了哪些假设（引用 H- 编号）、结果是否符合其预测；根因是什么；"
        "可沉淀的新假设（触发条件 + 预测，不写成定方向规则、不写置信度加减分）。"
        "若复盘判断正确，记录命中的假设及其结果]\n\n"
        "硬规则：① 只依据给定复盘报告，不编造数据、不新增未提及的结论；"
        "② 中文；③ 简洁——整张卡控制在 400 字内，突出可复用规律而非复述全文；"
        "④ 若报告显示预测正确，如实写成「正确案例」，不要硬凑错误。"
    )
    user = (
        f"## 比赛：{home} vs {away}（{league}）\n\n"
        f"### 对照复盘报告\n{review_report}\n"
    )
    out = _call_llm(system, user,
                    effort=config.FUND_ANALYZE_EFFORT,
                    tier="balanced",
                    timeout=config.FUND_ANALYZE_TIMEOUT,
                    max_tokens=config.FUND_ANALYZE_MAX_TOKENS)
    if not out or out.startswith(_LLM_ERR_PREFIXES):
        log.warning("实战教训蒸馏失败: %s", (out or "")[:120])
        return (out or "LLM 无返回"), False
    return out.strip(), True


# ─── 实战教训「三写一改」归档：路由判断 + 结构化方案生成（重档模型）────────────
# 这两步是重逻辑活（判归入哪个主题、写规则节、联动多处），一律走 .env 的重档
# 运行时模型（high），不用 distill_lesson 的轻档模型。落盘由 lesson_archive
# 做确定性文件编辑，编号/插入位置由代码算，LLM 只产文本内容与路由建议。

_LESSONS_DIR = os.path.join("rules", "实战教训")
_lesson_route_cache: str | None = None
_lesson_route_mtimes: dict | None = None


def load_lesson_route_context() -> str:
    """读『主题路由表』(reference_case_lessons.md) + 各 feedback_*.md 顶部触发条件，
    拼成一段供 route_lesson 判归属的上下文。模块级缓存（规则库不常变）。"""
    global _lesson_route_cache, _lesson_route_mtimes
    try:
        cur = {n: os.path.getmtime(os.path.join(_LESSONS_DIR, n))
               for n in sorted(os.listdir(_LESSONS_DIR))
               if n.endswith(".md")}
    except OSError:
        cur = {}
    if _lesson_route_cache is not None and _lesson_route_mtimes == cur:
        return _lesson_route_cache
    _lesson_route_mtimes = cur
    import re
    parts = []
    overview = os.path.join(_LESSONS_DIR, "reference_case_lessons.md")
    try:
        with open(overview, encoding="utf-8") as f:
            txt = f.read()
        # 只取「主题路由表」段（到「## 通用防错清单」前），避免整篇塞进 prompt
        m = re.search(r"## 主题路由表.*?(?=\n## )", txt, re.S)
        if m:
            parts.append("===== 主题路由表 =====\n" + m.group(0).strip())
    except OSError:
        pass
    # 各主题文件顶部触发条件（frontmatter 后第一段 > 触发条件…）
    try:
        for name in sorted(os.listdir(_LESSONS_DIR)):
            if not (name.startswith("feedback_") and name.endswith(".md")):
                continue
            slug = name[len("feedback_"):-len(".md")]
            try:
                with open(os.path.join(_LESSONS_DIR, name), encoding="utf-8") as f:
                    body = f.read()
            except OSError:
                continue
            trig = re.search(r"> \*\*触发条件\*\*：.*?(?=\n\n|\n## )", body, re.S)
            head = trig.group(0).strip() if trig else ""
            parts.append(f"----- slug={slug} ({name}) -----\n{head}")
    except OSError:
        pass
    _lesson_route_cache = "\n\n".join(parts)
    return _lesson_route_cache


def _route_lesson_llm(review_report: str, home: str, away: str,
                 league: str) -> tuple[dict | None, str | None]:
    """判定新复盘教训应归入哪个 feedback_*.md 主题。使用重档模型。

    返回 (dict, None) 成功 / (None, 原因) 失败——调用方据此降级为仅存数据卡。
    dict: {recommended: slug, candidates: [slug...], reason: str,
           need_new_topic: bool, new_topic_slug: str|None}
    """
    import json
    import re as _re
    if not available():
        return None, "未配置 LLM_ROUTE_ENDPOINTS"
    if not review_report.strip():
        return None, "复盘报告为空"
    ctx = load_lesson_route_context()
    system = (
        "你是足球赔率教训库的归档路由器。下面给你【现有主题路由表 + 各主题触发条件】"
        "和一份【赛后复盘报告】。判断这条新教训最该归入哪个现有主题文件（slug），"
        "并给出 1~3 个候选（按贴合度排序）。只有当核心教训确实不属于任何现有主题时，"
        "才置 need_new_topic=true 并起一个新 slug（小写+下划线，如 corner_flow）。\n"
        "只输出一个 JSON 对象，不要 markdown 代码块、不要多余文字。字段：\n"
        '  "recommended": 最贴合的现有主题 slug（need_new_topic=true 时置空串）；\n'
        '  "candidates": slug 数组（1~3 个，recommended 排第一）；\n'
        '  "reason": 一句话中文理由（≤60字）；\n'
        '  "need_new_topic": 布尔；\n'
        '  "new_topic_slug": 需新建时的 slug，否则 null。\n'
        "硬规则：① slug 必须来自给定列表（除非 need_new_topic）；"
        "② 优先归入现有主题，新建是例外；③ 只依据给定内容判断。"
    )
    user = (
        f"## 比赛：{home} vs {away}（{league}）\n\n"
        f"### 现有主题（路由表 + 触发条件）\n{ctx}\n\n"
        f"### 赛后复盘报告\n{review_report}\n"
    )
    raw = _call_llm(system, user,
                    effort=config.LLM_EFFORT_DEFAULT,
                    tier="heavy",
                    timeout=config.LLM_TIMEOUT,
                    max_tokens=4000)
    m = _re.search(r"\{.*\}", raw or "", _re.S)
    if not m:
        log.warning("教训路由未返回 JSON：%s", (raw or "")[:120])
        return None, (raw or "LLM 无返回")[:200]
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None, "LLM 返回非合法 JSON"
    cands = [str(s).strip() for s in (d.get("candidates") or []) if str(s).strip()]
    rec = str(d.get("recommended", "")).strip()
    need_new = bool(d.get("need_new_topic"))
    if not cands and rec:
        cands = [rec]
    if not rec and cands:
        rec = cands[0]
    if not rec and not need_new:
        return None, "LLM 未给出推荐主题"
    return {
        "recommended": rec,
        "candidates": cands,
        "reason": str(d.get("reason", "")).strip()[:80],
        "need_new_topic": need_new,
        "new_topic_slug": (str(d.get("new_topic_slug")).strip()
                           if d.get("new_topic_slug") else None),
    }, None


def route_lesson(review_report: str, home: str, away: str,
                 league: str) -> tuple[dict | None, str | None]:
    """保留原公开路由接口；Jev 仅在独立模式启用时参与。"""
    mode = config.TYPESAFE_LESSON_MODE
    if mode == "active":
        judgment = typesafe_decisions.route_lesson_topic(
            review_report,
            typesafe_decisions.load_lesson_topics(),
            home,
            away,
            league,
        )
        threshold = config.TYPESAFE_LESSON_MIN_CONFIDENCE
        if (judgment is not None and threshold is not None
                and not judgment.need_new_topic
                and judgment.recommended
                and judgment.confidence >= threshold):
            return {
                "recommended": judgment.recommended,
                "candidates": list(judgment.candidates),
                "reason": "TypeSafe 高置信度候选，管理员最终确认",
                "need_new_topic": False,
                "new_topic_slug": None,
            }, None
        # New-topic and uncertain judgments stay on the established LLM route.
        return _route_lesson_llm(review_report, home, away, league)

    baseline = _route_lesson_llm(review_report, home, away, league)
    if mode == "shadow":
        _start_typesafe_shadow(
            typesafe_decisions.log_lesson_shadow,
            review_report,
            baseline[0],
            name="typesafe-lesson-shadow",
        )
    return baseline


def compose_archive_plan(review_report: str, meta: dict, topic_slug: str,
                         topic_file_text: str, *, section_letter: str,
                         is_new_topic: bool = False
                         ) -> tuple[dict | None, str | None]:
    """产出「三写一改」的结构化文本方案。使用重档模型。

    编号（案例#、case_NN、字母节）由 lesson_archive 计算后回填占位符——这里只让
    LLM 用给定的 section_letter 写内容。返回 (plan_dict, None) 或 (None, 原因)。
    plan_dict 字段见下方 system prompt 说明。
    """
    import json
    import re as _re
    if not available():
        return None, "未配置 LLM_ROUTE_ENDPOINTS"
    home, away = meta.get("home", ""), meta.get("away", "")
    league = meta.get("league", "")
    date = (meta.get("kick_cst") or "")[:10]
    existing = ("（新建主题，无现有内容）" if is_new_topic
                else topic_file_text)
    from . import lesson_archive
    prefix = lesson_archive.hypothesis_prefix(topic_slug)
    system = (
        "你是足球赔率教训库的归档编辑。把一份【赛后复盘报告】写成可直接并入教训库的"
        "结构化材料。参考给定【目标主题文件现有内容】的写法（节标题、假设编号、"
        "来源引用、检查项句式），保持风格一致。\n"
        f"本次在该主题文件新增 **{section_letter} 节**（字母已定，直接用）。\n"
        "【证据四层】新教训一律先登记为**假设**：写「触发条件（尽量可机械判定）→ 预测」，"
        "不得写成定方向的规则；禁止出现置信度加减分、封顶、权重百分比、「必须改判」"
        "「优先级高于」等措辞。单个案例只是 1 场样本，不构成验证。\n"
        "只输出一个 JSON 对象，不要 markdown 代码块、不要多余文字。字段：\n"
        '  "card_md": 数据卡全文（Markdown）。四段结构：# 案例（数据存档）：'
        "[主队] [比分] [客队]（[日期] [赛事]）\\n\\n## 结果 / ## 关键信号 / "
        "## 教训与规则 / ## 衍生规则。顶部第一行是引用行（指向主题文件该节 + 案例号"
        "占位符 {CASE_NO}）；\n"
        f'  "rule_section_md": 主题文件新增的「## {section_letter}. <标题>」整节，'
        "首行为『> 来源：<对阵>（<日期> <赛事>）。<原判错误一句话>。存档："
        "{CARD_LINK}。』，随后 1~4 条『**"
        f"{prefix}-{section_letter}1：<触发条件> → 预测 <方向>**』；"
        "若与既有节是姊妹场景可加一段『与 X 的区别』，触发条件尽量写成互斥；\n"
        '  "checklist_items": 字符串数组，每条形如 "- [ ] 触发条件？→ 记 '
        f'{prefix}-{section_letter}1 命中"，对应新增假设；\n'
        '  "hypotheses": 数组，每个新增假设一项 {"code":"'
        f'{prefix}-{section_letter}1","trigger":"触发摘要（≤40字）",'
        '"prediction":"预测（≤12字）","mechanical":true/false}'
        "（mechanical=触发条件能否只用盘口/积分榜数据机械判定）；编号与 rule_section_md 一致；\n"
        '  "index_row": {"teams":"主 比分 客","date":"YYYY-MM-DD","league":"赛事",'
        '"result":"赛果一句话","topic_ref":"<主题缩写> ' + section_letter + '"}；\n'
        '  "trigger_extension": 若本案扩展了主题触发边界，给一句话（会追加到主题文件'
        "顶部触发条件与路由表）；否则 null；\n"
        '  "related_case_append": 追加到主题文件『## 相关』末尾案例列表的一项文本。\n'
        "硬规则：① 只依据复盘报告，不编造数据；② 全中文；③ 数据卡≤400字，突出可复用"
        "规律；④ 占位符 {CASE_NO}/{CARD_LINK} 原样保留，不要自己编号或写文件名；"
        "⑤ 若复盘预测正确，如实写成正确案例。"
    )
    user = (
        f"## 比赛：{home} vs {away}（{league}）  日期：{date}\n"
        f"## 目标主题：{topic_slug}（新增 {section_letter} 节）\n\n"
        f"### 目标主题文件现有内容\n{existing}\n\n"
        f"### 赛后复盘报告\n{review_report}\n"
    )
    raw = _call_llm(system, user,
                    effort=config.LLM_EFFORT_DEFAULT,
                    tier="heavy",
                    timeout=config.LLM_TIMEOUT,
                    max_tokens=8000)
    m = _re.search(r"\{.*\}", raw or "", _re.S)
    if not m:
        log.warning("归档方案未返回 JSON：%s", (raw or "")[:120])
        return None, (raw or "LLM 无返回")[:200]
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None, "LLM 返回非合法 JSON"
    card = str(d.get("card_md", "")).strip()
    sect = str(d.get("rule_section_md", "")).strip()
    if not card or not sect:
        return None, "LLM 返回缺 card_md / rule_section_md"
    items = [str(x).strip() for x in (d.get("checklist_items") or [])
             if str(x).strip()]
    row = d.get("index_row") or {}
    return {
        "card_md": card,
        "rule_section_md": sect,
        "checklist_items": items,
        "index_row": {
            "teams": str(row.get("teams", f"{home} vs {away}")).strip(),
            "date": str(row.get("date", date)).strip(),
            "league": str(row.get("league", league)).strip(),
            "result": str(row.get("result", "")).strip(),
            "topic_ref": str(row.get("topic_ref",
                                     f"{topic_slug} {section_letter}")).strip(),
        },
        "trigger_extension": (str(d.get("trigger_extension")).strip()
                              if d.get("trigger_extension") else None),
        "related_case_append": str(d.get("related_case_append", "")).strip(),
        "hypotheses": [h for h in (d.get("hypotheses") or []) if isinstance(h, dict)],
    }, None


def fan_fundamentals_brief(free_md: str, home: str, away: str,
                           league: str) -> str:
    """发布期：把报告免费正文里的球队近况/交锋/赛程改写成一段面向普通球迷的
    口语化「基本面速览」，供 /publish 插入文章免费区引流。

    素材取已成文的 free_md（报告 1b/1c/1d 段），不重新拉数据——publish 读的是
    历史归档报告，对应 fixture 可能已过 CLEANUP_DAYS 被清。
    失败/未配置返回 ""（调用方据此不插入，发布不中断）。
    """
    if not available() or not free_md.strip():
        return ""
    system = (
        "你是足球博客编辑。下面是一篇赛前分析报告的正文（含球队近况、历史交锋、"
        "赛程等）。请据此写一段【面向普通球迷的口语化基本面速览】：\n"
        "- 150~300 字，一段或两段，通俗易懂，不用盘口/亚盘/凯利等术语；\n"
        "- 只讲两队近期状态、交锋恩怨、伤停赛程等基本面看点，帮读者快速了解看点；\n"
        "- 不要给出比分预测或胜负结论（结论是付费内容，不可泄露）；\n"
        "- 只讲报告里【实际有】的信息；报告没提供的（如伤停、后续赛程等）"
        "直接略过、当它不存在，【严禁】写出「报告没有给出…」「缺少…信息」"
        "「资料未提供…」这类说明数据缺失的话，也不要编造；\n"
        "- 直接输出正文，不要标题、不要 markdown 标记。"
    )
    user = (
        f"## 比赛：{home} vs {away}\n## 联赛：{league}\n\n"
        f"### 报告正文（据此提炼基本面速览）\n{free_md}\n"
    )
    out = _call_llm(system, user,
                    effort=config.FUND_ANALYZE_EFFORT,
                    tier="balanced",
                    timeout=config.FUND_ANALYZE_TIMEOUT,
                    max_tokens=config.FUND_ANALYZE_MAX_TOKENS)
    if not out or out.startswith(_LLM_ERR_PREFIXES):
        log.warning("科普基本面段生成失败，跳过: %s", out[:120])
        return ""
    return out.strip()


def _remove_json_trailing_commas(text: str) -> str:
    """移除 JSON 对象/数组结束符前的尾逗号，不触碰字符串内的逗号。"""
    out: list[str] = []
    in_string = False
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            out.append(char)
            index += 1
            continue
        if char == ",":
            lookahead = index + 1
            while lookahead < len(text) and text[lookahead].isspace():
                lookahead += 1
            if lookahead < len(text) and text[lookahead] in "}]":
                index += 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _parse_wx_article_json(raw: str) -> tuple[dict | None, str]:
    """解析 LLM 文章 JSON，并容忍围栏、前后说明、原始换行和尾逗号。"""
    import json
    import re as _re

    text = (raw or "").strip()
    if not text:
        return None, "LLM 返回空内容"
    text = _re.sub(r"^```(?:json)?\s*", "", text,
                   flags=_re.IGNORECASE).strip()
    text = _re.sub(r"\s*```$", "", text).strip()

    candidates = [text]
    without_trailing_commas = _remove_json_trailing_commas(text)
    if without_trailing_commas != text:
        candidates.append(without_trailing_commas)

    first_brace = text.find("{")
    if first_brace >= 0:
        object_text = text[first_brace:]
        if object_text not in candidates:
            candidates.append(object_text)
        repaired_object_text = _remove_json_trailing_commas(object_text)
        if repaired_object_text not in candidates:
            candidates.append(repaired_object_text)

    last_error = "无法找到 JSON 对象"
    decoder = json.JSONDecoder(strict=False)
    for candidate in candidates:
        try:
            obj, _end = decoder.raw_decode(candidate)
        except json.JSONDecodeError as exc:
            last_error = (f"{exc.msg}（第{exc.lineno}行第{exc.colno}列，"
                          f"字符{exc.pos}）")
            continue
        if not isinstance(obj, dict):
            last_error = "JSON 顶层不是对象"
            continue
        return obj, ""
    return None, last_error


def _record_wx_article_error(error_out: list[str] | None, reason: str) -> None:
    if error_out is not None:
        error_out.append(reason)


def wx_compliant_article(free_md: str, home: str, away: str,
                         league: str, *,
                         error_out: list[str] | None = None) -> dict | None:
    """微信公众号发布：把报告免费正文改写成【合规叙事文章】（花式排版数据源）。

    产出结构化 dict，供 wechat_publish 渲染成杂志感排版：
      {"title","subtitle","lead","body",
       "highlights":[{"label","value"}×3], "prediction":{"score","note"}}
    面向大陆法规（中档：允许比分预测，禁赔率/概率/盘口）：
      - 叙事性写作，有历史纵深；关键客观数据用 **加粗** 标出（后续渲染成红字）；
      - highlights 是【定性看点】色块（如「主场优势/交锋压制/状态占优」），
        绝不放 XX% 胜负概率；
      - prediction 给一个具体比分预测 + 一句理由（球评常见，允许）；
      - 【硬红线】不得出现赔率/盘口/亚盘/凯利/让球/大小球/水位/下注/庄家名/胜负概率百分比。
    失败/未配置返回 None；error_out 可接收适合显示给用户的准确失败原因。
    """
    if not available():
        _record_wx_article_error(error_out, "未配置 LLM_ROUTE_ENDPOINTS")
        return None
    if not free_md.strip():
        _record_wx_article_error(error_out, "报告中没有可用于改写的正文")
        return None
    system = (
        "你是一位资深足球公众号主笔，也是一名足球裁判员，文风叙事、有历史纵深、专业克制"
        "（参考体育大刊的赛前推演长文）。下面是一篇赛前分析报告的正文（含近况/交锋/赛程/"
        "积分榜等）。据此写一篇面向球迷的赛前推演文章，输出 JSON，字段：\n"
        '  "title": 大标题，≤20字，有张力（可含两队名或点出看点）；\n'
        '  "subtitle": 副标题，≤30字，补充背景或悬念；\n'
        '  "lead": 开篇导语，3~4句，叙事化点题、勾起兴趣（像「没有黑马，没有童话」那种笔调）；\n'
        '  "body": 正文主体，【分段小节数组】，5~7 个小节，每项 {"heading":"小标题(≤12字)",'
        '"text":"该节正文(200~350字，可含多段，段落间用\\n\\n分隔)"}。总字数 1200~1800，'
        "篇幅充实有厚度。建议小节依次为：赛事情境铺陈 / 主队近况与状态 / 客队近况与状态 / "
        "历史交锋恩怨 / 赛程积分情境 / 临场看点收束（可按实际素材增减合并）。每节展开充分、"
        "避免一句话带过；融入历史对比与情境张力。把【关键客观数据/事实】用 **双星号加粗**"
        "（如 **近10次交手主队赢了7次**、**30分排名第2**），每节 1~2 处，用于渲染红色重点；\n"
        '  "compare": 两队核心数据【对比表】，数组 5~7 行，每行 {"item":"指标名(≤8字)",'
        '"home":"主队值(≤12字)","away":"客队值(≤12字)}，指标从报告里【真实有】的选，如'
        '联赛排名、积分、近10场战绩、场均进球、场均失球、主/客场战绩、近期状态等。'
        "只填报告里确有的数据，缺的行直接不列；绝不编造、绝不放概率/赔率；\n"
        '  "highlights": 3个【定性看点】色块，数组，每项 {"label":"看点名(≤6字)",'
        '"value":"一句定性判断(≤14字)"}，如 {"label":"主场优势","value":"近5个主场4胜"}、'
        '{"label":"交锋压制","value":"近10次占据上风"}、{"label":"状态","value":"两连胜势头正盛"}。'
        "【绝不】写 XX% 概率；\n"
        '  "prediction": {"score":"具体比分如 2-1","note":"一句预测理由(≤30字)"}，'
        "站在球迷视角给个人预判，可以给比分；\n"
        "【硬红线，违反整篇作废】：绝对不能出现任何博彩/操盘词汇——赔率、盘口、亚盘、欧赔、"
        "水位、凯利、让球、受让、大小球、上盘、下盘、诱盘、下注、投注、串关、庄家、返还率、"
        "以及任何庄家名（365/Pinnacle/威廉/SBO 等）、任何「胜负概率百分比」（如「法国方向52%」）；\n"
        "只讲报告里【实际有】的信息，缺的直接略过、不要写「报告未提供」、不要编造；\n"
        "全中文，直接输出 JSON，不要 markdown 代码块、不要多余文字。必须输出严格可被 "
        "json.loads 解析的完整 JSON：字符串内换行写成 \\n，内部双引号正确转义，"
        "禁止尾逗号，并确保所有引号、方括号和花括号闭合。"
    )
    user = (
        f"## 比赛：{home} vs {away}\n## 联赛：{league}\n\n"
        f"### 报告正文（据此提炼合规基本面文章）\n{free_md}\n"
    )
    out = _call_llm(system, user,
                    effort=config.FUND_ANALYZE_EFFORT,
                    tier="balanced",
                    timeout=max(config.FUND_ANALYZE_TIMEOUT, 150),
                    # 长文 + JSON + 推理 token 留足预算，降低尾部截断概率。
                    max_tokens=max(config.FUND_ANALYZE_MAX_TOKENS, 12000))
    if not out or out.startswith(_LLM_ERR_PREFIXES):
        reason = (out or "LLM 返回空内容")[:300]
        log.warning("微信合规文章生成请求失败: %s", reason)
        _record_wx_article_error(error_out, reason)
        return None
    obj, parse_error = _parse_wx_article_json(out)
    if obj is None:
        log.warning(
            "微信合规文章 JSON 解析失败，尝试自动修复：%s｜长度=%d｜尾部=%r",
            parse_error, len(out), out[-160:])
        repair_system = (
            "你是 JSON 语法修复器。只输出一个完整、合法的 JSON 对象，不要代码围栏、"
            "不要解释。保留原文的字段、事实和措辞，不新增任何事实；若原文尾部截断，"
            "只补齐语法必需的引号、方括号和花括号，不续写内容。字符串中的换行必须写成"
            "\\n，字符串内部的双引号必须转义，删除对象或数组末项后的尾逗号。"
        )
        repair_user = "修复下面这份微信公众号文章 JSON：\n\n" + out
        repaired = _call_llm(
            repair_system, repair_user, effort="low", tier="balanced",
            timeout=max(config.FUND_ANALYZE_TIMEOUT, 120),
            max_tokens=max(config.FUND_ANALYZE_MAX_TOKENS, 12000))
        if not repaired or repaired.startswith(_LLM_ERR_PREFIXES):
            repair_reason = (repaired or "LLM 返回空内容")[:300]
            reason = (f"LLM 返回的文章 JSON 格式不合法（{parse_error}），"
                      f"且自动修复请求失败：{repair_reason}")
            log.warning("微信合规文章 JSON 自动修复请求失败: %s", reason)
            _record_wx_article_error(error_out, reason)
            return None
        obj, repair_error = _parse_wx_article_json(repaired)
        if obj is None:
            reason = (f"LLM 返回的文章 JSON 格式不合法（{parse_error}）；"
                      f"自动修复后仍无法解析（{repair_error}）")
            log.warning(
                "微信合规文章 JSON 自动修复仍失败: %s｜长度=%d｜尾部=%r",
                reason, len(repaired), repaired[-160:])
            _record_wx_article_error(error_out, reason)
            return None
        log.info("微信合规文章 JSON 自动修复成功")
    title = str(obj.get("title", "")).strip()
    # body 现为分节数组 [{"heading","text"}]；兼容旧的纯字符串。
    sections = []
    raw_body = obj.get("body")
    if isinstance(raw_body, list):
        for sec in raw_body:
            if isinstance(sec, dict):
                head = str(sec.get("heading", "")).strip()
                txt = str(sec.get("text", "")).strip()
                if txt:
                    sections.append({"heading": head, "text": txt})
    elif isinstance(raw_body, str) and raw_body.strip():
        sections.append({"heading": "", "text": raw_body.strip()})
    if not title or not sections:
        reason = "LLM 返回的文章 JSON 缺少有效 title 或 body"
        log.warning("微信合规文章结构不完整: %s", reason)
        _record_wx_article_error(error_out, reason)
        return None
    # 结构化字段容错：缺字段给默认，类型不符则丢弃，保证渲染不炸。
    subtitle = str(obj.get("subtitle", "")).strip()
    lead = str(obj.get("lead", "")).strip()
    compare = []
    for row in (obj.get("compare") or [])[:8]:
        if isinstance(row, dict):
            it = str(row.get("item", "")).strip()
            hv = str(row.get("home", "")).strip()
            av = str(row.get("away", "")).strip()
            if it and (hv or av):
                compare.append({"item": it, "home": hv, "away": av})
    highlights = []
    for h in (obj.get("highlights") or [])[:3]:
        if isinstance(h, dict):
            lab = str(h.get("label", "")).strip()
            val = str(h.get("value", "")).strip()
            if lab and val:
                highlights.append({"label": lab, "value": val})
    prediction = {}
    p = obj.get("prediction")
    if isinstance(p, dict):
        prediction = {"score": str(p.get("score", "")).strip(),
                      "note": str(p.get("note", "")).strip()}
    return {"title": title, "subtitle": subtitle, "lead": lead,
            "sections": sections, "compare": compare,
            "highlights": highlights, "prediction": prediction}


def seo_summarize(free_body: str, home: str, away: str, league: str,
                  is_review: bool = False) -> tuple[dict | None, str | None]:
    """据报告【免费正文】生成 SEO 三件套，返回 (结果 dict 或 None, 错误说明 或 None)。

    成功：({"hook":…, "excerpt":…, "meta_desc":…}, None)
    失败/未配置：(None, "原因串")——调用方据此回退模板，并可把原因发回 TG 提示。
    只喂免费正文（第1~6节），天然不泄露第7节结论。
    用轻量模型 + 短超时（这是发布期的锦上添花，不该拖慢/卡死发布）。
    """
    import json
    import re as _re
    if not available():
        return None, "未配置 LLM_ROUTE_ENDPOINTS"
    view = "赛后复盘" if is_review else "赛前预测"
    system = (
        "你是足球博客的中文编辑。根据用户给的一篇文章免费正文，生成用于搜索引擎与"
        "列表展示的文案。只输出一个 JSON 对象，不要 markdown 代码块、不要多余文字。字段：\n"
        '  "hook": 一句话看点（≤20字），勾起读者兴趣，用作标题副标题；\n'
        '  "excerpt": 文章摘要（160~240字，可分两小段），用【基本面故事】写：'
        "先讲两队近况战绩（近 10 场胜平负、进失球、本赛事/淘汰赛表现、状态与攻防特征、"
        "对手质量），再讲历史交锋与赛事情境（中立场/主客场、是否决赛/淘汰赛、加时点球规则、"
        "休息与赛程恢复天数等看点）。像给读者做赛前背景导读，客观、可读、有信息量；\n"
        '  "meta_desc": 搜索引擎描述（≤150字），取 excerpt 前半段的核心，'
        "把队名与赛事关键词前置。\n"
        "硬规则：① 可以写两队【过去】的战绩/进球/交锋/状态等客观事实（这些是背景，不是预测），"
        "但【绝不】泄露本场的比分预测、胜平负/上下盘/大小球等结论性判断；"
        "② 不出现任何具体庄家名（如 365/Pinnacle/威廉），也不提「盘口/欧赔/亚盘/凯利/"
        "资金流向/返还率」这类操盘术语——摘要面向普通球迷讲基本面，不讲赔率方法论；"
        "③ 全中文；④ 视角是【{view}】；⑤ 只依据给定正文，不编造数据，正文没有的战绩/"
        "交锋不要杜撰；⑥ 不罗列盘口数字。"
    ).replace("{view}", view)
    user = (
        f"## 比赛：{home} vs {away}（{league}）\n"
        f"## 视角：{view}\n\n"
        f"### 免费正文\n{free_body}\n"
    )
    raw = _call_llm(system, user,
                    effort=config.LLM_LIVE_EFFORT,
                    tier="balanced",
                    timeout=config.LLM_LIVE_TIMEOUT,
                    max_tokens=config.LLM_LIVE_MAX_TOKENS)
    # _call_llm 失败时返回错误说明串（非 JSON），下面解析失败即回退并带回原因
    m = _re.search(r"\{.*\}", raw, _re.S)   # 容忍模型偶尔包裹代码块/前后缀
    if not m:
        log.warning("SEO 概括未返回 JSON，回退模板：%s", raw[:120])
        return None, raw[:200]
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        log.warning("SEO 概括 JSON 解析失败，回退模板：%s", m.group(0)[:120])
        return None, "LLM 返回非合法 JSON，无法解析"
    hook = str(d.get("hook", "")).strip()
    excerpt = str(d.get("excerpt", "")).strip()
    meta_desc = str(d.get("meta_desc", "")).strip()
    if not (hook and excerpt and meta_desc):   # 任一缺失即整体回退，避免半套文案
        log.warning("SEO 概括字段不全，回退模板：%s", str(d)[:120])
        return None, "LLM 返回字段不全（hook/excerpt/meta_desc 缺失）"
    return {"hook": hook[:30], "excerpt": excerpt[:300],
            "meta_desc": meta_desc[:150]}, None


# SOP 报告主段标题 → 进度阶段名（按 ### N. 数字识别，子段 1b/1c/1d 不计）
_STAGE_NAMES = {
    1: "数据提取",
    2: "盘口定性",
    3: "资金流向与热度",
    4: "假设匹配",
    5: "市场层读数",
    6: "缺失节点预测",
    7: "最终精算结论",
    8: "投注决策",
}
_TOTAL_STAGES = 8


def analyze_stream(csv_text: str, fundamentals: str,
                   home: str, away: str, league: str,
                   extra_instruction: str = "", effort: str = "",
                   visitor: bool = False, *, count_explore: bool = True,
                   pricing_input=None, purpose: str = "", task_id: str = "",
                   cancel=None, queue_hint: dict | None = None):
    """流式精算。yield 进度/结果事件，供 bot 实时播报：
      ('warning', 预警串)   —— 预计输入超过 warn-only 阈值，请求仍继续
      ('stage', n, 阶段名)  —— 模型开始写第 n 段（n=1..7）
      ('done', 完整报告)
      ('error', 错误串)
    阶段识别：检测累积全文里新出现的 `### N.` 主段标题。
    extra_instruction: 用户自定义侧重，透传给 _analyze_prompts。
    effort: 推理强度，透传给 _stream_llm。
    visitor: True=访客触发，用重档访客那份模型（管理员触发则用管理员那份）。
    purpose: 调用用途；只有普通赛前预设 / 自定义精算由 tgbot._run_sop 显式传 "prematch"
      （才可能带固定缓存键）。复盘盲推等复用本函数的路径不传，不能凭函数名或 tier 判断。
    task_id / cancel / queue_hint：任务关联、停止事件与同组排队提示，透传给 llm_client。
      已请求停止时不调用最终决策（不占探索额度、不出新决策）。
    """
    import re
    if not available():
        yield ("error", "未配置 LLM_ROUTE_ENDPOINTS，无法分析。请在 .env 配置。")
        return
    pricing = _pricing_for_call(csv_text, league, home, away, pricing_input)
    input_metrics: dict[str, int | str] = {}
    system, user = _analyze_prompts(
        csv_text, fundamentals, home, away, league, extra_instruction,
        input_metrics, **({"pricing": pricing} if pricing is not None else {}))
    # 匹配行首的 "### 3." / "###3." 等主段标题，捕获段号
    head_re = re.compile(r"(?m)^#{2,3}\s*(\d+)\s*[\.、]")
    seen: set[int] = set()
    for kind, payload in _stream_llm(system, user, effort, tier="heavy",
                                     visitor=visitor,
                                     input_metrics=input_metrics, purpose=purpose,
                                     task_id=task_id, cancel=cancel,
                                     queue_hint=queue_hint):
        if kind == "delta":
            # 每收到一块就透传一个轻量事件，供 bot 循环高频检查中断（消费方忽略未知事件）
            yield ("progress",)
            for m in head_re.finditer(payload):
                n = int(m.group(1))
                if n in _STAGE_NAMES and n not in seen:
                    seen.add(n)
                    yield ("stage", n, _STAGE_NAMES[n])
        elif kind == "done":
            if cancel is not None and cancel.is_set():
                # 取消且尚未定稿：不调用最终决策、不占探索额度、不产出半份报告
                return
            # 报告末尾附规则版本指纹（审查第 35 项）：让两份同场报告的差异
            # 能归因到「规则变了 / 输入变了 / 模型变了」三者之一。
            has_h2h, has_form = fund_has(fundamentals)
            mf = rules_manifest(
                league_name=league, has_h2h=has_h2h, has_form=has_form)
            # llm_client 在 yield done 之前已把实际出稿模型写进 input_metrics
            payload, quality_issue = apply_fund_quality(payload, fundamentals)
            if quality_issue:
                yield ("warning", f"{QUALITY_UNVERIFIED}：{quality_issue}")
            report = _finalize_with_focus(
                payload, home, away, league, extra_instruction,
                count_explore=count_explore,
                writer_model=str(input_metrics.get("actual_model", "")),
                **({"pricing": pricing} if pricing is not None else {}))
            yield ("done", report + "\n\n" + format_rules_manifest(mf))
        elif kind == "error":
            yield ("error", payload)
        elif kind == "warning":
            yield ("warning", payload)
        elif kind == "queued":
            # 重档并发已满、在 llm_client 里排队：透传给 bot 显示，并让它检查停止键
            yield ("queued", payload)


def review_blind_stream(csv_text: str, home: str, away: str, league: str,
                        effort: str = "", visitor: bool = False, *, task_id: str = "",
                        cancel=None, queue_hint: dict | None = None):
    """复盘第一遍【盲推】：只喂盘口 CSV，不给比分、不给基本面，
    让模型从上到下正向跑 SOP 步骤 1~8 得出赛前预判（它此时并不知道结果）。
    直接复用 analyze_stream（基本面置空），阶段名沿用精算 8 段。
    effort: 推理强度，透传给 analyze_stream。visitor: 透传角色。
    """
    blind_note = ("（赛后复盘·第一遍盲推：本次不提供基本面与比赛结果，"
                  "请仅依据盘口走势正向执行 SOP 步骤 1~8，给出赛前预判结论"
                  "与当时应下的投注决策。）")
    # 盲推是复盘的一部分，不是当日真正的精算：不占当日探索注额度（V14）
    # 不传 purpose：盲推不是普通赛前精算，不带固定缓存键
    yield from analyze_stream(csv_text, blind_note, home, away, league,
                              effort=effort, visitor=visitor, count_explore=False,
                              task_id=task_id, cancel=cancel, queue_hint=queue_hint)


def _review_prompts(csv_text: str, forecast_text: str, result_text: str,
                    home: str, away: str, league: str,
                    fund_brief: str = "",
                    input_metrics: dict | None = None,
                    score: tuple[int, int] | None = None) -> tuple[str, str]:
    """构造复盘第二遍【对照】的 (system, user)。

    关键：第一遍已在不知道比分的情况下正向推出预判（forecast_text）。
    本遍才揭晓真实比分，让模型对照「盲推预判 vs 实际结果」做归因，
    而非拿结果倒推 SOP。

    fund_brief：基本面研判（两阶段预处理产物）。非空时本遍结合基本面做归因，
    解释盲推（纯盘口、无基本面）对/错背后是否有基本面成因；空则退回纯盘口复盘。

    score：全场比分 (主, 客)。非空时在「实际结果」之后注入代码算好的【假设结算】表。
    """
    has_fund = bool(fund_brief.strip())
    fund_clause = (
        "本遍额外提供【基本面研判】（盲推时模型看不到，故基本面正是盲推的盲区）。"
        "请结合基本面研判解释盲推对/错的成因——盘口对了是否与基本面一致、"
        "盘口错了是否基本面早有预警。缺失数据不要编造。"
        if has_fund else
        "只依据盘口走势 + 预判 + 实际结果，不使用基本面，缺失数据不要编造。"
    )
    rules = load_rules()
    system = (
        rules
        + "\n\n===== 任务（赛后对照复盘）=====\n"
        "你是拥有20年经验的庄家操盘手和数据精算师。这是一场【已结束】比赛的复盘"
        "第二阶段。第一阶段已在【完全不知道比分】的前提下，仅凭盘口走势正向跑完"
        "SOP 得出了赛前预判（见下方『第一遍盲推预判』）。现在揭晓真实比分，请你"
        "对照【盲推预判】与【实际结果】做归因复盘。\n"
        "要求：以第一遍的正向预判为基准做检验，不要重新拿结果倒推 SOP；"
        "客观指出盲推哪里对、哪里错、为何错。" + fund_clause + "\n"
        "【证据四层口径】盲推按新分层产出：市场层给 p_市场，方向只来自「已验证」假设"
        "或基本面明文覆盖，其余判定为「无倾向」。复盘时据此区分三件事——"
        "① 盲推写「无倾向」不算判错，只核对 p_市场 与赛果是否相容、档位（价值注/探索注/空仓）"
        "是否按规则执行；② 盘路信号一律按假设层看待：只统计命中与否，"
        "不因单场结果把「假设」「观察中」说成有效规律；③ 数据质量只影响注额，不参与对错归因。"
        "若提供了【市场事实】与【已触发假设】段落（代码按同一份盘口算出），"
        "第 4、5 节的假设清单以其为准，逐条给出结论，不自行增删。"
        "若提供了「假设结算」表，第 4、5 节的假设结论照抄该表，不要自行判断。\n\n"
        "严格按以下结构输出对照复盘报告：\n"
        "## 复盘：[主队] [比分] [客队]\n"
        "## 赛事：[联赛]  开球：[CST]\n\n"
        "### 1. 实际结果\n"
        "- 全场比分 / 半场比分（如有加时·点球一并列出）\n"
        "- 胜平负：[主胜/平/客胜]；总进球数与大小球倾向\n\n"
        "### 2. 盘口结算回放\n"
        "- 主流亚盘主盘口（如 -0.75）最终结算：上盘[赢/输/走水]，并说明赢半/输半\n"
        "- 关键节点其它盘口的结算结果\n\n"
        "### 3. 盲推预判 vs 实际对照\n"
        "- 第一遍盲推的亚盘/胜平负/大小球/比分/信号强度/数据质量逐项列出（旧格式报告为置信度）\n"
        "- 与实际结果逐项比对：命中 / 偏差 / 完全错；盲推为「无倾向」的项写「无倾向（不计对错）」\n"
        "- 投注决策回放：档位（价值注/探索注/空仓）、选中候选与赔率、按第 2 节结算的盈亏"
        "（以注额为单位；空仓写 0）\n\n"
        "### 4. 信号有效性复盘\n"
        "- 已触发假设逐条检验（表格）：假设编号｜状态｜预测｜赛果是否符合（符合 / 不符合 / 无方向）\n"
        "- 市场层事实回看：热门方、欧亚差、水位走势与赛果的关系（只陈述，不升格为规律）\n"
        "- 误导项：盲推若偏离了「无倾向」，是哪条依据带偏的（未验证假设越权 / 基本面覆盖条件误判）\n"
        + ("- 基本面归因：结合基本面研判，指出盲推的盲区里哪些基本面因素"
           "（近况/实力锚/赛程情境/出线战意）本可修正或印证盘口信号\n"
           if has_fund else "")
        + "- 凯利/返还率事后检验（报警是否兑现）\n\n"
        "### 5. 经验教训\n"
        "- 假设样本记录：本场每条已触发假设记 1 个样本（H- 编号：符合 / 不符合 / 无方向），"
        "供登记表累计；不因本场一个样本建议改变假设状态\n"
        "- 盲推若判错，根因是什么"
        + ("（区分是纯盘口不可知，还是基本面本可补正的盲区）" if has_fund else "")
        + "；可沉淀的防错提醒\n\n"
        "### 6. 盘口指示强度评分\n"
        "- 盘口对结果的预示强度：[0~100]（事前仅凭盘口能多大程度预判此结果）\n"
        "- 一句话总结\n"
    )
    user = (
        f"## 比赛：{home} vs {away}\n## 联赛：{league}\n\n"
        f"### 全程盘口快照（CSV）\n{csv_text}\n\n"
        f"{market_hypotheses_block(csv_text, league)}"
        f"### 第一遍盲推预判（模型当时不知道比分）\n{forecast_text}\n\n"
        + (f"### 基本面研判（盲推时不可见，供本遍归因）\n{fund_brief}\n\n"
           if has_fund else "")
        + f"### 实际结果（现在才揭晓）\n{result_text}\n"
    )
    if score is not None:
        from . import hypothesis_settle
        settlement = hypothesis_settle.settlement_block(csv_text, league, score)
        if settlement:
            user += "\n" + settlement + "\n"
    if input_metrics is not None:
        input_metrics.update({
            "rule_chars": len(rules),
            "csv_chars": len(csv_text or ""),
            "fundamentals_chars": len(fund_brief or ""),
            "forecast_chars": len(forecast_text or ""),
            "result_chars": len(result_text or ""),
        })
    return system, user


def review(csv_text: str, forecast_text: str, result_text: str,
           home: str, away: str, league: str, effort: str = "",
           fund_brief: str = "", visitor: bool = False, *,
           score: tuple[int, int] | None = None) -> str:
    """复盘第二遍对照（阻塞版）。fund_brief 非空则结合基本面研判归因。visitor 透传角色。
    score：全场比分，非空时注入代码算好的假设结算表。"""
    if not available():
        return "未配置 LLM_ROUTE_ENDPOINTS，无法复盘。请在 .env 配置。"
    input_metrics: dict[str, int] = {}
    system, user = _review_prompts(
        csv_text, forecast_text, result_text, home, away, league, fund_brief,
        input_metrics, score=score)
    return _call_llm(system, user, effort, tier="heavy", visitor=visitor,
                     input_metrics=input_metrics)


# 复盘报告 ### N. 段标题 → 进度阶段名（对照复盘第二遍）
_REVIEW_STAGE_NAMES = {
    1: "实际结果",
    2: "盘口结算回放",
    3: "盲推预判 vs 实际对照",
    4: "信号有效性复盘",
    5: "经验教训",
    6: "盘口指示强度评分",
}
_REVIEW_TOTAL_STAGES = 6


def review_stream(csv_text: str, forecast_text: str, result_text: str,
                  home: str, away: str, league: str, effort: str = "",
                  fund_brief: str = "", visitor: bool = False, *,
                  score: tuple[int, int] | None = None, task_id: str = "",
                  cancel=None, queue_hint: dict | None = None):
    """复盘第二遍对照（流式）。score：全场比分，非空时注入代码算好的假设结算表。yield 进度/结果事件（同 analyze_stream）：
      ('warning', 预警串)   —— 预计输入超过 warn-only 阈值，请求仍继续
      ('stage', n, 阶段名)  —— 模型开始写第 n 段（n=1..6）
      ('done', 完整报告)
      ('error', 错误串)
    forecast_text 为第一遍盲推产出的预判全文。
    fund_brief 非空则结合基本面研判做归因（盲推的盲区）。
    effort: 推理强度，透传给 _stream_llm。visitor: 透传角色（重档访客/管理员那份模型）。
    """
    import re
    if not available():
        yield ("error", "未配置 LLM_ROUTE_ENDPOINTS，无法复盘。请在 .env 配置。")
        return
    input_metrics: dict[str, int] = {}
    system, user = _review_prompts(
        csv_text, forecast_text, result_text, home, away, league, fund_brief,
        input_metrics, score=score)
    head_re = re.compile(r"(?m)^#{2,3}\s*(\d+)\s*[\.、]")
    seen: set[int] = set()
    for kind, payload in _stream_llm(system, user, effort, tier="heavy",
                                     visitor=visitor,
                                     input_metrics=input_metrics, task_id=task_id,
                                     cancel=cancel, queue_hint=queue_hint):
        if kind == "delta":
            for m in head_re.finditer(payload):
                n = int(m.group(1))
                if n in _REVIEW_STAGE_NAMES and n not in seen:
                    seen.add(n)
                    yield ("stage", n, _REVIEW_STAGE_NAMES[n])
        elif kind == "done":
            yield ("done", payload)
        elif kind == "error":
            yield ("error", payload)
        elif kind == "warning":
            yield ("warning", payload)
        elif kind == "queued":
            # 重档并发已满、在 llm_client 里排队：透传给 bot 显示，并让它检查停止键
            yield ("queued", payload)


# ─── 串关(/parlay)用：从单场精算报告抽出结构化投注决策 ──────────────────────
def _extract_decision_llm(report: str, home: str = "", away: str = "",
                     visitor: bool = False) -> dict | None:
    """从一份单场精算报告（含第 8 节投注决策）抽出结构化决策，供串关裁判用。

    用调用者角色的【平衡档】+ JSON emission 范式（同 compose_archive_plan），比正则解析
    散文表格稳。返回 dict 或 None（LLM 未配置/返回非 JSON/缺关键字段）：
      {"play": 选中玩法, "odds": 十进制赔率, "edge": 小数(如 0.08),
       "p_final": 小数, "evidence": strong/medium/weak/none, "stake": 数或null,
       "pass": bool（该场是否整场 pass）}
    """
    import json
    import re as _re
    if not available():
        return None
    if not (report or "").strip():
        return None
    system = (
        "你是数据抽取器。用户给你一份足球单场精算报告，其中『### 8. 投注决策』段"
        "含各候选玩法的 edge 对比表与选中项。请只抽取【最终选中下注的那一项】，"
        "输出一个 JSON 对象，不要 markdown 代码块、不要多余文字。字段：\n"
        '  "pass": 布尔。若报告结论是整场 pass/空仓（无正 edge 玩法）为 true；否则 false；\n'
        '  "play": 选中玩法的简短中文（如 "让球主-1"/"大2.5"/"主胜"）；pass 时给 ""；\n'
        '  "odds": 该玩法的十进制赔率（数字，如 1.95）；pass 时给 0；\n'
        '  "edge": 该玩法的 edge，写成【小数】（如 +8.3% → 0.083，−1.9% → -0.019）；pass 时给 0；\n'
        '  "p_final": 该玩法的 p_最终，写成【小数】（如 57% → 0.57）；pass 时给 0；\n'
        '  "evidence": 信号强度，取 "strong"/"medium"/"weak"/"none"/"unknown" 之一。'
        "**只从报告显式写出的「信号强度」（新格式第 7 节）或「证据强度」（旧格式第 8 节）抽取**"
        "（强→strong、中→medium、弱→weak、无→none）；"
        "**报告两者都没写时一律给 \"unknown\"，严禁根据置信度或数据质量反推**；\n"
        '  若选中项是探索注（第 8 节写明「探索注」），"pass" 给 true——探索注不可串关；\n'
        '  "stake": 报告建议注额数字（美元，无则 null）。\n'
        "硬规则：① 只依据报告已有内容，不自行重算、不编造；② 数字用阿拉伯数字、"
        "百分数一律转小数；③ 只输出一个 JSON 对象。"
    )
    # 影子倾向只记录：喂给抽取模型前先剥掉，保证它不影响串关选腿
    user = (f"## 比赛：{home} vs {away}\n\n" if (home or away) else "") + \
           f"### 精算报告\n{typesafe_decisions.strip_shadow_lean(report)}\n"
    raw = _call_llm(system, user,
                    effort=config.FUND_ANALYZE_EFFORT,
                    tier="balanced",
                    timeout=config.FUND_ANALYZE_TIMEOUT,
                    max_tokens=800,
                    visitor=visitor)
    if not raw or raw.startswith(_LLM_ERR_PREFIXES):
        log.warning("extract_decision LLM 失败：%s", (raw or "")[:120])
        return None
    m = _re.search(r"\{.*\}", raw, _re.S)
    if not m:
        log.warning("extract_decision 未返回 JSON：%s", raw[:120])
        return None
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        log.warning("extract_decision 非合法 JSON：%s", raw[:120])
        return None

    def _num(v, default=None):
        """转 float 并拒绝 NaN/Inf；无法解析或非有限值返回 default。"""
        try:
            f = float(v)
        except (TypeError, ValueError):
            return default
        return f if math.isfinite(f) else default

    def _as_bool(v) -> bool:
        """严格布尔：真布尔直接用；字符串按字面判定。
        不可用 bool(str)——"false"/"no"/"0" 都是非空串，会被判成 True。"""
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "y", "是", "pass")
        return False

    is_pass = _as_bool(d.get("pass"))
    ev = str(d.get("evidence", "unknown")).strip().lower()
    if ev not in ("strong", "medium", "weak", "none", "unknown"):
        ev = "unknown"

    out = {
        "pass": is_pass,
        "play": str(d.get("play", "")).strip(),
        "odds": _num(d.get("odds")),
        "edge": _num(d.get("edge")),
        "p_final": _num(d.get("p_final")),
        "evidence": ev,
        "stake": _num(d.get("stake")),
        "warnings": [],
    }

    if is_pass:
        # pass 场不参与串关，数值字段按 0 归一即可，不做区间校验
        for k in ("odds", "edge", "p_final"):
            if out[k] is None:
                out[k] = 0.0
        return out

    # ── 非 pass：字段完整性 + 区间校验（任一不合法则整条作废，不输出可疑金额）──
    problems = []
    if out["odds"] is None or out["odds"] <= 1.0:
        problems.append(f"赔率非法({out['odds']})，须 > 1")
    if out["p_final"] is None or not (0.0 <= out["p_final"] <= 1.0):
        problems.append(f"p_final 非法({out['p_final']})，须在 [0,1]")
    if out["edge"] is None:
        problems.append("edge 缺失或非有限值")
    if out["stake"] is not None and out["stake"] < 0:
        problems.append(f"注额为负({out['stake']})")
    if problems:
        log.warning("extract_decision 字段非法，丢弃该场：%s｜原始=%s",
                    "；".join(problems), str(d)[:200])
        return None

    # ── edge 一致性复核：edge 应 ≈ p×O−1（二元式）。含走盘/半赢的盘口会
    #    合理偏离，故只告警不丢弃——但偏差过大说明报告自相矛盾，标进 warnings。
    recomputed = out["p_final"] * out["odds"] - 1
    if abs(recomputed - out["edge"]) > 0.05:
        msg = (f"edge 与 p×O−1 不一致：报告 {out['edge']:+.3f}、"
               f"重算 {recomputed:+.3f}（差 {abs(recomputed - out['edge']):.3f}）"
               "；若非走盘/半赢盘口则报告有误")
        out["warnings"].append(msg)
        log.warning("extract_decision %s", msg)
    return out


def extract_decision(report: str, home: str = "", away: str = "",
                     visitor: bool = False) -> dict | None:
    """保留串关抽取契约，并按独立 TypeSafe 模式选择路径。
    报告已含生成时代码写入的 decision_final 时直接读取（任何模式，不调模型）。"""
    final = typesafe_decisions.read_final_decision(report or "")
    if final is not None:
        return final
    mode = config.TYPESAFE_DECISION_MODE
    if mode == "active":
        result = typesafe_decisions.resolve_decision(report or "")
        if result is not None:
            deterministic = result.source in {
                "explicit_id", "exact_name", "explicit_pass", "deterministic_pass",
            }
            threshold = config.TYPESAFE_DECISION_MIN_CONFIDENCE
            confident_jev = (
                result.source == "jev"
                and threshold is not None
                and result.confidence is not None
                and result.confidence >= threshold
            )
            if deterministic or confident_jev:
                resolved = typesafe_decisions.decision_to_extract_dict(result)
                if resolved is not None:
                    return resolved
        return _extract_decision_llm(
            report, home, away, visitor=visitor)

    baseline = _extract_decision_llm(
        report, home, away, visitor=visitor)
    if mode == "shadow":
        _start_typesafe_shadow(
            typesafe_decisions.log_decision_shadow,
            report or "",
            baseline,
            name="typesafe-decision-shadow",
        )
    return baseline

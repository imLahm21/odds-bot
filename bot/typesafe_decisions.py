from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from . import config, focus

log = logging.getLogger("odds_bot.typesafe_decisions")
_LESSONS_DIR = Path(__file__).resolve().parents[1] / "rules" / "实战教训"
_NUMBER_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_CANDIDATE_ID_RE = re.compile(r"C\d{2,}", re.I)
_LEGACY_UNAVAILABLE_MARKERS = (
    "无报价", "未报价", "无直接报价", "数据异常", "盘口字段异常",
    "无法计算", "无法可靠计算", "不计算", "不纳入", "无数据", "跳过",
    "n/a",
)


def _frozen_map(value: Mapping | None = None) -> Mapping:
    return MappingProxyType(dict(value or {}))


@dataclass(frozen=True, slots=True)
class ChoiceJudgment:
    choice: str
    confidence: float
    probabilities: Mapping[str, float]
    requested_model: str
    actual_model: str
    request_id: str
    latency_ms: int
    token_usage: Mapping[str, int] = field(default_factory=_frozen_map)

    def __post_init__(self) -> None:
        object.__setattr__(self, "probabilities", _frozen_map(self.probabilities))
        object.__setattr__(self, "token_usage", _frozen_map(self.token_usage))


@dataclass(frozen=True, slots=True)
class LessonRouteJudgment:
    recommended: str
    candidates: tuple[str, ...]
    need_new_topic: bool
    confidence: float
    probabilities: Mapping[str, float]
    choice_judgment: ChoiceJudgment | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))
        object.__setattr__(self, "probabilities", _frozen_map(self.probabilities))


@dataclass(frozen=True, slots=True)
class DecisionCandidate:
    candidate_id: str
    play: str
    odds: float | None
    p_market: float | None
    p_final: float | None
    edge: float | None
    eligibility: str
    raw_row: str


@dataclass(frozen=True, slots=True)
class DecisionParseResult:
    selected_id: str | None
    is_pass: bool
    evidence: str
    stake: float | None
    candidates: tuple[DecisionCandidate, ...]
    source: str
    warnings: tuple[str, ...] = ()
    confidence: float | None = None
    probabilities: Mapping[str, float] = field(default_factory=_frozen_map)
    choice_judgment: ChoiceJudgment | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))
        object.__setattr__(self, "warnings", tuple(self.warnings))
        object.__setattr__(self, "probabilities", _frozen_map(self.probabilities))


def _value(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def typesafe_unavailable_reason() -> str | None:
    """Return a safe availability code without importing or constructing the SDK."""
    if not config.TYPESAFE_API_KEY:
        return "missing_api_key"
    try:
        from importlib.util import find_spec
        return None if find_spec("typesafe_sdk") is not None else "sdk_missing"
    except (ImportError, ValueError):
        return "sdk_missing"


def typesafe_available() -> bool:
    return typesafe_unavailable_reason() is None


def _token_usage(raw: Any) -> Mapping[str, int]:
    values: dict[str, int] = {}
    for name in ("input_tokens", "output_tokens"):
        value = _value(raw, name)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            values[name] = value
    return _frozen_map(values)


def _request_choice_result(
    state: Mapping[str, Any],
    criteria: Mapping[str, Any],
    instructions: str,
    *,
    question_id: str,
) -> tuple[ChoiceJudgment | None, str | None]:
    """Make one bounded Choice request. Returns only typed fields, never raw bodies."""
    if not config.TYPESAFE_API_KEY:
        return None, "missing_api_key"
    if not criteria or len(criteria) > 255:
        return None, "invalid_choice_criteria"

    started = time.perf_counter()
    try:
        from typesafe_sdk import Choice, RetryPolicy, TypeSafeClient
    except Exception:
        return None, "sdk_missing"

    # SDK debug output can include request and response bodies. Keep its logger silent.
    logging.getLogger("typesafe_sdk").disabled = True
    try:
        retry = RetryPolicy(
            max_retries=config.TYPESAFE_MAX_RETRIES,
            timeout=config.TYPESAFE_RETRY_BUDGET_SECONDS,
            http_statuses={408, 429, *range(500, 600)},
            api_connection_error=True,
            api_timeout_error=True,
        )
        client_args: dict[str, Any] = {
            "api_key": config.TYPESAFE_API_KEY,
            "model": config.TYPESAFE_MODEL,
            "timeout": config.TYPESAFE_HTTP_TIMEOUT_SECONDS,
            "retry": retry,
        }
        if config.TYPESAFE_BASE_URL:
            client_args["base_url"] = config.TYPESAFE_BASE_URL
        with TypeSafeClient(**client_args) as client:
            response = client.system_one(
                state=dict(state),
                questions={
                    question_id: Choice(
                        instructions=instructions,
                        criteria=dict(criteria),
                    )
                },
                model=config.TYPESAFE_MODEL,
            )

        answer_map = _value(response, "answers")
        answer = answer_map.get(question_id) if isinstance(answer_map, Mapping) else None
        if answer is None:
            answer_map = _value(response, "choices")
            answer = answer_map.get(question_id) if isinstance(answer_map, Mapping) else None
        if answer is None:
            return None, "missing_choice_answer"

        choice = _value(answer, "choice")
        confidence_raw = _value(answer, "confidence")
        probability_raw = _value(answer, "probabilities")
        if not isinstance(choice, str) or choice not in criteria:
            return None, "unknown_choice"
        try:
            confidence = float(confidence_raw)
        except (TypeError, ValueError):
            return None, "invalid_confidence"
        if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
            return None, "invalid_confidence"
        if not isinstance(probability_raw, Mapping):
            return None, "invalid_probabilities"

        probabilities: dict[str, float] = {}
        for option in criteria:
            if option not in probability_raw:
                return None, "incomplete_probabilities"
            try:
                probability = float(probability_raw[option])
            except (TypeError, ValueError):
                return None, "invalid_probabilities"
            if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
                return None, "invalid_probabilities"
            probabilities[option] = probability
        total = sum(probabilities.values())
        if abs(total - 1.0) > 0.03:
            return None, "invalid_probability_total"
        if probabilities[choice] + 1e-9 < max(probabilities.values()):
            return None, "choice_probability_mismatch"

        elapsed_ms = max(0, round((time.perf_counter() - started) * 1000))
        usage = _token_usage(_value(response, "usage"))
        return ChoiceJudgment(
            choice=choice,
            confidence=confidence,
            probabilities=_frozen_map(probabilities),
            requested_model=config.TYPESAFE_MODEL,
            actual_model=str(_value(response, "model") or config.TYPESAFE_MODEL),
            request_id=str(_value(response, "request_id") or ""),
            latency_ms=elapsed_ms,
            token_usage=usage,
        ), None
    except Exception as exc:
        # Exception text may contain service details or request data; log only its type.
        log.warning("TypeSafe 请求失败（%s）", type(exc).__name__)
        return None, f"request_error:{type(exc).__name__}"


def _extract_heading_section(text: str, heading_pattern: str) -> str | None:
    match = re.search(heading_pattern, text or "", re.I | re.M)
    if not match:
        return None
    tail = (text or "")[match.start():]
    next_heading = re.search(r"(?m)^###\s+", tail[match.end() - match.start():])
    if next_heading:
        end = match.end() + next_heading.start()
        return tail[:end - match.start()].strip()
    return tail.strip()


def _lesson_excerpt(review_report: str) -> str:
    patterns = (
        r"^###\s*4\s*[.．、]?\s*信号有效性复盘[^\r\n]*",
        r"^###\s*5\s*[.．、]?\s*经验教训[^\r\n]*",
    )
    parts = []
    for pattern in patterns:
        section = _extract_heading_section(review_report, pattern)
        if section:
            parts.append(strip_shadow_lean(section))
    return "\n\n".join(parts)


def _topic_dir(path: str | Path | None = None) -> Path:
    return Path(path) if path is not None else _LESSONS_DIR


def load_lesson_topics(
    topic_dir: str | Path | None = None,
) -> dict[str, dict[str, str]]:
    """Read only each feedback file's trigger condition and explicit guardrails."""
    topics: dict[str, dict[str, str]] = {}
    directory = _topic_dir(topic_dir)
    try:
        files = sorted(directory.glob("feedback_*.md"))
    except OSError:
        return topics
    for path in files:
        slug = path.stem.removeprefix("feedback_")
        try:
            body = path.read_text(encoding="utf-8")
        except OSError:
            continue
        trigger_match = re.search(
            r"(?ms)^>\s*\*\*触发条件\*\*：?(.*?)(?=\n\s*\n|\n## |\Z)", body)
        trigger = " ".join(
            line.strip().removeprefix("> ").strip()
            for line in trigger_match.group(1).splitlines()
        ) if trigger_match else ""
        guardrails = []
        for match in re.finditer(
            r"(?ms)^>\s*\*\*(?:前置过滤|排除边界|适用边界|不适用)\*\*：?(.*?)(?=\n\s*\n|\n## |\Z)",
            body,
        ):
            guardrails.append(" ".join(
                line.strip().removeprefix("> ").strip()
                for line in match.group(1).splitlines()
            ))
        topics[slug] = {
            "trigger": trigger,
            "exclusions": " ".join(item for item in guardrails if item),
        }
    return topics


def _coerce_topic_catalog(
    topic_catalog: Mapping[str, Any] | str | Path | None,
) -> dict[str, dict[str, str]]:
    if topic_catalog is None:
        return load_lesson_topics()
    if isinstance(topic_catalog, (str, Path)):
        return load_lesson_topics(topic_catalog)
    result: dict[str, dict[str, str]] = {}
    if not isinstance(topic_catalog, Mapping):
        return result
    for raw_slug, raw_value in topic_catalog.items():
        slug = str(raw_slug).strip()
        if not slug or slug == "__new_topic__":
            continue
        if isinstance(raw_value, Mapping):
            trigger = str(raw_value.get("trigger", "")).strip()
            exclusions = str(raw_value.get("exclusions", "")).strip()
        else:
            trigger = str(raw_value or "").strip()
            exclusions = ""
        result[slug] = {"trigger": trigger, "exclusions": exclusions}
    return result


def route_lesson_topic(
    review_report: str,
    topic_catalog: Mapping[str, Any] | str | Path | None,
    home: str,
    away: str,
    league: str,
) -> LessonRouteJudgment | None:
    """Choose among known lesson slugs using only review sections 4 and 5."""
    excerpt = _lesson_excerpt(review_report or "")
    topics = _coerce_topic_catalog(topic_catalog)
    if not excerpt or not topics or len(topics) >= 255:
        return None

    criteria: dict[str, Any] = {}
    for slug, detail in topics.items():
        criteria[slug] = {
            "trigger": detail["trigger"] or "No trigger condition recorded.",
            "exclusions": detail["exclusions"] or "No explicit exclusion recorded.",
        }
    criteria["__new_topic__"] = {
        "when": "The core lesson does not fit any listed existing topic.",
        "boundary": "Use only as a no-match choice. Do not invent a slug or a reason.",
    }
    state = {
        "match": {"home": home, "away": away, "league": league},
        "review_sections": excerpt,
        "topic_catalog": criteria,
    }
    judgment, _reason = _request_choice_result(
        state,
        criteria,
        "Which existing lesson topic best fits the core lesson in review sections "
        "4 and 5? Choose __new_topic__ only when none of the existing topics fits.",
        question_id="lesson_topic",
    )
    if judgment is None:
        return None

    ordered = sorted(
        ((slug, judgment.probabilities[slug]) for slug in topics),
        key=lambda item: item[1],
        reverse=True,
    )
    candidates = tuple(slug for slug, _ in ordered[:3])
    need_new = judgment.choice == "__new_topic__"
    recommended = "" if need_new else judgment.choice
    if not need_new and recommended not in topics:
        return None
    return LessonRouteJudgment(
        recommended=recommended,
        candidates=candidates,
        need_new_topic=need_new,
        confidence=judgment.confidence,
        probabilities=judgment.probabilities,
        choice_judgment=judgment,
    )
def extract_decision_section(report: str) -> str | None:
    """Return only section 8; never pass the surrounding match report to Jev."""
    return _extract_heading_section(report or "", _SECTION_8_RE)


def _plain(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "")
    return re.sub(r"\*\*|__|~~|\x60", "", value).strip()


def _header_key(value: str) -> str:
    return re.sub(r"[\s_\x60*]+", "", _plain(value)).lower()


def _split_pipe_row(line: str) -> list[str] | None:
    line = line.strip()
    if not line.startswith("|"):
        return None
    cells = line.strip("|").split("|")
    return [cell.strip() for cell in cells]


def _column_indexes(headers: list[str]) -> dict[str, int] | None:
    indexes: dict[str, int] = {}
    for index, raw in enumerate(headers):
        key = _header_key(raw)
        if key in {"id", "candidateid", "候选id", "候选编号"}:
            indexes.setdefault("id", index)
        elif "玩法" in key:
            indexes.setdefault("play", index)
        elif "赔率" in key:
            indexes.setdefault("odds", index)
        elif "p市场" in key or "pmarket" in key or "市场概率" in key:
            indexes.setdefault("p_market", index)
        elif "p最终" in key or "pfinal" in key or "最终概率" in key:
            indexes.setdefault("p_final", index)
        elif key == "edge" or key.startswith("edge"):
            indexes.setdefault("edge", index)
        elif "资格" in key or "eligibility" in key or "eligible" in key:
            indexes.setdefault("eligibility", index)
    required = {"play", "odds", "p_market", "p_final", "edge"}
    return indexes if required.issubset(indexes) else None


def _numeric_value(raw: str, *, percent: bool = False) -> float | None:
    text = unicodedata.normalize("NFKC", raw or "")
    has_percent = "%" in text or "％" in text
    text = text.replace("−", "-").replace("﹣", "-").replace("－", "-")
    text = text.replace("＋", "+").replace(",", "")
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    try:
        value = float(match.group(0))
    except ValueError:
        return None
    if has_percent or (
        percent
        and 1.0 < value <= 100.0
        and re.search(r"(?:全?[赢胜负输]|半[赢输]|走)\s*\d", text)
    ):
        value /= 100.0
    return value if math.isfinite(value) else None


def _eligibility(raw: str | None, odds_cell: str, row: str) -> str:
    status = _header_key(raw or "")
    row_key = unicodedata.normalize("NFKC", row).casefold()
    unavailable = any(
        marker.casefold() in row_key for marker in _LEGACY_UNAVAILABLE_MARKERS
    )
    suspicious = (
        "?" in odds_cell
        or "排除" in row
        or "疑似串市场" in row
        or "不可执行" in row
        or unavailable
    )
    if suspicious or "excluded" in row_key or any(
        token in status for token in ("excluded", "排除", "不合格")
    ):
        return "excluded"
    if raw is None or not status:
        return "eligible"
    if status in {"eligible", "合格", "可选"}:
        return "eligible"
    return "invalid"


@dataclass(frozen=True, slots=True)
class _TableLayout:
    header_index: int
    headers: list[str]
    columns: dict[str, int]
    rows: list[tuple[int, list[str]]]      # (line index, cells) of candidate rows
    table_lines: tuple[int, ...]           # every line index that belongs to the table
    error: str | None


def _table_layout(lines: list[str]) -> _TableLayout | None:
    """Locate the candidate table. Parser and rewriter share this, so row N here
    is always candidate C{N:02d} in both places."""
    for index, line in enumerate(lines):
        headers = _split_pipe_row(line)
        if not headers:
            continue
        columns = _column_indexes(headers)
        if columns is None:
            continue
        rows: list[tuple[int, list[str]]] = []
        table_lines = [index]
        error = None
        for offset in range(index + 1, len(lines)):
            cells = _split_pipe_row(lines[offset])
            if cells is None:
                if rows:
                    break
                continue
            table_lines.append(offset)
            if all(re.fullmatch(r":?-{3,}:?", _plain(cell)) for cell in cells):
                continue
            if len(cells) != len(headers):
                error = "table_column_count_mismatch"
                break
            if not any(cell.strip() for cell in cells):
                continue
            rows.append((offset, cells))
        return _TableLayout(index, headers, columns, rows,
                            tuple(table_lines), error)
    return None


def _table_rows(section: str) -> tuple[dict[str, int] | None,
                                       list[tuple[list[str], str]],
                                       str | None]:
    lines = section.splitlines()
    layout = _table_layout(lines)
    if layout is None:
        return None, [], "candidate_table_not_found"
    rows = [(cells, lines[offset].strip()) for offset, cells in layout.rows]
    return layout.columns, rows, layout.error


_SAME_AS_MARKET_RE = re.compile(
    r"^(?:[-—–]+(?:\s*[（(]\s*未融合\s*[)）])?"
    r"|=\s*p_?市场"
    r"|同(?:左|前|上|市场)?(?:\s*[,，、]\s*状态式.*)?"
    r"|(?:归一后)?不变"
    r"|未融合"
    r"|状态(?:式(?:微调|校准)?|模型)"
    r")$",
    re.I,
)


def _inherits_market_prob(raw: str) -> bool:
    return bool(_SAME_AS_MARKET_RE.fullmatch(_plain(raw)))


def _selected_fields(section: str) -> tuple[str | None, str]:
    plain = _plain(section)
    id_match = re.search(
        r"(?im)^\s*[-*]\s*选中候选\s*ID\s*[：:]\s*[\[【(（]*([A-Za-z0-9_-]+)",
        plain,
    )
    text_match = re.search(
        r"(?im)^\s*[-*]\s*选中项\s*[：:]\s*(.*)$",
        plain,
    )
    return (
        id_match.group(1).strip().upper() if id_match else None,
        text_match.group(1).strip() if text_match else "",
    )


def _looks_like_pass(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text or "")
    return bool(re.search(r"(?i)\bpass\b|空仓|不下注|无下注", normalized))


def _normalized_play(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").casefold()
    text = re.sub(r"\*\*|__|~~|\x60", "", text)
    return "".join(char for char in text if char.isalnum() or "\u3400" <= char <= "\u9fff")


def _extract_evidence(section: str) -> str:
    normalized = _plain(section)
    match = re.search(
        r"(?im)证据强度(?:与凯利分数)?\s*[：:]\s*([^\r\n]*(?:\r?\n\s*[-*]\s*[^\r\n]+)?)",
        normalized,
    )
    raw = (match.group(1) if match else "").strip()
    value = " ".join(line.strip() for line in raw.splitlines() if line.strip()).casefold()
    if re.search(r"\bstrong\b", value):
        return "strong"
    if re.search(r"\bmedium\b", value):
        return "medium"
    if re.search(r"\bweak\b", value):
        return "weak"
    if re.search(r"\bnone\b", value):
        return "none"
    cleaned = re.sub(
        r"^(?:[-*\s]|(?:本场|方向|盘口)?证据(?:强度)?(?:评定)?(?:为|属|取)?|[\s\[【「(（\"“”'’])+",
        "",
        value,
    )
    if re.match(r"^强(?:[\s,，.。;；:：/()\[【\]】「」\"“”'’—–-]|证据|档|$)", cleaned):
        return "strong"
    if re.match(
        r"^中(?:等(?:偏[强弱])?|强|偏[强弱])?(?:[\s,，.。;；:：/()\[【\]】「」\"“”'’—–-]|证据|档|k\b|$)",
        cleaned,
    ):
        return "medium"
    if re.match(
        r"^弱(?:至中(?:等)?|[~～-]\s*中|→无|证据)?(?:[\s,，.。;；:：/()\[【\]】「」\"“”'’—–-]|k\b|$)",
        cleaned,
    ):
        return "weak"
    if re.match(r"^(?:无|k\s*=\s*0|edge\s*[≤<=]+\s*0)", cleaned):
        return "none"
    inline = re.search(
        r"(?:证据(?:强度)?(?:评定)?(?:为|属)\s*[\[【「(（\"“”'’]*)(强|中(?:等|强)?|弱|无)",
        value,
    )
    if inline:
        hit = inline.group(1)
        return {"强": "strong", "弱": "weak", "无": "none"}.get(hit, "medium")
    if re.search(r"弱证据|证据偏弱|上限\s*k\s*=\s*1/8", value):
        return "weak"
    if (re.search(r"(?:实际|执行|取|[→>-])\s*k\s*=\s*0\b", value)
            and not re.search(r"k\s*=\s*1/[248]", value)):
        return "none"
    return "unknown"


def _extract_stake(section: str) -> tuple[float | None, bool]:
    lines = section.splitlines()
    for index, line in enumerate(lines):
        if not re.search(r"(?i)\*\*(?:模型初选)?注额(?:计算)?(?:\*\*\s*[：:]|\s*[：:])", line):
            continue
        block = [line]
        for following in lines[index + 1:]:
            if re.match(r"^\s*[-*]\s+\*\*[^*]+\*\*\s*[：:]", following):
                break
            block.append(following)
        text = "\n".join(block)
        if re.search(r"(?i)(?<![A-Za-z])(?:nan|inf(?:inity)?)(?![A-Za-z])", text):
            return None, True
        if _looks_like_pass(text):
            return 0.0, False
        cleaned_text = re.sub(
            r"[$￥¥]\s*100(?:\.0+)?\s*本金|本金\s*[$￥¥]\s*100(?:\.0+)?",
            "",
            text,
        )
        money = re.findall(
            r"(?:[$￥¥]\s*)([+-]?(?:\d[\d,]*(?:\.\d*)?|\.\d+))",
            cleaned_text,
        )
        if money:
            value = _numeric_value(money[-1])
            return value, value is None or value < 0
        value = _numeric_value(line.split("：", 1)[-1].split(":", 1)[-1])
        return value, value is not None and value < 0
    return None, False


def _invalid_parse(
    candidates: tuple[DecisionCandidate, ...],
    warnings: list[str],
    evidence: str,
    stake: float | None,
) -> DecisionParseResult:
    return DecisionParseResult(
        selected_id=None,
        is_pass=False,
        evidence=evidence,
        stake=stake,
        candidates=candidates,
        source="invalid",
        warnings=tuple(warnings),
    )


def parse_decision_section(report: str) -> DecisionParseResult | None:
    """Pure parser for section 8. Values are code-parsed and range-checked."""
    section = extract_decision_section(report)
    if not section:
        return None
    columns, rows, table_error = _table_rows(section)
    evidence = _extract_evidence(section)
    stake, bad_stake = _extract_stake(section)
    warnings: list[str] = []
    if bad_stake:
        warnings.append("invalid_stake")
    if columns is None or table_error:
        warnings.append(table_error or "candidate_table_not_found")
        return _invalid_parse((), warnings, evidence, stake)

    candidates: list[DecisionCandidate] = []
    ids_valid = True
    seen_ids: set[str] = set()
    for row_number, (cells, raw_row) in enumerate(rows, start=1):
        play = _plain(cells[columns["play"]])
        odds_cell = cells[columns["odds"]]
        explicit_id = (
            _plain(cells[columns["id"]]).upper()
            if "id" in columns else f"C{row_number:02d}"
        )
        expected_id = f"C{row_number:02d}"
        if (not _CANDIDATE_ID_RE.fullmatch(explicit_id)
                or explicit_id != expected_id
                or explicit_id in seen_ids):
            ids_valid = False
            warnings.append("invalid_or_nonsequential_candidate_id")
        seen_ids.add(explicit_id)

        odds = _numeric_value(odds_cell)
        p_market = _numeric_value(cells[columns["p_market"]], percent=True)
        p_final_cell = cells[columns["p_final"]]
        p_final = _numeric_value(p_final_cell, percent=True)
        if p_final is None and p_market is not None and _inherits_market_prob(p_final_cell):
            p_final = p_market
        edge = _numeric_value(cells[columns["edge"]], percent=True)
        eligibility_cell = (
            cells[columns["eligibility"]]
            if "eligibility" in columns else None
        )
        eligibility = _eligibility(eligibility_cell, odds_cell, raw_row)

        numeric_ok = (
            odds is not None and odds > 1.0
            and p_market is not None and 0.0 <= p_market <= 1.0
            and p_final is not None and 0.0 <= p_final <= 1.0
            and edge is not None and -1.0 <= edge <= odds - 1.0 + 0.05
        )
        if not numeric_ok:
            # Legacy reports sometimes list a market explicitly marked no-quote or
            # data-anomaly; it is not an executable candidate and may lack numbers.
            row_key = unicodedata.normalize("NFKC", raw_row).casefold()
            legacy_unavailable_row = (
                "eligibility" not in columns
                and any(marker.casefold() in row_key
                        for marker in _LEGACY_UNAVAILABLE_MARKERS)
            )
            if not legacy_unavailable_row:
                warnings.append(f"invalid_candidate_numbers:{explicit_id}")
                if eligibility == "eligible":
                    eligibility = "invalid"
        candidates.append(DecisionCandidate(
            candidate_id=explicit_id,
            play=play,
            odds=odds,
            p_market=p_market,
            p_final=p_final,
            edge=edge,
            eligibility=eligibility,
            raw_row=raw_row,
        ))

    candidate_tuple = tuple(candidates)
    if not candidates:
        return _invalid_parse(
            candidate_tuple, warnings + ["candidate_table_empty"], evidence, stake)
    if not ids_valid:
        return _invalid_parse(candidate_tuple, warnings, evidence, stake)
    if any(warning.startswith("invalid_candidate_numbers:")
           for warning in warnings):
        return _invalid_parse(candidate_tuple, warnings, evidence, stake)

    selected_id, selected_text = _selected_fields(section)
    selected: DecisionCandidate | None = None
    if selected_id:
        if selected_id == "NONE":
            return _invalid_parse(
                candidate_tuple, warnings + ["NONE_not_allowed_in_report"],
                evidence, stake)
        if selected_id == "PASS":
            return DecisionParseResult(
                selected_id="PASS", is_pass=True, evidence=evidence, stake=0.0,
                candidates=candidate_tuple, source="explicit_pass",
                warnings=tuple(warnings),
            )
        if "id" not in columns:
            return _invalid_parse(
                candidate_tuple, warnings + ["selected_id_without_id_column"],
                evidence, stake)
        selected = next(
            (candidate for candidate in candidates
             if candidate.candidate_id == selected_id),
            None,
        )
        if selected is None:
            return _invalid_parse(
                candidate_tuple, warnings + ["unknown_selected_id"],
                evidence, stake)
        if selected.eligibility != "eligible":
            return _invalid_parse(
                candidate_tuple, warnings + ["selected_candidate_not_eligible"],
                evidence, stake)

    eligible = [
        candidate for candidate in candidates
        if candidate.eligibility == "eligible"
    ]
    if not any(candidate.edge is not None and candidate.edge > 0
               for candidate in eligible):
        return DecisionParseResult(
            selected_id="PASS", is_pass=True, evidence=evidence, stake=0.0,
            candidates=candidate_tuple, source="deterministic_pass",
            warnings=tuple(warnings + ["no_positive_eligible_candidates"]),
        )
    if selected is not None:
        return DecisionParseResult(
            selected_id=selected.candidate_id, is_pass=False,
            evidence=evidence, stake=stake, candidates=candidate_tuple,
            source="explicit_id", warnings=tuple(warnings),
        )
    if _looks_like_pass(selected_text):
        return DecisionParseResult(
            selected_id="PASS", is_pass=True, evidence=evidence, stake=0.0,
            candidates=candidate_tuple, source="explicit_pass",
            warnings=tuple(warnings),
        )

    if selected_text:
        normalized = _normalized_play(selected_text)
        matches = [
            candidate for candidate in candidates
            if _normalized_play(candidate.play) == normalized
        ]
        if len(matches) == 1:
            selected = matches[0]
            if selected.eligibility == "eligible":
                return DecisionParseResult(
                    selected_id=selected.candidate_id, is_pass=False,
                    evidence=evidence, stake=stake, candidates=candidate_tuple,
                    source="exact_name", warnings=tuple(warnings),
                )
            return _invalid_parse(
                candidate_tuple, warnings + ["selected_candidate_not_eligible"],
                evidence, stake)
    return DecisionParseResult(
        selected_id=None,
        is_pass=False,
        evidence=evidence,
        stake=stake,
        candidates=candidate_tuple,
        source="ambiguous",
        warnings=tuple(warnings),
    )


def resolve_decision(report: str) -> DecisionParseResult | None:
    """Resolve an explicit or uniquely named choice, then use Jev only for ambiguity."""
    parsed = parse_decision_section(report)
    if parsed is None or parsed.source == "invalid":
        return None
    if parsed.selected_id is not None:
        return parsed
    if not parsed.candidates or any(
        candidate.eligibility == "invalid" for candidate in parsed.candidates
    ):
        return None

    criteria: dict[str, Any] = {}
    for candidate in parsed.candidates:
        criteria[candidate.candidate_id] = {
            "play": candidate.play,
            "eligibility": candidate.eligibility,
            "row": candidate.raw_row,
        }
    criteria["PASS"] = "The final section 8 decision explicitly says pass or empty stake."
    criteria["NONE"] = "The section does not identify one candidate or an explicit pass."
    section = strip_shadow_lean(extract_decision_section(report) or "")
    judgment, _reason = _request_choice_result(
        {"decision_section": section, "candidates": criteria},
        criteria,
        "Which candidate ID is the final selected wager in section 8? Choose PASS "
        "only when the final decision explicitly says pass or empty stake. Choose "
        "NONE when the section does not support one unambiguous answer.",
        question_id="decision_candidate",
    )
    if judgment is None:
        return None
    if judgment.choice == "NONE":
        return replace(
            parsed, selected_id=None, source="jev_none",
            confidence=judgment.confidence,
            probabilities=judgment.probabilities,
            choice_judgment=judgment,
            warnings=parsed.warnings + ("jev_selected_none",),
        )
    if judgment.choice == "PASS":
        return replace(
            parsed, selected_id="PASS", is_pass=True, stake=0.0,
            source="jev", confidence=judgment.confidence,
            probabilities=judgment.probabilities,
            choice_judgment=judgment,
        )
    selected = next(
        (candidate for candidate in parsed.candidates
         if candidate.candidate_id == judgment.choice),
        None,
    )
    if selected is None or selected.eligibility != "eligible":
        return replace(
            parsed, selected_id=None, source="invalid",
            confidence=judgment.confidence,
            probabilities=judgment.probabilities,
            choice_judgment=judgment,
            warnings=parsed.warnings + ("jev_selected_invalid_candidate",),
        )
    return replace(
        parsed, selected_id=selected.candidate_id, is_pass=False,
        source="jev", confidence=judgment.confidence,
        probabilities=judgment.probabilities,
        choice_judgment=judgment,
    )


def decision_to_extract_dict(result: DecisionParseResult) -> dict[str, Any] | None:
    """Copy the chosen row's values into analyzer.extract_decision's stable contract."""
    if result.source == "invalid" or "invalid_stake" in result.warnings:
        return None
    if result.is_pass or result.selected_id == "PASS":
        return {
            "pass": True, "play": "", "odds": 0.0, "edge": 0.0,
            "p_final": 0.0, "evidence": result.evidence,
            "stake": 0.0, "warnings": list(result.warnings),
        }
    selected = next(
        (candidate for candidate in result.candidates
         if candidate.candidate_id == result.selected_id),
        None,
    )
    if (selected is None or selected.eligibility != "eligible"
            or selected.odds is None or selected.odds <= 1.0
            or selected.edge is None or not math.isfinite(selected.edge)
            or selected.p_final is None
            or not 0.0 <= selected.p_final <= 1.0
            or result.stake is not None
            and (not math.isfinite(result.stake) or result.stake < 0)):
        return None
    return {
        "pass": False,
        "play": selected.play,
        "odds": selected.odds,
        "edge": selected.edge,
        "p_final": selected.p_final,
        "evidence": result.evidence,
        "stake": result.stake,
        "warnings": list(result.warnings),
    }


# ─── 生成时选中项：代码筛正 edge → Jev 在正 edge 候选 + PASS 中选 → 失败退回 edge 最高 ──
# Jev 只返回候选 ID；赔率/edge/p_final 一律从该行复制，k 与注额由代码按 SOP 7.5 算。

_SECTION_8_RE = r"^###\s*8(?:[.．、]|\s)\s*(?:投注决策|decision)[^\r\n]*"
_SECTION_7_RE = r"^###\s*7(?:[.．、]|\s)\s*最终精算结论[^\r\n]*"
_SECTION_7_MAX_CHARS = 6000
_DECISION_FINAL_RE = re.compile(
    r"(?m)^[ \t]*<!--[ \t]*decision_final[ \t]+(\{.*\})[ \t]*-->[ \t]*(?:\r?\n)?")
# 只供读取：最后一个定稿标记所在的物理行（与 scripts/backtest_reports.py 同口径；写稿仍用上面的正则）
_FINAL_MARKER_RE = re.compile(r"(?m)^[ \t]*<!--[ \t]*decision_final(?=[ \t{]|-->|$|\r)[^\r\n]*")
_FINAL_LINE_RE = re.compile(r"[ \t]*<!--[ \t]*decision_final[ \t]+(\{.*\})[ \t]*-->[ \t]*")
_EVIDENCE_LABELS = {
    "strong": "强", "medium": "中", "weak": "弱", "none": "无", "unknown": "未写明",
}
_FALLBACK_LABELS = {
    "jev_disabled": "未启用",
    "missing_api_key": "未配置 TYPESAFE_API_KEY",
    "sdk_missing": "未安装 TypeSafe SDK",
    "section_7_missing": "报告缺第 7 节结论",
    "no_confidence_threshold": "未配置 TYPESAFE_DECISION_MIN_CONFIDENCE",
    "low_confidence": "Jev 置信度低于阈值",
}


@dataclass(frozen=True, slots=True)
class DecisionSelection:
    selected_id: str                        # C01.. 或 PASS
    candidate: DecisionCandidate | None
    source: str                             # jev / jev_pass / edge_max / explore / no_positive_edge / low_quality / zero_kelly / zero_stake
    fallback_reason: str                    # Jev 未参与或未被采纳的原因码；采纳时为空
    evidence: str                           # 旧报告的证据强度；新报告等于生效的信号强度
    confidence_score: int | None            # 旧报告第 7 节置信度 0~100（新报告为 None）
    k: float
    stake: float
    candidates: tuple[DecisionCandidate, ...]
    positive_ids: tuple[str, ...]
    judgment: ChoiceJudgment | None = None
    signal: str | None = None               # 第 7 节信号强度（已按登记表封顶）；旧报告 None
    quality: int | None = None              # 第 7 节数据质量 0~100；旧报告 None
    tier: str = "pass"                      # value / explore / pass
    focus_modes: tuple[str, ...] = ()       # 自定义侧重模式（focus.MODES 的 key）
    focus_note: str = ""                    # 侧重对定稿做了什么调整（多条用「；」连接）
    lean: ShadowLean | None = None          # 第 7 节影子倾向（只记录，不参与任何选择）
    writer_model: str = ""                  # 实际出稿模型名（统计按模型拆开用）
    pricing_v2: Mapping[str, Any] | None = None   # 新版定价与观察记录（只增不改，缺失不写键）

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))
        object.__setattr__(self, "positive_ids", tuple(self.positive_ids))
        object.__setattr__(self, "focus_modes", tuple(self.focus_modes))


def extract_conclusion_section(report: str) -> str | None:
    return _extract_heading_section(report or "", _SECTION_7_RE)


def parse_report_confidence(report: str) -> int | None:
    """第 7 节「置信度」数值；兼容 `**72 / 100**`、`**74** / 100` 等写法。"""
    section = extract_conclusion_section(report)
    if not section:
        return None
    match = re.search(r"(?m)^\s*[-*]?\s*置信度\s*[：:]\s*(\d{1,3})", _plain(section))
    if not match:
        return None
    value = int(match.group(1))
    return value if 0 <= value <= 100 else None


_SIGNAL_WORDS = (("strong", "强"), ("medium", "中"), ("weak", "弱"), ("none", "无"))
_SIGNAL_RANK = {"none": 0, "weak": 1, "medium": 2, "strong": 3}


def parse_signal_strength(report: str) -> str | None:
    """第 7 节「信号强度：无/弱/中/强」→ none/weak/medium/strong；未写（旧报告）返回 None。"""
    section = extract_conclusion_section(report)
    if not section:
        return None
    match = re.search(r"(?m)^\s*[-*]?\s*信号强度\s*[：:]\s*(.*)$", _plain(section))
    if not match:
        return None
    value = match.group(1).strip().strip("[]【】「」()（）").strip().casefold()
    for key, word in _SIGNAL_WORDS:
        if value.startswith(word) or re.match(rf"{key}\b", value):
            return key
    return None


def parse_data_quality(report: str) -> int | None:
    """第 7 节「数据质量：85 / 100」→ 85；未写（旧报告）返回 None。"""
    section = extract_conclusion_section(report)
    if not section:
        return None
    match = re.search(r"(?m)^\s*[-*]?\s*数据质量\s*[：:]\s*\D{0,4}?(\d{1,3})", _plain(section))
    if not match:
        return None
    value = int(match.group(1))
    return value if 0 <= value <= 100 else None


# ─── 影子倾向（docs/置信度影子倾向计划.md）：只记录，不参与任何下注决定 ──────────
@dataclass(frozen=True, slots=True)
class ShadowLean:
    candidate_id: str      # 归一后的 C01..Cn
    play: str
    odds: float
    conf: int              # 50~100


_SHADOW_LEAN_LINE_RE = re.compile(r"(?m)^[ \t]*[-*]?[ \t]*\**影子倾向\**[ \t]*[：:].*(?:\r?\n)?")
_SHADOW_LEAN_FIELD_RE = re.compile(r"(?m)^\s*[-*]?\s*影子倾向\s*[：:]\s*(.*)$")
_SHADOW_LEAN_ID_RE = re.compile(r"(?<![A-Za-z0-9])[Cc](\d{1,2})(?!\d)")
_SHADOW_LEAN_CONF_RE = re.compile(r"置信度\s*[：:]?\s*(\d{1,3})")


def strip_shadow_lean(text: str) -> str:
    """去掉「影子倾向」行。凡是把报告交给会做选择的模型（Jev、串关抽取）之前都要先剥掉，
    保证影子倾向不影响任何下注决定。"""
    return _SHADOW_LEAN_LINE_RE.sub("", text or "")


def has_shadow_lean_line(report: str) -> bool:
    """第 7 节是否写了「影子倾向」行（不看内容；写「无」也算有）。"""
    section = extract_conclusion_section(report)
    return bool(section and _SHADOW_LEAN_FIELD_RE.search(_plain(section)))


def parse_shadow_lean(report: str, candidates) -> ShadowLean | None:
    """第 7 节「影子倾向：C01 …｜置信度 58 / 100」→ ShadowLean。
    只接受候选表里最靠前的两条让球行（主线两侧）；写「无」、缺行、ID 越界、
    置信度不在 [SHADOW_LEAN_CONF_MIN, SHADOW_LEAN_CONF_MAX] 时返回 None。"""
    section = extract_conclusion_section(report)
    if not section:
        return None
    match = _SHADOW_LEAN_FIELD_RE.search(_plain(section))
    if not match:
        return None
    value = match.group(1).strip()
    if re.match(r"^[\[【「(（]*无", value):
        return None
    id_match = _SHADOW_LEAN_ID_RE.search(value)
    conf_match = _SHADOW_LEAN_CONF_RE.search(value)
    if not id_match or not conf_match:
        return None
    candidate_id = f"C{int(id_match.group(1)):02d}"
    conf = int(conf_match.group(1))
    if not config.SHADOW_LEAN_CONF_MIN <= conf <= config.SHADOW_LEAN_CONF_MAX:
        return None
    main_line = [c for c in (candidates or ())
                 if _plain(c.play).startswith("让球")][:2]
    chosen = next((c for c in main_line if c.candidate_id == candidate_id), None)
    if chosen is None or chosen.odds is None or chosen.odds <= 1.0:
        return None
    return ShadowLean(candidate_id=candidate_id, play=_plain(chosen.play),
                      odds=float(chosen.odds), conf=conf)


def verified_hypothesis_count(path: str | Path | None = None) -> int:
    """假设登记表「三、登记表」里状态为「已验证」的行数。读不到文件时按 0 处理（最保守）。"""
    target = Path(path) if path else Path(__file__).resolve().parents[1] / config.HYPOTHESIS_REGISTRY
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return 0
    start = text.find("## 三、登记表")
    body = text[start:] if start >= 0 else ""
    count = 0
    for line in body.splitlines():
        cells = _split_pipe_row(line)
        if cells and cells[0].startswith("H-") and cells[-1].startswith("已验证"):
            count += 1
    return count


def effective_signal(signal: str | None) -> str | None:
    """登记表没有「已验证」假设时，信号强度最高只能是 weak（中/强需要已验证假设）。"""
    if signal is None:
        return None
    if _SIGNAL_RANK.get(signal, 0) > _SIGNAL_RANK["weak"] and verified_hypothesis_count() == 0:
        return "weak"
    return signal


def quality_factor(quality: int | None) -> float:
    value = config.QUALITY_DEFAULT if quality is None else quality
    for floor, factor in config.QUALITY_K_FACTORS:
        if value >= floor:
            return factor
    return 0.0


def kelly_fraction(signal: str | None, quality: int | None = None, *,
                   evidence: str = "unknown",
                   confidence_score: int | None = None) -> float:
    """SOP 7.5 第 4 条：k = 信号强度基础 k × 数据质量系数。

    旧格式报告（第 7 节无「信号强度」）回退：证据强度定 k，但过渡期上限压到 weak（1/8），
    证据强度「无」仍为 0；置信度 <60 分支保留（同样 ≤1/8）。"""
    if signal is not None:
        base = config.SIGNAL_BASE_K.get(signal, config.SIGNAL_BASE_K["none"])
        return base * quality_factor(quality)
    k_table = config.PARLAY_EVIDENCE_K
    k = k_table.get(evidence, k_table["medium"])
    k = min(k, k_table["weak"])
    if confidence_score is not None and confidence_score < 60:
        k = min(k, k_table["weak"])
    return k


def stake_for(candidate: DecisionCandidate, k: float) -> float:
    """注额 = 本金 × k × edge/(赔率−1)，截到单注上限，保留 1 位小数。"""
    if candidate.odds is None or candidate.odds <= 1.0 or candidate.edge is None:
        return 0.0
    raw = config.PARLAY_STAKE_BANKROLL * k * candidate.edge / (candidate.odds - 1.0)
    return round(max(0.0, min(raw, config.PARLAY_STAKE_CAP)), 1)


def _selection_pool(report: str) -> tuple[tuple[DecisionCandidate, ...], str] | None:
    """候选表 → (按行序重编号的候选, 证据强度)。模型写的「选中候选 ID」不参与此处判断。"""
    parsed = parse_decision_section(report)
    if parsed is None or not parsed.candidates:
        return None
    if any(warning in {"table_column_count_mismatch", "candidate_table_not_found"}
           for warning in parsed.warnings):
        return None
    candidates = tuple(
        replace(candidate, candidate_id=f"C{index:02d}")
        for index, candidate in enumerate(parsed.candidates, start=1)
    )
    return candidates, parsed.evidence


def _positive_candidates(
    candidates: tuple[DecisionCandidate, ...],
) -> list[DecisionCandidate]:
    # 解析时数字不合法的 eligible 行已被降为 invalid，这里只剩数字已校验的行
    return [
        candidate for candidate in candidates
        if candidate.eligibility == "eligible"
        and candidate.odds is not None and candidate.odds > 1.0
        and candidate.p_final is not None
        and candidate.edge is not None and candidate.edge > 0
    ]


def _request_selection(
    report: str,
    positives: list[DecisionCandidate],
    home: str,
    away: str,
    league: str,
    confidence_score: int | None,
    signal: str | None = None,
    quality: int | None = None,
    extra: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[ChoiceJudgment | None, str | None]:
    # 喂给 Jev 的第 7 节先剥掉影子倾向行：影子倾向只记录，不得影响选中项
    conclusion = strip_shadow_lean(extract_conclusion_section(report) or "").strip()
    if not conclusion:
        return None, "section_7_missing"
    criteria: dict[str, Any] = {
        candidate.candidate_id: {
            "play": candidate.play,
            "odds": round(candidate.odds, 3),
            "edge": f"{candidate.edge:+.1%}",
            "p_final": f"{candidate.p_final:.1%}",
            **dict((extra or {}).get(candidate.candidate_id, {})),
        }
        for candidate in positives
    }
    criteria["PASS"] = {
        "when": "Every candidate contradicts the section 7 direction, or the "
                "section 7 risk notes explicitly argue against each of them.",
        "boundary": "A thin but positive edge alone is not a reason to pass. "
                    "A market whose section 7 judgment is 无倾向 (no lean) has no "
                    "direction, so its candidates do not contradict section 7.",
    }
    state = {
        "match": {"home": home, "away": away, "league": league},
        "section_7_conclusion": conclusion[:_SECTION_7_MAX_CHARS],
        "candidates": criteria,
    }
    if signal is not None:
        state["signal_strength"] = signal
        state["data_quality"] = quality
    else:
        state["report_confidence"] = confidence_score
    return _request_choice_result(
        state,
        criteria,
        "Every listed candidate is a section 8 wager whose positive edge was "
        "computed and checked by code. Using the section 7 final conclusion "
        "(direction per market, signal strength, key evidence, risks), which single "
        "candidate should be the wager? Prefer the candidate whose side and market "
        "agree with the section 7 judgments and key evidence; a market judged "
        "无倾向 (no lean) neither supports nor contradicts its candidates, so judge "
        "those on edge alone; among equally consistent candidates prefer the higher "
        "edge. Choose PASS only when every candidate contradicts a section 7 "
        "direction.",
        question_id="decision_select",
    )


def select_decision(
    report: str,
    home: str = "",
    away: str = "",
    league: str = "",
    *,
    min_confidence: float | None,
    use_jev: bool = True,
    explore_allowed: bool = True,
    modes: tuple[str, ...] = (),
    writer_model: str = "",
) -> DecisionSelection | None:
    """三档决策（SOP 7.5 第 6 条）：
      价值注 —— 有 eligible 且 edge>0 的候选：Jev 在正 edge 候选 + PASS 中选；
                Jev 失败/低置信度 → edge 最高的正值项；k = 信号强度 × 数据质量；
      探索注 —— 无正 edge 但有 eligible 候选 edge ≥ EXPLORE_MIN_EDGE：取 edge 最高的一项，
                固定平注 EXPLORE_STAKE，不调 Jev（explore_allowed=False 时跳过，如已达日上限）；
      空仓   —— 以上都不满足，或数据质量 < QUALITY_MIN_TO_BET。
    modes（自定义侧重，见 bot/focus.py）：
      ou           —— 价值档/探索档有大小球候选时只在其中选，没有则按常规；
      aggressive   —— 价值注 k ×FOCUS_AGGRESSIVE_K_MULT，上限 FOCUS_K_MAX；
      conservative —— 价值注 k ×FOCUS_CONSERVATIVE_K_MULT，且不下探索注。
    任何模式都不绕过数据质量门槛。modes=() 时与未加侧重前完全一致。
    影子倾向（第 7 节）只解析后放进结果供 decision_final 记录，任何分支都不读它；
    writer_model 同样只记录。
    候选表无法解析时返回 None（报告保持原样，串关抽取走既有 fallback）。"""
    pool = _selection_pool(report)
    if pool is None:
        return None
    modes = tuple(modes or ())
    candidates, evidence = pool
    lean = (parse_shadow_lean(report, candidates)
            if config.SHADOW_LEAN_MODE == "on" else None)
    raw_signal = parse_signal_strength(report)
    signal = effective_signal(raw_signal)
    quality = parse_data_quality(report) if raw_signal is not None else None
    confidence_score = None if raw_signal is not None else parse_report_confidence(report)
    positives = _positive_candidates(candidates)
    common = {
        "evidence": signal if signal is not None else evidence,
        "confidence_score": confidence_score,
        "candidates": candidates,
        "positive_ids": tuple(c.candidate_id for c in positives),
        "signal": signal,
        "quality": quality,
        "focus_modes": modes,
        "lean": lean,                     # 只记录：下面任何分支都不得读取
        "writer_model": writer_model or "",
    }
    notes: list[str] = []

    def make(**kwargs: Any) -> DecisionSelection:
        return DecisionSelection(focus_note="；".join(notes), **kwargs, **common)

    if quality is not None and quality < config.QUALITY_MIN_TO_BET:
        return make(selected_id="PASS", candidate=None, source="low_quality",
                    fallback_reason="", k=0.0, stake=0.0)
    if "conservative" in modes:
        explore_allowed = False
    if not positives:
        explore = None
        if explore_allowed:
            if "ou" in modes:
                explore = _explore_candidate(
                    tuple(c for c in candidates if focus.is_ou_play(c.play)))
                notes.append("大小球重点：仅在大小球候选中选定" if explore is not None
                             else "大小球重点：大小球无合格候选，按常规选定")
            if explore is None:
                explore = _explore_candidate(candidates)
        elif "conservative" in modes:
            notes.append("保守口径：不下探索注")
        if explore is not None:
            return make(selected_id=explore.candidate_id, candidate=explore,
                        source="explore", fallback_reason="", k=0.0,
                        stake=round(config.EXPLORE_STAKE, 1), tier="explore")
        return make(selected_id="PASS", candidate=None, source="no_positive_edge",
                    fallback_reason="", k=0.0, stake=0.0)

    if "ou" in modes:
        ou_positives = [c for c in positives if focus.is_ou_play(c.play)]
        if ou_positives:
            positives = ou_positives          # Jev 与 edge 最高规则都只在大小球候选里选
            notes.append("大小球重点：仅在大小球候选中选定")
        else:
            notes.append("大小球重点：大小球无合格候选，按常规选定")

    judgment: ChoiceJudgment | None = None
    reason: str | None = "jev_disabled"
    if use_jev:
        judgment, reason = _request_selection(
            report, positives, home, away, league, confidence_score,
            signal=signal, quality=quality)

    chosen: DecisionCandidate | None = None
    source = "edge_max"
    fallback = reason or ""
    if judgment is not None:
        if min_confidence is None:
            fallback = "no_confidence_threshold"
        elif judgment.confidence < min_confidence:
            fallback = "low_confidence"
        elif judgment.choice == "PASS":
            return make(
                selected_id="PASS", candidate=None, source="jev_pass",
                fallback_reason="", k=0.0, stake=0.0, judgment=judgment)
        else:
            chosen = next(
                (c for c in positives if c.candidate_id == judgment.choice), None)
            if chosen is None:
                fallback = "unknown_choice"
            else:
                source, fallback = "jev", ""
    if chosen is None:
        if _model_pick_is_pass(report):
            return make(
                selected_id="PASS", candidate=None, source="model_pass",
                fallback_reason=fallback, k=0.0, stake=0.0, judgment=judgment)
        chosen = max(positives, key=lambda c: c.edge)   # 并列取表中靠前者

    k = kelly_fraction(signal, quality, evidence=evidence,
                       confidence_score=confidence_score)
    if "aggressive" in modes:
        # 上限只封顶加倍后的值，不会把原本已更高的 k 压低
        k = min(k * config.FOCUS_AGGRESSIVE_K_MULT, max(config.FOCUS_K_MAX, k))
        notes.append(f"激进口径：凯利分数 ×{config.FOCUS_AGGRESSIVE_K_MULT:g}"
                     f"（上限 {_k_label(config.FOCUS_K_MAX)}）")
    if "conservative" in modes:
        k = k * config.FOCUS_CONSERVATIVE_K_MULT
        notes.append(f"保守口径：凯利分数 ×{config.FOCUS_CONSERVATIVE_K_MULT:g}，不下探索注")
    if k <= 0:
        return make(
            selected_id="PASS", candidate=None, source="zero_kelly",
            fallback_reason=fallback, k=0.0, stake=0.0, judgment=judgment)
    stake = stake_for(chosen, k)
    if stake <= 0:                    # 薄 edge × 高赔率：注额舍入到 $0.0，等同空仓
        return make(
            selected_id="PASS", candidate=None, source="zero_stake",
            fallback_reason=fallback, k=k, stake=0.0, judgment=judgment)
    return make(
        selected_id=chosen.candidate_id, candidate=chosen, source=source,
        fallback_reason=fallback, k=k, stake=stake,
        judgment=judgment, tier="value")


def _explore_candidate(
    candidates: tuple[DecisionCandidate, ...],
) -> DecisionCandidate | None:
    """探索注候选：eligible、数字完整、edge ≥ EXPLORE_MIN_EDGE 中 edge 最高者（并列取靠前）。"""
    if config.EXPLORE_MODE != "on" or config.EXPLORE_STAKE <= 0:
        return None
    pool = [
        candidate for candidate in candidates
        if candidate.eligibility == "eligible"
        and candidate.odds is not None and candidate.odds > 1.0
        and candidate.p_final is not None
        and candidate.edge is not None and candidate.edge >= config.EXPLORE_MIN_EDGE
    ]
    return max(pool, key=lambda c: c.edge) if pool else None


def _k_label(k: float) -> str:
    for label, value in (("1/2", 0.5), ("1/4", 0.25), ("1/8", 0.125), ("0", 0.0)):
        if abs(k - value) < 1e-9:
            return label
    return f"{k:g}"


def _fallback_label(reason: str) -> str:
    if reason.startswith("request_error:"):
        return f"调用失败（{reason.split(':', 1)[1]}）"
    return _FALLBACK_LABELS.get(reason, reason or "未知原因")


def _focus_k_tail(raw_k: float, k: float) -> str:
    """k 被侧重口径调整过时，注额说明末尾补「；侧重口径 ×倍数 → k=…」，便于对数。"""
    if raw_k <= 0 or abs(k - raw_k) < 1e-12:
        return ""
    return f"；侧重口径 ×{k / raw_k:g} → k={k:g}"


def _selection_block(selection: DecisionSelection) -> list[str]:
    """第 8 节最终选定段（代码写入，替代模型初选）。"""
    judgment = selection.judgment
    jev_note = (
        f"{judgment.actual_model}，置信度 {judgment.confidence:.2f}"
        if judgment else ""
    )
    n_pos = len(selection.positive_ids)
    if selection.source == "jev":
        source_line = f"Jev（{jev_note}）在 {n_pos} 个正 edge 候选 + PASS 中选定"
    elif selection.source == "jev_pass":
        source_line = f"Jev（{jev_note}）判定 PASS：正 edge 候选均与第 7 节结论不一致"
    elif selection.source == "no_positive_edge":
        source_line = "代码判定：无符合条件且 edge>0 的候选，直接 pass（未调用 Jev）"
    elif selection.source == "explore":
        source_line = (f"探索注：无正 edge，取 edge ≥ {config.EXPLORE_MIN_EDGE:+.0%} 的最高项，"
                       f"固定平注，用于收集样本（未调用 Jev）")
    elif selection.source == "low_quality":
        source_line = (f"代码判定：数据质量 {selection.quality} < {config.QUALITY_MIN_TO_BET}，"
                       f"本场空仓（未调用 Jev）")
    elif selection.source == "zero_stake":
        source_line = (f"选定项 edge 过薄，按 k={_k_label(selection.k)} 算出的注额舍入为 0，"
                       f"不下注")
    elif selection.source == "table_mismatch":
        source_line = "代码判定：第 8 节候选表与程序表不一致，本场空仓（未调用 Jev，不沿用正文金额）"
    elif selection.source == "pricing_failed":
        source_line = "新版定价或定稿不可用，本场空仓，未采用模型初选金额"
    elif selection.source == "v2_blocked":
        source_line = (f"新版规则 {V2_POLICY}：正 edge 候选均未通过稳健性条件，本场空仓"
                       "（未调用 Jev，不转探索）")
    else:
        fallback = _fallback_label(selection.fallback_reason)
        if judgment and selection.fallback_reason in {"low_confidence",
                                                      "no_confidence_threshold"}:
            fallback += f"；Jev 选 {judgment.choice}，{jev_note}"
        if selection.source == "zero_kelly":
            source_line = (f"证据强度=无（k=0），不下注（edge 最高规则；"
                           f"Jev 未参与：{fallback}）")
        elif selection.source == "model_pass":
            source_line = f"保留模型初选 PASS（Jev 未参与：{fallback}）"
        else:
            source_line = f"代码 edge 最高规则（Jev 未参与：{fallback}）"

    lines = [f"- **选中候选 ID**：{selection.selected_id}"]
    candidate = selection.candidate
    if candidate is None:
        lines.append("- **选中项**：pass，空仓")
    else:
        lines.append(
            f"- **选中项**：{candidate.play} @ {candidate.odds:.2f}"
            f"（edge {candidate.edge:+.1%}，p_最终 {candidate.p_final:.1%}）")
    lines.append(f"- **决策来源**：{source_line}")
    v2_line = _v2_basis_line(selection)
    if v2_line:
        lines.append(v2_line)
    if selection.focus_note:
        lines.append(f"- **侧重调整**：{selection.focus_note}")
    if candidate is None:
        lines.append("- **注额**：pass，空仓")
    elif _is_v2(selection):
        amount = (selection.pricing_v2 or {}).get("observation", {}).get("amount") or {}
        quality = selection.quality if selection.quality is not None else config.QUALITY_DEFAULT
        lines.append(
            f"- **注额**：${selection.stake:.2f}（价值注；k={selection.k:g}（候选生效信号"
            f"{_EVIDENCE_LABELS.get(selection.signal, selection.signal)} × 数据质量 {quality}）；"
            f"本金 {config.PARLAY_STAKE_BANKROLL:.0f}×k×五态凯利比例 {amount.get('fraction', 0):.4f}，"
            "已截单注上限，按分向下取整；参考额，未核实成交条件）")
    elif selection.tier == "explore":
        lines.append(
            f"- **注额**：${selection.stake:.1f}"
            f"（探索注，固定平注；期望收益为负，不可串关，记账时与价值注分开）")
    elif selection.signal is not None:
        quality = selection.quality if selection.quality is not None else config.QUALITY_DEFAULT
        base = config.SIGNAL_BASE_K.get(selection.signal, config.SIGNAL_BASE_K["none"])
        raw_k = base * quality_factor(selection.quality)
        focus_tail = _focus_k_tail(raw_k, selection.k)
        lines.append(
            f"- **注额**：${selection.stake:.1f}"
            f"（价值注；k={_k_label(base)}（信号强度"
            f"{_EVIDENCE_LABELS.get(selection.signal, selection.signal)}）"
            f"×{quality_factor(selection.quality):g}（数据质量 {quality}）"
            f"={(raw_k if focus_tail else selection.k):g}"
            f"；本金 {config.PARLAY_STAKE_BANKROLL:.0f}×k×edge/(赔率−1)，已截单注上限"
            f"{focus_tail}）")
    else:
        # 旧格式报告：证据强度定 k，过渡期上限 1/8
        raw_k = kelly_fraction(None, None, evidence=selection.evidence,
                               confidence_score=selection.confidence_score)
        focus_tail = _focus_k_tail(raw_k, selection.k)
        lines.append(
            f"- **注额**：${selection.stake:.1f}"
            f"（k={_k_label(raw_k if focus_tail else selection.k)}，证据强度"
            f"{_EVIDENCE_LABELS.get(selection.evidence, selection.evidence)}，过渡期上限 1/8"
            + (f"，置信度 {selection.confidence_score}" if selection.confidence_score is not None else "")
            + f"；本金 {config.PARLAY_STAKE_BANKROLL:.0f}×k×edge/(赔率−1)，"
              f"已截单注上限{focus_tail}）")
    payload = {
        "schema": "decision_final/1",
        "selected_id": selection.selected_id,
        "tier": selection.tier if candidate is not None else "pass",
        "signal": selection.signal,
        "quality": selection.quality,
        "pass": candidate is None,
        "play": candidate.play if candidate else "",
        "odds": round(candidate.odds, 6) if candidate else 0.0,
        "edge": round(candidate.edge, 6) if candidate else 0.0,
        "p_final": round(candidate.p_final, 6) if candidate else 0.0,
        "evidence": selection.evidence,
        "k": selection.k,
        "stake": selection.stake,
        "source": selection.source,
        "fallback_reason": selection.fallback_reason,
        "jev_confidence": judgment.confidence if judgment else None,
    }
    if selection.focus_modes:
        # 只增不改（schema 仍为 decision_final/1）；无侧重时不写，预设精算报告逐字不变
        payload["focus"] = list(selection.focus_modes)
    # 影子倾向与出稿模型：只增不改，缺失时不写键；可见文字行不加任何内容
    if selection.lean is not None:
        payload["lean"] = {"id": selection.lean.candidate_id, "play": selection.lean.play,
                           "odds": round(selection.lean.odds, 6), "conf": selection.lean.conf}
    if selection.writer_model:
        payload["writer_model"] = selection.writer_model
    if selection.pricing_v2 is not None:
        payload["pricing_v2"] = selection.pricing_v2
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).replace("-->", "--\\u003e")
    # 注释放在段首：放在注额行之后会被注额解析当作续行（含 "pass" 字样）
    return [f"<!-- decision_final {body} -->"] + lines


def _is_v2(selection: DecisionSelection) -> bool:
    obs = (selection.pricing_v2 or {}).get("observation") or {}
    return obs.get("strategy") == "v2_active"


def _pct_text(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:+.1f}%".replace("-", "−")


def _v2_basis_line(selection: DecisionSelection) -> str:
    """新版正式定稿的可见依据行：选中项的基线/最终 edge、换中位价、压力与留一；PASS 时列离入池最近的一项。"""
    if not _is_v2(selection):
        return ""
    pricing = selection.pricing_v2 or {}
    obs = pricing.get("observation") or {}
    rows = {r["id"]: r for r in pricing.get("rows") or []}
    head = (f"新版程序池（规则 {obs.get('policy', V2_POLICY)}）：原始正值 {len(obs.get('raw_positive') or [])} 项，"
            f"通过 {len(obs.get('passed') or [])} 项")
    row = rows.get(selection.selected_id)
    if row is None:
        near = obs.get("closest") or {}
        if near:
            head += (f"；最近一项 {near.get('id')} edge {_pct_text(near.get('edge_final'))}"
                     f"（{'、'.join(near.get('reasons') or []) or '已通过'}）")
        elif not rows:
            head += "；无可定价行，数据不足"
        return f"- **定价依据**：{head}"
    return (f"- **定价依据**：{head}；{row['id']} 取 {row['book']} @{row['odds_ref']:.2f}，"
            f"基线 edge {_pct_text(row['edge_base'])} → 最终 {_pct_text(row['edge_final'])}"
            f"（{row.get('label')}）；换中位价 {_pct_text(row.get('edge_at_median'))}、"
            f"−2% 压力 {_pct_text(row.get('edge_stress'))}、留一 {_pct_text(row.get('edge_loo'))}")


_MODEL_PICK_LABELS = (
    (re.compile(r"^(\s*[-*]\s*)\*\*选中项\*\*"), r"\1**模型初选**"),
    (re.compile(r"^(\s*[-*]\s*)\*\*选中项\s*([：:])\s*(.*?)\*\*"), r"\1**模型初选**\2 \3"),
    (re.compile(r"^(\s*[-*]\s*)\*\*注额(?:计算)?\*\*"), r"\1**模型初选注额**"),
    (re.compile(r"^(\s*[-*]\s*)\*\*注额(?:计算)?\s*([：:])\s*(.*?)\*\*"), r"\1**模型初选注额**\2 \3"),
)
_MODEL_SELECTED_ID_RE = re.compile(r"^\s*[-*]\s*\*\*选中候选\s*ID(?:\*\*|\s*[：:])")
# 代码写入的最终选定段（紧跟 decision_final 注释的四行）
_PRIOR_BLOCK_LINE_RE = re.compile(
    r"^- \*\*(?:选中候选 ID|选中项|决策来源|侧重调整|注额|定价依据)\*\*：")


def _strip_prior_selection_block(section: str) -> str:
    lines = (section or "").split("\n")
    prior_block: set[int] = set()
    for index, line in enumerate(lines):
        if not _DECISION_FINAL_RE.match(line + "\n"):
            continue
        prior_block.add(index)
        follow = index + 1
        while follow < len(lines) and _PRIOR_BLOCK_LINE_RE.match(lines[follow]):
            prior_block.add(follow)
            follow += 1
        if follow < len(lines) and not lines[follow].strip():
            prior_block.add(follow)
    return "\n".join(
        line for index, line in enumerate(lines) if index not in prior_block
    )


def _model_pick_is_pass(report: str) -> bool:
    section = extract_decision_section(report or "")
    if not section:
        return False
    cleaned = _strip_prior_selection_block(section)
    selected_id, selected_text = _selected_fields(cleaned)
    if selected_id == "PASS" or _looks_like_pass(selected_text):
        return True
    plain = _plain(cleaned)
    model_match = re.search(
        r"(?im)^\s*[-*]\s*模型初选\s*[：:]\s*(.*)$",
        plain,
    )
    return bool(model_match and _looks_like_pass(model_match.group(1)))


def _section_span(report: str) -> tuple[int, int] | None:
    match = re.search(_SECTION_8_RE, report, re.I | re.M)
    if not match:
        return None
    rest = report[match.end():]
    following = re.search(r"(?m)^###\s+", rest)
    end = match.end() + (following.start() if following else len(rest))
    return match.start(), end


def apply_selection(report: str, selection: DecisionSelection) -> str:
    """把代码/Jev 的最终选定写回第 8 节：
    · 候选表 ID 列归一为 C01..Cn（缺列则补），与 selected_id 对应；
    · 模型原「选中项/注额」改名为「模型初选/模型初选注额」，删去其「选中候选 ID」；
    · 表后插入最终选定段 + 机器可读的 decision_final 注释；
    · 已有代码写入的最终选定段先整段移除，重复调用结果不叠加。"""
    report = report or ""
    span = _section_span(report)
    if span is None:
        return report
    start, end = span
    lines = report[start:end].split("\n")
    layout = _table_layout(lines)
    if layout is None or layout.error:
        return report
    prior_block: set[int] = set()
    for index, line in enumerate(lines):
        if not _DECISION_FINAL_RE.match(line + "\n"):
            continue
        prior_block.add(index)
        follow = index + 1
        while follow < len(lines) and _PRIOR_BLOCK_LINE_RE.match(lines[follow]):
            prior_block.add(follow)
            follow += 1
        if follow < len(lines) and not lines[follow].strip():
            prior_block.add(follow)

    has_id = "id" in layout.columns
    row_numbers = {offset: n for n, (offset, _) in enumerate(layout.rows, start=1)}
    table_set = set(layout.table_lines)
    table_end = layout.table_lines[-1]
    output: list[str] = []
    for index, line in enumerate(lines):
        if index in prior_block:
            continue
        if index in table_set:
            cells = _split_pipe_row(line) or []
            if index == layout.header_index:
                if not has_id:
                    cells.insert(0, "ID")
            elif index in row_numbers:
                row_id = f"C{row_numbers[index]:02d}"
                if has_id:
                    cells[layout.columns["id"]] = row_id
                else:
                    cells.insert(0, row_id)
            elif all(re.fullmatch(r":?-{3,}:?", _plain(c)) for c in cells):
                if not has_id:
                    cells.insert(0, "----")
            else:
                continue                      # 全空行不计编号，直接丢弃
            output.append("| " + " | ".join(cells) + " |")
            if index == table_end:
                output.append("")
                output.extend(_selection_block(selection))
                if index + 1 < len(lines) and lines[index + 1].strip():
                    output.append("")
            continue
        if _MODEL_SELECTED_ID_RE.match(line):
            continue
        for pattern, replacement in _MODEL_PICK_LABELS:
            line = pattern.sub(replacement, line)
        output.append(line)
    return report[:start] + "\n".join(output) + report[end:]


def read_final_payload(report: str) -> dict[str, Any] | None:
    """最后一条 decision_final/1 的完整字典（末条损坏不回退到更早的定稿）；没有或不合法返回 None。
    研究功能必须读完整 payload，不用会精简字段的 read_final_decision，也不调 extract_decision。
    先定位最后一个定稿标记所在的物理行，再只解析这一行；末条被截断时返回 None，不恢复更早的选项。"""
    markers = list(_FINAL_MARKER_RE.finditer((report or "").lstrip("\ufeff")))
    if not markers:
        return None
    line = _FINAL_LINE_RE.fullmatch(markers[-1].group(0))
    if line is None:
        return None
    try:
        data = json.loads(line.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("schema") != "decision_final/1":
        return None
    return data


def read_final_decision(report: str) -> dict[str, Any] | None:
    """读取 apply_selection 写入的 decision_final，转成 extract_decision 契约。
    字段缺失或越界一律返回 None，由调用方走既有解析/LLM 路径。"""
    data = read_final_payload(report)
    if data is None:
        return None
    evidence = data.get("evidence")
    if evidence not in _EVIDENCE_LABELS:
        return None

    def number(key: str) -> float | None:
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        value = float(value)
        return value if math.isfinite(value) else None

    stake = number("stake")
    if data.get("tier") == "explore":
        # 探索注不可串关：对串关抽取一律视同 pass（保留玩法与注额供展示）
        return {
            "pass": True, "play": str(data.get("play") or ""),
            "odds": number("odds") or 0.0, "edge": number("edge") or 0.0,
            "p_final": number("p_final") or 0.0, "evidence": evidence,
            "stake": stake or 0.0, "tier": "explore",
            "warnings": ["explore_tier_not_parlayable"],
        }
    if data.get("pass") is True:
        return {
            "pass": True, "play": "", "odds": 0.0, "edge": 0.0,
            "p_final": 0.0, "evidence": evidence, "stake": 0.0, "warnings": [],
        }
    odds, edge, p_final = number("odds"), number("edge"), number("p_final")
    play = data.get("play")
    if (data.get("pass") is not False or not isinstance(play, str) or not play
            or odds is None or odds <= 1.0
            or edge is None or edge <= 0
            or p_final is None or not 0.0 <= p_final <= 1.0
            or stake is None or stake < 0):
        return None
    return {
        "pass": False, "play": play, "odds": odds, "edge": edge,
        "p_final": p_final, "evidence": evidence, "stake": stake,
        "warnings": [],
    }


def read_pricing_v2(report: str) -> dict[str, Any] | None:
    """最后一条 decision_final 里的 pricing_v2 对象；没有或不合法返回 None。"""
    data = read_final_payload(report)
    if data is None:
        return None
    pricing = data.get("pricing_v2")
    return pricing if isinstance(pricing, dict) else None


def _case_hash(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


def _log_shadow(record: dict[str, Any]) -> None:
    log.info(
        "TYPESAFE_SHADOW %s",
        json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
    )


def log_lesson_shadow(
    review_report: str,
    baseline: Mapping[str, Any] | None,
) -> None:
    """Run after the baseline route and log only a hash and typed comparison fields."""
    excerpt = _lesson_excerpt(review_report or "")
    judgment = route_lesson_topic(review_report, None, "", "", "")
    baseline_choice = ""
    baseline_new = False
    if isinstance(baseline, Mapping):
        baseline_new = bool(baseline.get("need_new_topic"))
        baseline_choice = (
            "__new_topic__" if baseline_new
            else str(baseline.get("recommended") or "")
        )

    typesafe_choice = ""
    top3: list[str] = []
    confidence: float | None = None
    probabilities: Mapping[str, float] = {}
    metadata: ChoiceJudgment | None = None
    fallback_reason = ""
    if judgment is None:
        fallback_reason = "no_valid_typesafe_judgment"
    else:
        typesafe_choice = (
            "__new_topic__" if judgment.need_new_topic else judgment.recommended
        )
        top3 = list(judgment.candidates)
        confidence = judgment.confidence
        probabilities = judgment.probabilities
        metadata = judgment.choice_judgment

    agreement = None
    if isinstance(baseline, Mapping) and judgment is not None:
        agreement = (
            baseline_new == judgment.need_new_topic
            and (baseline_new or baseline_choice == judgment.recommended)
        )
    _log_shadow({
        "feature": "lesson",
        "case_hash": _case_hash(excerpt),
        "baseline_choice": baseline_choice,
        "typesafe_choice": typesafe_choice,
        "top3": top3,
        "confidence": confidence,
        "probabilities": dict(probabilities),
        "agreement": agreement,
        "requested_model": metadata.requested_model if metadata else config.TYPESAFE_MODEL,
        "actual_model": metadata.actual_model if metadata else "",
        "request_id": metadata.request_id if metadata else "",
        "latency_ms": metadata.latency_ms if metadata else 0,
        "token_usage": dict(metadata.token_usage) if metadata else {},
        "fallback_reason": fallback_reason,
    })


def log_decision_shadow(
    report: str,
    baseline: Mapping[str, Any] | None,
) -> None:
    """Compare the LLM baseline with a section-8-only TypeSafe result."""
    section = extract_decision_section(report or "") or ""
    result = resolve_decision(report or "")
    resolved = decision_to_extract_dict(result) if result else None
    metadata = result.choice_judgment if result else None
    baseline_choice = ""
    if isinstance(baseline, Mapping):
        baseline_choice = (
            "PASS" if baseline.get("pass")
            else str(baseline.get("play") or "")
        )

    typesafe_choice = result.selected_id if result and result.selected_id else "NONE"
    probabilities = result.probabilities if result else {}
    top3 = [
        key for key, _ in sorted(
            probabilities.items(), key=lambda item: item[1], reverse=True
        )[:3]
    ]
    if result is None:
        fallback_reason = "no_valid_typesafe_decision"
    elif result.source == "jev_none":
        fallback_reason = "jev_selected_none"
    elif resolved is None:
        fallback_reason = "decision_validation_failed"
    else:
        fallback_reason = ""

    agreement: bool | None = None
    if isinstance(baseline, Mapping) and resolved is not None:
        if baseline.get("pass"):
            agreement = bool(resolved.get("pass"))
        elif resolved.get("pass"):
            agreement = False
        elif result and result.selected_id:
            selected = next(
                (candidate for candidate in result.candidates
                 if candidate.candidate_id == result.selected_id),
                None,
            )
            agreement = bool(
                selected
                and _normalized_play(selected.play)
                == _normalized_play(str(baseline.get("play") or ""))
            )

    _log_shadow({
        "feature": "decision",
        "case_hash": _case_hash(section),
        "baseline_choice": baseline_choice,
        "typesafe_choice": typesafe_choice,
        "top3": top3,
        "confidence": result.confidence if result else None,
        "probabilities": dict(probabilities),
        "agreement": agreement,
        "requested_model": metadata.requested_model if metadata else config.TYPESAFE_MODEL,
        "actual_model": metadata.actual_model if metadata else "",
        "request_id": metadata.request_id if metadata else "",
        "latency_ms": metadata.latency_ms if metadata else 0,
        "token_usage": dict(metadata.token_usage) if metadata else {},
        "fallback_reason": fallback_reason,
    })


def _model_pick_id(report: str) -> str:
    """报告模型自己写的选中候选（影子对比基线）；无法确定时为 NONE。"""
    parsed = parse_decision_section(report)
    if parsed is None or parsed.source in {"invalid", "ambiguous"}:
        return "NONE"
    return parsed.selected_id or "NONE"


def selection_record(
    report: str,
    selection: DecisionSelection | None,
    *,
    feature: str,
) -> dict[str, Any]:
    """选中项决策的结构化日志：只含哈希、候选 ID 和数值，不含报告正文。"""
    section = extract_decision_section(report or "") or ""
    judgment = selection.judgment if selection else None
    baseline = _model_pick_id(report)
    final_choice = selection.selected_id if selection else ""
    probabilities = dict(judgment.probabilities) if judgment else {}
    return {
        "feature": feature,
        "case_hash": _case_hash(section),
        "baseline_choice": baseline,
        "typesafe_choice": judgment.choice if judgment else "",
        "final_choice": final_choice,
        "source": selection.source if selection else "",
        "tier": selection.tier if selection else "",
        "signal": selection.signal if selection else None,
        "quality": selection.quality if selection else None,
        "positive_ids": list(selection.positive_ids) if selection else [],
        "top3": [key for key, _ in sorted(
            probabilities.items(), key=lambda item: item[1], reverse=True)[:3]],
        "confidence": judgment.confidence if judgment else None,
        "probabilities": probabilities,
        "agreement": (baseline == final_choice) if selection else None,
        "requested_model": judgment.requested_model if judgment else config.TYPESAFE_MODEL,
        "actual_model": judgment.actual_model if judgment else "",
        "request_id": judgment.request_id if judgment else "",
        "latency_ms": judgment.latency_ms if judgment else 0,
        "token_usage": dict(judgment.token_usage) if judgment else {},
        "fallback_reason": (
            selection.fallback_reason if selection
            else "candidate_table_unavailable"),
    }


def log_selection_shadow(report: str, home: str, away: str, league: str) -> None:
    """影子模式：后台跑一遍生成时选定，只记日志，不改报告。"""
    selection = select_decision(
        report, home, away, league,
        min_confidence=config.TYPESAFE_DECISION_MIN_CONFIDENCE)
    _log_shadow(selection_record(report, selection, feature="decision_select"))


def log_selection(report: str, selection: DecisionSelection | None) -> None:
    """active 模式的审计行（同 TYPESAFE_SHADOW 字段口径，另加影子倾向 ID 与置信度）。"""
    record = selection_record(report, selection, feature="decision_select")
    lean = selection.lean if selection else None
    record["lean_id"] = lean.candidate_id if lean else ""
    record["lean_conf"] = lean.conf if lean else None
    log.info(
        "TYPESAFE_DECISION %s",
        json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
    )


# ─── 新版定价的候选分类与观察（docs/投注决策分层改造计划.md 8.3）────────────────
# A 只要求正 edge（对照）；B 再要求覆盖、来源、同步、留一与压力都站得住（第一轮观察输出）；
# C 在 B 上再要求独立模型同向且已实际融合，或同盘口已验证支持。阈值是试验提案，可能降低入池率。
REASON_ORDER = ("excluded", "unpriced", "conflict", "non_positive", "few_books", "other_book",
                "stale_group", "loo_missing", "loo_nonpositive", "stress_nonpositive",
                "no_independent_support")
POOL_MIN_BOOKS = 3
POOL_MAX_SPREAD_MINUTES = 60
THIN_EDGE = 0.05                    # 原薄优势标记：只做回测分桶，不作自动门槛
_OU_MARKETS = ("ou", "ou_home", "ou_away")


@dataclass(frozen=True, slots=True)
class PoolResult:
    policy: str                                  # A / B / C
    positive_ids: tuple[str, ...]                # 原始正值池（edge_final>0 且合格）
    passed_ids: tuple[str, ...]                  # 通过本规则的价值池
    reasons: Mapping[str, tuple[str, ...]]       # 每行全部未通过原因（按 REASON_ORDER）
    flags: Mapping[str, tuple[str, ...]]         # 只解释不扣分：depends_on_price / thin_edge
    focus_note: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "positive_ids", tuple(self.positive_ids))
        object.__setattr__(self, "passed_ids", tuple(self.passed_ids))
        object.__setattr__(self, "reasons", _frozen_map(self.reasons))
        object.__setattr__(self, "flags", _frozen_map(self.flags))


def _row_reasons(row: Any, policy: str, weight_effective: float, verified: bool) -> tuple[str, ...]:
    found: set[str] = set()
    if not row.eligible:
        found.add("excluded" if row.reason == "suspect_pair" else "unpriced")
    if row.pool_status == "conflict":
        found.add("conflict")
    if row.edge_final is None:
        found.add("unpriced")
    elif row.edge_final <= 0:
        found.add("non_positive")
    if policy in ("B", "C"):
        if row.n_books < POOL_MIN_BOOKS:
            found.add("few_books")
        if row.book_role == "other":
            found.add("other_book")
        if row.spread_minutes is None or row.spread_minutes > POOL_MAX_SPREAD_MINUTES:
            found.add("stale_group")
        if row.loo_status != "ok":
            found.add("loo_missing")
        elif row.edge_loo is None or row.edge_loo <= 0:
            found.add("loo_nonpositive")
        if row.edge_stress is None or row.edge_stress <= 0:
            found.add("stress_nonpositive")
    if policy == "C":
        fund_ok = (weight_effective > 0 and row.pool_status == "pooled"
                   and row.edge_fund is not None and row.edge_fund > 0)
        if not (fund_ok or verified):
            found.add("no_independent_support")
    return tuple(code for code in REASON_ORDER if code in found)


def classify_candidates(rows, policy: str = "B", *, weight_effective: float = 0.0,
                        verified: frozenset | set = frozenset(), modes: tuple[str, ...] = ()) -> PoolResult:
    """逐行给出原始正值池与按 policy 通过的价值池；被挡的正值项保留全量原因。
    ou 侧重：合格池存在大小球（含主客队进球）时只看大小球，否则按原池。"""
    if policy not in ("A", "B", "C"):
        raise ValueError(f"unknown policy {policy}")
    reasons, flags, positive, passed = {}, {}, [], []
    for index, row in enumerate(rows, start=1):
        cid = f"C{index:02d}"
        reasons[cid] = _row_reasons(row, policy, weight_effective, row.key in verified)
        notes = []
        if row.edge_at_median is not None and row.edge_at_median < 0:
            notes.append("depends_on_price")
        if row.edge_final is not None and 0 < row.edge_final < THIN_EDGE:
            notes.append("thin_edge")
        flags[cid] = tuple(notes)
        if row.eligible and row.pool_status != "conflict" and row.edge_final is not None and row.edge_final > 0:
            positive.append(cid)
            if not reasons[cid]:
                passed.append(cid)
    note = ""
    if "ou" in modes:
        ou_ids = {f"C{i:02d}" for i, r in enumerate(rows, start=1) if r.market in _OU_MARKETS}
        if any(cid in ou_ids for cid in passed):
            for cid in set(passed) - ou_ids:
                reasons[cid] = ("focus_ou",)
            passed = [cid for cid in passed if cid in ou_ids]
            note = "大小球重点：仅在大小球候选中选定"
        else:
            note = "大小球重点：大小球无合格候选，按常规选定"
    return PoolResult(policy, positive, passed, reasons, flags, note)


def _key_list(key: tuple) -> list:
    return [key[0], key[1], key[2]]


def observe_pricing(table: Any, policy: str = "B", *, final: DecisionSelection | None = None,
                    quality: int | None = None, signal: str | None = None, directions: tuple = (),
                    modes: tuple[str, ...] = ()) -> dict[str, Any]:
    """观察期第一名：按 edge_final 降序、同值按 ID 数值升序，不调用 Jev。
    与旧定稿按 key 对齐（不把 C 编号当跨策略主键）。只记录，不改变旧顶层结论。
    signal 为第 7 节正式信号强度；directions 为本场已验证且可定向的触发（hypotheses.verified_directions），
    每个候选的生效强度与 k 按 hypotheses.candidate_authority 逐项判定。"""
    from . import candidates as _candidates, hypotheses
    rows = list(table.priced)
    weight = float(table.meta.get("weight_effective") or 0.0)
    authority = {r.key: hypotheses.candidate_authority(r.key, list(directions), signal) for r in rows}
    verified = frozenset(k for k, a in authority.items() if a.matched)
    result = classify_candidates(rows, policy, weight_effective=weight, verified=verified, modes=modes)
    by_id = {f"C{i:02d}": r for i, r in enumerate(rows, start=1)}
    obs: dict[str, Any] = {
        "policy": policy, "weight_effective": weight,
        "raw_positive": list(result.positive_ids), "passed": list(result.passed_ids),
        "blocked": [{"id": cid, "key": _key_list(by_id[cid].key), "reasons": list(result.reasons[cid]),
                     "primary": result.reasons[cid][0]}
                    for cid in result.positive_ids if cid not in result.passed_ids],
        "labels": {cid: _candidates.model_label(r) for cid, r in by_id.items()},
        "flags": {cid: list(f) for cid, f in result.flags.items() if f},
        "focus_note": result.focus_note,
        "market_view": _candidates.market_view(table),
    }
    obs["signal_formal"] = signal
    obs["authority"] = {cid: {"signal": a.signal, "matched": list(a.matched),
                              "conflicts": list(a.conflicts), "notes": list(a.notes)}
                        for cid, r in by_id.items()
                        if (a := authority[r.key]).matched or a.conflicts or a.notes}
    if quality is not None and quality < config.QUALITY_MIN_TO_BET:
        obs.update({"kind": "pass", "reason": "low_quality", "top": None})
    elif result.passed_ids:
        top_id = sorted(result.passed_ids, key=lambda c: (-by_id[c].edge_final, int(c[1:])))[0]
        row = by_id[top_id]
        eff = authority[row.key].signal
        plan = stake_plan(row.s_final, row.odds_ref, candidate_k(eff, quality, modes))
        obs.update({"kind": "positive", "reason": "passed",
                    "top": {**_obs_row(top_id, row), "signal": eff}, "amount": _plan_dict(plan)})
        if plan.stake_display <= 0:
            # 金额不可执行：保留观察并结束本场，不递补第二名，也不转探索
            obs["reason"] = plan.reason if plan.reason != "reference_only" else "zero_stake"
    elif result.positive_ids:
        obs.update({"kind": "positive", "reason": "all_positive_blocked", "top": None})
    else:
        explore = explore_record(table, quality=quality, modes=modes)
        obs.update({"kind": "explore" if explore else "none", "reason": "no_positive_edge",
                    "top": None, "explore": explore})
    if obs["top"] is None:
        near = [(cid, r) for cid, r in by_id.items() if r.edge_final is not None and r.eligible]
        if near:
            cid, r = max(near, key=lambda x: (x[1].edge_final, -int(x[0][1:])))
            obs["closest"] = {"id": cid, "key": _key_list(r.key), "edge_final": r.edge_final,
                              "reasons": list(result.reasons[cid])}
    obs["final_match"] = _final_match(final, rows, obs.get("top"))
    return obs


def _obs_row(cid: str, row: Any) -> dict[str, Any]:
    return {"id": cid, "key": _key_list(row.key), "play": row.play, "book": row.book,
            "odds_ref": row.odds_ref, "edge_base": row.edge_base, "edge_final": row.edge_final,
            "p_final": row.p_final, "edge_at_median": row.edge_at_median,
            "edge_stress": row.edge_stress, "edge_loo": row.edge_loo}


def play_match_key(play: str) -> str:
    """跨表对齐玩法文本的键：保留正负号（主 −0.25 与客 +0.25 不同），不用会抹掉符号的 _normalized_play。"""
    return _header_key(play).replace("−", "-")


def _final_match(final: DecisionSelection | None, rows: list, top: dict | None) -> dict[str, Any]:
    """旧定稿与观察第一名按 key 对齐；旧文本追加项无法匹配时列 old_only，不猜。"""
    if final is None:
        return {"status": "no_final"}
    if final.candidate is None:
        return {"status": "final_pass", "same": top is None}
    wanted = play_match_key(final.candidate.play)
    hits = [r for r in rows if play_match_key(r.play) == wanted]
    if len(hits) != 1:
        return {"status": "old_only", "final_play": final.candidate.play, "same": False}
    key = _key_list(hits[0].key)
    return {"status": "matched", "final_key": key, "final_tier": final.tier,
            "same": bool(top and top["key"] == key)}


# ─── 新版注额（docs/投注决策分层改造计划.md 9.1~9.3）──────────────────────────────
# 理论额（未截）→ 截单注上限 → 按分向下取的参考展示额 → 有真实报价、起投额和步长时才有可执行额。
# 展示精度不参与决定；不把小额向上补齐；探索只记录样本，不占资金、不计当日额度、不可串关。
from decimal import ROUND_FLOOR, Decimal  # noqa: E402

_KELLY_HI = 1.0 - 1e-12
_CENT = Decimal("0.01")


def full_kelly(states: Mapping[str, float], odds: float) -> float:
    """五态全凯利比例。单位收益 r = [O−1, (O−1)/2, 0, −0.5, −1]，最大化 Σ p_i·log(1 + f·r_i)。
    纯二元取 edge/(O−1)；只有赢/走/输取 edge/((O−1)(win+lose))；含半赢/半输时在 [0, hi] 二分 60 次。
    edge ≤ 0 返回 0。返回值未乘 k，也未截上限。"""
    from . import goals_model
    s = goals_model.complete_states(dict(states))
    b = odds - 1.0
    edge = goals_model.edge_from_states(s, odds)
    if edge <= 0 or b <= 0:
        return 0.0
    if s["half_win"] == 0 and s["half_lose"] == 0:
        win, loss = Decimal(str(s["win"])), Decimal(str(s["lose"]))
        profit = Decimal(str(odds)) - 1
        return min(float((win * profit - loss) / (profit * (win + loss))), _KELLY_HI)
    returns = (b, b / 2, 0.0, -0.5, -1.0)
    probs = tuple(s[k] for k in goals_model.STATES)

    def slope(f: float) -> float:
        return sum(p * r / (1.0 + f * r) for p, r in zip(probs, returns) if p)

    if slope(_KELLY_HI) >= 0:
        return _KELLY_HI
    lo, hi = 0.0, _KELLY_HI
    for _ in range(60):
        mid = (lo + hi) / 2
        if slope(mid) > 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def floor_to_step(amount: float, step: str | float | Decimal) -> Decimal:
    """按任意步长向下取整：floor(amount / step) × step（Decimal 从字符串构造，0.05 这类步长也对）。"""
    step_d = Decimal(str(step))
    value = Decimal(str(amount))
    return (value / step_d).to_integral_value(rounding=ROUND_FLOOR) * step_d


@dataclass(frozen=True, slots=True)
class StakePlan:
    k: float
    fraction: float                # 全凯利比例（未乘 k）
    stake_raw: float               # 本金 × k × f，未截
    stake_capped: float            # 截单注上限
    stake_display: float           # 按分向下取的参考额
    stake_exec: float | None       # 有真实报价、起投额与步长才有值
    amount_basis: str              # reference / verified_quote
    reason: str                    # "" / below_display_unit / below_minimum / edge_exec_nonpositive / reference_only


def stake_plan(states: Mapping[str, float], odds_ref: float, k: float) -> StakePlan:
    """参考价下的理论金额。k ≤ 0 直接空仓。"""
    if k <= 0:
        return StakePlan(k, 0.0, 0.0, 0.0, 0.0, None, "reference", "zero_kelly")
    f = full_kelly(states, odds_ref)
    raw = config.PARLAY_STAKE_BANKROLL * k * f
    capped = min(raw, config.PARLAY_STAKE_CAP)
    display = float(floor_to_step(capped, _CENT))
    reason = "below_display_unit" if 0 < capped < 0.01 else ("" if capped > 0 else "non_positive")
    return StakePlan(k, f, raw, capped, display, None, "reference", reason or "reference_only")


def review_exec(row: Mapping[str, Any], quote: Mapping[str, Any], k: float, *,
                predicted_utc: str | None, kickoff_utc: str | None) -> dict[str, Any]:
    """离线实价复核：固定预测分布 s_final，只替换赔率重算 edge_exec 与凯利。报价须同场同玩法同盘口、
    晚于预测时点且早于开球；edge_exec ≤ 0 不执行，低于起投额不向上凑。不重选、不追改历史决定，
    复核金额也不是已成交金额。"""
    from . import market_facts
    key = [row.get("market"), row.get("side"), row.get("line")]
    if [quote.get("market"), quote.get("side"), quote.get("line")] != key:
        return {"status": "key_mismatch", "stake_exec": None}
    when = market_facts.utc_stamp(quote.get("quoted_at_utc"))
    lo, hi = market_facts.utc_stamp(predicted_utc), market_facts.utc_stamp(kickoff_utc)
    if not when or not lo or not hi or not lo < when < hi:
        return {"status": "quote_out_of_window", "stake_exec": None}
    if any(quote.get(key) is None for key in ("odds_exec", "min_stake", "stake_step")):
        return {"status": "missing_quote_terms", "stake_exec": None}
    odds = float(quote["odds_exec"])
    step, minimum = Decimal(str(quote["stake_step"])), Decimal(str(quote["min_stake"]))
    if not math.isfinite(odds) or odds <= 1 or not step.is_finite() or not minimum.is_finite() or step <= 0 or minimum < 0:
        return {"status": "invalid_quote_terms", "stake_exec": None}
    from . import goals_model
    edge = goals_model.edge_from_states(row["s_final"], odds)
    out = {"status": "ok", "odds_exec": odds, "edge_exec": edge, "amount_basis": "verified_quote",
           "quoted_at_utc": when, "executed": None}
    if edge <= 0 or k <= 0:
        return {**out, "stake_exec": 0.0, "reason": "edge_exec_nonpositive" if edge <= 0 else "zero_kelly"}
    raw = config.PARLAY_STAKE_BANKROLL * k * full_kelly(row["s_final"], odds)
    capped = min(raw, config.PARLAY_STAKE_CAP)
    stepped = floor_to_step(capped, step)
    out.update(stake_raw=raw, stake_capped=capped)
    if stepped < minimum or stepped <= 0:
        return {**out, "stake_exec": 0.0, "reason": "below_minimum"}
    return {**out, "stake_exec": float(stepped), "reason": ""}


def candidate_k(signal: str | None, quality: int | None, modes: tuple[str, ...] = ()) -> float:
    """新版 k：选中候选的生效信号 × 数据质量系数，侧重口径只调 k（不越过报价或质量限制）。"""
    base = config.SIGNAL_BASE_K.get(signal or "none", config.SIGNAL_BASE_K["none"])
    k = base * quality_factor(quality)
    if "aggressive" in modes:
        k = min(k * config.FOCUS_AGGRESSIVE_K_MULT, max(config.FOCUS_K_MAX, k))
    if "conservative" in modes:
        k = k * config.FOCUS_CONSERVATIVE_K_MULT
    return k


def _plan_dict(plan: StakePlan) -> dict[str, Any]:
    return {"k": plan.k, "fraction": plan.fraction, "stake_raw": plan.stake_raw,
            "stake_capped": plan.stake_capped, "stake_display": plan.stake_display,
            "stake_exec": plan.stake_exec, "amount_basis": plan.amount_basis, "reason": plan.reason}


def explore_record(table: Any, *, quality: int | None, modes: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """新版探索：只在没有原始正值时记录 EXPLORE_MIN_EDGE ≤ edge_final ≤ 0 的最高项（并列取靠前），
    写单位模拟额。不调 _explore_budget_left / _count_explore，不占真实额度，不传给串关。"""
    if (config.EXPLORE_MODE != "on" or "conservative" in modes
            or (quality is not None and quality < config.QUALITY_MIN_TO_BET)):
        return None
    rows = [(f"C{i:02d}", r) for i, r in enumerate(table.priced, start=1)]
    if any(r.eligible and r.edge_final is not None and r.edge_final > 0 for _cid, r in rows):
        return None
    pool = [(cid, r) for cid, r in rows if r.eligible and r.pool_status != "conflict"
            and r.edge_final is not None and config.EXPLORE_MIN_EDGE <= r.edge_final <= 0]
    if "ou" in modes and any(r.market in _OU_MARKETS for _c, r in pool):
        pool = [(cid, r) for cid, r in pool if r.market in _OU_MARKETS]
    if not pool:
        return None
    cid, row = max(pool, key=lambda x: (x[1].edge_final, -int(x[0][1:])))
    return {"kind": "explore", "id": cid, "key": _key_list(row.key), "play": row.play,
            "odds_ref": row.odds_ref, "edge_final": row.edge_final,
            "unit_stake": config.EXPLORE_STAKE, "reason": "no_positive_edge_sample",
            "counts_toward_daily": False, "parlay": False}


# ─── DECISION_V2_MODE=active：新版程序池定稿（docs/投注决策分层改造计划.md 8.3 / 9.4 / 10.2）──
# 候选、概率、注额与档位都由程序对象决定；Jev 只在通过规则 B 的候选 + PASS 中判断与第 7 节的
# 方向一致性，不得改数字、引入新 ID 或放行观察项。表格对不上就明确 PASS（table_mismatch），
# 不沿用未核验的模型金额，也不让 extract_decision 再交给 LLM 重选。
V2_POLICY = "B"


def _v2_candidate(index: int, row: Any) -> DecisionCandidate:
    from . import candidates as _candidates
    return DecisionCandidate(
        candidate_id=f"C{index:02d}", play=row.play, odds=row.odds_ref, p_market=row.p_market,
        p_final=row.p_final, edge=row.edge_final,
        eligibility="eligible" if row.eligible and row.pool_status != "conflict" else "excluded",
        raw_row=_candidates.format_row_v2(index, row))


def v2_table_check(report: str, table: Any) -> dict[str, Any]:
    """第 8 节候选表与程序表逐行核对（按代码自身的格式化结果）：
    · 行数、ID 顺序、玩法必须一致，否则 mismatch；
    · 数字不同或把程序排除项改回 eligible → 用代码行重绘（redraw）；
    · 程序 eligible 而正文改为 excluded → 允许，记 writer_excluded。"""
    from . import candidates as _candidates
    section = extract_decision_section(report or "")
    lines = (section or "").splitlines()
    layout = _table_layout(lines) if section else None
    if layout is None or layout.error:
        return {"status": "mismatch", "issues": [layout.error if layout else "candidate_table_not_found"],
                "redraw": [], "writer_excluded": []}
    rows = list(table.priced)
    issues, redraw, writer_excluded = [], [], []
    if len(layout.rows) != len(rows):
        issues.append(f"rows:{len(layout.rows)}≠{len(rows)}")
    cols = layout.columns
    if len(layout.headers) != 8 or cols != {"id": 0, "play": 1, "odds": 2, "p_market": 4,
                                            "p_final": 5, "edge": 6, "eligibility": 7}:
        return {"status": "mismatch", "issues": ["table_columns"], "redraw": [], "writer_excluded": []}
    for index, ((_offset, cells), row) in enumerate(zip(layout.rows, rows), start=1):
        cid = f"C{index:02d}"
        if _plain(cells[cols["id"]]).upper() != cid:
            issues.append(f"id:{cid}")
        if _header_key(cells[cols["play"]]).replace("−", "-") != _header_key(row.play).replace("−", "-"):
            issues.append(f"play:{cid}")
            continue
        code = _split_pipe_row(_candidates.format_row_v2(index, row)) or []
        code_ok = code[-1] == "eligible"
        shown = _eligibility(cells[7], cells[2], " | ".join(cells))
        if not _plain(cells[7]) or shown == "invalid":
            issues.append(f"eligibility:{cid}")
        if any(_plain(cells[k]).replace("-", "−") != code[k] for k in range(2, 7)):
            redraw.append(cid)
        if shown == "excluded" and code_ok:
            writer_excluded.append(cid)
        elif shown != "excluded" and not code_ok:
            redraw.append(cid)
    status = "mismatch" if issues else ("redrawn" if redraw else "ok")
    return {"status": status, "issues": issues, "redraw": sorted(set(redraw)),
            "writer_excluded": writer_excluded}


def redraw_table_v2(report: str, table: Any, ids: list[str], excluded=()) -> str:
    """把指定候选行换成代码格式化的行（保留正文对其他行的排除标记）。"""
    from . import candidates as _candidates
    span = _section_span(report or "")
    if span is None or not ids:
        return report
    start, end = span
    lines = report[start:end].split("\n")
    layout = _table_layout(lines)
    if layout is None or layout.error:
        return report
    for index, (offset, _cells) in enumerate(layout.rows, start=1):
        if f"C{index:02d}" in ids and index <= len(table.priced):
            row = table.priced[index - 1]
            if f"C{index:02d}" in excluded:
                row = replace(row, eligible=False)
            lines[offset] = _candidates.format_row_v2(index, row)
    return report[:start] + "\n".join(lines) + report[end:]


def select_v2(report: str, table: Any, home: str = "", away: str = "", league: str = "", *,
              directions: tuple = (), min_confidence: float | None, use_jev: bool = True,
              modes: tuple[str, ...] = (), writer_model: str = "",
              check: Mapping[str, Any] | None = None) -> DecisionSelection:
    """新版正式定稿：规则 B 通过的候选 + PASS 交给 Jev（最多一次），明确 PASS 保留；
    Jev 不可用 / 低置信度 / 未知 ID → 先尊重模型明确 PASS，再取通过池里 edge 最高者。
    选中后金额不可执行则 PASS（zero_stake），不递补第二名、不转探索。"""
    from . import candidates as _candidates, hypotheses
    modes = tuple(modes or ())
    check = dict(check or v2_table_check(report, table))
    rows = [replace(r, eligible=False, reason="writer_excluded")
            if f"C{i:02d}" in check["writer_excluded"] else r
            for i, r in enumerate(table.priced, 1)]
    table = replace(table, priced=rows)
    cands = tuple(_v2_candidate(i, r) for i, r in enumerate(rows, start=1))
    signal_formal = parse_signal_strength(report)
    quality = parse_data_quality(report)
    lean = parse_shadow_lean(report, cands) if config.SHADOW_LEAN_MODE == "on" else None
    obs = observe_pricing(table, V2_POLICY, quality=quality, signal=signal_formal,
                          directions=directions, modes=modes)
    obs.update({"strategy": "v2_active", "table_check": check})
    by_id = {c.candidate_id: (c, r) for c, r in zip(cands, rows)}
    passed = obs["passed"]
    notes = [obs["focus_note"]] if obs.get("focus_note") else []

    def make(selected_id: str, candidate: DecisionCandidate | None, source: str, *, k: float = 0.0,
             stake: float = 0.0, signal: str | None = None, fallback: str = "",
             judgment: ChoiceJudgment | None = None, amount: Mapping | None = None) -> DecisionSelection:
        record = {**obs, "final_source": source}
        if amount is not None:
            record["amount"] = dict(amount)
        eff = signal or (signal_formal if signal_formal in _SIGNAL_RANK else "none")
        return DecisionSelection(
            selected_id=selected_id, candidate=candidate, source=source, fallback_reason=fallback,
            evidence=eff, confidence_score=None, k=k, stake=stake, candidates=cands,
            positive_ids=tuple(obs["raw_positive"]), judgment=judgment, signal=eff, quality=quality,
            tier="value" if candidate is not None else "pass", focus_modes=modes,
            focus_note="；".join(notes), lean=lean, writer_model=writer_model or "",
            pricing_v2=_candidates.pricing_payload(table, record))

    if check["status"] == "mismatch":
        return make("PASS", None, "table_mismatch")
    if quality is not None and quality < config.QUALITY_MIN_TO_BET:
        return make("PASS", None, "low_quality")
    if not passed:
        return make("PASS", None, "v2_blocked" if obs["raw_positive"] else "no_positive_edge")
    authority = {cid: hypotheses.candidate_authority(by_id[cid][1].key, list(directions), signal_formal)
                 for cid in passed}
    judgment: ChoiceJudgment | None = None
    reason: str | None = "jev_disabled"
    if use_jev:
        judgment, reason = _request_selection(
            report, [by_id[cid][0] for cid in passed], home, away, league, None,
            signal=signal_formal, quality=quality,
            extra={cid: {"model": obs["labels"].get(cid), "signal": authority[cid].signal,
                         "risk": obs["flags"].get(cid, [])} for cid in passed})
    chosen_id: str | None = None
    source, fallback = "edge_max", reason or ""
    if judgment is not None:
        if min_confidence is None:
            fallback = "no_confidence_threshold"
        elif judgment.confidence < min_confidence:
            fallback = "low_confidence"
        elif judgment.choice == "PASS":
            return make("PASS", None, "jev_pass", judgment=judgment)
        elif judgment.choice in passed:
            chosen_id, source, fallback = judgment.choice, "jev", ""
        else:
            fallback = "unknown_choice"
    if chosen_id is None:
        if _model_pick_is_pass(report):
            return make("PASS", None, "model_pass", fallback=fallback, judgment=judgment)
        chosen_id = sorted(passed, key=lambda c: (-by_id[c][1].edge_final, int(c[1:])))[0]
    cand, row = by_id[chosen_id]
    eff = authority[chosen_id].signal
    plan = stake_plan(row.s_final, row.odds_ref, candidate_k(eff, quality, modes))
    if plan.stake_display <= 0:
        return make("PASS", None, "zero_stake", k=plan.k, signal=eff, fallback=fallback,
                    judgment=judgment, amount=_plan_dict(plan))
    return make(chosen_id, cand, source, k=plan.k, stake=plan.stake_display, signal=eff,
                fallback=fallback, judgment=judgment, amount=_plan_dict(plan))


def pricing_failed_pass(report: str, writer_model: str) -> str:
    selection = DecisionSelection(
        selected_id="PASS", candidate=None, source="pricing_failed", fallback_reason="",
        evidence="none", confidence_score=None, k=0.0, stake=0.0, candidates=(),
        positive_ids=(), writer_model=writer_model)
    return apply_selection_v2(report, selection, None)


def apply_selection_v2(report: str, selection: DecisionSelection, table: Any) -> str:
    """重绘不一致的代码行 → 写回定稿；候选表无法定位时把 PASS 定稿块插到第 8 节末尾（或报告末尾），
    保证 read_final_decision 总能读到结论。"""
    check = (selection.pricing_v2 or {}).get("observation", {}).get("table_check") or {}
    if selection.source in ("pricing_failed", "table_mismatch"):
        start, end = _section_span(report) or (len(report), len(report))
        block = "\n".join(_selection_block(selection))
        out = report[:start].rstrip() + "\n\n### 8. 投注决策\n\n" + block + "\n\n" + report[end:]
        return sync_summary_v2(out, selection)
    if check.get("status") == "redrawn":
        report = redraw_table_v2(report, table, check["redraw"], check["writer_excluded"])
    out = sync_summary_v2(apply_selection(report, selection), selection)
    if _DECISION_FINAL_RE.search(out):
        return out
    block = "\n".join(_selection_block(selection))
    span = _section_span(out)
    if span is None:
        return out.rstrip() + "\n\n" + block + "\n"
    _start, end = span
    return out[:end].rstrip() + "\n\n" + block + "\n\n" + out[end:].lstrip("\n")


_SUMMARY_MONEY_RE = re.compile(r"(?m)^(>\s*[-*]\s*)(?:\*\*)?(资金决策|投注决策|注额)(?:\*\*)?\s*[：:].*$")


def sync_summary_v2(report: str, selection: DecisionSelection) -> str:
    """active：文首摘要里的资金行与程序定稿冲突时改写为程序结论（只动第 1 节之前的摘要）。"""
    head_end = re.search(r"(?m)^###\s*1\s*[.、]", report or "")
    if head_end is None:
        return report
    head, rest = report[:head_end.start()], report[head_end.start():]
    cand = selection.candidate
    text = ("PASS，空仓（程序定稿）" if cand is None else
            f"{cand.play} @ {cand.odds:.2f}，参考额 ${selection.stake:.2f}（程序定稿，未核实成交条件）")
    head = _SUMMARY_MONEY_RE.sub(lambda m: f"{m.group(1)}资金决策：{text}", head)
    return head + rest

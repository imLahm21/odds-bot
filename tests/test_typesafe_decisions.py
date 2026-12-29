import json
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bot import analyzer, config
from bot import typesafe_decisions as decisions


STANDARD_REPORT = """## Match report contains private material
### 8. 投注决策
| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |
|----|------|------|-------------|--------|--------|------|------|
| C01 | 主胜 | 2.00 | 50% | 52% | 54% | +8.0% | eligible |
| C02 | 客胜 | 1.90 | 52.6% | 49% | 48% | −8.8% | excluded |
- **选中候选 ID**：C01
- **选中项**：主胜
- **证据强度与凯利分数**：中，k=1/4
- **注额**：$2.5
### 9. 报告归档
not part of section 8
"""

LEGACY_REPORT = """### 8. 投注决策
| 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge |
|------|------|-------------|--------|--------|------|
| 主胜 | 2.00 | 50% | 52% | 54% | +8.0% |
- **选中项**：主胜
- **证据强度与凯利分数**：弱，理论 k=1/8
- **注额**：$2.5
"""

AMBIGUOUS_REPORT = """### 8. 投注决策
| 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge |
|------|------|-------------|--------|--------|------|
| 主胜 | 2.00 | 50% | 52% | 54% | +8.0% |
| 客胜 | 1.90 | 52.6% | 49% | 48% | −8.8% |
- **选中项**：理论比较后优先考虑其中一项
- **证据强度与凯利分数**：中
- **注额**：$2.5
"""


class TestDecisionParsing(unittest.TestCase):
    def test_extracts_only_section_8(self):
        section = decisions.extract_decision_section(STANDARD_REPORT)
        self.assertIsNotNone(section)
        self.assertIn("C01", section)
        self.assertNotIn("private material", section)
        self.assertNotIn("section 8", section)

    def test_standard_table_uses_explicit_id_and_copies_values(self):
        result = decisions.parse_decision_section(STANDARD_REPORT)
        self.assertIsNotNone(result)
        self.assertEqual(result.selected_id, "C01")
        self.assertEqual(result.source, "explicit_id")
        self.assertEqual(result.evidence, "medium")
        self.assertEqual(result.stake, 2.5)
        self.assertEqual(result.candidates[0].p_market, 0.52)
        self.assertEqual(result.candidates[0].p_final, 0.54)
        self.assertEqual(result.candidates[0].edge, 0.08)
        self.assertEqual(result.candidates[1].eligibility, "excluded")
        output = decisions.decision_to_extract_dict(result)
        self.assertEqual(
            output,
            {
                "pass": False,
                "play": "主胜",
                "odds": 2.0,
                "edge": 0.08,
                "p_final": 0.54,
                "evidence": "medium",
                "stake": 2.5,
                "warnings": [],
            },
        )

    def test_legacy_table_assigns_ids_and_exactly_matches_name(self):
        result = decisions.parse_decision_section(LEGACY_REPORT)
        self.assertEqual(result.source, "exact_name")
        self.assertEqual(result.selected_id, "C01")
        self.assertEqual(result.candidates[0].candidate_id, "C01")
        self.assertEqual(result.evidence, "weak")

    def test_unicode_percent_sign_and_minus_are_normalized(self):
        report = LEGACY_REPORT.replace(
            "+8.0%", "−2.5％"
        ).replace("52% | 54%", "５２％ | ５４％")
        result = decisions.parse_decision_section(report)
        self.assertEqual(result.candidates[0].p_market, 0.52)
        self.assertEqual(result.candidates[0].p_final, 0.54)
        self.assertEqual(result.candidates[0].edge, -0.025)

    def test_real_report_shorthand_p_final_bold_id_and_stake_variants(self):
        report = """### 7. 最终精算结论
- **置信度**：**74 / 100**
### 8. 投注决策
| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **C01** | **让球主线 Norway -1.0** | 1.93 | 51.8% | 状态式(赢38.9%/走22.0%) | 状态式微调 | **+4.0%** | eligible |
| C02 | 让球次线 Everton 0 | 2.40 | 41.7% | 胜30.7/走25.6 | 同 | −0.7% | eligible |
| C03 | 全场大小球 大 3.25 | 1.71 | 58.48% | 50.80% (全赢) + 19.7% (半赢) | 同前 | +3.79% | eligible |
| **C04** | **全场大小球主线 大 3.0** | **1.84** | **54.3%** | 状态式(赢41.1%/走21.0%) | 状态式校准 | **+5.8%** | **eligible** |
- **选中候选 ID**：**C04**（全场大小球 大 3.0；若偏好让步玩法则首推 **C01**）
- **选中项**：**全场大 3.0 球 @1.84**
- **证据强度与凯利分数**：证据强度为【强】（10 节点完备），取凯利分数 **k = 1/4**。
- **注额计算**：
  - 代入：`100 × 0.25 × 0.058 / 0.84 = $1.73`
  - 建议注额：**$1.8**（按 $100 本金计）
"""
        result = decisions.parse_decision_section(report)
        self.assertIsNotNone(result)
        self.assertEqual(result.source, "explicit_id")
        self.assertEqual(result.selected_id, "C04")
        self.assertEqual(result.evidence, "strong")
        self.assertEqual(result.stake, 1.8)
        self.assertEqual(result.warnings, ())
        self.assertAlmostEqual(result.candidates[0].p_final, 0.389)
        self.assertAlmostEqual(result.candidates[1].p_final, 0.307)
        self.assertAlmostEqual(result.candidates[2].p_final, 0.508)
        self.assertAlmostEqual(result.candidates[3].p_final, 0.411)

        selection = decisions.select_decision(report, min_confidence=None, use_jev=False)
        self.assertEqual(selection.positive_ids, ("C01", "C03", "C04"))
        rewritten = decisions.apply_selection(report, selection)
        self.assertIn("- **模型初选注额**：", rewritten)
        self.assertNotIn("- **注额计算**：", rewritten)

    def test_evidence_strength_variants_and_colon_inside_bold_pass(self):
        for raw_ev, expected in (
            ("中（k = 1/4）（10 节点完整）", "medium"),
            ("**中等证据强度（k = 1/4）**", "medium"),
            ("证据强度为**中**，凯利分数取 **k = 1/4**", "medium"),
            ("弱至中，取 k=1/8", "weak"),
            ("无（edge ≤ 0 → k=0）", "none"),
        ):
            with self.subTest(raw_ev=raw_ev):
                sec = f"- **证据强度与凯利分数**：{raw_ev}"
                self.assertEqual(decisions._extract_evidence(sec), expected)

        colon_bold_pass = STANDARD_REPORT.replace(
            "- **选中候选 ID**：C01\n- **选中项**：主胜",
            "- **选中项：pass，空仓。**",
        )
        parsed = decisions.parse_decision_section(colon_bold_pass)
        self.assertTrue(parsed.is_pass)
        self.assertEqual(parsed.selected_id, "PASS")

    def test_pass_is_normalized_to_existing_contract(self):
        report = STANDARD_REPORT.replace(
            "- **选中候选 ID**：C01", "- **选中候选 ID**：PASS"
        ).replace("- **选中项**：主胜", "- **选中项**：pass，空仓")
        result = decisions.parse_decision_section(report)
        self.assertTrue(result.is_pass)
        self.assertEqual(result.selected_id, "PASS")
        self.assertEqual(
            decisions.decision_to_extract_dict(result),
            {
                "pass": True,
                "play": "",
                "odds": 0.0,
                "edge": 0.0,
                "p_final": 0.0,
                "evidence": "medium",
                "stake": 0.0,
                "warnings": [],
            },
        )

    def test_no_positive_eligible_edge_is_deterministic_pass(self):
        report = LEGACY_REPORT.replace("+8.0%", "−2.0%").replace(
            "- **选中项**：主胜", "")
        result = decisions.parse_decision_section(report)
        self.assertEqual(result.source, "deterministic_pass")
        self.assertEqual(result.selected_id, "PASS")
        self.assertTrue(result.is_pass)

    def test_nonfinite_stake_forces_fallback(self):
        report = STANDARD_REPORT.replace("$2.5", "$Inf")
        result = decisions.parse_decision_section(report)
        self.assertIsNone(decisions.decision_to_extract_dict(result))
        self.assertIn("invalid_stake", result.warnings)

    def test_legacy_no_quote_row_is_excluded_without_inventing_numbers(self):
        report = LEGACY_REPORT.replace(
            "| 主胜 | 2.00 | 50% | 52% | 54% | +8.0% |",
            "| 主胜 | 2.00 | 50% | 52% | 54% | +8.0% |\n"
            "| 双重机会 | 无报价 | — | — | — | 无法计算，不编造 |",
        )
        result = decisions.parse_decision_section(report)
        self.assertEqual(result.source, "exact_name")
        self.assertEqual(result.candidates[1].eligibility, "excluded")
        self.assertIsNone(result.candidates[1].odds)
        self.assertFalse(any("invalid_candidate_numbers" in w
                             for w in result.warnings))
    def test_duplicate_or_nonsequential_ids_are_rejected(self):
        report = STANDARD_REPORT.replace("| C02 |", "| C01 |")
        result = decisions.parse_decision_section(report)
        self.assertEqual(result.source, "invalid")
        self.assertIn("invalid_or_nonsequential_candidate_id", result.warnings)

    def test_unknown_or_excluded_selected_id_is_rejected(self):
        unknown = STANDARD_REPORT.replace("选中候选 ID**：C01", "选中候选 ID**：C99")
        self.assertEqual(
            decisions.parse_decision_section(unknown).source, "invalid")
        excluded = STANDARD_REPORT.replace("选中候选 ID**：C01", "选中候选 ID**：C02")
        self.assertEqual(
            decisions.parse_decision_section(excluded).source, "invalid")

    def test_nonfinite_and_out_of_range_numbers_are_rejected(self):
        nonfinite = STANDARD_REPORT.replace("52% | 54%", "NaN | Inf")
        parsed = decisions.parse_decision_section(nonfinite)
        self.assertEqual(parsed.source, "invalid")
        self.assertTrue(any("invalid_candidate_numbers" in w for w in parsed.warnings))
        out_of_range = STANDARD_REPORT.replace("52% | 54%", "52% | 101%")
        self.assertEqual(
            decisions.parse_decision_section(out_of_range).source, "invalid")

    def test_string_false_is_not_truthy_in_legacy_fallback(self):
        response = (
            '{"pass":"false","play":"主胜","odds":2,"edge":0.08,'
            '"p_final":0.54,"evidence":"medium","stake":2.5}'
        )
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "off"),
            patch.object(analyzer, "available", return_value=True),
            patch.object(analyzer, "_call_llm", return_value=response),
        ):
            result = analyzer.extract_decision("legacy report")
        self.assertFalse(result["pass"])


class TestChoiceAdapter(unittest.TestCase):
    def test_missing_key_returns_without_importing_sdk(self):
        with (
            patch.object(config, "TYPESAFE_API_KEY", ""),
            patch.dict(sys.modules, {"typesafe_sdk": None}),
        ):
            judgment, reason = decisions._request_choice_result(
                {"text": "x"}, {"a": None}, "choose", question_id="q")
        self.assertIsNone(judgment)
        self.assertEqual(reason, "missing_api_key")

    def test_sdk_response_is_validated_and_metadata_is_copied(self):
        captured = {}

        class FakeChoice:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        class FakeRetryPolicy:
            def __init__(self, **kwargs):
                captured["retry"] = kwargs

        class FakeClient:
            def __init__(self, **kwargs):
                captured["client"] = kwargs

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def system_one(self, **kwargs):
                captured["request"] = kwargs
                return SimpleNamespace(
                    answers={
                        "q": SimpleNamespace(
                            choice="a",
                            confidence=0.9,
                            probabilities={"a": 0.9, "b": 0.1},
                        )
                    },
                    model="jev-1.13.0",
                    request_id="req-test",
                    usage=SimpleNamespace(input_tokens=12, output_tokens=4),
                )

        sdk = types.ModuleType("typesafe_sdk")
        sdk.Choice = FakeChoice
        sdk.RetryPolicy = FakeRetryPolicy
        sdk.TypeSafeClient = FakeClient
        with (
            patch.object(config, "TYPESAFE_API_KEY", "test-key"),
            patch.object(config, "TYPESAFE_BASE_URL", ""),
            patch.dict(sys.modules, {"typesafe_sdk": sdk}),
        ):
            judgment, reason = decisions._request_choice_result(
                {"text": "short"}, {"a": None, "b": None},
                "choose one", question_id="q")

        self.assertIsNone(reason)
        self.assertEqual(judgment.choice, "a")
        self.assertEqual(judgment.request_id, "req-test")
        self.assertEqual(judgment.actual_model, "jev-1.13.0")
        self.assertEqual(dict(judgment.token_usage), {
            "input_tokens": 12, "output_tokens": 4,
        })
        self.assertEqual(captured["client"]["timeout"], 5.0)
        self.assertEqual(captured["retry"]["max_retries"], 2)
        self.assertEqual(captured["retry"]["timeout"], 12.0)
        self.assertIn(429, captured["retry"]["http_statuses"])
        self.assertIn(503, captured["retry"]["http_statuses"])

    def test_bad_choice_probability_shape_fails_closed(self):
        class FakeChoice:
            def __init__(self, **kwargs):
                pass

        class FakeRetryPolicy:
            def __init__(self, **kwargs):
                pass

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def system_one(self, **kwargs):
                return SimpleNamespace(
                    answers={
                        "q": SimpleNamespace(
                            choice="unknown",
                            confidence=0.99,
                            probabilities={"a": 1.0},
                        )
                    },
                    model="jev-1.13.0",
                    request_id="req",
                    usage=None,
                )

        sdk = types.ModuleType("typesafe_sdk")
        sdk.Choice = FakeChoice
        sdk.RetryPolicy = FakeRetryPolicy
        sdk.TypeSafeClient = FakeClient
        with (
            patch.object(config, "TYPESAFE_API_KEY", "test-key"),
            patch.dict(sys.modules, {"typesafe_sdk": sdk}),
        ):
            judgment, reason = decisions._request_choice_result(
                {}, {"a": None}, "choose", question_id="q")
        self.assertIsNone(judgment)
        self.assertEqual(reason, "unknown_choice")

    def test_request_exception_log_does_not_include_exception_body(self):
        marker = "private-report-marker"

        class FakeChoice:
            def __init__(self, **kwargs):
                pass

        class FakeRetryPolicy:
            def __init__(self, **kwargs):
                pass

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def system_one(self, **kwargs):
                raise RuntimeError(marker)

        sdk = types.ModuleType("typesafe_sdk")
        sdk.Choice = FakeChoice
        sdk.RetryPolicy = FakeRetryPolicy
        sdk.TypeSafeClient = FakeClient
        with (
            patch.object(config, "TYPESAFE_API_KEY", "test-key"),
            patch.dict(sys.modules, {"typesafe_sdk": sdk}),
            self.assertLogs(decisions.log, level="WARNING") as logs,
        ):
            judgment, reason = decisions._request_choice_result(
                {"text": marker}, {"a": None}, "choose", question_id="q")
        self.assertIsNone(judgment)
        self.assertNotIn(marker, "\n".join(logs.output))


class TestLessonRouting(unittest.TestCase):
    def test_only_sections_four_and_five_reach_choice(self):
        report = """private prefix
### 1. Original analysis
do not send
## Review
### 4. 信号有效性复盘
section four
### 5. 经验教训
section five
### 6. Other review text
do not send
"""
        probabilities = {
            "topic_a": 0.7,
            "topic_b": 0.1,
            "topic_c": 0.1,
            "__new_topic__": 0.1,
        }
        answer = decisions.ChoiceJudgment(
            choice="topic_a", confidence=0.8,
            probabilities=probabilities,
            requested_model="jev-1.13.0",
            actual_model="jev-1.13.0",
            request_id="req",
            latency_ms=5,
        )
        with patch.object(
            decisions, "_request_choice_result", return_value=(answer, None)
        ) as request:
            result = decisions.route_lesson_topic(
                report,
                {
                    "topic_a": {"trigger": "trigger A", "exclusions": "exclude A"},
                    "topic_b": {"trigger": "trigger B", "exclusions": ""},
                    "topic_c": {"trigger": "trigger C", "exclusions": ""},
                },
                "Home", "Away", "League",
            )
        state = request.call_args.args[0]
        state_text = json.dumps(state, ensure_ascii=False)
        self.assertEqual(result.recommended, "topic_a")
        self.assertEqual(result.candidates, ("topic_a", "topic_b", "topic_c"))
        self.assertIn("section four", state_text)
        self.assertIn("section five", state_text)
        self.assertIn("exclude A", state_text)
        self.assertNotIn("private prefix", state_text)
        self.assertNotIn("Original analysis", state_text)
        self.assertNotIn("Other review text", state_text)

    def test_active_high_confidence_route_returns_top_three(self):
        judgment = decisions.LessonRouteJudgment(
            recommended="topic_a",
            candidates=("topic_a", "topic_b", "topic_c"),
            need_new_topic=False,
            confidence=0.93,
            probabilities={"topic_a": 0.6, "topic_b": 0.2,
                           "topic_c": 0.1, "__new_topic__": 0.1},
        )
        with (
            patch.object(config, "TYPESAFE_LESSON_MODE", "active"),
            patch.object(config, "TYPESAFE_LESSON_MIN_CONFIDENCE", 0.9),
            patch.object(decisions, "load_lesson_topics", return_value={}),
            patch.object(decisions, "route_lesson_topic", return_value=judgment),
            patch.object(analyzer, "_route_lesson_llm") as fallback,
        ):
            route, error = analyzer.route_lesson("review", "H", "A", "L")
        self.assertIsNone(error)
        self.assertEqual(route["recommended"], "topic_a")
        self.assertEqual(route["candidates"], ["topic_a", "topic_b", "topic_c"])
        fallback.assert_not_called()

    def test_active_new_topic_judgment_uses_existing_llm_fallback(self):
        judgment = decisions.LessonRouteJudgment(
            recommended="",
            candidates=("topic_a",),
            need_new_topic=True,
            confidence=0.95,
            probabilities={"topic_a": 0.05, "__new_topic__": 0.95},
        )
        baseline = ({"recommended": "legacy", "candidates": ["legacy"]}, None)
        with (
            patch.object(config, "TYPESAFE_LESSON_MODE", "active"),
            patch.object(config, "TYPESAFE_LESSON_MIN_CONFIDENCE", 0.9),
            patch.object(decisions, "load_lesson_topics", return_value={}),
            patch.object(decisions, "route_lesson_topic", return_value=judgment),
            patch.object(analyzer, "_route_lesson_llm",
                         return_value=baseline) as fallback,
        ):
            result = analyzer.route_lesson("review", "H", "A", "L")
        self.assertIs(result, baseline)
        fallback.assert_called_once()

    def test_new_topic_is_a_no_match_outcome_without_generated_slug(self):
        answer = decisions.ChoiceJudgment(
            choice="__new_topic__", confidence=0.9,
            probabilities={"topic_a": 0.05, "__new_topic__": 0.95},
            requested_model="jev-1.13.0",
            actual_model="jev-1.13.0",
            request_id="req",
            latency_ms=4,
        )
        report = "### 4. 信号有效性复盘\nA\n### 5. 经验教训\nB"
        with patch.object(
            decisions, "_request_choice_result", return_value=(answer, None)
        ):
            result = decisions.route_lesson_topic(
                report, {"topic_a": "trigger"}, "", "", "")
        self.assertTrue(result.need_new_topic)
        self.assertEqual(result.recommended, "")
        self.assertEqual(result.candidates, ("topic_a",))


class TestDecisionResolution(unittest.TestCase):
    def test_ambiguous_legacy_report_selects_id_then_copies_row_values(self):
        probabilities = {
            "C01": 0.1, "C02": 0.8, "PASS": 0.05, "NONE": 0.05,
        }
        answer = decisions.ChoiceJudgment(
            choice="C02", confidence=0.8,
            probabilities=probabilities,
            requested_model="jev-1.13.0",
            actual_model="jev-1.13.0",
            request_id="req",
            latency_ms=7,
        )
        with patch.object(
            decisions, "_request_choice_result", return_value=(answer, None)
        ) as request:
            result = decisions.resolve_decision(AMBIGUOUS_REPORT)
        state = request.call_args.args[0]
        self.assertEqual(set(state["candidates"]), {"C01", "C02", "PASS", "NONE"})
        self.assertEqual(result.selected_id, "C02")
        output = decisions.decision_to_extract_dict(result)
        self.assertEqual(output["play"], "客胜")
        self.assertEqual(output["odds"], 1.9)
        self.assertAlmostEqual(output["edge"], -0.088)

    def test_none_or_unknown_candidate_requires_fallback(self):
        answer = decisions.ChoiceJudgment(
            choice="NONE", confidence=0.95,
            probabilities={"C01": 0.02, "C02": 0.02, "PASS": 0.01, "NONE": 0.95},
            requested_model="jev-1.13.0", actual_model="jev-1.13.0",
            request_id="req", latency_ms=1,
        )
        with patch.object(
            decisions, "_request_choice_result", return_value=(answer, None)
        ):
            result = decisions.resolve_decision(AMBIGUOUS_REPORT)
        self.assertEqual(result.source, "jev_none")
        self.assertIsNone(decisions.decision_to_extract_dict(result))

    def test_active_explicit_decision_uses_deterministic_parse(self):
        parsed = decisions.parse_decision_section(STANDARD_REPORT)
        expected = decisions.decision_to_extract_dict(parsed)
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "active"),
            patch.object(config, "TYPESAFE_DECISION_MIN_CONFIDENCE", None),
            patch.object(decisions, "resolve_decision", return_value=parsed),
            patch.object(analyzer, "_extract_decision_llm") as fallback,
        ):
            result = analyzer.extract_decision(STANDARD_REPORT)
        self.assertEqual(result, expected)
        fallback.assert_not_called()

    def test_decision_shadow_returns_baseline_and_schedules_comparison(self):
        baseline = {
            "pass": False, "play": "baseline", "odds": 2.0, "edge": 0.1,
            "p_final": 0.55, "evidence": "medium", "stake": 1.0,
        }
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "shadow"),
            patch.object(analyzer, "_extract_decision_llm",
                         return_value=baseline),
            patch.object(analyzer, "_start_typesafe_shadow") as schedule,
        ):
            result = analyzer.extract_decision(STANDARD_REPORT, visitor=True)
        self.assertIs(result, baseline)
        schedule.assert_called_once()
        self.assertIs(schedule.call_args.args[0], decisions.log_decision_shadow)
    def test_active_low_confidence_jev_falls_back_with_visitor_role(self):
        result = decisions.DecisionParseResult(
            selected_id="C01", is_pass=False, evidence="medium", stake=1.0,
            candidates=(
                decisions.DecisionCandidate(
                    "C01", "主胜", 2.0, 0.52, 0.54, 0.08, "eligible", "| C01 |"
                ),
            ),
            source="jev", confidence=0.4,
        )
        response = (
            '{"pass":false,"play":"主胜","odds":2,"edge":0.08,'
            '"p_final":0.54,"evidence":"medium","stake":1}'
        )
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "active"),
            patch.object(config, "TYPESAFE_DECISION_MIN_CONFIDENCE", 0.9),
            patch.object(decisions, "resolve_decision", return_value=result),
            patch.object(analyzer, "available", return_value=True),
            patch.object(analyzer, "_call_llm", return_value=response) as call,
        ):
            output = analyzer.extract_decision(
                AMBIGUOUS_REPORT, visitor=True)
        self.assertEqual(output["play"], "主胜")
        self.assertTrue(call.call_args.kwargs["visitor"])


class TestShadowBehavior(unittest.TestCase):
    def test_lesson_shadow_returns_baseline_route_for_admin_buttons(self):
        jwt_stub = types.ModuleType("jwt")
        jwt_stub.encode = lambda *args, **kwargs: "token"
        markdown_stub = types.ModuleType("markdown")
        markdown_stub.markdown = lambda text, **kwargs: text
        with patch.dict(sys.modules, {
            "jwt": jwt_stub,
            "markdown": markdown_stub,
        }):
            from bot import tgbot

        baseline = {
            "recommended": "topic_a",
            "candidates": ["topic_a", "topic_b"],
            "reason": "baseline",
            "need_new_topic": False,
            "new_topic_slug": None,
        }
        with (
            patch.object(config, "TYPESAFE_LESSON_MODE", "shadow"),
            patch.object(analyzer, "_route_lesson_llm",
                         return_value=(baseline, None)),
            patch.object(analyzer, "_start_typesafe_shadow") as schedule,
        ):
            result = analyzer.route_lesson("report", "Home", "Away", "League")
        self.assertIs(result[0], baseline)
        schedule.assert_called_once()
        keyboard = tgbot._lesson_topic_keyboard("token", result[0])
        callbacks = [
            row[0]["callback_data"] for row in keyboard["inline_keyboard"]
        ]
        self.assertEqual(callbacks[:2], [
            "la:token:topic_a", "la:token:topic_b",
        ])
        self.assertIn("la:token:__new__", callbacks)

    def test_decision_shadow_log_contains_hash_not_report_or_raw_row(self):
        report = """private-outside-marker
### 8. 投注决策
| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |
|----|------|------|-------------|--------|--------|------|------|
| C01 | row_private_marker | 2.00 | 50% | 52% | 54% | +8.0% | eligible |
- **选中候选 ID**：C01
- **选中项**：主胜
- **注额**：$2.5
"""
        baseline = {
            "pass": False, "play": "baseline_play", "odds": 2.0,
            "edge": 0.08, "p_final": 0.54, "evidence": "medium",
            "stake": 2.5,
        }
        with self.assertLogs(decisions.log, level="INFO") as captured:
            decisions.log_decision_shadow(report, baseline)
        line = "\n".join(captured.output)
        self.assertIn("TYPESAFE_SHADOW", line)
        self.assertNotIn("private-outside-marker", line)
        self.assertNotIn("row_private_marker", line)
        record = json.loads(line.split("TYPESAFE_SHADOW ", 1)[1])
        self.assertEqual(record["feature"], "decision")
        self.assertEqual(record["typesafe_choice"], "C01")
        self.assertEqual(len(record["case_hash"]), 20)


SELECT_REPORT = """## 比赛：Home vs Away
### 7. 最终精算结论
- **亚盘判定**：上盘 conclusion_private_marker
- **置信度**：72 / 100
### 8. 投注决策
| ID | 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge | 资格 |
|----|------|------|-------------|--------|--------|------|------|
| C01 | 主胜 | 2.00 | 50% | 52% | 54% | +8.0% | eligible |
| C02 | 大 2.5 | 1.90 | 52.6% | 55% | 57% | +8.3% | eligible |
| C03 | 客胜 | 4.00 | 25% | 22% | 22% | −12.0% | eligible |
| C04 | 双进 Yes | 3.00 | 33.3% | 40% | 40% | +20.0% | excluded |
- **选中候选 ID**：C01
- **选中项**：主胜
- **证据强度与凯利分数**：中，k=1/4
- **注额**：$2.0
"""

LEGACY_SELECT_REPORT = """### 7. 最终精算结论
- **置信度**：**68 / 100**
### 8. 投注决策
| 玩法 | 赔率 | 门槛=1/赔率 | p_市场 | p_最终 | edge |
|------|------|-------------|--------|--------|------|
| 主胜 | 2.00 | 50% | 52% | 54% | +8.0% |
| 客胜 | 4.00 | 25% | 22% | 22% | −12.0% |
- **选中项**：主胜
- **证据强度与凯利分数**：中
- **注额**：$2.0

### 9. 其他
tail text
"""


def _judgment(choice: str, confidence: float) -> "decisions.ChoiceJudgment":
    return decisions.ChoiceJudgment(
        choice=choice, confidence=confidence,
        probabilities={"C01": 0.1, "C02": 0.1, "PASS": 0.1, choice: confidence},
        requested_model="jev-1.13.0", actual_model="jev-1.13.0",
        request_id="req", latency_ms=3,
    )


class TestGenerationSelection(unittest.TestCase):
    def _select(self, report=SELECT_REPORT, *, answer=None, reason=None,
                min_confidence=0.8):
        with patch.object(decisions, "_request_choice_result",
                          return_value=(answer, reason)) as request:
            selection = decisions.select_decision(
                report, "Home", "Away", "League", min_confidence=min_confidence)
        return selection, request

    def test_no_positive_edge_passes_without_calling_jev(self):
        report = SELECT_REPORT.replace("+8.0%", "−10.0%").replace("+8.3%", "−5.0%")
        selection, request = self._select(report)
        request.assert_not_called()
        self.assertEqual(selection.selected_id, "PASS")
        self.assertEqual(selection.source, "no_positive_edge")
        self.assertEqual(selection.stake, 0.0)

    def test_only_eligible_positive_rows_reach_jev(self):
        selection, request = self._select(answer=_judgment("C01", 0.9))
        criteria = request.call_args.args[1]
        self.assertEqual(set(criteria), {"C01", "C02", "PASS"})   # C03 负、C04 excluded
        state_text = json.dumps(request.call_args.args[0], ensure_ascii=False)
        self.assertIn("conclusion_private_marker", state_text)
        self.assertEqual(selection.positive_ids, ("C01", "C02"))

    def test_confident_jev_choice_is_used_and_stake_is_computed(self):
        selection, _ = self._select(answer=_judgment("C01", 0.9))
        self.assertEqual(selection.source, "jev")
        self.assertEqual(selection.selected_id, "C01")
        self.assertEqual(selection.fallback_reason, "")
        self.assertEqual(selection.k, 0.125)        # 旧格式报告：过渡期上限 1/8
        self.assertEqual(selection.stake, 1.0)      # 100×0.125×0.08/1.0
        self.assertEqual(selection.tier, "value")

    def test_low_confidence_falls_back_to_max_edge(self):
        selection, _ = self._select(answer=_judgment("C01", 0.5))
        self.assertEqual(selection.source, "edge_max")
        self.assertEqual(selection.selected_id, "C02")
        self.assertEqual(selection.fallback_reason, "low_confidence")
        self.assertEqual(selection.stake, 1.2)      # 100×0.125×0.083/0.9

    def test_missing_threshold_never_trusts_jev(self):
        selection, _ = self._select(answer=_judgment("C01", 0.99),
                                    min_confidence=None)
        self.assertEqual(selection.source, "edge_max")
        self.assertEqual(selection.fallback_reason, "no_confidence_threshold")

    def test_sdk_failure_falls_back_to_max_edge(self):
        selection, _ = self._select(reason="request_error:RuntimeError")
        self.assertEqual(selection.source, "edge_max")
        self.assertEqual(selection.selected_id, "C02")
        self.assertEqual(selection.fallback_reason, "request_error:RuntimeError")

    def test_choice_outside_positive_pool_falls_back(self):
        selection, _ = self._select(answer=_judgment("C03", 0.95))
        self.assertEqual(selection.source, "edge_max")
        self.assertEqual(selection.fallback_reason, "unknown_choice")

    def test_confident_jev_pass_is_respected(self):
        selection, _ = self._select(answer=_judgment("PASS", 0.9))
        self.assertEqual(selection.source, "jev_pass")
        self.assertEqual(selection.selected_id, "PASS")
        self.assertIsNone(selection.candidate)

    def test_low_confidence_preserves_explicit_model_pass(self):
        report = SELECT_REPORT.replace(
            "- **选中候选 ID**：C01\n- **选中项**：主胜",
            "- **选中候选 ID**：PASS\n- **选中项**：pass，空仓",
        ).replace("- **注额**：$2.0", "- **注额**：pass，空仓")
        selection, _ = self._select(report, answer=_judgment("PASS", 0.56))
        self.assertEqual(selection.source, "model_pass")
        self.assertEqual(selection.selected_id, "PASS")
        self.assertEqual(selection.fallback_reason, "low_confidence")
        self.assertIsNone(selection.candidate)
        self.assertEqual(selection.stake, 0.0)
        rewritten = decisions.apply_selection(report, selection)
        self.assertIn("保留模型初选 PASS", rewritten)
        self.assertTrue(decisions.read_final_decision(rewritten)["pass"])
        again = decisions.select_decision(rewritten, min_confidence=None, use_jev=False)
        self.assertEqual(again.source, "model_pass")
        self.assertEqual(again.selected_id, "PASS")

    def test_zero_evidence_passes(self):
        report = SELECT_REPORT.replace("中，k=1/4", "无，k=0")
        selection, _ = self._select(report, answer=_judgment("C01", 0.9))
        self.assertEqual(selection.source, "zero_kelly")
        self.assertEqual(selection.selected_id, "PASS")

    def test_confidence_below_60_caps_kelly_fraction(self):
        report = SELECT_REPORT.replace("72 / 100", "55 / 100").replace(
            "中，k=1/4", "强，k=1/2")
        selection, _ = self._select(report, answer=_judgment("C01", 0.9))
        self.assertEqual(selection.confidence_score, 55)
        self.assertEqual(selection.k, 0.125)
        self.assertEqual(selection.stake, 1.0)

    def test_stake_rounding_to_zero_passes(self):
        report = SELECT_REPORT.replace(
            "| C01 | 主胜 | 2.00 | 50% | 52% | 54% | +8.0% |",
            "| C01 | 平局 | 9.00 | 11.1% | 11% | 11.2% | +0.8% |",
        ).replace("55% | 57% | +8.3%", "50% | 50% | −5.0%")
        selection, _ = self._select(report, answer=_judgment("C01", 0.9))
        self.assertEqual(selection.source, "zero_stake")
        self.assertEqual(selection.selected_id, "PASS")
        output = decisions.apply_selection(report, selection)
        self.assertTrue(decisions.read_final_decision(output)["pass"])

    def test_stake_is_capped(self):
        report = SELECT_REPORT.replace(
            "| C01 | 主胜 | 2.00 | 50% | 52% | 54% | +8.0% |",
            "| C01 | 主胜 | 1.50 | 66.7% | 70% | 99% | +48.5% |").replace(
            "中，k=1/4", "强，k=1/2")
        selection, _ = self._select(report, answer=_judgment("C01", 0.9))
        self.assertEqual(selection.stake, config.PARLAY_STAKE_CAP)

    def test_unparseable_table_returns_none(self):
        report = SELECT_REPORT.replace("| C01 | 主胜 | 2.00 |", "| C01 | 主胜 |")
        selection, request = self._select(report)
        self.assertIsNone(selection)
        request.assert_not_called()


class TestApplySelection(unittest.TestCase):
    def _apply(self, report, answer):
        with patch.object(decisions, "_request_choice_result",
                          return_value=(answer, None)):
            selection = decisions.select_decision(report, min_confidence=0.8)
        return selection, decisions.apply_selection(report, selection)

    def test_block_is_written_and_model_pick_is_relabelled(self):
        selection, output = self._apply(SELECT_REPORT, _judgment("C01", 0.9))
        section = decisions.extract_decision_section(output)
        self.assertIn("**模型初选**：主胜", section)
        self.assertIn("**模型初选注额**：$2.0", section)
        self.assertEqual(section.count("选中候选 ID"), 1)
        self.assertIn("- **选中候选 ID**：C01", section)
        self.assertIn("- **决策来源**：Jev", section)
        parsed = decisions.parse_decision_section(output)
        self.assertEqual(parsed.selected_id, "C01")
        self.assertEqual(parsed.stake, selection.stake)

    def test_fallback_block_states_jev_did_not_participate(self):
        _, output = self._apply(SELECT_REPORT, _judgment("C01", 0.2))
        self.assertIn("Jev 未参与", output)
        self.assertIn("- **选中候选 ID**：C02", output)

    def test_missing_id_column_is_inserted_and_rest_of_report_kept(self):
        selection, output = self._apply(LEGACY_SELECT_REPORT, None)
        self.assertEqual(selection.selected_id, "C01")
        self.assertIn("| ID | 玩法 |", output)
        self.assertIn("| C01 | 主胜 |", output)
        self.assertIn("| C02 | 客胜 |", output)
        self.assertIn("### 9. 其他\ntail text", output)
        self.assertTrue(output.startswith("### 7. 最终精算结论"))

    def test_apply_is_idempotent(self):
        selection, output = self._apply(SELECT_REPORT, _judgment("C01", 0.9))
        again = decisions.apply_selection(output, selection)
        self.assertEqual(again, output)
        self.assertEqual(len(decisions._DECISION_FINAL_RE.findall(again)), 1)

    def test_reapplying_different_selection_replaces_block(self):
        _, output = self._apply(SELECT_REPORT, _judgment("C01", 0.9))
        with patch.object(decisions, "_request_choice_result",
                          return_value=(None, "missing_api_key")):
            second = decisions.select_decision(output, min_confidence=0.8)
        rewritten = decisions.apply_selection(output, second)
        self.assertEqual(rewritten.count("选中候选 ID"), 1)
        self.assertEqual(decisions.read_final_decision(rewritten)["play"], "大 2.5")
        self.assertNotIn("模型初选**：主胜 @", rewritten)


class TestFinalDecisionContract(unittest.TestCase):
    def _final_report(self, answer=None):
        with patch.object(decisions, "_request_choice_result",
                          return_value=(answer, None)):
            selection = decisions.select_decision(SELECT_REPORT, min_confidence=0.8)
        return decisions.apply_selection(SELECT_REPORT, selection)

    def test_read_final_decision_returns_extract_contract(self):
        final = decisions.read_final_decision(self._final_report(_judgment("C01", 0.9)))
        self.assertEqual(final, {
            "pass": False, "play": "主胜", "odds": 2.0, "edge": 0.08,
            "p_final": 0.54, "evidence": "medium", "stake": 1.0, "warnings": [],
        })

    def test_pass_final_decision(self):
        final = decisions.read_final_decision(self._final_report(_judgment("PASS", 0.9)))
        self.assertTrue(final["pass"])
        self.assertEqual(final["stake"], 0.0)

    def test_invalid_payloads_are_rejected(self):
        report = self._final_report(_judgment("C01", 0.9))
        for old, new in (('"edge":0.08', '"edge":-0.08'),
                         ('"odds":2.0', '"odds":1.0'),
                         ('"p_final":0.54', '"p_final":1.54'),
                         ('"schema":"decision_final/1"', '"schema":"x"'),
                         ('"evidence":"medium"', '"evidence":"huge"'),
                         ('"stake":1.0', '"stake":"1"')):
            with self.subTest(old=old):
                self.assertIn(old, report)
                self.assertIsNone(
                    decisions.read_final_decision(report.replace(old, new)))

    def test_extract_decision_prefers_final_block_without_llm(self):
        report = self._final_report(_judgment("C01", 0.9))
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "off"),
            patch.object(analyzer, "_extract_decision_llm") as llm,
        ):
            result = analyzer.extract_decision(report)
        llm.assert_not_called()
        self.assertEqual(result["play"], "主胜")
        self.assertEqual(result["stake"], 1.0)

    def test_manifest_strip_removes_final_block_comment(self):
        report = self._final_report(_judgment("C01", 0.9))
        stripped = analyzer.strip_rules_manifest(report)
        self.assertNotIn("decision_final", stripped)
        self.assertIn("- **选中候选 ID**：C01", stripped)


class TestFinalizeDecision(unittest.TestCase):
    def test_off_mode_returns_report_unchanged(self):
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "off"),
            patch.object(decisions, "select_decision") as select,
        ):
            self.assertIs(analyzer.finalize_decision(SELECT_REPORT), SELECT_REPORT)
        select.assert_not_called()

    def test_shadow_mode_schedules_log_and_returns_report(self):
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "shadow"),
            patch.object(analyzer, "_start_typesafe_shadow") as schedule,
        ):
            result = analyzer.finalize_decision(SELECT_REPORT, "H", "A", "L")
        self.assertIs(result, SELECT_REPORT)
        schedule.assert_called_once()
        self.assertIs(schedule.call_args.args[0], decisions.log_selection_shadow)

    def test_active_mode_rewrites_section_8(self):
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "active"),
            patch.object(config, "TYPESAFE_DECISION_MIN_CONFIDENCE", 0.8),
            patch.object(decisions, "_request_choice_result",
                         return_value=(_judgment("C01", 0.9), None)),
        ):
            result = analyzer.finalize_decision(SELECT_REPORT, "H", "A", "L")
        self.assertEqual(decisions.read_final_decision(result)["play"], "主胜")

    def test_active_mode_keeps_report_on_error(self):
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "active"),
            patch.object(decisions, "select_decision", side_effect=RuntimeError("x")),
        ):
            self.assertIs(analyzer.finalize_decision(SELECT_REPORT), SELECT_REPORT)

    def test_selection_log_contains_ids_not_report_text(self):
        with patch.object(decisions, "_request_choice_result",
                          return_value=(_judgment("C01", 0.9), None)):
            selection = decisions.select_decision(SELECT_REPORT, min_confidence=0.8)
        with self.assertLogs(decisions.log, level="INFO") as captured:
            decisions.log_selection(SELECT_REPORT, selection)
        line = "\n".join(captured.output)
        self.assertNotIn("conclusion_private_marker", line)
        self.assertNotIn("主胜", line)
        record = json.loads(line.split("TYPESAFE_DECISION ", 1)[1])
        self.assertEqual(record["final_choice"], "C01")
        self.assertEqual(record["baseline_choice"], "C01")
        self.assertTrue(record["agreement"])
        self.assertEqual(record["positive_ids"], ["C01", "C02"])


class V2StakeTests(unittest.TestCase):
    """docs/投注决策分层改造计划.md 9.1~9.3：五态凯利、金额精度、实价复核与探索记录。"""

    def setUp(self):
        for name, value in {"PARLAY_STAKE_BANKROLL": 100.0, "PARLAY_STAKE_CAP": 12.0, "EXPLORE_MODE": "on",
                            "EXPLORE_MIN_EDGE": -0.03, "EXPLORE_STAKE": 1.0, "QUALITY_MIN_TO_BET": 40}.items():
            patcher = patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_full_kelly_cases_from_plan(self):
        self.assertAlmostEqual(decisions.full_kelly({"win": .55, "lose": .45}, 2.0), 0.10, places=12)
        self.assertAlmostEqual(decisions.full_kelly({"win": .40, "push": .25, "lose": .35}, 1.95),
                               0.04210526, places=8)
        self.assertEqual(decisions.full_kelly({"win": .40, "half_lose": .20, "lose": .40}, 2.25), 0.0)
        self.assertEqual(decisions.full_kelly({"win": .30, "lose": .70}, 2.0), 0.0)
        mixed = {"win": .35, "half_win": .15, "push": .05, "half_lose": .10, "lose": .35}
        f = decisions.full_kelly(mixed, 2.1)
        r = (1.1, .55, 0.0, -.5, -1.0)
        p = [mixed[k] for k in ("win", "half_win", "push", "half_lose", "lose")]
        import math
        growth = lambda x: sum(pi * math.log(1 + x * ri) for pi, ri in zip(p, r))  # noqa: E731
        self.assertGreater(f, 0)
        self.assertGreaterEqual(growth(f), growth(f + 1e-4))
        self.assertGreaterEqual(growth(f), growth(f - 1e-4))

    def test_stake_fields_keep_full_precision_and_floor_to_cents(self):
        self.assertEqual(decisions.stake_plan({"win": .6, "lose": .4}, 2, .125).stake_display, 2.50)
        plan = decisions.stake_plan({"win": .55, "lose": .45}, 2.0, 0.125)
        self.assertAlmostEqual(plan.stake_raw, 1.25, places=12)
        self.assertEqual((plan.stake_display, plan.stake_exec, plan.amount_basis), (1.25, None, "reference"))
        p = 0.15903553                                     # Ajax 平局九家去水
        ajax = decisions.stake_plan({"win": p, "lose": 1 - p}, 6.46, 0.125)
        self.assertAlmostEqual(ajax.stake_raw, 0.062659, places=6)
        self.assertEqual(ajax.stake_display, 0.06)
        self.assertAlmostEqual(100 * 0.125 * 0.027 / 5.46, 0.061813, places=6)     # 旧二位 edge 近似
        tiny = decisions.stake_plan({"win": 0.2001, "lose": 0.7999}, 5.0, 0.125)
        self.assertEqual((tiny.stake_display, tiny.reason), (0.0, "below_display_unit"))
        self.assertGreater(tiny.stake_raw, 0)
        big = decisions.stake_plan({"win": .9, "lose": .1}, 3.0, 0.5)
        self.assertEqual((big.stake_capped, big.stake_display), (12.0, 12.0))
        self.assertEqual(str(decisions.floor_to_step(0.17, "0.05")), "0.15")
        self.assertEqual(decisions.stake_plan({"win": .55, "lose": .45}, 2.0, 0.0).reason, "zero_kelly")

    def test_review_exec_window_minimum_and_no_rounding_up(self):
        p = 0.15903553
        row = {"market": "h2h", "side": "draw", "line": None, "s_final": {"win": p, "lose": 1 - p}}
        quote = {"market": "h2h", "side": "draw", "line": None, "quoted_at_utc": "2026-12-06T13:00:00Z",
                 "odds_exec": 6.46, "min_stake": 1, "stake_step": "0.5"}
        window = {"predicted_utc": "2026-12-06T12:00:00Z", "kickoff_utc": "2026-12-06T13:30:00Z"}
        res = decisions.review_exec(row, quote, 0.125, **window)
        self.assertEqual((res["stake_exec"], res["reason"]), (0.0, "below_minimum"))
        self.assertIsNone(res["executed"])                  # 复核额不是成交额
        cheap = decisions.review_exec(row, {**quote, "odds_exec": 5.75}, 0.125, **window)
        self.assertEqual(cheap["reason"], "edge_exec_nonpositive")
        early = decisions.review_exec(row, {**quote, "quoted_at_utc": "2026-12-06T11:00:00Z"}, 0.125, **window)
        self.assertEqual(early["status"], "quote_out_of_window")
        wrong = decisions.review_exec(row, {**quote, "side": "home"}, 0.125, **window)
        self.assertEqual(wrong["status"], "key_mismatch")
        ok = decisions.review_exec(row, {**quote, "min_stake": 0.01, "stake_step": "0.01"}, 0.125, **window)
        self.assertEqual((ok["stake_exec"], ok["amount_basis"]), (0.06, "verified_quote"))
        for missing in ("min_stake", "stake_step", "odds_exec"):
            partial = {k: v for k, v in quote.items() if k != missing}
            self.assertIsNone(decisions.review_exec(row, partial, 0.125, **window)["stake_exec"])

    def _table(self, edges):
        from test_goal_pricing import v2_table
        from dataclasses import replace
        table = v2_table(0.0)
        rows = [replace(r, edge_final=edges.get(i, -0.10), eligible=True, pool_status="market_only")
                for i, r in enumerate(table.priced)]
        return replace(table, priced=rows)

    def test_explore_is_a_record_without_budget(self):
        table = self._table({3: -0.02, 5: -0.01})
        with patch.object(analyzer, "_reserve_explore", return_value=True) as counted, \
                patch.object(analyzer, "_explore_budget_left") as budget:
            obs = decisions.observe_pricing(table, "B", quality=100, signal="none")
        counted.assert_not_called()
        budget.assert_not_called()
        self.assertEqual((obs["kind"], obs["explore"]["id"]), ("explore", "C06"))
        self.assertEqual((obs["explore"]["counts_toward_daily"], obs["explore"]["parlay"]), (False, False))
        self.assertIsNone(decisions.explore_record(table, quality=100, modes=("conservative",)))
        self.assertIsNone(decisions.explore_record(table, quality=30))

    def test_blocked_or_unexecutable_positive_never_explores_or_falls_back(self):
        from dataclasses import replace
        table = self._table({4: 0.0005, 6: 0.0004})
        rows = list(table.priced)
        for i in (4, 6):
            rows[i] = replace(rows[i], n_books=5, book_role="primary", spread_minutes=5.0, loo_status="ok",
                              edge_loo=0.0003, edge_stress=0.0001, s_final={"win": 0.2001, "half_win": 0.0,
                              "push": 0.0, "half_lose": 0.0, "lose": 0.7999}, odds_ref=5.0)
        obs = decisions.observe_pricing(replace(table, priced=rows), "B", quality=100, signal="none")
        self.assertEqual((obs["kind"], obs["top"]["id"], obs["reason"]), ("positive", "C05", "below_display_unit"))
        self.assertNotIn("explore", obs)
        blocked = decisions.observe_pricing(self._table({4: 0.03}), "B", quality=100, signal="none")
        self.assertEqual((blocked["kind"], blocked["reason"]), ("positive", "all_positive_blocked"))
        self.assertNotIn("explore", blocked)


def _v2_fixture():
    """可通过规则 B 的一行（C06 平局）+ 其余负值行的新版程序表，以及照抄该表的报告。"""
    from dataclasses import replace
    from bot import candidates
    from test_goal_pricing import v2_table
    table = v2_table(0.0)
    rows = []
    for i, r in enumerate(table.priced):
        if i == 5:
            p = 0.30
            r = replace(r, s_final={"win": p, "half_win": 0.0, "push": 0.0, "half_lose": 0.0, "lose": 1 - p},
                        p_final=p, edge_final=p * r.odds_ref - 1, edge_base=p * r.odds_ref - 1,
                        n_books=5, book_role="primary", spread_minutes=5.0, loo_status="ok",
                        edge_loo=0.02, edge_stress=0.01, eligible=True, pool_status="market_only")
        else:
            r = replace(r, edge_final=-0.05, edge_base=-0.05)
        rows.append(r)
    table = replace(table, priced=rows)
    body = [ln for ln in candidates.format_table_v2(table).splitlines() if ln.startswith("|")]
    report = ("## 比赛：H vs A\n### 7. 最终精算结论\n- **亚盘判定**：无倾向\n- **信号强度**：无\n"
              "- **数据质量**：100 / 100\n- **影子倾向**：C01 让球 H -0.25｜置信度 55 / 100｜依据：x\n"
              "### 8. 投注决策\n" + "\n".join(body) + "\n- **选中候选 ID**：C06\n- **选中项**：胜平负 平局\n"
              "- **注额**：$0.5\n")
    return table, report


class V2FinalizeTests(unittest.TestCase):
    """docs/投注决策分层改造计划.md 10.1 / 10.2：off 不变、observe 只附记录、active 程序池定稿。"""

    def setUp(self):
        for name, value in {"TYPESAFE_DECISION_MODE": "active", "TYPESAFE_DECISION_MIN_CONFIDENCE": 0.8,
                            "PARLAY_STAKE_BANKROLL": 100.0, "PARLAY_STAKE_CAP": 12.0, "EXPLORE_MODE": "on",
                            "SHADOW_LEAN_MODE": "on", "QUALITY_MIN_TO_BET": 40}.items():
            patcher = patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.table, self.report = _v2_fixture()
        self.pricing = analyzer.PricingBundle(self.table, (), {"side": None, "pp": 0.0, "big": False})

    def _finalize(self, mode, report=None, jev=None):
        calls = []

        def fake(state, criteria, instructions, *, question_id):
            calls.append((dict(state), dict(criteria)))
            return jev, (None if jev else "jev_disabled")
        with patch.object(config, "DECISION_V2_MODE", mode), \
                patch.object(decisions, "_request_choice_result", side_effect=fake), \
                patch.object(analyzer, "_explore_budget_left", return_value=True), \
                patch.object(analyzer, "_reserve_explore", return_value=True):
            out = analyzer.finalize_decision(report or self.report, "H", "A", "Premier League",
                                             pricing=self.pricing)
        return out, calls

    def test_off_and_observe_keep_the_old_final(self):
        off, off_calls = self._finalize("off")
        observe, obs_calls = self._finalize("observe")
        old, new = decisions.read_final_decision(off), decisions.read_final_decision(observe)
        self.assertEqual(old, new)                               # 旧顶层结论不变
        self.assertIsNone(decisions.read_pricing_v2(off))
        pricing = decisions.read_pricing_v2(observe)
        self.assertEqual(pricing["observation"]["strategy"], "v2_observe")
        self.assertEqual(len(off_calls), len(obs_calls))         # Jev 次数不增加
        self.assertEqual(off.replace("\r", "").count("<!-- decision_final"), 1)
        self.assertNotIn("pricing_v2", analyzer.prepare_report_for_publish(observe))

    def test_active_selects_from_rule_b_pool_with_cent_amount(self):
        out, calls = self._finalize("active")
        final = decisions.read_final_decision(out)
        self.assertFalse(final["pass"])
        self.assertEqual(final["play"], "胜平负 平局")
        pricing = decisions.read_pricing_v2(out)
        obs = pricing["observation"]
        self.assertEqual((obs["strategy"], obs["final_source"], obs["passed"]), ("v2_active", "edge_max", ["C06"]))
        self.assertEqual(final["stake"], obs["amount"]["stake_display"])
        self.assertEqual(round(final["stake"], 2), final["stake"])
        self.assertIn("- **定价依据**：新版程序池（规则 B）", out)
        self.assertIn("- **模型初选注额**", out)
        state, criteria = calls[0]
        self.assertEqual(set(criteria), {"C06", "PASS"})        # Jev 只见通过池
        self.assertNotIn("影子倾向", state["section_7_conclusion"])
        again = decisions.apply_selection_v2(out, decisions.select_v2(
            out, self.table, min_confidence=0.8, use_jev=False), self.table)
        self.assertEqual(again.count("<!-- decision_final"), 1)    # 幂等
        self.assertEqual(again.count("- **定价依据**"), 1)

    def test_missing_pricing_or_failed_finalize_never_uses_unchecked_stake(self):
        with patch.object(decisions, "select_v2", side_effect=ValueError("bad input")):
            failed, calls = self._finalize("active")
            self.assertTrue(decisions.read_final_decision(failed)["pass"])
            self.assertEqual(calls, [])
        self.pricing = None
        missing, calls = self._finalize("active")
        self.assertTrue(decisions.read_final_decision(missing)["pass"])
        self.assertEqual(calls, [])

    def test_active_rejects_wrong_sign_and_ambiguous_eligibility(self):
        for report in (self.report.replace("H -0.25 |", "H +0.25 |"),
                       self.report.replace("| eligible |", "| pending |")):
            out, calls = self._finalize("active", report)
            self.assertTrue(decisions.read_final_decision(out)["pass"])
            self.assertEqual(calls, [])

    def test_active_respects_jev_pass_and_falls_back_on_low_confidence(self):
        judgment = decisions.ChoiceJudgment("PASS", 0.9, {"PASS": 0.9}, "m", "m", "r", 1)
        out, _ = self._finalize("active", jev=judgment)
        self.assertTrue(decisions.read_final_decision(out)["pass"])
        self.assertEqual(decisions.read_pricing_v2(out)["observation"]["final_source"], "jev_pass")
        low = decisions.ChoiceJudgment("PASS", 0.5, {"PASS": 0.5}, "m", "m", "r", 1)
        out, _ = self._finalize("active", jev=low)
        self.assertEqual(decisions.read_final_decision(out)["play"], "胜平负 平局")

    def test_table_mismatch_is_a_readable_pass(self):
        broken = self.report.replace("| C03 |", "| C03 | 多出来的一列 |", 1)
        out, calls = self._finalize("active", report=broken)
        final = decisions.read_final_decision(out)
        self.assertTrue(final["pass"])
        self.assertEqual(decisions.read_pricing_v2(out)["observation"]["final_source"], "table_mismatch")
        self.assertEqual(calls, [])
        renamed = self.report.replace("胜平负 平局 |", "胜平负 和局 |", 1)
        out, _ = self._finalize("active", report=renamed)
        self.assertEqual(decisions.read_pricing_v2(out)["observation"]["final_source"], "table_mismatch")

    def test_wrong_numbers_are_redrawn_and_writer_exclusion_is_kept(self):
        row6 = next(l for l in self.report.splitlines() if l.startswith("| C06 |"))
        wrong = self.report.replace(row6, row6.replace(row6.split("|")[7].strip(), "+9.9%"), 1)
        check = decisions.v2_table_check(wrong, self.table)
        self.assertEqual((check["status"], check["redraw"]), ("redrawn", ["C06"]))
        out, _ = self._finalize("active", report=wrong)
        self.assertNotIn("+9.9%", out.split("<!-- decision_final")[0])
        excluded = self.report.replace(row6, row6.replace("eligible", "excluded"), 1)
        out, _ = self._finalize("active", report=excluded)
        self.assertTrue(decisions.read_final_decision(out)["pass"])
        self.assertEqual(decisions.v2_table_check(excluded, self.table)["writer_excluded"], ["C06"])
        fixed, _ = self._finalize("active", excluded.replace(row6.split("|")[7].strip(), "+9.9%"))
        self.assertEqual(decisions.v2_table_check(fixed, self.table)["writer_excluded"], ["C06"])
        self.assertEqual(decisions.read_pricing_v2(fixed)["observation"]["passed"], [])

    def test_active_never_places_an_explore_bet(self):
        from dataclasses import replace
        rows = [replace(r, edge_final=-0.01 if i == 3 else -0.05) for i, r in enumerate(self.table.priced)]
        self.pricing = analyzer.PricingBundle(replace(self.table, priced=rows), (), {})
        from bot import candidates
        body = [ln for ln in candidates.format_table_v2(self.pricing.table).splitlines() if ln.startswith("|")]
        report = self.report.split("### 8. 投注决策")[0] + "### 8. 投注决策\n" + "\n".join(body) + "\n"
        out, _ = self._finalize("active", report=report)
        final = decisions.read_final_decision(out)
        self.assertTrue(final["pass"])
        self.assertNotEqual(final.get("tier"), "explore")
        obs = decisions.read_pricing_v2(out)["observation"]
        self.assertEqual((obs["kind"], obs["explore"]["id"]), ("explore", "C04"))
        from bot import parlay
        self.assertFalse(parlay._leg_ok(final)[0])

    def test_top_summary_money_line_follows_program_final(self):
        summary = "> **赛前精算摘要**\n> - 资金决策：**C16 弗赖堡进球大 1.5，edge +1.7%**\n\n### 1. 数据提取\n"
        report = self.report.replace("## 比赛：H vs A\n", "## 比赛：H vs A\n" + summary, 1)
        out, _ = self._finalize("active", report=report)
        head = out.split("### 1. 数据提取")[0]
        self.assertNotIn("C16", head)
        self.assertIn("> - 资金决策：胜平负 平局 @", head)
        self.assertIn("（程序定稿，未核实成交条件）", head)

    def test_rollback_drill_off_matches_no_pricing(self):
        """13.4：DECISION_V2_MODE=off 时，热门、冷门、走盘线与空仓四种情形的输出和探索计数都与不传定价一致。"""
        lines = self.report.splitlines()
        rows = [i for i, l in enumerate(lines) if l.startswith("| C")]

        def variant(positive_id):
            out = list(lines)
            for i in rows:
                cells = out[i].split("|")
                cid = cells[1].strip()
                cells[7] = " +3.0% " if cid == positive_id else " −4.0% "
                out[i] = "|".join(cells)
            return "\n".join(out) + "\n"
        cases = {"热门": variant("C05"), "冷门": variant("C07"), "走盘线": variant("C03"), "空仓": variant("")}
        for name, report in cases.items():
            with self.subTest(name), patch.object(config, "DECISION_V2_MODE", "off"), \
                    patch.object(decisions, "_request_choice_result", return_value=(None, "jev_disabled")), \
                    patch.object(analyzer, "_explore_budget_left", return_value=True), \
                    patch.object(analyzer, "_reserve_explore", return_value=True) as counted:
                plain = analyzer.finalize_decision(report, "H", "A", "Premier League")
                plain_count = counted.call_count
                with_pricing = analyzer.finalize_decision(report, "H", "A", "Premier League",
                                                          pricing=self.pricing)
                self.assertEqual(plain, with_pricing)
                self.assertEqual(counted.call_count, 2 * plain_count)
                self.assertIsNone(decisions.read_pricing_v2(with_pricing))

    def test_typesafe_not_active_disables_v2(self):
        with patch.object(config, "TYPESAFE_DECISION_MODE", "shadow"), \
                patch.object(config, "DECISION_V2_MODE", "active"):
            self.assertEqual(config.decision_v2_mode(), "off")
            with patch.object(analyzer, "_start_typesafe_shadow"):
                out = analyzer.finalize_decision(self.report, pricing=self.pricing)
        self.assertEqual(out, self.report)


if __name__ == "__main__":
    unittest.main()


NEW_FORMAT_REPORT = SELECT_REPORT.replace(
    "- **置信度**：72 / 100",
    "- **信号强度**：无\n- **数据质量**：85 / 100（扣分构成：时效 5、不同步 5、临场附加 5）",
).replace("- **证据强度与凯利分数**：中，k=1/4",
          "- **信号强度与凯利分数**：基础 k 1/8 × 质量系数 1.0 = 1/8")


class TestSignalQualityTiers(unittest.TestCase):
    def _select(self, report, answer=None, **kwargs):
        with patch.object(decisions, "_request_choice_result",
                          return_value=(answer, None)) as request:
            return decisions.select_decision(
                report, "Home", "Away", "League", min_confidence=0.8, **kwargs), request

    def test_parse_signal_and_quality(self):
        self.assertEqual(decisions.parse_signal_strength(NEW_FORMAT_REPORT), "none")
        self.assertEqual(decisions.parse_data_quality(NEW_FORMAT_REPORT), 85)
        self.assertIsNone(decisions.parse_signal_strength(SELECT_REPORT))
        strong = NEW_FORMAT_REPORT.replace("信号强度**：无", "信号强度**：强")
        self.assertEqual(decisions.parse_signal_strength(strong), "strong")

    def test_kelly_is_base_times_quality_factor(self):
        self.assertEqual(decisions.kelly_fraction("none", 85), 0.125)
        self.assertEqual(decisions.kelly_fraction("medium", 70), 0.25 * 0.75)
        self.assertEqual(decisions.kelly_fraction("strong", 45), 0.5 * 0.5)
        self.assertEqual(decisions.kelly_fraction("strong", 30), 0.0)
        self.assertEqual(decisions.kelly_fraction(None, None, evidence="strong"), 0.125)
        self.assertEqual(decisions.kelly_fraction(None, None, evidence="none"), 0.0)

    def test_signal_capped_at_weak_without_verified_hypotheses(self):
        strong = NEW_FORMAT_REPORT.replace("信号强度**：无", "信号强度**：强")
        with patch.object(decisions, "verified_hypothesis_count", return_value=0):
            selection, _ = self._select(strong, _judgment("C01", 0.9))
        self.assertEqual(selection.signal, "weak")
        self.assertEqual(selection.k, 0.125)
        with patch.object(decisions, "verified_hypothesis_count", return_value=1):
            selection, _ = self._select(strong, _judgment("C01", 0.9))
        self.assertEqual(selection.signal, "strong")
        self.assertEqual(selection.k, 0.5)

    def test_registry_currently_has_no_verified_hypotheses(self):
        self.assertEqual(decisions.verified_hypothesis_count(), 0)

    def test_value_bet_uses_quality_factor_and_writes_tier(self):
        report = NEW_FORMAT_REPORT.replace("85 / 100", "65 / 100")
        selection, _ = self._select(report, _judgment("C01", 0.9))
        self.assertEqual(selection.tier, "value")
        self.assertEqual(selection.k, 0.125 * 0.75)
        self.assertEqual(selection.stake, 0.8)          # 100×0.09375×0.08/1.0 = 0.75 → 0.8
        output = decisions.apply_selection(report, selection)
        self.assertIn('"tier":"value"', output)
        self.assertIn("数据质量 65", output)

    def test_explore_tier_when_no_positive_edge(self):
        report = NEW_FORMAT_REPORT.replace("+8.0%", "−1.0%").replace("+8.3%", "−2.5%")
        selection, request = self._select(report)
        request.assert_not_called()
        self.assertEqual(selection.tier, "explore")
        self.assertEqual(selection.source, "explore")
        self.assertEqual(selection.selected_id, "C01")   # −1.0% 是最高
        self.assertEqual(selection.stake, 1.0)
        output = decisions.apply_selection(report, selection)
        self.assertIn("探索注", output)
        final = decisions.read_final_decision(output)
        self.assertTrue(final["pass"])                   # 串关抽取视同 pass
        self.assertEqual(final["tier"], "explore")

    def test_no_explore_when_all_edges_below_floor_or_budget_used(self):
        report = NEW_FORMAT_REPORT.replace("+8.0%", "−4.0%").replace("+8.3%", "−5.0%")
        selection, _ = self._select(report)
        self.assertEqual(selection.selected_id, "PASS")
        self.assertEqual(selection.source, "no_positive_edge")
        report = NEW_FORMAT_REPORT.replace("+8.0%", "−1.0%").replace("+8.3%", "−2.5%")
        selection, _ = self._select(report, explore_allowed=False)
        self.assertEqual(selection.selected_id, "PASS")

    def test_low_quality_passes_everything(self):
        report = NEW_FORMAT_REPORT.replace("85 / 100", "35 / 100")
        selection, request = self._select(report, _judgment("C01", 0.9))
        request.assert_not_called()
        self.assertEqual(selection.source, "low_quality")
        self.assertEqual(selection.selected_id, "PASS")
        self.assertIn("数据质量 35", decisions.apply_selection(report, selection))

    def test_parlay_rejects_explore_leg(self):
        from bot import parlay
        ok, reason = parlay._leg_ok({"tier": "explore", "edge": 0.0, "evidence": "medium"})
        self.assertFalse(ok)
        self.assertIn("探索注", reason)

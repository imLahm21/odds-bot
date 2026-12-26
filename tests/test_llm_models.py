"""LLM 主模型、回退模型与既有 odds.db 一次性迁移测试。"""

import os
import json
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("APIFOOTBALL_KEY", "offline-test-key")

# 本地最小测试环境可能未安装 bot 运行依赖；这些测试不发网络请求。
try:
    import dotenv  # noqa: F401
except ModuleNotFoundError:
    dotenv_stub = types.ModuleType("dotenv")
    dotenv_stub.load_dotenv = lambda *args, **kwargs: None
    sys.modules["dotenv"] = dotenv_stub

try:
    import requests  # noqa: F401
except ModuleNotFoundError:
    requests_stub = types.ModuleType("requests")
    requests_stub.exceptions = types.SimpleNamespace(
        Timeout=TimeoutError, RequestException=Exception)
    requests_stub.post = lambda *args, **kwargs: None
    sys.modules["requests"] = requests_stub

try:
    import jwt  # noqa: F401
except ModuleNotFoundError:
    jwt_stub = types.ModuleType("jwt")
    jwt_stub.encode = lambda *args, **kwargs: "token"
    sys.modules["jwt"] = jwt_stub

try:
    import markdown  # noqa: F401
except ModuleNotFoundError:
    markdown_stub = types.ModuleType("markdown")
    markdown_stub.markdown = lambda text, **kwargs: text
    sys.modules["markdown"] = markdown_stub

from bot import analyzer, config, db, llm_client, tgbot   # noqa: E402
from bot import full_model_settings                         # noqa: E402
from scripts import probe_llm_efforts                       # noqa: E402

# OpenRouter 本地别名（-op），按授权组与追加顺序列出。
_OP_GPT = ("gpt-6-astra-op", "gpt-6.1-sol-op", "gpt-6.1-terra-op",
           "gpt-6-sol-op", "gpt-6-luna-op", "gpt-6.3-astra-op")
_OP_GEMINI = ("gemini-4-carbon-op", "gemini-4-argon-op", "gemini-4-hydrogen-op",
              "gemini-3.8-flash-op", "gemini-4-neon-op")
_OP_CLAUDE_56 = ("claude-opus-5-6-op", "claude-sonnet-5-6-op")
_OP_CLAUDE = ("claude-fable-5-2-op", "claude-opus-5-5-op", "claude-sonnet-5-5-op",
              "claude-haiku-5-5-op") + _OP_CLAUDE_56
_OP_GROK = ("grok-4.7-op", "grok-4.6-op", "grok-4.5-op")
_OP_MODELS = _OP_GPT + _OP_GEMINI + _OP_CLAUDE + _OP_GROK
# 首批之后单独追加的 -op 模型不参与首批菜单顺序。
_OP_FIRST_BATCH = tuple(m for m in _OP_MODELS
                        if m not in {"gemini-4-neon-op", "gpt-6.3-astra-op", *_OP_CLAUDE_56})
_OP_LIGHT = frozenset({"gpt-6-luna-op", "claude-haiku-5-5-op"})
_OP_HEAVY = frozenset(_OP_MODELS) - _OP_LIGHT - {"grok-4.5-op", "claude-sonnet-5-6-op"}
_OP_BALANCED = (frozenset(_OP_MODELS) - _OP_LIGHT
                - {"gpt-6-astra-op", "gpt-6.3-astra-op", "claude-fable-5-2-op",
                   "claude-opus-5-5-op", "claude-opus-5-6-op"})


# 当前「恢复模型默认」的主模型方案（2026-12-06 按 Artificial Analysis 重定）：
# 访客三档默认留空，由管理员在 /llm 面板按需开放。
PRIMARY = {
    "model_heavy": "gpt-6.2-astra-cpa",
    "model_heavy_visitor": "",
    "model_balanced": "gpt-6.2-sol-cpa",
    "model_balanced_visitor": "",
    "model_light": "gpt-6-luna",
    "model_light_visitor": "",
}

# 版本化迁移（LLM_TIER_MODEL_PROFILE_UPGRADES + GPT 分离）把 v1 旧方案改写成的主模型方案。
# 迁移目标不随「恢复默认」变化，只有新装库才直接拿到 PRIMARY。
MIGRATED_PRIMARY = {
    "model_heavy": "gpt-6-astra-cpa",
    "model_heavy_visitor": "deepseek-v4-pro",
    "model_balanced": "gpt-5.6-terra",
    "model_balanced_visitor": "deepseek-v4.1-flash",
    "model_light": "gpt-6-luna",
    "model_light_visitor": "gpt-6-luna",
}

# 上一版（v1）的主模型方案，被 PROFILE_UPGRADES 第一条精确识别。
OLD_PRIMARY = {
    "model_heavy": "gpt-6-astra",
    "model_heavy_visitor": "grok-4.6",
    "model_balanced": "gpt-5.6-sol",
    "model_balanced_visitor": "grok-4.6",
    "model_light": "deepseek-v4-flash",
    "model_light_visitor": "deepseek-v4-flash",
}

# 已彻底下线的旧模型名（不在 LLM_MODELS 里），由 UPGRADE_MAP 单值改写。
RETIRED_VALUES = {
    "model_heavy": "gpt-5.5",
    "model_heavy_visitor": "gpt-5.5",
    "model_balanced": "gpt-5.4-mini",
    "model_balanced_visitor": "gpt-5.4-mini",
    "model_light": "gpt-5.4-mini",
    "model_light_visitor": "gpt-5.4-mini",
}

# RETIRED_VALUES 经单值映射后应得到的主模型值。
RETIRED_UPGRADED = {
    "model_heavy": "grok-4.6",
    "model_heavy_visitor": "deepseek-v4-pro",
    "model_balanced": "grok-4.5",
    "model_balanced_visitor": "deepseek-v4.1-flash",
    "model_light": "gpt-6-luna",
    "model_light_visitor": "gpt-6-luna",
}

# 上一版（v1）的回退方案，被 PROFILE_UPGRADES 第二条精确识别。
V1_FALLBACK_PROFILE = {
    "model_heavy": "grok-4.6",
    "model_heavy_visitor": "grok-4.6",
    "model_balanced": "grok-4.6",
    "model_balanced_visitor": "grok-4.6",
    "model_light": "deepseek-v4-flash",
    "model_light_visitor": "deepseek-v4-flash",
}

V1_FALLBACK_UPGRADED = {
    "model_heavy": "grok-4.6",
    "model_heavy_visitor": "deepseek-v4-pro",
    "model_balanced": "grok-4.5",
    "model_balanced_visitor": "deepseek-v4.1-flash",
    "model_light": "gpt-6-luna",
    "model_light_visitor": "gpt-6-luna",
}

# 回退槽（fallback_*）的 seed 默认值。db 现在存 12 个键 = 6 主 + 6 回退。
# 管理员回退与主模型分属不同密钥组；访客回退随访客主模型一起留空。
FALLBACK_SLOTS = {
    "fallback_heavy": "gemini-4-carbon-op",
    "fallback_heavy_visitor": "",
    "fallback_balanced": "gemini-4-hydrogen-op",
    "fallback_balanced_visitor": "",
    "fallback_light": "deepseek-v4.1-flash",
    "fallback_light_visitor": "",
}


def full_state(primary: dict) -> dict:
    """把 6 个主模型期望值补成 get_llm_runtime_state 返回的完整 12 键。"""
    return {**primary, **FALLBACK_SLOTS}


# 供 patch llm_client._runtime_models 用：绕开 DB，锁定 12 槽位取值。
RUNTIME_MODELS = full_state(PRIMARY)


class _FakeBreaker:
    def __init__(self):
        self.records = []
        self.state = "CLOSED"

    def allow(self):
        return True

    def record(self, ok):
        self.records.append(ok)

    def stats(self):
        return {
            "state": self.state,
            "consecutive": 0,
            "total": len(self.records),
            "fails": sum(1 for ok in self.records if not ok),
            "error_rate": 0.0,
            "half_ok": 0,
            "open_remain": 0,
        }


class TestModelProfile(unittest.TestCase):
    def test_primary_and_fallback_exactly_match_profile(self):
        actual = {}
        for tier in config.LLM_TIER_MODELS:
            actual[f"model_{tier}"] = config.llm_tier_default(tier, False)
            actual[f"model_{tier}_visitor"] = config.llm_tier_default(tier, True)
        self.assertEqual(actual, PRIMARY)
        self.assertEqual(config.LLM_FALLBACK_TIER_MODELS, {
            "heavy": {"admin": "gemini-4-carbon-op", "visitor": ""},
            "balanced": {"admin": "gemini-4-hydrogen-op", "visitor": ""},
            "light": {"admin": "deepseek-v4.1-flash", "visitor": ""},
        })
        self.assertEqual(config.LLM_MODEL, "gpt-6.2-astra-cpa")
        self.assertEqual(config.LLM_LIVE_MODEL, "gpt-6-luna")
        self.assertEqual(
            {model: config.llm_route_groups_for_model(model)
             for model in config.LLM_MODELS},
            {
                "gpt-6-astra": ("ik_gpt",),
                "gpt-5.6-sol": ("ik_gpt",),
                "gpt-6-sol": ("ik_gpt",),
                "gpt-6.1-sol": ("ik_gpt",),
                "claude-opus-5-5": ("ik_claude",),
                "claude-sonnet-5-5": ("ik_claude",),
                "grok-4.7": ("ik_grok",),
                "gpt-6-luna": ("cpa_gpt",),
                "gemini-3.8-flash": ("ik_gemini",),
                "gemini-4-argon": ("ik_gemini",),
                "glm-5.3": ("ik_glm",),
                "grok-4.6": ("ik_grok",),
                "deepseek-v4-pro": ("ik_deepseek",),
                "deepseek-v4.1-flash": ("ik_deepseek",),
                "gpt-5.6-terra": ("ik_gpt",),
                "glm-5.3-flash": ("ik_glm",),
                "grok-4.5": ("ik_grok",),
                "gpt-5.6-luna": ("cpa_gpt",),
                "claude-opus-5-5-high": ("cpa_claude",),
                "claude-sonnet-5-5-high": ("cpa_claude",),
                "gemini-3.8-flash-high": ("cpa_gemini",),
                "gemini-4-argon-high": ("cpa_gemini",),
                "gpt-6-astra-cpa": ("cpa_gpt",),
                "gpt-6.1-sol-cpa": ("cpa_gpt",),
                "gpt-6.1-terra-cpa": ("cpa_gpt",),
                "gemini-4-hydrogen-xhigh": ("cpa_gemini",),
                "gemini-4-carbon": ("ik_gemini",),
                "gemini-4-hydrogen": ("ik_gemini",),
                **{model: ("op_gpt",) for model in _OP_GPT},
                **{model: ("op_gemini",) for model in _OP_GEMINI},
                **{model: ("op_claude",) for model in _OP_CLAUDE},
                **{model: ("op_grok",) for model in _OP_GROK},
                "gpt-6.2-sol-cpa": ("cpa_gpt",),
                "gpt-6.2-astra-cpa": ("cpa_gpt",),
                "gpt-6.3-astra-cpa": ("cpa_gpt",),
                "gpt-6.2-sol": ("ik_gpt",),
                "gpt-6.2-astra": ("ik_gpt",),
            })

    def test_group_inferred_from_model_prefix(self):
        """新模型沿用 IK 家族路由；CPA 模型按明确清单开放。"""
        self.assertEqual(
            config.llm_route_groups_for_model("grok-4.7"), ("ik_grok",))
        self.assertEqual(
            config.llm_route_groups_for_model("deepseek-v5"),
            ("ik_deepseek",))
        self.assertEqual(
            config.llm_route_groups_for_model("glm-6"), ("ik_glm",))
        self.assertEqual(
            config.llm_route_groups_for_model("gemini-4-flash"),
            ("ik_gemini",))
        self.assertEqual(
            config.llm_route_groups_for_model("gpt-7-nova"), ("ik_gpt",))
        self.assertEqual(
            config.llm_route_groups_for_model("gpt-5.6-luna"),
            ("cpa_gpt",))
        self.assertEqual(config.llm_route_groups_for_model("llama-4"), ())
        self.assertEqual(config.llm_route_groups_for_model(""), ())
        self.assertTrue(config.llm_model_registered("gpt-6-astra"))
        # gpt-5.6-terra 已重新登记为中型池成员（用户方案），不再算「下线」
        self.assertTrue(config.llm_model_registered("gpt-5.6-terra"))
        # gpt-5.5 才是彻底下线的名字：前缀仍能推出组，但 registered 为 False——
        # 这正是「能推出组 ≠ 仍在服役」的场景。
        self.assertFalse(config.llm_model_registered("gpt-5.5"))
        self.assertEqual(
            config.llm_route_groups_for_model("gpt-5.5"), ("ik_gpt",))

    def test_tier_pools_keep_light_isolated_and_allow_intentional_overlap(self):
        """Terra/GLM Flash 跨 heavy+balanced；走地 light 仍与重任务隔离。"""
        heavy = set(config.llm_tier_eligible_models("heavy"))
        balanced = set(config.llm_tier_eligible_models("balanced"))
        light = set(config.llm_tier_eligible_models("light"))
        self.assertEqual(heavy, {
            "gpt-6-astra", "gpt-6-sol", "gpt-6.1-sol", "gemini-3.8-flash", "glm-5.3",
            "grok-4.6", "deepseek-v4-pro", "deepseek-v4.1-flash",
            "gpt-5.6-terra", "glm-5.3-flash", "grok-4.7",
            "claude-opus-5-5", "claude-sonnet-5-5", "gemini-4-argon",
            "claude-opus-5-5-high", "claude-sonnet-5-5-high",
            "gemini-3.8-flash-high", "gemini-4-argon-high",
            "gpt-6-astra-cpa", "gpt-6.1-sol-cpa", "gpt-6.1-terra-cpa",
            "gemini-4-hydrogen-xhigh", "gemini-4-carbon", "gemini-4-hydrogen",
            *_OP_HEAVY, "gpt-6.2-sol-cpa", "gpt-6.2-astra-cpa", "gpt-6.2-sol", "gpt-6.2-astra",
            "gpt-6.3-astra-cpa",
        })
        self.assertEqual(balanced, {*_OP_BALANCED, "gpt-5.6-terra", "deepseek-v4.1-flash",
                                    "gpt-6.1-sol-cpa", "gpt-6.1-terra-cpa", "gpt-6.2-sol-cpa",
                                    "gpt-6.2-sol",
                                    "glm-5.3-flash", "grok-4.5",
                                    "gpt-6-sol", "gpt-6.1-sol", "grok-4.6",
                                    "grok-4.7", "gemini-3.8-flash", "claude-sonnet-5-5",
                                    "gemini-4-argon", "claude-sonnet-5-5-high",
                                    "gemini-3.8-flash-high", "gemini-4-argon-high",
                                    "gemini-4-hydrogen-xhigh", "gemini-4-carbon",
                                    "gemini-4-hydrogen"})
        self.assertEqual(light, {"deepseek-v4.1-flash", "gpt-5.6-luna", "gpt-6-luna",
                                 "gpt-6-luna-op", "claude-haiku-5-5-op"})
        self.assertNotIn("gpt-5.6-sol", heavy | balanced | light)
        self.assertEqual(heavy & balanced,
                         {*(_OP_HEAVY & _OP_BALANCED), "gpt-5.6-terra", "deepseek-v4.1-flash",
                          "gpt-6.1-sol-cpa", "gpt-6.1-terra-cpa", "gpt-6.2-sol-cpa",
                          "gpt-6.2-sol",
                          "glm-5.3-flash", "gpt-6-sol", "gpt-6.1-sol", "grok-4.6",
                          "grok-4.7", "gemini-3.8-flash", "claude-sonnet-5-5",
                          "gemini-4-argon", "claude-sonnet-5-5-high",
                          "gemini-3.8-flash-high", "gemini-4-argon-high",
                          "gemini-4-hydrogen-xhigh", "gemini-4-carbon",
                          "gemini-4-hydrogen"})
        # 唯一刻意的跨轻档模型：DeepSeek V4.1 Flash 作走地回退（关思考首字最快）。
        # 走地调用的强度/超时由轻档调用方决定，与它在重档的用法互不影响。
        self.assertEqual(heavy & light, {"deepseek-v4.1-flash"})
        self.assertEqual(balanced & light, {"deepseek-v4.1-flash"})

    def test_cpa_models_are_appended_without_reordering_existing_menu_indices(self):
        new_models = (
            "claude-opus-5-5-high", "claude-sonnet-5-5-high",
            "gemini-3.8-flash-high", "gemini-4-argon-high",
            "gpt-6-astra-cpa", "gpt-6.1-sol-cpa", "gpt-6.1-terra-cpa",
            "gemini-4-hydrogen-xhigh", "gemini-4-carbon", "gemini-4-hydrogen",
        )
        cpa_62 = ("gpt-6.2-sol-cpa", "gpt-6.2-astra-cpa")
        neon = ("gemini-4-neon-op",)
        ik_62 = ("gpt-6.2-sol", "gpt-6.2-astra")
        astra_63 = ("gpt-6.3-astra-cpa", "gpt-6.3-astra-op")
        appended = new_models + _OP_FIRST_BATCH + cpa_62 + neon + ik_62 + astra_63 + _OP_CLAUDE_56
        self.assertEqual(tuple(config.LLM_MODELS)[-len(appended):], appended)
        for tier, expected in (
            ("heavy", new_models + tuple(m for m in _OP_FIRST_BATCH if m in _OP_HEAVY)
             + cpa_62 + neon + ik_62 + astra_63 + _OP_CLAUDE_56[:1]),
            ("balanced", new_models[1:4] + new_models[5:]
             + tuple(m for m in _OP_FIRST_BATCH if m in _OP_BALANCED)
             + cpa_62[:1] + neon + ik_62[:1] + _OP_CLAUDE_56[1:]),
        ):
            self.assertEqual(tuple(config.llm_tier_eligible_models(tier))[-len(expected):],
                             expected)
        # 2026-12-06 DeepSeek V4.1 Flash 加入轻档作走地回退：它登记得早，排在轻档首位，
        # 轻档选择菜单序号整体后移一位（部署前发出的轻档选择菜单需重新打开）。
        self.assertEqual(config.llm_tier_eligible_models("light"),
                         ["deepseek-v4.1-flash", "gpt-5.6-luna", "gpt-6-luna",
                          "gpt-6-luna-op", "claude-haiku-5-5-op"])

    def test_effort_labels_and_per_model_capabilities(self):
        self.assertEqual(config.LLM_EFFORT_LABELS, {
            "none": "关闭 / none", "low": "低 / low",
            "medium": "普通 / medium", "high": "高 / high",
            "xhigh": "极高 / xhigh", "max": "最高 / max", "ultra": "超高 / ultra",
        })
        self.assertEqual(config.llm_model_efforts("gemini-3.8-flash"),
                         ("low", "medium", "high"))
        # Google 官方：xhigh 仅 Hydrogen 支持；Gemini 4 不能关闭思考
        for model in ("gemini-4-argon", "gemini-4-argon-high", "gemini-4-carbon"):
            self.assertEqual(config.llm_model_efforts(model), ("low", "medium", "high"))
        for model in ("gemini-4-hydrogen", "gemini-4-hydrogen-xhigh"):
            self.assertEqual(config.llm_model_efforts(model),
                             ("low", "medium", "high", "xhigh"))
        self.assertEqual(config.llm_model_efforts("gemini-4-argon"),
                         ("low", "medium", "high"))
        self.assertEqual(config.llm_model_efforts("gpt-6-astra"),
                         ("low", "medium", "high", "xhigh", "max", "ultra"))
        self.assertEqual(config.llm_model_efforts("gpt-5.6-sol"),
                         ("none", "low", "medium", "high", "xhigh", "max",
                          "ultra"))
        self.assertEqual(config.llm_model_efforts("gpt-6-sol"),
                         config.llm_model_efforts("gpt-5.6-sol"))
        self.assertEqual(config.llm_model_efforts("gpt-6.1-sol"),
                         ("low", "medium", "high", "xhigh", "max"))
        for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
            self.assertEqual(config.llm_model_efforts(model),
                             ("low", "medium", "high", "xhigh", "max"))
        self.assertEqual(config.llm_model_efforts("grok-4.7"),
                         config.llm_model_efforts("grok-4.6"))
        self.assertEqual(config.llm_model_efforts("gpt-6-luna"),
                         config.llm_model_efforts("gpt-5.6-luna"))
        self.assertEqual(config.llm_model_efforts("gpt-5.6-terra"),
                         ("none", "low", "medium", "high", "xhigh", "max"))
        self.assertEqual(config.llm_model_efforts("glm-5.3"),
                         ("low", "high", "max"))
        self.assertEqual(config.llm_model_efforts("glm-5.3-flash"),
                         ("low", "high", "max"))
        for effort in ("none", "minimal", "medium", "xhigh", "ultra"):
            self.assertFalse(config.llm_model_supports_effort("glm-5.3-flash", effort))
        self.assertEqual(config.llm_model_efforts("grok-4.6"),
                         ("low", "medium", "high", "xhigh"))
        self.assertEqual(config.llm_model_efforts("deepseek-v4.1-flash"),
                         ("none", "low", "high", "max"))
        self.assertEqual(config.llm_model_efforts("gpt-5.6-luna"),
                         ("none", "low", "medium", "high", "xhigh", "max"))
        # 未登记私有模型无法本地判断，保持升级前的全部可选行为。
        self.assertEqual(config.llm_model_efforts("custom-private-model"),
                         tuple(config.LLM_EFFORT_LABELS))

    def test_output_token_budget_parsing_and_per_model_override(self):
        parsed = config._parse_model_token_limits(
            "deepseek-v4-pro:48000, glm-5.3:64000, bad, zero:0, nope:x")
        self.assertEqual(parsed, {
            "deepseek-v4-pro": 48000,
            "glm-5.3": 64000,
        })
        with (
            patch.object(config, "LLM_MAX_TOKENS", 32000),
            patch.object(config, "LLM_MODEL_MAX_TOKENS",
                         {"deepseek-v4-pro": 48000}),
        ):
            self.assertEqual(
                config.llm_max_tokens_for_model("deepseek-v4-pro"), 48000)
            self.assertEqual(
                config.llm_max_tokens_for_model("gpt-6-astra"), 32000)
        with (
            patch.object(config, "LLM_INPUT_WARN_TOKENS", 240000),
            patch.object(config, "LLM_MODEL_INPUT_WARN_TOKENS",
                         {"deepseek-v4-pro": 220000}),
        ):
            self.assertEqual(
                config.llm_input_warn_tokens_for_model("deepseek-v4-pro"),
                220000)
            self.assertEqual(
                config.llm_input_warn_tokens_for_model("gpt-6-astra"),
                240000)

    def test_cpa_model_budgets_are_independent_from_ik_standard_names(self):
        budgets = config._parse_model_token_limits(
            "claude-opus-5-5:128000,claude-opus-5-5-high:64000,"
            "claude-sonnet-5-5-high:128000,gemini-3.8-flash-high:65536,"
            "gemini-4-argon-high:65536")
        warnings = config._parse_model_token_limits(
            "claude-opus-5-5:500000,claude-opus-5-5-high:700000,"
            "claude-sonnet-5-5-high:700000,gemini-3.8-flash-high:700000,"
            "gemini-4-argon-high:700000")
        with (
            patch.object(config, "LLM_MODEL_MAX_TOKENS", budgets),
            patch.object(config, "LLM_MODEL_INPUT_WARN_TOKENS", warnings),
        ):
            self.assertEqual(config.llm_max_tokens_for_model("claude-opus-5-5"), 128000)
            self.assertEqual(config.llm_max_tokens_for_model("claude-opus-5-5-high"), 64000)
            self.assertEqual(config.llm_input_warn_tokens_for_model("claude-opus-5-5"), 500000)
            for model in (
                "claude-opus-5-5-high", "claude-sonnet-5-5-high",
                "gemini-3.8-flash-high", "gemini-4-argon-high",
            ):
                self.assertEqual(config.llm_max_tokens_for_model(model), budgets[model])
                self.assertEqual(config.llm_input_warn_tokens_for_model(model), 700000)

    def test_analyze_prompt_reports_component_sizes_without_changing_content(self):
        metrics = {}
        csv_text = "col1,col2\n1,2\n"
        fundamentals = "基本面原文"
        with (
            patch.object(analyzer, "load_rules", return_value="规则正文"),
            patch.object(analyzer.goals_model, "states_from_csv",
                         return_value={}),
            patch.object(analyzer.goals_model, "format_states_block",
                         return_value="状态块"),
        ):
            system, user = analyzer._analyze_prompts(
                csv_text, fundamentals, "主队", "客队", "联赛",
                input_metrics=metrics)
        self.assertTrue(system.startswith("规则正文"))
        self.assertIn(csv_text, user)
        self.assertIn(fundamentals, user)
        self.assertEqual(metrics, {
            "rule_chars": len("规则正文"),
            "csv_chars": len(csv_text),
            "fundamentals_chars": len(fundamentals),
        })

    def test_effort_keyboard_filters_by_current_model_and_visitor_role(self):
        def callbacks(keyboard):
            return [button["callback_data"]
                    for row in keyboard["inline_keyboard"] for button in row]

        with (
            patch.object(tgbot, "_is_admin", return_value=True),
            patch.object(llm_client, "get_tier_model",
                         return_value="gemini-3.8-flash"),
        ):
            admin_core = callbacks(tgbot._effort_keyboard(1, "p", 99))
        self.assertEqual(admin_core, ["ae:p:99:low", "ae:p:99:medium",
                                      "ae:p:99:high"])

        with (
            patch.object(tgbot, "_is_admin", return_value=True),
            patch.object(llm_client, "get_tier_model",
                         return_value="gpt-6-astra"),
        ):
            admin_keyboard = tgbot._effort_keyboard(1, "p", 99)
            admin_extended = callbacks(admin_keyboard)
        self.assertEqual(admin_extended,
                         ["ae:p:99:low", "ae:p:99:medium", "ae:p:99:high",
                          "ae:p:99:xhigh", "ae:p:99:max", "ae:p:99:ultra"])
        self.assertTrue(all(len(row) <= 3
                            for row in admin_keyboard["inline_keyboard"]))

        with (
            patch.object(tgbot, "_is_admin", return_value=False),
            patch.object(llm_client, "get_tier_model",
                         return_value="gpt-6-astra"),
        ):
            visitor = callbacks(tgbot._effort_keyboard(1, "p", 99))
        self.assertEqual(visitor, ["ae:p:99:low", "ae:p:99:medium",
                                   "ae:p:99:high"])

        with (
            patch.object(tgbot, "_is_admin", return_value=False),
            patch.object(llm_client, "get_tier_model",
                         return_value="deepseek-v4.1-flash"),
        ):
            visitor_deepseek = callbacks(tgbot._effort_keyboard(1, "p", 99))
        self.assertEqual(visitor_deepseek,
                         ["ae:p:99:none", "ae:p:99:low", "ae:p:99:high"])

    def test_payload_uses_provider_token_field_and_filters_effort(self):
        ik = llm_client._payload(
            "gpt-6-astra", "system", "user", 50, "xhigh", False, "ik_gpt")
        self.assertEqual(ik["max_tokens"], 50)
        self.assertNotIn("max_completion_tokens", ik)
        self.assertEqual(ik["reasoning_effort"], "xhigh")

        cpa = llm_client._payload(
            "gpt-5.6-luna", "system", "user", 50, "high", True,
            "cpa_gpt")
        self.assertEqual(cpa["max_tokens"], 50)
        self.assertNotIn("max_completion_tokens", cpa)
        self.assertTrue(cpa["stream"])
        self.assertEqual(cpa["stream_options"], {"include_usage": True})

        with self.assertLogs("odds_bot.llm", level="WARNING"):
            filtered = llm_client._payload(
                "gemini-3.8-flash", "system", "user", 50, "xhigh", False,
                "ik_gemini")
        self.assertNotIn("reasoning_effort", filtered)

        forced = {}
        llm_client._apply_completion_options(
            forced, "gemini-3.8-flash", "ik_gemini", 50, "xhigh",
            force_effort=True)
        self.assertEqual(forced["reasoning_effort"], "xhigh")

    def test_gpt_61_sol_keyboard_and_request_efforts(self):
        with (
            patch.object(tgbot, "_is_admin", return_value=True),
            patch.object(llm_client, "get_tier_model", return_value="gpt-6.1-sol"),
        ):
            buttons = [button["callback_data"]
                       for row in tgbot._effort_keyboard(1, "p", 99)["inline_keyboard"]
                       for button in row]
        self.assertEqual(buttons, ["ae:p:99:low", "ae:p:99:medium", "ae:p:99:high",
                                   "ae:p:99:xhigh", "ae:p:99:max"])
        for effort in ("low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                payload = llm_client._payload(
                    "gpt-6.1-sol", "system", "user", 4096, effort, False, "ik_gpt")
                self.assertEqual(payload["reasoning_effort"], effort)
        for effort in ("none", "minimal", "ultra"):
            with self.subTest(effort=effort), self.assertLogs("odds_bot.llm", level="WARNING"):
                payload = llm_client._payload(
                    "gpt-6.1-sol", "system", "user", 4096, effort, False, "ik_gpt")
                self.assertNotIn("reasoning_effort", payload)

    def test_added_tier_choices_can_be_saved_and_survive_seed(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            db.seed_config(conn)
            choices = {"heavy": ("gpt-6.1-sol", "claude-opus-5-5", "claude-sonnet-5-5",
                                  "gemini-4-argon", "claude-opus-5-5-high",
                                  "claude-sonnet-5-5-high", "gemini-3.8-flash-high",
                                  "gemini-4-argon-high"),
                       "balanced": ("gpt-6.1-sol", "grok-4.7", "gemini-3.8-flash",
                                    "claude-sonnet-5-5", "gemini-4-argon",
                                    "claude-sonnet-5-5-high", "gemini-3.8-flash-high",
                                    "gemini-4-argon-high")}
            for tier, models in choices.items():
                for model in models:
                    for role in ("", "_visitor"):
                        for kind in ("model", "fallback"):
                            key = f"{kind}_{tier}{role}"
                            with self.subTest(key=key, model=model):
                                self.assertTrue(db.set_llm_runtime_state(conn, key, model))
                                db.seed_config(conn)
                                self.assertEqual(db.get_llm_runtime_state(conn)[key], model)
            self.assertFalse(db.set_llm_runtime_state(conn, "model_light", "gpt-6.1-sol"))
            for model in ("claude-opus-5-5", "claude-sonnet-5-5",
                          "claude-opus-5-5-high", "claude-sonnet-5-5-high",
                          "gemini-3.8-flash-high", "gemini-4-argon-high"):
                self.assertFalse(db.set_llm_runtime_state(conn, "model_light", model))
            self.assertFalse(db.set_llm_runtime_state(conn, "model_balanced", "claude-opus-5-5"))
            self.assertFalse(db.set_llm_runtime_state(conn, "model_balanced", "claude-opus-5-5-high"))
        finally:
            conn.close()

    def test_effort_probe_distinguishes_rejection_from_budget_exhaustion(self):
        self.assertEqual(probe_llm_efforts._probe_status({"ok": False}),
                         "rejected")
        self.assertEqual(probe_llm_efforts._probe_status({
            "ok": True, "finish_reason": "length",
        }), "accepted_budget_exhausted")
        self.assertEqual(probe_llm_efforts._probe_status({
            "ok": True, "finish_reason": "stop",
            "usage": {"reasoning_tokens": 0},
        }), "accepted")

    def test_grouped_endpoint_parser_separates_each_credential_family(self):
        raw = (
            "ik_gpt|key-gpt-1|https://api.ikuncode.cc/v1|IK-GPT-1,"
            "ik_gpt|key-gpt-2|https://api.ikuncode.cc/v1|IK-GPT-2,"
            "ik_grok|key-grok|https://api.ikuncode.cc/v1|IK-Grok,"
            "ik_deepseek|key-deepseek|https://api.ikuncode.cc/v1|IK-DeepSeek,"
            "ik_glm|key-glm|https://api.ikuncode.cc/v1|IK-GLM,"
            "ik_gemini|key-gemini|https://api.ikuncode.cc/v1|IK-Gemini,"
            "ik_claude|key-claude|https://api.ikuncode.ai/v1|IK-Claude,"
            "cpa_gpt|key-cpa|https://cpa.example.test:8443/v1|CPA-GPT"
        )
        endpoints = llm_client._parse_route_endpoints(raw)
        self.assertEqual(len(endpoints), 8)
        self.assertEqual(
            [ep["route_group"] for ep in endpoints].count("ik_gpt"), 2)
        self.assertEqual(
            {frozenset(ep) for ep in endpoints},
            {frozenset({"key", "base_url", "label", "route_group"})})

    def test_claude_routes_only_to_its_credential_group(self):
        endpoints = llm_client._parse_route_endpoints(
            "ik_gpt|test-gpt-key|https://api.ikuncode.cc/v1|GPT,"
            "ik_claude|test-claude-key|https://api.ikuncode.ai/v1|Claude")
        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", [_FakeBreaker(), _FakeBreaker()]),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_get_disabled", return_value=set()),
        ):
            for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
                with self.subTest(model=model):
                    self.assertEqual(config.llm_route_groups_for_model(model), ("ik_claude",))
                    self.assertEqual(llm_client.configured_count_for_model(model), 1)
                    self.assertFalse(llm_client._supports_model(endpoints[0], model))
                    self.assertEqual(llm_client._endpoints_by_priority(model), [(1, endpoints[1])])
                    self.assertEqual(probe_llm_efforts._endpoint_indices(model), (1,))

    def test_claude_effort_keyboard_and_compatible_payload(self):
        for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
            for admin, efforts in ((True, ("low", "medium", "high", "xhigh", "max")),
                                   (False, ("low", "medium", "high"))):
                with (
                    self.subTest(model=model, admin=admin),
                    patch.object(tgbot, "_is_admin", return_value=admin),
                    patch.object(llm_client, "get_tier_model", return_value=model),
                ):
                    callbacks = [button["callback_data"]
                                 for row in tgbot._effort_keyboard(1, "p", 99)["inline_keyboard"]
                                 for button in row]
                    self.assertEqual(callbacks, [f"ae:p:99:{effort}" for effort in efforts])
            for effort in ("low", "medium", "high", "xhigh", "max"):
                with self.subTest(model=model, effort=effort):
                    payload = llm_client._payload(
                        model, "system", "user", 128000, effort, True, "ik_claude")
                    self.assertEqual(payload["max_tokens"], 128000)
                    self.assertNotIn("max_completion_tokens", payload)
                    self.assertEqual(payload["reasoning_effort"], effort)
                    self.assertTrue(payload["stream"])
            for effort in ("none", "ultra"):
                self.assertFalse(config.llm_model_supports_effort(model, effort))

    def test_legacy_env_vars_no_longer_produce_endpoints(self):
        """旧变量彻底不参与路由，但必须被显式报出来，不能沉默。"""
        env = {
            "LLM_BASE_URL": "https://api.openai.com/v1",
            "LLM_API_KEY": "test-openai-key",
            "LLM_ENDPOINTS": "k|https://api.ikuncode.cc/v1|Codex",
            "LLM_ROUTE_ENDPOINTS": "",
        }
        with patch.dict(os.environ, env, clear=False):
            self.assertEqual(llm_client._parse_route_endpoints(), [])
            self.assertEqual(
                set(llm_client._legacy_env_present()),
                {"LLM_BASE_URL", "LLM_API_KEY", "LLM_ENDPOINTS"})

    def test_same_key_cannot_be_assigned_to_two_groups(self):
        raw = (
            "ik_gpt|same-key|https://api.ikuncode.cc/v1|IK-GPT,"
            "ik_grok|same-key|https://api.ikuncode.cc/v1|IK-Grok"
        )
        with self.assertLogs("odds_bot.llm", level="ERROR"):
            endpoints = llm_client._parse_route_endpoints(raw)
        self.assertEqual(len(endpoints), 1)
        self.assertEqual(endpoints[0]["route_group"], "ik_gpt")

    def test_cpa_distinct_keys_are_kept_once_per_group(self):
        raw = (
            "cpa_gpt|private-cpa-gpt|https://cpa.example.test:8443/v1/|CPA-GPT,"
            "cpa_claude|private-cpa-claude|https://cpa.example.test:8443/v1|CPA-Claude,"
            "cpa_gemini|private-cpa-gemini|https://cpa.example.test:8443/v1|CPA-Gemini,"
            "cpa_claude|private-cpa-claude|https://cpa.example.test:8443/v1|Duplicate"
        )
        endpoints = llm_client._parse_route_endpoints(raw)
        self.assertEqual([ep["route_group"] for ep in endpoints],
                         ["cpa_gpt", "cpa_claude", "cpa_gemini"])
        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_runtime_models", dict(RUNTIME_MODELS)),
            patch.object(llm_client, "_legacy_env_present", return_value=[]),
        ):
            rendered = json.dumps(llm_client.routing_snapshot())
        for endpoint in endpoints:
            self.assertNotIn(endpoint["key"], rendered)

    def test_cpa_key_cannot_be_assigned_to_another_group(self):
        first = "cpa_gpt|private-test-key|https://cpa.example.test:8443/v1|CPA-GPT,"
        for other in (
            "cpa_claude|private-test-key|https://cpa.example.test:8443/v1|CPA-Claude",
            "cpa_gemini|private-test-key|https://cpa.example.test:8443/v1|CPA-Gemini",
            "ik_claude|private-test-key|https://cpa.example.test:8443/v1|IK",
            "cpa_claude|private-test-key|https://other.example.test:8443/v1|Other",
            "cpa_claude|private-test-key|https://cpa.example.test:9443/v1|Other-Port",
            "cpa_claude|private-test-key|https://cpa.example.test:8443/other|Other-Path",
        ):
            for raw in (first + other, other + "," + first.rstrip(",")):
                with self.subTest(raw=raw), self.assertLogs(
                    "odds_bot.llm", level="ERROR"
                ) as captured:
                    endpoints = llm_client._parse_route_endpoints(raw)
                self.assertEqual(len(endpoints), 1)
                self.assertNotIn("private-test-key", "\n".join(captured.output))

    def test_cpa_routes_and_payloads_use_exact_provider_model_names(self):
        expected = {
            "cpa_gpt": {"gpt-6-astra-cpa", "gpt-6.1-sol-cpa", "gpt-6.1-terra-cpa",
                        "gpt-6.2-sol-cpa", "gpt-6.2-astra-cpa", "gpt-6.3-astra-cpa",
                        "gpt-5.6-luna", "gpt-6-luna"},
            "cpa_claude": {"claude-opus-5-5-high", "claude-sonnet-5-5-high"},
            "cpa_gemini": {"gemini-3.8-flash-high", "gemini-4-argon-high",
                           "gemini-4-hydrogen-xhigh"},
        }
        endpoints = llm_client._parse_route_endpoints(
            ",".join(f"{group}|test-key-{group}|https://cpa.example.test:8443/v1|{group}"
                     for group in expected))
        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", [_FakeBreaker() for _ in endpoints]),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_get_disabled", return_value=set()),
        ):
            for group, models in expected.items():
                self.assertEqual(set(config.llm_models_in_group(group)), models)
                for model in models:
                    with self.subTest(model=model):
                        routed = llm_client._endpoints_by_priority(model)
                        self.assertEqual([ep["route_group"] for _, ep in routed], [group])
                        payload = llm_client._payload(
                            model, "system", "user", 1024, "high", True, group)
                        # -cpa 是本地别名：选路用别名，发给上游的是真实模型名
                        self.assertEqual(payload["model"], config.llm_upstream_model(model))
                        self.assertNotIn("-cpa", payload["model"])
                        self.assertEqual(payload["reasoning_effort"], "high")
                        self.assertEqual(probe_llm_efforts._endpoint_indices(model),
                                         tuple(idx for idx, _ in routed))
            for model in ("gpt-6-sol", "gpt-5.6-terra", "xhgj-v1-flash", "xhgj-v1-pro",
                          "claude-opus-5-5", "claude-sonnet-5-5",
                          "gemini-3.8-flash", "gemini-4-argon"):
                self.assertEqual(llm_client.configured_count_for_model(model), 0)
        self.assertNotIn("openai_gpt", config.LLM_ROUTE_GROUPS)
        self.assertFalse(config.llm_model_registered("xhgj-v1-flash"))
        self.assertFalse(config.llm_model_registered("xhgj-v1-pro"))

    def test_cpa_gpt_62_and_63_model_specs(self):
        """6.2 Sol 进重档和平衡档，6.2 与 6.3 Astra 只进重档。"""
        cases = {"gpt-6.2-sol-cpa": ("gpt-6.2-sol", ("heavy", "balanced")),
                 "gpt-6.2-astra-cpa": ("gpt-6.2-astra", ("heavy",)),
                 "gpt-6.3-astra-cpa": ("gpt-6.3-astra", ("heavy",))}
        for alias, (upstream, tiers) in cases.items():
            with self.subTest(alias=alias):
                spec = config.LLM_MODELS[alias]
                self.assertEqual(spec["tiers"], tiers)
                self.assertEqual(config.llm_upstream_model(alias), upstream)
                self.assertEqual(config.llm_base_model(alias), upstream)
                self.assertEqual(full_model_settings.model_identity(alias), upstream)
                self.assertEqual(config.llm_route_groups_for_model(alias), ("cpa_gpt",))
                self.assertEqual(config.llm_model_efforts(alias),
                                 ("low", "medium", "high", "xhigh", "max"))
                self.assertEqual(config.llm_model_display_id(alias), alias)
                self.assertEqual(config.FULL_CONSULT_MODEL_GRADES[alias], "flagship")
        self.assertNotIn("gpt-6.2-astra-cpa", config.llm_tier_eligible_models("balanced"))
        # IK 标准名（2026-12-07）：只走 ik_gpt，档位与强度同 CPA 别名，面板显示加 -ikun
        for model, alias in (("gpt-6.2-sol", "gpt-6.2-sol-cpa"),
                             ("gpt-6.2-astra", "gpt-6.2-astra-cpa")):
            with self.subTest(model=model):
                self.assertTrue(config.llm_model_registered(model))
                self.assertEqual(config.llm_route_groups_for_model(model), ("ik_gpt",))
                self.assertEqual(config.llm_upstream_model(model), model)
                self.assertEqual(config.LLM_MODELS[model]["tiers"],
                                 config.LLM_MODELS[alias]["tiers"])
                self.assertEqual(config.llm_model_efforts(model), config.llm_model_efforts(alias))
                self.assertEqual(config.llm_model_display_id(model), model + "-ikun")
                self.assertEqual(config.FULL_CONSULT_MODEL_GRADES[model], "flagship")
                # 防自审：IK 与 CPA 同款视为同一模型
                self.assertEqual(full_model_settings.model_identity(model),
                                 full_model_settings.model_identity(alias))
        self.assertNotIn("gpt-6.2-astra", config.llm_tier_eligible_models("balanced"))
        with patch.dict(config.LLM_MODEL_MAX_TOKENS, {"gpt-6.2-sol": 128000}, clear=True):
            self.assertEqual(config.llm_max_tokens_for_model("gpt-6.2-sol-cpa"), 128000)

    def test_openrouter_routes_send_vendor_slug_and_max_tokens(self):
        expected = {"op_gpt": _OP_GPT, "op_gemini": _OP_GEMINI,
                    "op_claude": _OP_CLAUDE, "op_grok": _OP_GROK}
        vendors = {"op_gpt": "openai/", "op_gemini": "google/",
                   "op_claude": "anthropic/", "op_grok": "x-ai/"}
        endpoints = llm_client._parse_route_endpoints(
            ",".join(f"{group}|test-key-{group}|https://openrouter.ai/api/v1|{group}"
                     for group in expected))
        self.assertEqual([ep["route_group"] for ep in endpoints], list(expected))
        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", [_FakeBreaker() for _ in endpoints]),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_get_disabled", return_value=set()),
        ):
            for group, models in expected.items():
                self.assertEqual(config.LLM_ROUTE_GROUPS[group]["provider"], "openrouter")
                self.assertEqual(tuple(config.llm_models_in_group(group)), models)
                for model in models:
                    with self.subTest(model=model):
                        routed = llm_client._endpoints_by_priority(model)
                        self.assertEqual([ep["route_group"] for _, ep in routed], [group])
                        payload = llm_client._payload(
                            model, "system", "user", 1024, "high", True, group)
                        self.assertTrue(payload["model"].startswith(vendors[group]))
                        self.assertFalse(payload["model"].endswith("-op"))
                        self.assertEqual(payload["model"], config.llm_upstream_model(model))
                        self.assertEqual(payload["max_tokens"], 1024)
                        self.assertNotIn("max_completion_tokens", payload)
                        self.assertEqual(payload["reasoning_effort"], "high")
            # 标准名仍只走 IK，不会因为配了 OpenRouter 而被路由过去
            for model in ("gpt-6.1-sol", "claude-opus-5-5", "gemini-4-argon", "grok-4.7"):
                self.assertEqual(llm_client.configured_count_for_model(model), 0)
        self.assertEqual(config.llm_upstream_model("claude-opus-5-5-op"),
                         "anthropic/claude-opus-5.5")
        for alias, upstream in zip(_OP_CLAUDE_56, ("anthropic/claude-opus-5.6",
                                                  "anthropic/claude-sonnet-5.6")):
            with self.subTest(alias=alias):
                self.assertEqual(config.llm_upstream_model(alias), upstream)
                self.assertEqual(config.FULL_CONSULT_MODEL_GRADES[alias], "flagship")
        self.assertEqual(config.llm_upstream_model("gpt-6.1-sol-op"), "openai/gpt-6.1-sol")
        self.assertEqual(config.llm_upstream_model("gpt-6.3-astra-op"), "openai/gpt-6.3-astra")
        self.assertEqual(config.FULL_CONSULT_MODEL_GRADES["gpt-6.3-astra-op"], "flagship")

    def test_openrouter_claude_marks_system_prompt_for_caching(self):
        """OpenRouter 上的 Claude 必须显式打缓存断点；其它组合保持纯字符串 system。"""
        for model in _OP_CLAUDE:
            with self.subTest(model=model):
                payload = llm_client._payload(model, "规则库", "本场数据", 1024, "high",
                                              True, "op_claude")
                system, user = payload["messages"]
                self.assertEqual(system["content"], [
                    {"type": "text", "text": "规则库",
                     "cache_control": {"type": "ephemeral"}}])
                # 断点只在公共的 system 上；每场不同的 user 内容不入缓存
                self.assertEqual(user["content"], "本场数据")
                self.assertNotIn("cache_control", payload)
        for model, group in (("gpt-6.1-sol-op", "op_gpt"), ("gemini-4-argon-op", "op_gemini"),
                             ("grok-4.7-op", "op_grok"), ("claude-opus-5-5", "ik_claude"),
                             ("claude-opus-5-5-high", "cpa_claude")):
            with self.subTest(model=model):
                payload = llm_client._payload(model, "规则库", "本场数据", 1024, "high",
                                              False, group)
                self.assertEqual(payload["messages"][0]["content"], "规则库")
        # 空 system 不构造缓存块
        empty = llm_client._payload("claude-opus-5-5-op", "", "u", 64, "", False, "op_claude")
        self.assertEqual(empty["messages"][0]["content"], "")

    def test_openrouter_efforts_follow_openrouter_model_metadata(self):
        expected = {
            "gpt-6-astra-op": ("low", "medium", "high", "xhigh", "max"),
            "gpt-6.1-sol-op": ("low", "medium", "high", "xhigh", "max"),
            "gpt-6.1-terra-op": ("none", "low", "medium", "high", "xhigh", "max"),
            "gpt-6-sol-op": ("none", "low", "medium", "high", "xhigh", "max"),
            "gpt-6-luna-op": ("none", "low", "medium", "high", "xhigh", "max"),
            "gpt-6.3-astra-op": ("low", "medium", "high", "xhigh", "max"),
            "gemini-4-carbon-op": ("low", "medium", "high"),
            "gemini-4-argon-op": ("low", "medium", "high"),
            "gemini-4-hydrogen-op": ("low", "medium", "high", "xhigh"),
            "gemini-3.8-flash-op": ("low", "medium", "high"),
            "gemini-4-neon-op": ("low", "medium", "high", "xhigh"),
            "claude-fable-5-2-op": ("low", "medium", "high", "xhigh", "max"),
            "claude-opus-5-5-op": ("low", "medium", "high", "xhigh", "max"),
            "claude-sonnet-5-5-op": ("low", "medium", "high", "xhigh", "max"),
            "claude-opus-5-6-op": ("low", "medium", "high", "xhigh", "max"),
            "claude-sonnet-5-6-op": ("low", "medium", "high", "xhigh", "max"),
            "claude-haiku-5-5-op": ("none", "low", "medium", "high", "xhigh", "max"),
            "grok-4.7-op": ("low", "medium", "high", "xhigh"),
            "grok-4.6-op": ("low", "medium", "high", "xhigh"),
            "grok-4.5-op": ("low", "medium", "high"),
        }
        self.assertEqual(set(expected), set(_OP_MODELS))
        for model, efforts in expected.items():
            with self.subTest(model=model):
                self.assertEqual(config.llm_model_efforts(model), efforts)
                self.assertFalse(config.llm_model_supports_effort(model, "ultra"))

    def test_openrouter_aliases_inherit_base_budgets_and_identity(self):
        budgets = {"gpt-6.1-sol": 128000, "claude-opus-5-5": 96000,
                   "grok-4.7-op": 50000, "gpt-6.3-astra": 128000}
        warnings = {"gpt-6.1-sol": 700000, "claude-opus-5-5": 500000, "gpt-6.3-astra": 700000}
        with (
            patch.object(config, "LLM_MAX_TOKENS", 32000),
            patch.object(config, "LLM_INPUT_WARN_TOKENS", 240000),
            patch.object(config, "LLM_MODEL_MAX_TOKENS", budgets),
            patch.object(config, "LLM_MODEL_INPUT_WARN_TOKENS", warnings),
        ):
            self.assertEqual(config.llm_max_tokens_for_model("gpt-6.1-sol-op"), 128000)
            self.assertEqual(config.llm_max_tokens_for_model("claude-opus-5-5-op"), 96000)
            self.assertEqual(config.llm_input_warn_tokens_for_model("gpt-6.1-sol-op"), 700000)
            self.assertEqual(
                config.llm_input_warn_tokens_for_model("claude-opus-5-5-op"), 500000)
            # 别名单列时优先；基础模型未单列时回落全局默认
            self.assertEqual(config.llm_max_tokens_for_model("grok-4.7-op"), 50000)
            self.assertEqual(config.llm_max_tokens_for_model("claude-fable-5-2-op"), 32000)
            self.assertEqual(
                config.llm_input_warn_tokens_for_model("claude-fable-5-2-op"), 240000)
            for alias in ("gpt-6.3-astra-cpa", "gpt-6.3-astra-op"):
                with self.subTest(alias=alias):
                    self.assertEqual(config.llm_max_tokens_for_model(alias), 128000)
                    self.assertEqual(config.llm_input_warn_tokens_for_model(alias), 700000)
                    self.assertEqual(full_model_settings.model_identity(alias), "gpt-6.3-astra")
        for alias, base in (("gpt-6.1-sol-op", "gpt-6.1-sol"),
                            ("claude-opus-5-5-op", "claude-opus-5-5"),
                            ("gpt-6.1-sol-cpa", "gpt-6.1-sol")):
            with self.subTest(alias=alias):
                self.assertEqual(config.llm_base_model(alias), base)
                self.assertEqual(full_model_settings.model_identity(alias), base)

    def test_ik_and_cpa_probes_keep_exact_model_ids_and_do_not_cross_groups(self):
        groups = ("ik_claude", "cpa_claude", "ik_gemini", "cpa_gemini")
        endpoints = [self._group_endpoint(group, group) for group in groups]
        cases = (
            ("claude-opus-5-5", "ik_claude"),
            ("claude-sonnet-5-5", "ik_claude"),
            ("gemini-3.8-flash", "ik_gemini"),
            ("gemini-4-argon", "ik_gemini"),
            ("gemini-4-carbon", "ik_gemini"),
            ("gemini-4-hydrogen", "ik_gemini"),
            ("claude-opus-5-5-high", "cpa_claude"),
            ("claude-sonnet-5-5-high", "cpa_claude"),
            ("gemini-3.8-flash-high", "cpa_gemini"),
            ("gemini-4-argon-high", "cpa_gemini"),
            ("gemini-4-hydrogen-xhigh", "cpa_gemini"),
        )
        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", [_FakeBreaker() for _ in endpoints]),
            patch.object(llm_client, "_last_probe", {}),
            patch.object(llm_client, "get_settings",
                         return_value={"non_stream_timeout": 180}),
        ):
            for model, group in cases:
                response = types.SimpleNamespace(
                    status_code=200, text="",
                    json=lambda: {"model": model, "choices": [
                        {"finish_reason": "stop", "message": {"content": "pong"}}]},
                )
                for index, endpoint in enumerate(endpoints):
                    with (
                        self.subTest(model=model, group=endpoint["route_group"]),
                        patch.object(llm_client.requests, "post",
                                     return_value=response) as post,
                    ):
                        result = llm_client.probe_model(index, model, effort="medium")
                        if endpoint["route_group"] != group:
                            self.assertTrue(result["skipped"])
                            post.assert_not_called()
                        else:
                            self.assertTrue(result["ok"])
                            self.assertEqual(post.call_args.kwargs["json"]["model"], model)
                            self.assertEqual(post.call_args.kwargs["json"]["reasoning_effort"],
                                             "medium")

    @staticmethod
    def _group_endpoint(label, group):
        """构造与 _parse_route_endpoints 输出同形的假端点（四个键，不多不少）。"""
        return {
            "key": f"key-{label}",
            "base_url": ("https://cpa.example.test:8443/v1" if group.startswith("cpa_")
                         else "https://api.ikuncode.cc/v1"),
            "label": label,
            "route_group": group,
        }

    def _all_group_endpoints(self):
        """每个已注册组各一条端点，供「全组齐备」场景复用。"""
        return [self._group_endpoint(group, group)
                for group in config.LLM_ROUTE_GROUPS]

    def test_group_first_selection_and_independent_round_robin(self):
        endpoints = [
            self._group_endpoint("GPT-1", "ik_gpt"),
            self._group_endpoint("GPT-2", "ik_gpt"),
            self._group_endpoint("Grok", "ik_grok"),
            self._group_endpoint("DeepSeek", "ik_deepseek"),
            self._group_endpoint("GLM", "ik_glm"),
            self._group_endpoint("CPA", "cpa_gpt"),
            self._group_endpoint("OP-Gemini", "op_gemini"),
        ]
        breakers = [_FakeBreaker() for _ in endpoints]
        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", breakers),
            patch.object(llm_client, "_runtime_models", dict(RUNTIME_MODELS)),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "_legacy_env_present", return_value=[]),
        ):
            grok = llm_client._endpoints_by_priority("grok-4.6")
            luna = llm_client._endpoints_by_priority("gpt-5.6-luna")
            first_gpt = llm_client._endpoints_by_priority("gpt-6-astra")
            second_gpt = llm_client._endpoints_by_priority("gpt-6-astra")
            cpa_gpt = llm_client._endpoints_by_priority("gpt-6-astra-cpa")
            self.assertEqual(llm_client.routing_issues(), [])

        self.assertEqual([ep["label"] for _, ep in grok], ["Grok"])
        self.assertEqual([ep["label"] for _, ep in luna], ["CPA"])
        self.assertEqual(
            {ep["label"] for _, ep in first_gpt}, {"GPT-1", "GPT-2"})
        # IK / CPA 按模型名分离：同一上游模型的两个本地名各走各的供应商
        self.assertEqual([ep["label"] for _, ep in cpa_gpt], ["CPA"])
        self.assertNotEqual(
            first_gpt[0][1]["label"], second_gpt[0][1]["label"])

    def test_routing_issues_reports_missing_required_group(self):
        endpoints = [
            self._group_endpoint("GPT", "ik_gpt"),
            self._group_endpoint("Grok", "ik_grok"),
            self._group_endpoint("DeepSeek", "ik_deepseek"),
            self._group_endpoint("CPA", "cpa_gpt"),
        ]
        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_runtime_models", dict(RUNTIME_MODELS)),
            patch.object(llm_client, "_legacy_env_present", return_value=[]),
        ):
            issues = llm_client.routing_issues()
        # 缺 op_gemini → 命中两个管理员回退槽：重档 Carbon、平衡 Hydrogen；
        # 访客槽默认留空，不算问题。
        self.assertEqual(len(issues), 2)
        for item in issues:
            self.assertIn("op_gemini", item)
            self.assertIn("管理员·回退", item)
        joined = "\n".join(issues)
        self.assertIn("gemini-4-carbon-op", joined)
        self.assertIn("gemini-4-hydrogen-op", joined)
        self.assertNotIn("访客", joined)

    def test_routing_issues_flags_leftover_legacy_env(self):
        with (
            patch.object(llm_client, "_ENDPOINTS", self._all_group_endpoints()),
            patch.object(llm_client, "_runtime_models", dict(RUNTIME_MODELS)),
            patch.object(llm_client, "_legacy_env_present",
                         return_value=["LLM_API_KEY"]),
        ):
            issues = llm_client.routing_issues()
        self.assertEqual(len(issues), 1)
        self.assertIn("LLM_API_KEY", issues[0])
        self.assertIn("已不参与路由", issues[0])

    def test_routing_issues_flags_fallback_equal_to_primary(self):
        """回退与主模型相同 = 没有回退（同组同挂），必须报出来但不静默改值。"""
        runtime = dict(RUNTIME_MODELS)
        runtime["fallback_heavy"] = runtime["model_heavy"]
        with (
            patch.object(llm_client, "_ENDPOINTS", self._all_group_endpoints()),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_legacy_env_present", return_value=[]),
        ):
            issues = llm_client.routing_issues()
            fallback = llm_client.get_fallback_model("heavy", visitor=False)
        self.assertEqual(len(issues), 1)
        self.assertIn("等于没有回退", issues[0])
        self.assertIn(runtime["model_heavy"], issues[0])
        # 只报告，不改值
        self.assertEqual(fallback, runtime["model_heavy"])

    def test_routing_issues_flags_unregistered_model_without_blocking(self):
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy"] = "gpt-5.5"      # 已彻底下线的旧名字
        with (
            patch.object(llm_client, "_ENDPOINTS", self._all_group_endpoints()),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_legacy_env_present", return_value=[]),
        ):
            issues = llm_client.routing_issues()
            snapshot = {(s["tier"], s["role"]): s
                        for s in llm_client.slot_snapshot()}
            chain = llm_client.resolve_model_chain("heavy", visitor=False)
        self.assertEqual(len(issues), 1)
        self.assertIn("gpt-5.5", issues[0])
        self.assertIn("404", issues[0])
        slot = snapshot[("heavy", "admin")]
        self.assertTrue(slot["primary_ready"])
        self.assertTrue(slot["primary_retired"])
        self.assertEqual(chain[0], "gpt-5.5")

    def test_group_signature_prevents_cross_group_switch_collision(self):
        left = self._group_endpoint("Shared", "ik_gpt")
        right = self._group_endpoint("Shared", "ik_grok")
        self.assertNotEqual(llm_client._sig(left), llm_client._sig(right))
        self.assertEqual(llm_client._legacy_sig(left),
                         llm_client._legacy_sig(right))

    def test_routing_snapshot_never_exposes_keys(self):
        endpoint = self._group_endpoint("SecretEndpoint", "ik_gpt")
        endpoint["key"] = "never-print-this-secret"
        with (
            patch.object(llm_client, "_ENDPOINTS", [endpoint]),
            patch.object(llm_client, "_runtime_models", dict(RUNTIME_MODELS)),
            patch.object(llm_client, "_legacy_env_present", return_value=[]),
        ):
            snapshot = llm_client.routing_snapshot()
        rendered = json.dumps(snapshot, ensure_ascii=False)
        self.assertNotIn("never-print-this-secret", rendered)
        self.assertEqual(snapshot["endpoints"][0]["route_group"], "ik_gpt")
        # 6 槽位（3 档 × 2 角色），每槽位内含 primary+fallback 两个模型值
        # （12 个 runtime_state 键，但 slot_snapshot 按槽位分组，不是按键铺平）。
        self.assertEqual(len(snapshot["slots"]), 6)
        self.assertNotIn("mode", snapshot)
        self.assertEqual(snapshot["output_token_budget"]["default"],
                         config.LLM_MAX_TOKENS)
        self.assertEqual(snapshot["output_token_budget"]["per_model"],
                         config.LLM_MODEL_MAX_TOKENS)
        self.assertEqual(snapshot["input_warn_tokens"]["default"],
                         config.LLM_INPUT_WARN_TOKENS)
        self.assertEqual(snapshot["input_warn_tokens"]["per_model"],
                         config.LLM_MODEL_INPUT_WARN_TOKENS)
        self.assertEqual(snapshot["input_warn_tokens"]["action"], "warn_only")

    def test_llm_panel_and_keyboard_are_group_based(self):
        groups = list(config.LLM_ROUTE_GROUPS)
        endpoints = [self._group_endpoint(group, group) for group in groups]
        breakers = [_FakeBreaker() for _ in endpoints]
        settings = {key: spec["default"]
                    for key, spec in config.LLM_SETTING_SPECS.items()}

        def current_model(tier, visitor=False):
            return config.llm_tier_default(tier, visitor)

        def current_fallback(tier, visitor=False):
            return config.llm_tier_fallback(tier, visitor)

        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", breakers),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value=settings),
            patch.object(llm_client, "get_tier_model",
                         side_effect=current_model),
            patch.object(llm_client, "get_fallback_model",
                         side_effect=current_fallback),
            patch.object(llm_client, "configured_groups",
                         return_value=set(groups)),
            patch.object(llm_client, "slot_snapshot", return_value=[]),
        ):
            panel = tgbot._llm_panel_text()
            keyboard = tgbot._llm_panel_keyboard()

        for group in groups:
            self.assertIn(group, panel)
        self.assertNotIn("key-ik_gpt", panel)
        callbacks = [button["callback_data"]
                     for row in keyboard["inline_keyboard"]
                     for button in row]
        self.assertTrue(all(f"ltg:{group}" in callbacks for group in groups))
        self.assertTrue(any(cb.startswith("lms:") for cb in callbacks))
        self.assertNotIn("lt:all:heavy", callbacks)
        # 槽位按钮与面板文字带供应商后缀；回调仍只用档位/序号，不含显示名
        texts = [button["text"] for row in keyboard["inline_keyboard"] for button in row]
        self.assertIn("🎚️访客主 未设", texts)
        self.assertIn("🛟访客退 未设", texts)
        self.assertIn("🎚️管理主 gpt-6-luna-cpa", texts)
        self.assertIn("🛟管理退 gemini-4-carbon-op", texts)
        self.assertIn("🛟管理退 deepseek-v4.1-flash-ikun", texts)
        self.assertIn("模型：deepseek-v4-pro-ikun, deepseek-v4.1-flash-ikun", panel)
        self.assertIn("gpt-5.6-luna-cpa, gpt-6-luna-cpa, gpt-6-astra-cpa", panel)
        self.assertFalse(any("-ikun" in cb for cb in callbacks))

    def test_slot_picker_folds_models_by_provider(self):
        """模型选择器先按 IK / CPA / OP 分组，再列该供应商的模型；写值序号仍是整池序号。"""
        pool = config.llm_tier_eligible_models("heavy")
        with (
            patch.object(llm_client, "configured_count_for_model", return_value=1),
            patch.object(llm_client, "get_tier_model", return_value="gpt-6.1-terra-cpa"),
            patch.object(llm_client, "get_fallback_model", return_value=""),
        ):
            top = tgbot._llm_slot_keyboard("heavy", "v", "p")
            cpa = tgbot._llm_slot_keyboard("heavy", "v", "p", "cpa")
            fallback = tgbot._llm_slot_keyboard("heavy", "a", "f")
            light = tgbot._llm_slot_keyboard("light", "a", "p")
        top_rows = [row[0] for row in top["inline_keyboard"]]
        # 访客主模型可留空（不开放）；管理员主模型没有这个选项
        self.assertEqual([b["callback_data"] for b in top_rows],
                         ["lms:heavy:v:p:ikuncode", "lms:heavy:v:p:cpa",
                          "lms:heavy:v:p:openrouter", "lmv:heavy:v:p:x", "lm:"])
        self.assertTrue(top_rows[1]["text"].startswith("📂 CPA"))
        self.assertIn("· 当前", top_rows[1]["text"])
        self.assertNotIn("· 当前", top_rows[0]["text"])
        groups = tgbot._llm_slot_groups(pool)
        self.assertEqual(sum(len(idxs) for idxs in groups.values()), len(pool))

        cpa_rows = [row[0] for row in cpa["inline_keyboard"]]
        picks = [b for b in cpa_rows if b["callback_data"].startswith("lmv:")]
        picked = [pool[int(b["callback_data"].rsplit(":", 1)[1])] for b in picks]
        self.assertEqual(picked, [pool[i] for i in groups["cpa"]])
        self.assertIn("gpt-6.1-terra-cpa", picked)
        self.assertTrue(all("CPA · " in b["text"] for b in picks))
        self.assertIn("· 当前", next(b["text"] for b in picks
                                     if b["callback_data"].endswith(
                                         f":{pool.index('gpt-6.1-terra-cpa')}")))
        self.assertEqual([b["callback_data"] for b in cpa_rows[-2:]],
                         ["lms:heavy:v:p", "lm:"])

        # 「不设回退」留在分组层；只有一家供应商以外的情况都要折叠
        self.assertIn("lmv:heavy:a:f:x",
                      [row[0]["callback_data"] for row in fallback["inline_keyboard"]])
        self.assertTrue(all(row[0]["callback_data"].startswith("lms:light:a:p:")
                            for row in light["inline_keyboard"][:-1]))
        for keyboard in (top, cpa, fallback, light):
            for row in keyboard["inline_keyboard"]:
                for button in row:
                    self.assertLessEqual(len(button["callback_data"].encode()), 64)

    def test_slot_picker_callback_opens_provider_page(self):
        sent = []
        with (
            patch.object(tgbot, "_is_admin", return_value=True, create=True),
            patch.object(tgbot, "answer_callback"),
            patch.object(tgbot, "edit_text",
                         side_effect=lambda chat, msg, text, kb=None: sent.append((text, kb))),
            patch.object(llm_client, "configured_count_for_model", return_value=1),
            patch.object(llm_client, "get_tier_model", return_value="gpt-6.1-terra-cpa"),
            patch.object(llm_client, "get_fallback_model", return_value=""),
        ):
            tgbot._handle_llm_model_callback("cb", "lms:heavy:v:p", 1, 2)
            tgbot._handle_llm_model_callback("cb", "lms:heavy:v:p:openrouter", 1, 2)
        group_text, group_kb = sent[0]
        self.assertIn("当前：gpt-6.1-terra-cpa", group_text)
        self.assertIn("按供应商分组", group_text)
        op_text, op_kb = sent[1]
        self.assertIn("· OP</b>", op_text)
        labels = [row[0]["text"] for row in op_kb["inline_keyboard"]
                  if row[0]["callback_data"].startswith("lmv:")]
        self.assertTrue(labels and all("OP · " in text for text in labels))

    def test_llm_panel_fits_telegram_limit_with_many_endpoints(self):
        """线上 19 条端点时面板曾达 5488 可见字符，sendMessage 400 message is too long。"""
        layout = {"ik_gpt": 3, "ik_grok": 1, "ik_deepseek": 2, "ik_glm": 2, "ik_gemini": 1,
                  "ik_claude": 3, "cpa_gpt": 1, "cpa_claude": 1, "cpa_gemini": 1,
                  "op_gpt": 1, "op_gemini": 1, "op_claude": 1, "op_grok": 1}
        endpoints = []
        for group, count in layout.items():
            for n in range(count):
                ep = self._group_endpoint(f"{group.upper()}-Endpoint-Label-{n}", group)
                if group.startswith("op_"):
                    ep["base_url"] = "https://openrouter.ai/api/v1"
                endpoints.append(ep)
        self.assertEqual(len(endpoints), 19)
        settings = {key: spec["default"] for key, spec in config.LLM_SETTING_SPECS.items()}
        slots = [{"label": spec["label"], "role": role,
                  "primary": config.llm_tier_default(tier, role == "visitor"),
                  "fallback": config.llm_tier_fallback(tier, role == "visitor"),
                  "primary_ready": True, "primary_retired": False,
                  "fallback_ready": True, "fallback_retired": False}
                 for tier, spec in config.LLM_TIER_MODELS.items()
                 for role in ("admin", "visitor")]
        failing = 16      # op_gemini：上次测试失败，应保留明细

        def last_probe(idx):
            if idx != failing:
                return {"ok": True, "which": "heavy", "ts": time.time(),
                        "req_model": "gpt-6.1-sol", "latency_ms": 321}
            return {"ok": False, "http_status": 503, "which": "heavy", "ts": time.time(),
                    "req_model": "gemini-4-hydrogen-op", "latency_ms": 1234,
                    "error": "upstream overloaded " * 10}
        results = [{"label": ep["label"], "which": "heavy", "req_model": "gpt-6.1-sol",
                    "ok": False, "http_status": 500, "latency_ms": 999,
                    "error": "internal error " * 8} for ep in endpoints] * 2
        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", [_FakeBreaker() for _ in endpoints]),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value=settings),
            patch.object(llm_client, "slot_snapshot", return_value=slots),
            patch.object(llm_client, "routing_issues", return_value=[]),
            patch.object(llm_client, "last_probe", side_effect=last_probe),
            patch.object(llm_client, "probe_all", return_value=results),
            patch.object(tgbot, "edit_text") as edit,
        ):
            panel = tgbot._llm_panel_text()
            self.assertLessEqual(tgbot._tg_len(panel), 4096)
            # 组内模型只在授权组段列一次，不再逐端点重复
            self.assertNotIn("组内模型", panel)
            self.assertIn("gpt-6-astra-op", panel)
            self.assertIn("deepseek-v4-pro-ikun", panel)
            # 19 条端点放不下完整明细：正常端点一行，异常端点保留地址、错误率和上次测试
            self.assertIn("0. <b>IK_GPT-Endpoint-Label-0</b> 🟢启用 · ✅正常 · "
                          "<code>ik_gpt</code>\n1. ", panel)
            self.assertIn("<code>openrouter.ai/api/v1</code> · 连续失败", panel)
            self.assertIn("upstream overloaded", panel)
            self.assertEqual(panel.count("上次测试"), 1)
            # 长度预算足够时仍给完整明细
            few = tgbot._llm_panel_text(100000)
            self.assertEqual(few.count("上次测试"), 19)
            # 预算很紧时退到每端点一行 / 省略明细，仍能发出
            for budget in (2600, 1800):
                with self.subTest(budget=budget):
                    squeezed = tgbot._llm_panel_text(budget)
                    self.assertLessEqual(tgbot._tg_len(squeezed),
                                         max(budget, tgbot._tg_len(
                                             tgbot._llm_panel_text(0))))
                    self.assertIn("模型槽位", squeezed)
                    self.assertIn("可调参数", squeezed)
            # 全部端点测试结果（38 行长错误）拼在面板前也不超限
            tgbot._llm_run_probe(1, 2, "all", "both")
            text = edit.call_args.args[2]
            self.assertLessEqual(tgbot._tg_len(text), 4096)
            self.assertIn("连通性测试结果", text)
            self.assertIn("行未显示", text)
            self.assertIn("模型槽位", text)

    def test_display_ids_mark_provider_without_changing_model_ids(self):
        self.assertEqual(config.llm_model_display_id("gemini-3.8-flash"),
                         "gemini-3.8-flash-ikun")
        self.assertEqual(config.llm_model_display_id("deepseek-v4-pro"),
                         "deepseek-v4-pro-ikun")
        self.assertEqual(config.llm_model_display_id("gpt-6-luna"), "gpt-6-luna-cpa")
        self.assertEqual(config.llm_model_display_id("gpt-5.6-luna"), "gpt-5.6-luna-cpa")
        for model in ("gpt-6-astra-cpa", "claude-opus-5-5-high",
                      "gemini-4-hydrogen-xhigh", "gpt-6.1-sol-op", "claude-opus-5-5-op"):
            self.assertEqual(config.llm_model_display_id(model), model)
        # 未登记 / 空值原样显示，不套供应商后缀
        for model in ("gpt-5.5", "custom-private-model", ""):
            self.assertEqual(config.llm_model_display_id(model), model)
        markers = {"ikuncode": ("-ikun",), "cpa": ("-cpa", "-high", "-xhigh"),
                   "openrouter": ("-op",)}
        shown = set()
        for model in config.LLM_MODELS:
            with self.subTest(model=model):
                provider = config.LLM_ROUTE_GROUPS[
                    config.llm_route_groups_for_model(model)[0]]["provider"]
                display = config.llm_model_display_id(model)
                self.assertTrue(display.startswith(model))
                self.assertTrue(display.endswith(markers[provider]))
                shown.add(display)
        self.assertEqual(len(shown), len(config.LLM_MODELS))

    def test_group_probe_tests_only_selected_model_on_each_group_endpoint(self):
        endpoints = [
            {"label": "GPT-1", "route_group": "ik_gpt"},
            {"label": "GPT-2", "route_group": "ik_gpt"},
            {"label": "Grok", "route_group": "ik_grok"},
        ]
        calls = []

        def fake_probe(idx, model):
            calls.append((idx, model))
            return {
                "ok": True, "http_status": 200, "latency_ms": 1,
                "model": model, "req_model": model, "which": "model",
                "error": "", "breaker_state": "CLOSED",
            }

        with (
            patch.object(llm_client, "endpoints", return_value=endpoints),
            patch.object(llm_client, "probe_model", side_effect=fake_probe),
            patch.object(tgbot, "_llm_panel_text", return_value="panel"),
            patch.object(tgbot, "_llm_panel_keyboard",
                         return_value={"inline_keyboard": []}),
            patch.object(tgbot, "edit_text") as edit,
        ):
            tgbot._llm_run_group_probe(1, 2, "ik_gpt", "gpt-5.6-terra")

        self.assertEqual({model for _, model in calls}, {"gpt-5.6-terra"})
        self.assertEqual({idx for idx, _ in calls}, {0, 1})
        edit.assert_called_once()

    def test_group_probe_keyboard_requires_one_model_choice(self):
        for group in ("ik_gpt", "ik_claude", "ik_gemini", "cpa_claude", "cpa_gemini",
                      "op_gpt", "op_gemini", "op_claude", "op_grok"):
            with self.subTest(group=group):
                keyboard = tgbot._llm_group_probe_keyboard(group)
                callbacks = [button["callback_data"]
                             for row in keyboard["inline_keyboard"] for button in row]
                prefix = f"ltgm:{group}:"
                choices = {cb[len(prefix):] for cb in callbacks if cb.startswith(prefix)}
                self.assertEqual(choices, set(config.llm_models_in_group(group)))
                if group.startswith("op_"):
                    self.assertTrue(all(choice.endswith("-op") for choice in choices))
                elif group in {"cpa_claude", "cpa_gemini"}:
                    self.assertTrue(all(choice.endswith(("-high", "-xhigh"))
                                        for choice in choices))
                elif group in {"ik_claude", "ik_gemini"}:
                    self.assertFalse(any(choice.endswith(("-high", "-xhigh"))
                                         for choice in choices))
                self.assertTrue(all(len(cb.encode("utf-8")) <= 64 for cb in callbacks))
                self.assertIn("lm:", callbacks)

    def test_model_labels_carry_provider_prefix(self):
        """TG 按钮靠标签前缀区分供应商：IK 组模型以「IK · 」开头，CPA 组以「CPA · 」开头。"""
        prefixes = {"ikuncode": "IK · ", "cpa": "CPA · ", "openrouter": "OP · "}
        for model in config.LLM_MODELS:
            with self.subTest(model=model):
                groups = config.llm_route_groups_for_model(model)
                providers = {config.LLM_ROUTE_GROUPS[g]["provider"] for g in groups}
                self.assertEqual(len(providers), 1)
                self.assertTrue(config.llm_model_label(model).startswith(
                    prefixes[providers.pop()]))

    def test_resolve_model_chain_drops_model_with_no_configured_group(self):
        """访客重档默认 deepseek，只买了 GPT 密钥时——链应该跳过它、退到回退模型，
        而不是把请求硬发给没有 key 的组（这正是本次要修的故障模式）。"""
        gpt_only = [self._group_endpoint("GPT", "ik_gpt")]
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy_visitor"] = "deepseek-v4-flash"
        runtime["fallback_heavy_visitor"] = "gpt-6-astra"
        with (
            patch.object(llm_client, "_ENDPOINTS", gpt_only),
            patch.object(llm_client, "_runtime_models", runtime),
        ):
            chain = llm_client.resolve_model_chain("heavy", visitor=True)
        self.assertEqual(chain, ["gpt-6-astra"])

    def test_resolve_model_chain_empty_when_nothing_configured(self):
        with (
            patch.object(llm_client, "_ENDPOINTS", []),
            patch.object(llm_client, "_runtime_models", dict(RUNTIME_MODELS)),
        ):
            chain = llm_client.resolve_model_chain("heavy", visitor=False)
        self.assertEqual(chain, [])

    def test_chat_escalates_to_fallback_group_when_primary_group_absent(self):
        """核心场景：只买了 GPT 密钥，访客重档默认 deepseek——
        chat() 必须自动升级到回退模型（grok 会被跳过，因为 grok 组同样没配密钥；
        这里回退直接指向 GPT 组内的模型，验证真正打进请求的是回退模型名）。"""
        gpt_ep = self._group_endpoint("GPT", "ik_gpt")
        breaker = _FakeBreaker()
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy_visitor"] = "deepseek-v4-flash"
        runtime["fallback_heavy_visitor"] = "gpt-6-astra"
        calls = []

        def fake_do_chat(ep, payload, read_to, retries, request_id):
            calls.append(payload["model"])
            return "ok", True, "", False, False, False

        with (
            patch.object(llm_client, "_ENDPOINTS", [gpt_ep]),
            patch.object(llm_client, "_breakers", [breaker]),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"]
                for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(llm_client, "_do_chat", side_effect=fake_do_chat),
        ):
            result = llm_client.chat(
                "system", "user", tier="heavy", visitor=True)

        self.assertEqual(result, "ok")
        self.assertEqual(calls, ["gpt-6-astra"])

    def test_chat_token_exhaustion_skips_sibling_keys_and_uses_fallback(self):
        endpoints = [
            self._group_endpoint("DeepSeek-1", "ik_deepseek"),
            self._group_endpoint("DeepSeek-2", "ik_deepseek"),
            self._group_endpoint("GLM", "ik_glm"),
        ]
        breakers = [_FakeBreaker() for _ in endpoints]
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy"] = "deepseek-v4-pro"
        runtime["fallback_heavy"] = "glm-5.3"
        calls = []

        def fake_do_chat(ep, payload, read_to, retries, request_id):
            calls.append((ep["label"], payload["model"],
                          payload.get("max_tokens"),
                          payload.get("reasoning_effort")))
            if payload["model"] == "deepseek-v4-pro":
                return (None, False,
                        llm_client._token_exhausted_message(payload),
                        False, False, True)
            return "ok", True, "", False, False, False

        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", breakers),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"]
                for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(config, "LLM_MAX_TOKENS", 32000),
            patch.object(config, "LLM_MODEL_MAX_TOKENS",
                         {"deepseek-v4-pro": 48000}),
            patch.object(llm_client, "_do_chat", side_effect=fake_do_chat),
        ):
            result = llm_client.chat(
                "system", "user", effort="high", tier="heavy")

        self.assertEqual(result, "ok")
        self.assertEqual([call[1] for call in calls],
                         ["deepseek-v4-pro", "glm-5.3"])
        self.assertEqual(calls[0][2:], (48000, "high"))
        self.assertEqual(calls[1][2:], (32000, "high"))
        self.assertEqual(breakers[0].records, [])
        self.assertEqual(breakers[1].records, [])
        self.assertEqual(breakers[2].records, [True])

    def test_do_chat_classifies_length_as_token_exhaustion(self):
        ep = self._group_endpoint("DeepSeek", "ik_deepseek")
        payload = llm_client._payload(
            "deepseek-v4-pro", "system", "user", 32000, "medium", False,
            "ik_deepseek")

        class Response:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {
                    "choices": [{
                        "finish_reason": "length",
                        "message": {"content": ""},
                    }],
                    "usage": {"completion_tokens": 32000},
                }

        with patch.object(llm_client.requests, "post", return_value=Response()):
            result = llm_client._do_chat(ep, payload, 180, 0)
        self.assertFalse(result[1])
        self.assertTrue(result[5])
        self.assertIn("finish_reason=length", result[2])
        self.assertIn("max_tokens=32000", result[2])

    def test_stream_one_classifies_empty_length_as_token_exhaustion(self):
        ep = self._group_endpoint("DeepSeek", "ik_deepseek")
        payload = llm_client._payload(
            "deepseek-v4-pro", "system", "user", 32000, "medium", True,
            "ik_deepseek")

        class Response:
            status_code = 200
            text = ""
            encoding = ""

            @staticmethod
            def iter_lines(decode_unicode=False):
                chunk = {
                    "choices": [{
                        "finish_reason": "length",
                        "delta": {"reasoning_content": "thinking"},
                    }],
                    "usage": {"completion_tokens": 32000},
                }
                yield "data: " + json.dumps(chunk)
                yield "data: [DONE]"

        with patch.object(llm_client.requests, "post", return_value=Response()):
            events = list(llm_client._stream_one(ep, payload, 60, 90, 0))
        self.assertEqual([event[0] for event in events],
                         [llm_client._USAGE_EVENT,
                          llm_client._TOKEN_EXHAUSTED_EVENT])
        self.assertEqual(events[0][1]["completion_tokens"], 32000)
        self.assertIn("正文未产出", events[1][1])

    def test_stream_usage_option_400_retries_without_changing_request(self):
        ep = self._group_endpoint("IK", "ik_gpt")
        payload = llm_client._payload(
            "gpt-6-astra", "system", "user", 32000, "high", True,
            "ik_gpt")

        class UnsupportedResponse:
            status_code = 400
            text = "Unsupported parameter: stream_options"

        class SuccessResponse:
            status_code = 200
            text = ""
            encoding = ""

            @staticmethod
            def iter_lines(decode_unicode=False):
                usage = {
                    "prompt_tokens": 267943,
                    "completion_tokens": 12000,
                    "prompt_tokens_details": {"cached_tokens": 88064},
                }
                yield "data: " + json.dumps({"choices": [], "usage": usage})
                yield "data: " + json.dumps({
                    "choices": [{
                        "finish_reason": "stop",
                        "delta": {"content": "报告"},
                    }],
                }, ensure_ascii=False)
                yield "data: [DONE]"

        with patch.object(
                llm_client.requests, "post",
                side_effect=[UnsupportedResponse(), SuccessResponse()]) as post:
            events = list(llm_client._stream_one(ep, payload, 60, 90, 0))

        self.assertEqual(post.call_count, 2)
        first_payload = post.call_args_list[0].kwargs["json"]
        second_payload = post.call_args_list[1].kwargs["json"]
        self.assertIn("stream_options", first_payload)
        self.assertNotIn("stream_options", second_payload)
        self.assertEqual(first_payload["messages"], second_payload["messages"])
        self.assertEqual(first_payload["reasoning_effort"],
                         second_payload["reasoning_effort"])
        self.assertEqual(first_payload["max_tokens"], second_payload["max_tokens"])
        self.assertEqual([event[0] for event in events],
                         ["delta", llm_client._USAGE_EVENT, "done"])

    def test_warn_mode_continues_and_logs_actual_cached_usage(self):
        endpoint = self._group_endpoint("DeepSeek", "ik_deepseek")
        breaker = _FakeBreaker()
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy"] = "deepseek-v4-pro"
        runtime["fallback_heavy"] = ""
        sent_payloads = []

        def fake_stream(ep, payload, first_byte_to, idle_to, retries, ctl=None):
            sent_payloads.append(payload)
            yield (llm_client._USAGE_EVENT, {
                "prompt_tokens": 267943,
                "completion_tokens": 22415,
                "prompt_tokens_details": {"cached_tokens": 88064},
                "completion_tokens_details": {"reasoning_tokens": 18000},
                "total_tokens": 290358,
            })
            yield ("done", "ok")

        with (
            patch.object(llm_client, "_ENDPOINTS", [endpoint]),
            patch.object(llm_client, "_breakers", [breaker]),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"]
                for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(config, "LLM_INPUT_WARN_TOKENS", 10),
            patch.object(config, "LLM_MODEL_INPUT_WARN_TOKENS", {}),
            patch.object(llm_client, "_stream_one", side_effect=fake_stream),
            self.assertLogs("odds_bot.llm", level="INFO") as captured,
        ):
            events = list(llm_client.stream_chat(
                "system", "user", effort="high", tier="heavy",
                input_metrics={
                    "rule_chars": 100,
                    "csv_chars": 200,
                    "fundamentals_chars": 30,
                }))

        self.assertEqual([event[0] for event in events], ["warning", "done"])
        self.assertIn("仍按原 prompt 继续精算", events[0][1])
        self.assertEqual(len(sent_payloads), 1)
        self.assertEqual(sent_payloads[0]["messages"][0]["content"], "system")
        self.assertEqual(sent_payloads[0]["messages"][1]["content"], "user")
        self.assertEqual(sent_payloads[0]["reasoning_effort"], "high")
        rendered = "\n".join(captured.output)
        self.assertIn("rule_chars=100", rendered)
        self.assertIn("csv_chars=200", rendered)
        self.assertIn("fundamentals_chars=30", rendered)
        self.assertIn("cached_tokens=88064", rendered)
        self.assertIn("reasoning_tokens=18000", rendered)
        self.assertEqual(breaker.records, [True])

    def test_chat_reports_precise_error_when_chain_empty(self):
        """两个候选都缺组时，错误串必须点名具体缺哪个组——不能只说「失败」。
        端点池非空（否则 available() 为 False，走的是另一条「未配置」文案），
        但唯一配置的组（ik_gpt）覆盖不了这个槽位的主/回退模型。"""
        gpt_only = [self._group_endpoint("GPT", "ik_gpt")]
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy"] = "deepseek-v4-flash"
        runtime["fallback_heavy"] = "grok-4.6"
        with (
            patch.object(llm_client, "_ENDPOINTS", gpt_only),
            patch.object(llm_client, "_runtime_models", runtime),
        ):
            result = llm_client.chat("system", "user", tier="heavy")
        self.assertIn("deepseek-v4-flash", result)
        self.assertIn("ik_deepseek", result)
        self.assertIn("grok-4.6", result)
        self.assertIn("ik_grok", result)

    def test_stream_chat_escalates_before_first_byte(self):
        """流式：主模型组无端点时应静默升级到回退模型，用户全程只看到一次输出。"""
        gpt_ep = self._group_endpoint("GPT", "ik_gpt")
        breaker = _FakeBreaker()
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy_visitor"] = "deepseek-v4-flash"
        runtime["fallback_heavy_visitor"] = "gpt-6-astra"
        routed = []

        def fake_stream(ep, payload, first_byte_to, idle_to, retries, ctl=None):
            routed.append(payload["model"])
            yield ("done", "ok")

        with (
            patch.object(llm_client, "_ENDPOINTS", [gpt_ep]),
            patch.object(llm_client, "_breakers", [breaker]),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"]
                for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(llm_client, "_stream_one", side_effect=fake_stream),
        ):
            events = list(llm_client.stream_chat(
                "system", "user", tier="heavy", visitor=True))
        self.assertEqual(events, [("done", "ok")])
        self.assertEqual(routed, ["gpt-6-astra"])

    def test_explicit_stream_model_fallback_uses_fallback_effort(self):
        endpoints = [
            self._group_endpoint("GPT", "ik_gpt"),
            self._group_endpoint("DeepSeek", "ik_deepseek"),
        ]
        breakers = [_FakeBreaker() for _ in endpoints]
        calls = []

        def fake_stream(ep, payload, first_byte_to, idle_to, retries, ctl=None):
            calls.append((payload["model"],
                          payload.get("reasoning_effort")))
            if payload["model"] == "gpt-6-astra":
                yield ("error", "primary failed before first byte")
            else:
                yield ("done", "fallback ok")

        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", breakers),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"]
                for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(llm_client, "_stream_one", side_effect=fake_stream),
        ):
            events = list(llm_client.stream_chat_model(
                "system", "user", model="gpt-6-astra", effort="xhigh",
                fallback_models=("deepseek-v4-pro",),
                fallback_efforts=("max",),
            ))

        self.assertEqual(events, [("done", "fallback ok")])
        self.assertEqual(calls, [("gpt-6-astra", "xhigh"),
                                 ("deepseek-v4-pro", "max")])

    def test_stream_token_exhaustion_skips_sibling_keys_and_uses_fallback(self):
        endpoints = [
            self._group_endpoint("DeepSeek-1", "ik_deepseek"),
            self._group_endpoint("DeepSeek-2", "ik_deepseek"),
            self._group_endpoint("GLM", "ik_glm"),
        ]
        breakers = [_FakeBreaker() for _ in endpoints]
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy"] = "deepseek-v4-pro"
        runtime["fallback_heavy"] = "glm-5.3"
        calls = []

        def fake_stream(ep, payload, first_byte_to, idle_to, retries, ctl=None):
            calls.append((ep["label"], payload["model"],
                          payload.get("max_tokens"),
                          payload.get("reasoning_effort")))
            if payload["model"] == "deepseek-v4-pro":
                yield (llm_client._TOKEN_EXHAUSTED_EVENT,
                       llm_client._token_exhausted_message(payload))
            else:
                yield ("done", "fallback ok")

        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", breakers),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"]
                for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(config, "LLM_MAX_TOKENS", 32000),
            patch.object(config, "LLM_MODEL_MAX_TOKENS",
                         {"deepseek-v4-pro": 48000}),
            patch.object(llm_client, "_stream_one", side_effect=fake_stream),
        ):
            events = list(llm_client.stream_chat(
                "system", "user", effort="high", tier="heavy"))

        self.assertEqual(events, [("done", "fallback ok")])
        self.assertEqual([call[1] for call in calls],
                         ["deepseek-v4-pro", "glm-5.3"])
        self.assertEqual(calls[0][2:], (48000, "high"))
        self.assertEqual(calls[1][2:], (32000, "high"))
        self.assertEqual(breakers[0].records, [])
        self.assertEqual(breakers[1].records, [])
        self.assertEqual(breakers[2].records, [True])

    def test_stream_partial_length_does_not_switch_or_trip_breaker(self):
        endpoints = [
            self._group_endpoint("DeepSeek", "ik_deepseek"),
            self._group_endpoint("GLM", "ik_glm"),
        ]
        breakers = [_FakeBreaker() for _ in endpoints]
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy"] = "deepseek-v4-pro"
        runtime["fallback_heavy"] = "glm-5.3"
        routed = []

        def fake_stream(ep, payload, first_byte_to, idle_to, retries, ctl=None):
            routed.append(payload["model"])
            yield ("delta", "部分正文")
            yield (llm_client._TOKEN_EXHAUSTED_EVENT,
                   llm_client._token_exhausted_message(
                       payload, has_content=True))

        with (
            patch.object(llm_client, "_ENDPOINTS", endpoints),
            patch.object(llm_client, "_breakers", breakers),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_rr_counters", {}),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"]
                for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(llm_client, "_stream_one", side_effect=fake_stream),
        ):
            events = list(llm_client.stream_chat(
                "system", "user", effort="medium", tier="heavy"))

        self.assertEqual([event[0] for event in events], ["delta", "error"])
        self.assertIn("正文只生成了一部分", events[-1][1])
        self.assertEqual(routed, ["deepseek-v4-pro"])
        self.assertEqual(breakers[0].records, [])
        self.assertEqual(breakers[1].records, [])

    def test_stream_chat_does_not_switch_model_after_content_emitted(self):
        """已经吐过正文的流断了，不能静默换模型重来——那会产生重复可见输出。"""
        gpt_ep = self._group_endpoint("GPT", "ik_gpt")
        breaker = _FakeBreaker()
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy"] = "gpt-6-astra"
        runtime["fallback_heavy"] = "gpt-5.6-sol"

        def fake_stream(ep, payload, first_byte_to, idle_to, retries, ctl=None):
            yield ("delta", "已经吐出的正文")
            yield ("error", "读取中断")

        with (
            patch.object(llm_client, "_ENDPOINTS", [gpt_ep]),
            patch.object(llm_client, "_breakers", [breaker]),
            patch.object(llm_client, "_runtime_models", runtime),
            patch.object(llm_client, "_get_disabled", return_value=set()),
            patch.object(llm_client, "get_settings", return_value={
                key: spec["default"]
                for key, spec in config.LLM_SETTING_SPECS.items()}),
            patch.object(llm_client, "_stream_one", side_effect=fake_stream),
        ):
            events = list(llm_client.stream_chat("system", "user", tier="heavy"))
        kinds = [ev[0] for ev in events]
        self.assertEqual(kinds, ["delta", "error"])
        self.assertEqual(breaker.records, [False])

    def test_probe_skips_unsupported_model_without_http(self):
        cpa = self._group_endpoint("CPA", "cpa_gpt")
        breaker = _FakeBreaker()
        with (
            patch.object(llm_client, "_ENDPOINTS", [cpa]),
            patch.object(llm_client, "_breakers", [breaker]),
            patch.object(llm_client, "get_tier_model",
                         return_value="grok-4.6"),
            patch.object(llm_client.requests, "post") as post,
        ):
            result = llm_client.probe(0, "heavy")
        self.assertTrue(result["skipped"])
        self.assertEqual(result["req_model"], "grok-4.6")
        post.assert_not_called()
        self.assertEqual(breaker.records, [])

    def test_cpa_probe_uses_max_tokens(self):
        cpa = self._group_endpoint("CPA", "cpa_gpt")
        breaker = _FakeBreaker()

        class Response:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {"model": "gpt-5.6-luna",
                        "choices": [{"message": {"content": "pong"}}]}

        with (
            patch.object(llm_client, "_ENDPOINTS", [cpa]),
            patch.object(llm_client, "_breakers", [breaker]),
            patch.object(llm_client, "get_settings",
                         return_value={"non_stream_timeout": 180}),
            patch.object(llm_client.requests, "post",
                         return_value=Response()) as post,
        ):
            result = llm_client.probe_model(0, "gpt-5.6-luna")
        self.assertTrue(result["ok"])
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["max_tokens"], 256)
        self.assertNotIn("max_completion_tokens", payload)

    def test_probe_line_marks_length_as_budget_exhaustion_not_unavailable(self):
        line = tgbot._fmt_probe_line({
            "label": "IK-GLM", "which": "model",
            "req_model": "glm-5.3-flash", "ok": True,
            "http_status": 200, "latency_ms": 1234,
            "model": "glm-5.3-flash", "finish_reason": "length",
        })
        self.assertIn("✅", line)
        self.assertIn("端点可用", line)
        self.assertIn("探针预算耗尽", line)

    def test_effort_probe_sends_level_and_reports_safe_usage(self):
        cpa = self._group_endpoint("CPA", "cpa_gpt")
        breaker = _FakeBreaker()

        class Response:
            status_code = 200
            text = ""

            @staticmethod
            def json():
                return {
                    "model": "gpt-5.6-luna",
                    "choices": [{"finish_reason": "stop",
                                 "message": {"content": "2.42"}}],
                    "usage": {
                        "prompt_tokens": 20,
                        "completion_tokens": 30,
                        "completion_tokens_details": {"reasoning_tokens": 24},
                        "total_tokens": 50,
                    },
                }

        with (
            patch.object(llm_client, "_ENDPOINTS", [cpa]),
            patch.object(llm_client, "_breakers", [breaker]),
            patch.object(llm_client.requests, "post",
                         return_value=Response()) as post,
        ):
            result = llm_client.probe_model(
                0, "gpt-5.6-luna", effort="max", max_tokens=64,
                timeout_seconds=120, prompt="calc")
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["reasoning_effort"], "max")
        self.assertEqual(payload["max_tokens"], 64)
        self.assertEqual(payload["messages"][0]["content"], "calc")
        self.assertEqual(post.call_args.kwargs["timeout"][1], 120)
        self.assertEqual(result["sent_effort"], "max")
        self.assertEqual(result["usage"]["reasoning_tokens"], 24)
        self.assertEqual(result["finish_reason"], "stop")

    def test_chain_error_names_missing_groups_for_every_candidate(self):
        runtime = dict(RUNTIME_MODELS)
        runtime["model_heavy_visitor"] = "deepseek-v4-flash"
        runtime["fallback_heavy_visitor"] = "grok-4.6"
        with (
            patch.object(llm_client, "_ENDPOINTS", []),
            patch.object(llm_client, "_runtime_models", runtime),
        ):
            msg = llm_client.chain_error("heavy", visitor=True)
        self.assertIn("deepseek-v4-flash", msg)
        self.assertIn("ik_deepseek", msg)
        self.assertIn("grok-4.6", msg)
        self.assertIn("ik_grok", msg)

    def test_parlay_decision_extraction_forwards_visitor_role(self):
        response = (
            '{"pass":true,"play":"","odds":0,"edge":0,'
            '"p_final":0,"evidence":"none","stake":null}'
        )
        with (
            patch.object(analyzer, "available", return_value=True),
            patch.object(analyzer, "_call_llm",
                         return_value=response) as call,
        ):
            result = analyzer.extract_decision(
                "### 8. decision\npass", visitor=True)
        self.assertTrue(result["pass"])
        self.assertTrue(call.call_args.kwargs["visitor"])
        self.assertEqual(call.call_args.kwargs["tier"], "balanced")

    def test_typesafe_failure_keeps_visitor_llm_fallback_route(self):
        response = (
            '{"pass":true,"play":"","odds":0,"edge":0,'
            '"p_final":0,"evidence":"none","stake":null}'
        )
        with (
            patch.object(config, "TYPESAFE_DECISION_MODE", "active"),
            patch.object(config, "TYPESAFE_DECISION_MIN_CONFIDENCE", 0.9),
            patch.object(analyzer.typesafe_decisions, "resolve_decision",
                         return_value=None),
            patch.object(analyzer, "available", return_value=True),
            patch.object(analyzer, "_call_llm",
                         return_value=response) as call,
        ):
            result = analyzer.extract_decision(
                "### 8. decision\npass", visitor=True)
        self.assertTrue(result["pass"])
        self.assertTrue(call.call_args.kwargs["visitor"])
        self.assertEqual(call.call_args.kwargs["tier"], "balanced")

    def test_old_primary_values_migrate_once(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            conn.executemany(
                "INSERT INTO llm_runtime_state (key, value) VALUES (?,?)",
                list(OLD_PRIMARY.items()))
            db.seed_config(conn)
            self.assertEqual(
                db.get_llm_runtime_state(conn), full_state(MIGRATED_PRIMARY))
            version = conn.execute(
                "SELECT value FROM llm_runtime_state WHERE key=?",
                (db._LLM_MODEL_PROFILE_KEY,)).fetchone()
            self.assertEqual(version[0], config.LLM_TIER_MODEL_PROFILE_VERSION)

            conn.execute(
                "UPDATE llm_runtime_state SET value='gpt-5.6-terra' "
                "WHERE key='model_balanced'")
            conn.commit()
            db.seed_config(conn)
            self.assertEqual(
                db.get_llm_runtime_state(conn)["model_balanced"],
                "gpt-5.6-terra")
        finally:
            conn.close()

    def test_unknown_custom_model_is_preserved(self):
        """用户可能把某槽位指向网关的私有模型——迁移不能替他决定，只能改
        它认得的旧名字。"""
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            rows = dict(OLD_PRIMARY)
            rows["model_heavy"] = "custom-private-model"
            conn.executemany(
                "INSERT INTO llm_runtime_state (key, value) VALUES (?,?)",
                list(rows.items()))
            db.seed_config(conn)
            state = db.get_llm_runtime_state(conn)
            # 未登记的私有模型原样保留（不因档位校验被抹掉）
            self.assertEqual(state["model_heavy"], "custom-private-model")
            # A saved Sol choice is upgraded while a private model is preserved.
            self.assertEqual(state["model_balanced"], "gpt-6-sol")
        finally:
            conn.close()

    def test_cpa_light_migration_is_scoped_and_runs_once_on_existing_profile(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            saved = full_state(PRIMARY)
            saved.update({
                "model_heavy": "claude-opus-5-5",
                "model_balanced": "gpt-6.1-sol",
                "model_light": "gpt-5.6-luna",
                "model_light_visitor": "gpt-5.6-luna",
                "fallback_light": "gpt-5.6-luna",
                "fallback_light_visitor": "gpt-5.6-luna",
            })
            conn.executemany(
                "INSERT INTO llm_runtime_state (key, value) VALUES (?,?)",
                [*saved.items(), (db._LLM_MODEL_PROFILE_KEY,
                                  config.LLM_TIER_MODEL_PROFILE_VERSION)])
            db.seed_config(conn)
            expected = dict(saved)
            for key in ("model_light", "model_light_visitor",
                        "fallback_light", "fallback_light_visitor"):
                expected[key] = "gpt-6-luna"
            expected["model_balanced"] = "gpt-6.1-sol-cpa"   # IK / CPA GPT 分离迁移
            self.assertEqual(db.get_llm_runtime_state(conn), expected)

            # 之后管理员主动改选旧模型，重启时不重复迁移覆盖。
            self.assertTrue(db.set_llm_runtime_state(
                conn, "model_light", "gpt-5.6-luna"))
            db.seed_config(conn)
            expected["model_light"] = "gpt-5.6-luna"
            self.assertEqual(db.get_llm_runtime_state(conn), expected)
        finally:
            conn.close()

    def test_cpa_gpt_split_migration_rewrites_saved_names_once(self):
        """IK / CPA GPT 分离：已保存的同名 GPT 改写为 CPA 别名；钉在 ik_gpt 的兜底不动；只跑一次。"""
        import json
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            saved = full_state(PRIMARY)
            saved.update({"model_heavy": "gpt-6-astra", "fallback_heavy": "gpt-6.1-sol",
                          "model_balanced": "gpt-6-sol"})
            conn.executemany(
                "INSERT INTO llm_runtime_state (key, value) VALUES (?,?)",
                [*saved.items(), (db._LLM_MODEL_PROFILE_KEY,
                                  config.LLM_TIER_MODEL_PROFILE_VERSION)])
            conn.execute(
                "INSERT INTO full_model_routes (profile, role, slots_json) VALUES (?,?,?)",
                ("analyze", "market_primary", json.dumps([
                    {"model": "gpt-6.1-sol", "effort": "xhigh"},
                    {"model": "deepseek-v4-pro", "effort": "max"},
                    {"model": "", "effort": ""}])))
            conn.execute("INSERT INTO full_model_rescue VALUES (?,?,?,?,?)",
                         ("analyze", "gpt-6.1-sol", "high", "cpa_gpt", None))
            conn.execute("INSERT INTO full_model_rescue VALUES (?,?,?,?,?)",
                         ("review", "gpt-6-astra", "low", "ik_gpt", None))
            db.seed_config(conn)
            state = db.get_llm_runtime_state(conn)
            self.assertEqual(state["model_heavy"], "gpt-6-astra-cpa")
            self.assertEqual(state["fallback_heavy"], "gpt-6.1-sol-cpa")
            self.assertEqual(state["model_balanced"], "gpt-6-sol")      # 仅 IK 有，不动
            slots = json.loads(conn.execute(
                "SELECT slots_json FROM full_model_routes").fetchone()[0])
            self.assertEqual(slots[0]["model"], "gpt-6.1-sol-cpa")
            self.assertEqual(slots[1]["model"], "deepseek-v4-pro")
            self.assertEqual(db.get_full_model_rescue(conn, "analyze"),
                             {"model": "gpt-6.1-sol-cpa", "effort": "high",
                              "route_group": "cpa_gpt"})
            self.assertEqual(db.get_full_model_rescue(conn, "review"),
                             {"model": "gpt-6-astra", "effort": "low",
                              "route_group": "ik_gpt"})

            # 之后管理员主动选回 IK 版，重启不再改写
            self.assertTrue(db.set_llm_runtime_state(conn, "model_heavy", "gpt-6-astra"))
            db.seed_config(conn)
            self.assertEqual(db.get_llm_runtime_state(conn)["model_heavy"], "gpt-6-astra")
        finally:
            conn.close()

    def test_cpa_light_migration_preserves_private_model_and_empty_fallbacks(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            saved = full_state(PRIMARY)
            saved["model_light"] = "custom-cpa-light"
            conn.executemany(
                "INSERT INTO llm_runtime_state (key, value) VALUES (?,?)",
                [*saved.items(), (db._LLM_MODEL_PROFILE_KEY,
                                  config.LLM_TIER_MODEL_PROFILE_VERSION)])
            with self.assertLogs("odds_bot.db", level="WARNING"):
                db.seed_config(conn)
            self.assertEqual(db.get_llm_runtime_state(conn), saved)
        finally:
            conn.close()

    def test_retired_model_names_upgrade_by_single_value_map(self):
        """已彻底下线的旧名字按单值映射改写到当前档位的合法模型。"""
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            conn.executemany(
                "INSERT INTO llm_runtime_state (key, value) VALUES (?,?)",
                list(RETIRED_VALUES.items()))
            db.seed_config(conn)
            self.assertEqual(
                db.get_llm_runtime_state(conn), full_state(RETIRED_UPGRADED))
        finally:
            conn.close()

    def test_cross_tier_value_is_pulled_back_to_tier_default(self):
        """模型换档后的自愈：库里存着「已登记但不属于该档」的值时重置为本档默认。
        面板产生不了这种组合，只可能来自配置演进，故重置不会覆盖有效的人工选择。"""
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            db.seed_config(conn)
            # 绕过校验直接塞一个跨档值：luna 是轻档模型，塞进重档主槽
            conn.execute("UPDATE llm_runtime_state SET value='gpt-5.6-luna' "
                         "WHERE key='model_heavy'")
            conn.commit()
            db.seed_config(conn)
            self.assertEqual(
                db.get_llm_runtime_state(conn)["model_heavy"], "gpt-6.2-astra-cpa")
        finally:
            conn.close()

    def test_previous_primary_and_fallback_profiles_resolve_luna_ambiguity(self):
        """两条完整旧方案各自被精确识别（解决 deepseek-v4-flash 同时可能表示
        主轻档或回退轻档的歧义），分别迁到主方案 / 回退方案的新值。"""
        for old_profile, expected in (
                (OLD_PRIMARY, MIGRATED_PRIMARY),
                (V1_FALLBACK_PROFILE, V1_FALLBACK_UPGRADED)):
            with self.subTest(old_profile=old_profile):
                conn = sqlite3.connect(":memory:")
                try:
                    conn.executescript(db.SCHEMA)
                    conn.executemany(
                        "INSERT INTO llm_runtime_state (key, value) "
                        "VALUES (?,?)", list(old_profile.items()))
                    db.seed_config(conn)
                    self.assertEqual(
                        db.get_llm_runtime_state(conn), full_state(expected))
                finally:
                    conn.close()

    def test_seed_writes_all_twelve_slots_on_fresh_db(self):
        """全新库（无任何旧值）也要 seed 出完整 12 键——这是本次从 6 键扩到
        12 键最容易漏的地方：只 seed 主模型、忘了回退槽。"""
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            db.seed_config(conn)
            state = db.get_llm_runtime_state(conn)
            self.assertEqual(len(state), 12)
            self.assertEqual(state, full_state(PRIMARY))
        finally:
            conn.close()

    def test_fallback_button_backend_and_reset(self):
        """「一键切到回退模型」把回退值写进主槽；恢复默认把 12 槽位复原。
        访客回退默认留空，访客主槽保持留空。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "odds.db")
            db.init_db(path)
            with patch.object(config, "DB_PATH", path):
                llm_client.apply_fallback_models()
                self.assertEqual(
                    llm_client.get_tier_model("heavy"), "gemini-4-carbon-op")
                self.assertEqual(
                    llm_client.get_tier_model("balanced"), "gemini-4-hydrogen-op")
                self.assertEqual(
                    llm_client.get_tier_model("light"), "deepseek-v4.1-flash")
                for tier in config.LLM_TIER_MODELS:
                    self.assertEqual(
                        llm_client.get_tier_model(tier, visitor=True), "")
                # 回退槽本身不动（幂等，可反复点）
                self.assertEqual(
                    llm_client.get_fallback_model("heavy"), "gemini-4-carbon-op")

                # 管理员给访客开放后，恢复默认把访客重新清空
                self.assertTrue(llm_client.set_tier_model(
                    "heavy", "gpt-6.2-sol", visitor=True))
                llm_client.reset_runtime_models()
                self.assertEqual(
                    llm_client.get_tier_model("heavy"), "gpt-6.2-astra-cpa")
                self.assertEqual(
                    llm_client.get_tier_model("balanced"), "gpt-6.2-sol-cpa")
                self.assertEqual(
                    llm_client.get_tier_model("light"), "gpt-6-luna")
                self.assertEqual(
                    llm_client.get_fallback_model("heavy"), "gemini-4-carbon-op")
                self.assertEqual(
                    llm_client.get_fallback_model("balanced"), "gemini-4-hydrogen-op")
                self.assertEqual(
                    llm_client.get_fallback_model("light"), "deepseek-v4.1-flash")
                for tier in config.LLM_TIER_MODELS:
                    self.assertEqual(
                        llm_client.get_tier_model(tier, visitor=True), "")
                    self.assertEqual(
                        llm_client.get_fallback_model(tier, visitor=True), "")

    def test_visitor_primary_can_be_cleared_but_admin_primary_cannot(self):
        """访客主模型允许留空（= 不开放），面板「🚫 访客留空」写的就是空串；
        管理员主模型留空会让所有功能停摆，db 层拒绝。"""
        conn = sqlite3.connect(":memory:")
        try:
            conn.executescript(db.SCHEMA)
            db.seed_config(conn)
            self.assertTrue(db.set_llm_runtime_state(
                conn, "model_heavy_visitor", "gpt-6.2-sol"))
            self.assertTrue(db.set_llm_runtime_state(conn, "model_heavy_visitor", ""))
            self.assertFalse(db.set_llm_runtime_state(conn, "model_heavy", ""))
            self.assertEqual(db._unregistered_runtime_models(conn), [])
        finally:
            conn.close()

    def test_empty_visitor_slot_reports_unconfigured_not_missing_key(self):
        """访客槽留空时报「未配置模型」，不误导去 .env 补密钥。"""
        with patch.object(llm_client, "_runtime_models", dict(RUNTIME_MODELS)):
            self.assertEqual(llm_client.resolve_model_chain("heavy", visitor=True), [])
            msg = llm_client.chain_error("heavy", visitor=True)
        self.assertTrue(msg.startswith("LLM 请求失败"))
        self.assertIn("未配置模型", msg)
        self.assertNotIn(".env", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)

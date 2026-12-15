<div align="center">

# odds-bot

**Automated Football Odds Polling & Handicap Analysis Backend**

[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![SQLite](https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![API-Football](https://img.shields.io/badge/API--Football-v3-00A859)](https://www.api-football.com/)
[![Telegram](https://img.shields.io/badge/Telegram-Bot-26A5E4?logo=telegram&logoColor=white)](https://core.telegram.org/bots)
[![LLM](https://img.shields.io/badge/LLM-OpenAI--compatible-412991)](https://platform.openai.com/docs/api-reference)
[![License](https://img.shields.io/badge/License-MIT-yellow)](https://opensource.org/license/MIT)

[English](README.md) | [中文](README.zh.md)

<br>

<a href="docs/screenshots/telegram-fixtures.png"><img src="docs/screenshots/telegram-fixtures.png" width="320" alt="Telegram /fixtures: upcoming matches with one-tap analyze buttons"></a>

<sub><code>/fixtures</code> · Upcoming matches: tap a button under the list to analyze or review a match</sub>

</div>

A fully automated polling daemon built on **API-Football**. It periodically scrapes European odds,
Asian handicap and over/under lines for the leagues you watch, stores them as a time series in SQLite,
and feeds them to an analysis SOP (see `CLAUDE.md`). Optionally it runs a Telegram bot for remote
control, in-play (live) alerts, and OpenAI-compatible LLM endpoints for pre-match projection,
post-match review, and one-click publishing to a blog.

> The legacy interactive script `main.py` (based on The Odds API) is kept and does not affect the daemon.

> The bot's buttons and messages are in Chinese. This README quotes button labels exactly as they
> appear in Telegram, with an English translation next to them.

## Features

- **📈 Automatic odds scraping**: five scheduled jobs poll from 4 days before kickoff until the final
  minutes, covering 1X2, Asian handicap, over/under, both teams to score, home/away team totals and
  Kelly indexes, stored as a 10-node time series.
- **📋 Fundamentals**: form, head-to-head, schedule, standings, season stats, injuries and lineups, all cut
  off at kickoff; the key numbers are computed by code into a fact table.
- **📊 Pre-match projection `/analyze`**: an LLM follows the SOP rule library and writes an 8-section report;
  prices, de-vigged probabilities, five-state edge and stake for every candidate bet are computed by code.
- **🔍 Post-match review `/review`**: the model first forecasts without seeing the score, then the score is
  revealed for attribution, and hypotheses are settled automatically.
- **🧪 Full-model cross analysis / review** (admin): 9 expert roles + synthesis + independent audit; each role
  has its own model, fallbacks and reasoning effort.
- **🎰 3-leg parlays** (beta) and **📡 in-play alerts**: goals, line moves and suspensions pushed instantly.
- **🤖 Multi-LLM routing**: heavy / balanced / light tiers, keys isolated by key group, automatic failover and
  circuit breakers, switchable live in the `/llm` panel with no restart.
- **📝 One-click publishing**: send a report to a Ghost blog (optional paywall), or rewrite it as a
  fundamentals-only article saved as a WeChat Official Account draft.
- **🔐 Two-tier permissions**: admins change config and run operations; visitors can only query and analyze,
  with a daily limit.

> Just want to use the bot? See the [🎓 Visitor guide](#-visitor-guide-step-by-step).
> Want to run your own? See [Server deployment](#server-deployment).

---

## ⚠️ Important Notice

Please read the following carefully before using this project:

- **📚 Educational Purpose Only**: This project is provided for technical learning and research
  purposes only. It is not gambling advice, investment guidance, or a betting recommendation of any kind.
- **⚖️ Compliant Use**: Use this project only in compliance with the laws and regulations of your
  country or region. Any unlawful use is strictly prohibited.
- **🧾 Disclaimer**: The authors assume no liability for any financial loss, account bans, service
  interruptions, data loss, or any other direct or indirect damages resulting from the use of this project.
- **🔑 Third-Party Services**: You are responsible for obtaining and complying with the terms of any
  third-party APIs (API-Football, LLM providers, Telegram, Ghost, WeChat, etc.) you configure.
  All API keys are yours to manage.

---

## Architecture

```
bot/
├── config.py            # League list (league_id + season), watched bookmakers, polling intervals, node definitions,
│                        #   model tiers and quota guards — edit here to add leagues or tune parameters
├── api_client.py        # API-Football request layer: key rotation + 429/401 retry + quota probe
├── db.py                # SQLite: schema / bulk insert / WAL / dedup / dynamic config
├── parser.py            # JSON → rows + Kelly index (full quarter-ball Asian handicap parsing)
├── scheduler.py         # APScheduler jobs A/B/C/D/E
├── fundamentals.py      # Fundamentals: fact table + form / H2H / schedule / standings (home & away splits) /
│                        #   season stats / injuries / lineups, all cut off at kickoff → text fed to /analyze
├── market_facts.py      # Market-layer facts: favourite side, Euro/Asian gap, odds-movement shape (pure functions)
├── hypotheses.py        # Hypothesis triggers that can be decided from market facts alone (pure functions)
├── hypothesis_settle.py # Settles hypotheses by final score (shared by /review and /hypstats)
├── goals_model.py       # Derives λ from over/under lines → score and goal-difference distributions
├── candidates.py        # Section-8 candidate table: prices, de-vigged probabilities, five-state edge — all by code
├── focus.py             # Custom focus: encoding and parsing of button modes and free-text notes
├── analyzer.py          # Loads the full SOP rule set and runs projection / review / fundamentals preview
├── multi_analyzer.py    # Full-model cross analysis/review, independent audit and Jev finalization
├── full_model_settings.py # Full-model role defaults and fallback/effort validation
├── full_model_ui.py     # /llm panels for the two independent full-model profiles
├── typesafe_decisions.py # TypeSafe/Jev bounded decisions: section-8 pick / parlay extraction / lesson routing
├── parlay.py            # Deterministic 3-leg parlay judge (beta)
├── llm_client.py        # Multi-endpoint LLM failover + circuit breaker + three-tier model routing
├── report_display.py    # Display layer: hides machine-only fields in Telegram/published output; archives keep the original
├── report_paths.py      # Report archive layout (year / month / kickoff date)
├── ghost_publish.py     # Report → Ghost blog post (with paywall)
├── wechat_publish.py    # Report → compliant fundamentals article → WeChat Official Account draft (draft only)
├── lesson_archive.py    # Post-match review → case-lesson archive (deterministic, no LLM)
├── tgbot.py             # Telegram commands and inline panels
└── daemon.py            # Entry point: init → fetch fixtures → start scheduler (+ bot)
scripts/                 # Local maintenance, calibration and API/LLM probe tools; see scripts/README.md
```

### Database tables

- `fixtures`: fixture metadata (teams, kickoff time, league, status)
- `odds_history`: timestamped pre-match odds snapshots (European + Asian handicap + over/under + Kelly);
  the core data for rebuilding the SOP's 10 nodes
- `live_odds_history`: in-play snapshots (minute + live score + main line + suspension state), separate from the pre-match table
- `watched_leagues` / `watched_bookmakers`: dynamic scraping config, toggled live from the Telegram bot
- `live_subscriptions`: who subscribed to which match's in-play alerts
- `analyze_usage`: per-visitor daily `/analyze` counter (persisted so restarts do not reset it)
- `llm_settings` / `llm_endpoint_state` / `llm_runtime_state`: LLM circuit-breaker parameters, endpoint switches and
  the chosen models for the three tiers (edited live in the `/llm` panel, no restart)
- `full_model_routes`: manual model/effort overrides for full-model analysis and review, independent of the ordinary tiers
- `full_model_rescue`: the shared rescue model, effort and pinned key group for analysis and for review

### Five scheduled jobs

| Job | Frequency | Action |
|-----|-----------|--------|
| A | Daily 02:00 / 14:00 (Beijing time) | Fetch the full season's fixtures for watched leagues → `fixtures` (also corrects placeholder kickoff times that moved out of the short window) |
| B | Every 1 hour | Latest odds for fixtures in the next 4 days → `odds_history` (covers the −72h opening node) |
| C | Every 15 minutes | Only fixtures within 2h of kickoff (high-frequency pre-match) |
| D | Every 5 minutes | The 30-minute sprint before kickoff, catching informed-money moves before the market closes |
| E | Every 1 minute | In-play alerts: bulk-fetch live matches and push goals/line moves to subscribers |

> **Quota guards**: pre-match jobs B/C/D and in-play job E each have a tiered floor (B stops first; C/D and E stop
> last). When the day's remaining quota falls below the floor, the round stops early and admins get a Telegram
> alert, so the high-frequency pre-match and in-play jobs are protected.
>
> Watched leagues/bookmakers live in the `watched_leagues` / `watched_bookmakers` tables and are toggled from the
> Telegram bot. The scheduler reads them on every run, so a toggle takes effect immediately with no restart.

### Telegram bot (optional)

When `TELEGRAM_BOT_TOKEN` is set, the daemon also runs a Telegram bot with inline-button controls:

| `/llm` · Endpoint pool | `/status` · Enabled leagues and bookmakers |
|:----------------------:|:------------------------------------------:|
| [<img src="docs/screenshots/telegram-llm.png" width="260" alt="LLM key groups, models and endpoint health">](docs/screenshots/telegram-llm.png) | [<img src="docs/screenshots/telegram-status.png" width="260" alt="Enabled leagues and bookmakers">](docs/screenshots/telegram-status.png) |

| Command | Purpose |
|---------|---------|
| `/fixtures` | Fixtures from 3 days ago to 3 days ahead (✅ started → `/review`, 🔵 upcoming → `/analyze`) |
| `/coverage <fixture_id>` | Data collection progress for a fixture: how many of the 10 nodes were captured, which are missing, snapshots × bookmakers per node, and time to kickoff |
| `/export <fixture_id>` | Export every odds snapshot of a fixture as a CSV file |
| `/analyze <fixture_id>` | Preview fundamentals + odds movement, then tap **preset** or **custom focus** and pick a reasoning effort to run the SOP projection |
| `/parlay <id1> <id2> <id3>` | **(Beta)** 3-leg parlay: runs three single-match projections on the spot → deterministic judge (each leg needs edge > 0 and evidence of at least "medium") |
| `/review <fixture_id>` | Review of a **finished** match: fetches the final score live + the full odds movement → LLM attribution after the fact |
| `/live <fixture_id>` | Subscribe to a match's in-play alerts (goals and line moves pushed instantly) |
| `/unlive <fixture_id>` | Unsubscribe from a match's in-play alerts |
| `/lives` | List the in-play matches I am subscribed to |
| `/status` | Which leagues/bookmakers are enabled |
| `/leagues` | League toggle panel (tap ✅ on / ⬜ off) **(admin)** |
| `/bookmakers` | Bookmaker toggle panel **(admin)** |
| `/add <keyword>` or `/add <id> <season>` | Add a watched league by keyword search or by league_id **(admin)** |
| `/remove <id>` | Remove a watched league **(admin)** |
| `/publish` | Publish an archived report to the Ghost blog **(admin)** |
| `/wxpublish` | Rewrite a report as a compliant fundamentals-only article and save it as a WeChat Official Account draft (draft only, never mass-sent) **(admin)** |
| `/lesson` | Archive a past review as a case lesson **(admin)** |
| `/llm` | LLM endpoint tests / failover / circuit-breaker parameters / three model tiers and full-model analysis & review settings **(admin)** |
| `/hypstats` | Fetch missing scores and report hit rates of registered hypotheses since registration, with status suggestions (never writes the registry) **(admin)** |

> **`/analyze` runs in two steps.** Step one reads the database and shows an odds-movement preview, then pulls
> fundamentals (a lighter balanced-tier model writes a short fundamentals read first; the heavy tier is not used). The last
> message carries two inline buttons: **🎯 预设精算** (preset) runs the standard SOP directly; **✍️ 自定义侧重**
> (custom focus) first asks for a **reasoning effort**, then opens a focus keyboard where you can pick several
> modes or add one line of text (injury news, a node you want examined, a scenario). The focus task goes at the
> end of the input and the report gains a `### 9. 侧重专题` (focus topic) section after section 8; the preset
> prompt and decision are not affected. The heavy model then runs (streamed, with live progress) and the report
> is archived under `report/<year>/<month>/<date>/`.
> **Four focus modes** (enforced by code; none changes the direction rules, and data quality below 40 still
> means no bet):
> 📊 over/under — injects the total-goals distribution and the final pick prefers over/under candidates;
> 🎯 correct score — injects a score probability table and fair odds (no prices, so not a candidate and no edge);
> 🔥 aggressive — value-bet Kelly fraction × `FOCUS_AGGRESSIVE_K_MULT` (default 2, capped at 1/2);
> 🛡 conservative — value-bet Kelly fraction × `FOCUS_CONSERVATIVE_K_MULT` (default 0.5), and no exploration bet.
> **`/review`** is fully independent of `/analyze`: the AI first forecasts from the odds movement without knowing
> the score, then the real score is revealed for comparison. The report is archived as
> `report/<year>/<month>/<date>/<home>_vs_<away>_review.md`.

**Security and two-tier permissions**: the bot only answers chat IDs on the `.env` whitelist. Anyone else is
told their own chat_id but cannot control the bot. With no whitelist configured, everyone is refused.

- `TELEGRAM_ALLOWED_CHAT_IDS` — everyone who may use the bot (admins + visitors). **Visitors** can only query
  and analyze: `/fixtures` `/coverage` `/export` `/analyze` `/review` `/live` `/unlive` `/lives` `/status`.
- `TELEGRAM_ADMIN_CHAT_IDS` — **admins**, who on top of visitor rights can change config and run operations:
  `/leagues` `/bookmakers` `/add` `/remove` `/publish` `/wxpublish` `/lesson` `/llm` `/hypstats` (and their toggle buttons).
- Backward compatible: without `TELEGRAM_ADMIN_CHAT_IDS`, everyone in `ALLOWED` is an admin (the old behaviour).
- To let someone else use the bot: add their chat_id to `TELEGRAM_ALLOWED_CHAT_IDS` (**not** to ADMIN). They
  become a visitor — they can pick matches and run `/analyze`, `/review` and in-play subscriptions, but cannot
  touch your league/bookmaker config. Note that visitor runs use your LLM/API quota; each person's private chat
  with the bot is separate and invisible to others.
- Visitor model slots for all three tiers are **empty** by default: before visitors can run `/analyze`, `/review`
  or in-play reads, pick models for the matching visitor slots in `/llm` (see the next section).

### Model tiers, key groups and fallbacks

LLM projection is routed by **tier**, not a hard-coded model name. Each tier has an admin and a visitor role,
and each role has a **primary + fallback** model: 12 slots in total, switchable at any time in the `/llm` panel
with no restart:

| Tier | Used for | Pool (by provider) | Admin primary (fallback) | Visitor |
|------|----------|--------------------|--------------------------|---------|
| heavy | Main SOP projection (`/analyze` `/review` `/parlay`), lesson routing and archiving | IK 18, CPA 11, OpenRouter 15 | `gpt-6.2-astra-cpa` (`gemini-4-carbon-op`) | empty |
| balanced | Fundamentals preview, SEO/explainer sections, WeChat articles, lesson distilling, parlay extraction | IK 14, CPA 7, OpenRouter 12 | `gpt-6.2-sol-cpa` (`gemini-4-hydrogen-op`) | empty |
| light | In-play reads (low effort, 30 s timeout) | IK `deepseek-v4.1-flash`; CPA `gpt-5.6-luna` `gpt-6-luna`; OpenRouter `gpt-6-luna-op` `claude-haiku-5-5-op` | `gpt-6-luna` (`deepseek-v4.1-flash`) | empty |

The full model list per tier is `LLM_MODELS` in `bot/config.py` and the `/llm` picker.

The table shows the values that **✨ 恢复模型默认** (restore model defaults) writes back (re-set on 2026-12-06 from
Artificial Analysis Intelligence Index v5.0.2). Visitor primaries and fallbacks for all three tiers are **empty**
by default, meaning not open: a visitor call fails with "未配置模型" (model not configured) until an admin picks
a model for that visitor slot in `/llm`. **🚫 访客留空** (leave visitor empty) in the visitor primary menu closes it again.

**Pools by purpose**: the `/llm` model picker only lists models allowed for the target tier. To keep the
existing balanced defaults and fallbacks, `gpt-5.6-terra`, `deepseek-v4.1-flash` and `glm-5.3-flash` are open to
both heavy and balanced. Light is strictly isolated apart from `deepseek-v4.1-flash` (the in-play fallback, open to
all three tiers), so heavy reasoning models never end up in the 1-minute in-play loop.
Register new models and their tiers in `LLM_MODELS` in `bot/config.py`; provider aliases also need a key group in
`LLM_MODEL_GROUP_OVERRIDES`. In the deployment `.env`, `LLM_MODEL_MAX_TOKENS` and `LLM_MODEL_INPUT_WARN_TOKENS`
accept the base model ID to configure all of its aliases at once. Restart the process after a code update to load
the model list; after that, models can be switched in the panel without a restart. The output budget caps
reasoning tokens plus the visible answer together; the input warning threshold only warns. An output budget passed
explicitly by a task takes precedence.

**Keys are isolated by key group**: different model families (GPT/Grok/DeepSeek/GLM/Gemini/Claude) usually need
different keys — a key authorized only for GPT will get a 403 when it asks for Grok. Each model is assigned to its
key group by name prefix (`ik_gpt`/`ik_grok`/`ik_deepseek`/`ik_glm`/`ik_gemini`/`ik_claude`); the listed CPA
models can also use `cpa_gpt`/`cpa_claude`/`cpa_gemini`. A key belongs to exactly one group, and the three CPA
groups must each use a different key. A group may hold several keys, which rotate. If a group is missing, its
models are marked ❌ in `/llm` and the fallback model takes over.

**CPA**: providers are separated by model name, and one model name belongs to exactly one key group. Both Luna
models use `cpa_gpt`; the old `openai_gpt` group was removed. Standard GPT names (`gpt-6-astra`, `gpt-6.1-sol`, …)
route only to IK. CPA's GPT uses the local aliases `gpt-6-astra-cpa`, `gpt-6.1-sol-cpa`, `gpt-6.1-terra-cpa`,
`gpt-6.2-sol-cpa` (heavy / balanced), `gpt-6.2-astra-cpa` and `gpt-6.3-astra-cpa` (both heavy only). They route
only to `cpa_gpt`, and the request automatically swaps back to the real upstream model name (dropping `-cpa`); an
alias with no token budget of its own uses the upstream model's settings.
IK also offers GPT-6.2: the standard names `gpt-6.2-sol` (heavy / balanced) and `gpt-6.2-astra` (heavy only) route
only to `ik_gpt`, with the same effort levels as the CPA aliases (low–max), and are shown as `-ikun` in the panel;
both providers share the `gpt-6.2-*` budget in `.env`.
Claude / Gemini are separated by their real model IDs: standard names route only to IK (IK's Gemini 4 offers
`gemini-4-argon`, `gemini-4-carbon` and `gemini-4-hydrogen`); the following five variants are CPA only.

| CPA-only model ID | Key group | Tiers | Output budget example | Input warning example |
|---|---|---|---:|---:|
| `claude-opus-5-5-high` | `cpa_claude` | heavy | 128000 | 700000 |
| `claude-sonnet-5-5-high` | `cpa_claude` | heavy / balanced | 128000 | 700000 |
| `gemini-4-argon-high` | `cpa_gemini` | heavy / balanced | 65536 | 700000 |
| `gemini-3.8-flash-high` | `cpa_gemini` | heavy / balanced | 65536 | 700000 |
| `gemini-4-hydrogen-xhigh` | `cpa_gemini` | heavy / balanced | 65536 | 700000 |

Whichever ID you pick is sent exactly as is; no suffix is stripped or added. Reasoning effort is still passed
separately as `reasoning_effort`. The new variants reuse the base model's local effort options for now; whether
CPA actually accepts and honours each level needs a separate probe. The budget numbers are configuration examples,
not verified upstream limits. New options are appended to the end of the menu, keeping existing numbering and slot
choices. If you only enable CPA, manually switch the Claude / Gemini primaries and fallbacks you need to the
matching `-high` entries in `/llm`; the key-group test menu also lists IK standard names and CPA variants separately.
`xhgj-v1-flash` / `xhgj-v1-pro` are not registered. The admin light tier defaults to `gpt-6-luna`.
On the first start after deployment, `gpt-5.6-luna` saved in the light primary/fallback slots is migrated once to
`gpt-6-luna`, keeping other model choices and empty fallbacks; later manual choices are not overwritten on restart.

**OpenRouter**: four groups `op_gpt`/`op_gemini`/`op_claude`/`op_grok`, base URL `https://openrouter.ai/api/v1`.
Each group uses its own key (the same key cannot span groups; you can set a spending cap per key in the OpenRouter
dashboard). Write the keys into both the local and the server `.env` with a local PowerShell script (hidden input,
automatic backup, atomic replace):
`powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\set_openrouter_keys.ps1 -SshTarget ubuntu@<server-ip> -SshPort <port>`
(when the repository is on a Google Drive volume, RemoteSigned refuses to run it directly; `-ExecutionPolicy Bypass`
applies only to this one process and does not change system settings). Models use the local alias
"standard name + `-op`" (such as `gpt-6.1-sol-op`, `claude-opus-5-5-op`), route only to the matching `op_*` group,
and the request swaps in the OpenRouter ID (such as `openai/gpt-6.1-sol`, `anthropic/claude-opus-5.5`).
An alias with no token budget or warning threshold of its own uses the standard name's settings (without `-op`);
the full-model self-audit guard also treats it as the same model as its IK/CPA counterparts.
Effort options come from the OpenRouter model metadata `reasoning.supported_efforts`. There are 18 models, covering
GPT-6 Astra / 6.1 Sol / 6.1 Terra / 6 Sol / 6 Luna / 6.3 Astra, Gemini 4 Carbon / Argon / Hydrogen / Neon and
3.8 Flash, Claude Fable 5.2 / Opus 5.5 / Sonnet 5.5 / Haiku 5.5, and Grok 4.7 / 4.6 / 4.5. Tiers follow the standard
names; Fable 5.2 is heavy only, and Haiku 5.5 and GPT-6 Luna are light only. Gemini 4 Neon (`gemini-4-neon-op`, added
2026-11-22) is only offered by OpenRouter and is open to heavy and balanced, effort low–xhigh.

`gpt-6.3-astra-op` is heavy only and sends `openai/gpt-6.3-astra`. It shares the `gpt-6.3-astra` token budget and
warning threshold in `.env` with the CPA alias.

**Panel display names**: in the `/llm` panel, the full-model settings and the key-group tests, IK standard names are
shown as `xxx-ikun` (such as `gemini-3.8-flash-ikun`), and the two CPA-only Luna models as `gpt-6-luna-cpa` /
`gpt-5.6-luna-cpa`. This is display only: the stored choices, logs, `.env` key names and the model names sent
upstream are still the original IDs.

**Claude**: `ik_claude` uses IK's OpenAI-compatible endpoint `/v1/chat/completions` and reuses the existing blocking
and streaming clients. Use the base URL `https://api.ikuncode.ai/v1`, not the full `/messages` address. Opus 5.5 is
open to heavy; Sonnet 5.5 to heavy and balanced. Admins get five effort levels; visitors still get only
low/medium/high. Full-model analysis and review use the separate settings described below.

**Fallback models** deliberately default to a same-tier model in a **different key group** from the primary (for
example the heavy admin primary `gpt-6.2-astra-cpa` uses `cpa_gpt`, and its fallback `gemini-4-carbon-op` uses
`op_gemini`), so the fallback still helps when the primary's whole group is down (rate limits, invalid keys, open
circuit breakers). The light admin fallback `deepseek-v4.1-flash` uses `ik_deepseek`.
OpenRouter fallbacks depend on account credit; with no credit the fallback fails with HTTP 402.

**Concurrency, staggering and input caching**: heavy and full-model requests are capped per key group
(`LLM_GROUP_MAX_CONCURRENT`, default `cpa_gpt` 3, `cpa_gemini` 3, `cpa_claude` 2, other groups 2 per key); extra
requests queue instead of hitting upstream rate limits. Light and balanced calls do not use a slot. When you start
several projections in a row and the heavy primary is in a CPA / OpenRouter group, the first is sent immediately and
the rest wait `LLM_CACHE_WARMUP_SECONDS` after it (default 25 seconds, 0 disables) so they reuse the rule-library
prefix cache the first one wrote; IK groups use incremental staggering.
Claude via OpenRouter gets a cache breakpoint at the end of the rule-library system prompt: reuse within 5 minutes
reads the cache at 0.1× the input price (the first write costs 1.25×). `/review` runs one at a time (up to 20 queued
per person) and yields to running projections.

**Full-model cross analysis**: under `/analyze`, admins can choose **🧪 全模型交叉精算** (full-model cross analysis),
then the standard SOP or a custom focus. It uses 9 expert roles, a final synthesis and a final audit; it does not
force a call to every registered model. By default `gpt-6.2-astra-cpa` writes the synthesis and
`claude-fable-5-2-op` audits it independently. The defaults use only CPA's GPT and OpenRouter (re-set on 2026-12-06
from Artificial Analysis index v5.0.2, shared by analysis and review): roles that read the whole CSV prefer CPA;
fundamentals is led by Opus and reviewed by Carbon; the market read is led by GPT-6.2 Sol and challenged by Neon;
risk review is Astra; the cross-market check is Hydrogen; lesson matching is Sonnet; data audit and the numeric
summary use the fast-grade Terra. The OpenRouter part costs about $2–3 per run (estimate).

| Role | Primary / effort | Fallback 1 → Fallback 2 |
|------|------------------|-------------------------|
| Data audit | `gpt-6.1-terra-cpa` / low | `claude-haiku-5-5-op` / low → `gpt-6-luna` / low |
| Fundamentals | `claude-opus-5-5-op` / high | `gpt-6.2-sol-cpa` / high → `gemini-4-neon-op` / high |
| Fundamentals review | `gemini-4-carbon-op` / high | `gpt-6.2-sol-cpa` / high → `claude-sonnet-5-5-op` / high |
| Market primary | `gpt-6.2-sol-cpa` / xhigh | `gemini-4-neon-op` / high → `claude-opus-5-5-op` / high |
| Market challenge | `gemini-4-neon-op` / high | `gpt-6.2-astra-cpa` / xhigh → `claude-opus-5-5-op` / high |
| Numeric summary | `gpt-6.1-terra-cpa` / high | `claude-haiku-5-5-op` / high → `gpt-6-luna` / medium |
| Risk review | `gpt-6.2-astra-cpa` / xhigh | `claude-opus-5-5-op` / high → `gemini-4-carbon-op` / high |
| Cross-market check | `gemini-4-hydrogen-op` / xhigh | `gpt-6.2-sol-cpa` / xhigh → `claude-sonnet-5-5-op` / high |
| Lesson match | `claude-sonnet-5-5-op` / max | `gpt-6.2-sol-cpa` / high → `gemini-4-neon-op` / high |
| Final synthesis | `gpt-6.2-astra-cpa` / xhigh | `gemini-4-neon-op` / high → `gpt-6.2-sol-cpa` / xhigh |
| Final audit | `claude-fable-5-2-op` / high | `gemini-4-carbon-op` / high → `gpt-6.2-sol-cpa` / xhigh |

Each role can set a primary model, two optional fallbacks and the reasoning effort of each; the checks that
fallbacks share the primary's grade and that the first effective fallback leaves the primary's key group still apply.
Per-model output budgets are still read from `.env`. Expert modules, synthesis, audit and repair are all streamed
model by model. The synthesis text is not shown to the user live; if a model fails midway (even after producing part
of the text), the next candidate rewrites it. A single role's model chain has a total time limit of
`FULL_CONSULT_ROLE_DEADLINE` (default 900 seconds). A whole run takes about 10–20 minutes.
Expert modules give directions according to the four evidence layers: without a verified hypothesis or an explicit
fundamentals override, code downgrades a module's direction to neutral, and quotes not found in the input are marked
unverified. With fewer than `FULL_CONSULT_MIN_OK_MODULES` (default 5) successful modules, synthesis does not start.
Audit issues are blocker or minor; only blockers trigger one repair round. The repaired report replaces the original
only if it passes acceptance (length, no increase in deterministic issues, a parsable section-8 candidate table); when
the audit fails, a separate warning message is sent first.
The models that actually wrote the synthesis or repair are removed from the audit chain; CPA `-high` variants and the
matching IK standard names count as the same base model. With no independent auditor, the report is explicitly marked
as not passing audit — it never falls back to self-audit. Archives keep the `_consult.md` suffix; the
"全模型执行记录" (full-model execution log) at the end shows the actual models, efforts and failovers.

**Full-model cross review**: under `/review`, admins can choose **🧪 全模型交叉复盘** (full-model cross review),
standard or custom focus. In the first stage all models forecast blind, without the score or fundamentals; only after
the blind forecast is the result revealed and fundamentals pulled, then every model attributes by module, and the
synthesis chain merges and the audit chain audits as before. The merged review uses the `_review_consult.md` suffix
and does not overwrite the older `_review.md`. The hypothesis conclusions in sections 4 and 5 of a review are settled
by code from the score and injected (a "假设结算" / hypothesis settlement table, also used by single-model reviews); the
blind first stage does not count against the day's exploration bets. Both stages together take about 20–40 minutes.

**Manual adjustment and persistence**: `/llm` → **🎛️ 全模型精算配置** (full-model analysis profile) /
**🎛️ 全模型复盘配置** (full-model review profile) → role → model and effort. The choice is saved only after you pick an
effort; "模型默认" (model default) means no parameter is sent, which is different from `none`. Only values allowed by
the local model table are shown, which does not mean the upstream has been tested to support them — CPA's separate
effort parameter in particular should be verified with a key-group probe.
The two profiles are stored independently in `odds.db.full_model_routes` and do not change the ordinary
heavy/balanced/light tiers; defaults live in code and only manual overrides are stored, so they survive restarts. You
can restore a single role or a whole profile to defaults after confirmation; clear incompatible fallbacks before
switching the primary's grade. Each job uses one snapshot, and both review stages share the same review profile, so
edits during a run only affect the next job. Analysis and the blind first stage of review share the ordinary
projection's Jev bounded finalization after audit repair, following the existing switches and confidence thresholds;
the second stage does not re-pick or rewrite the blind forecast. Old button callbacks and archive suffixes are kept,
and historical files are never rewritten.

**Shared rescue**: each profile has one shared rescue model, default `gpt-6.2-sol-cpa / high`, pinned to `cpa_gpt`.
Go to `/llm` → full-model analysis/review profile → **🛟 公共兜底模型 / 授权组 / 强度** (rescue model / key group /
effort) to change the three values, turn it off or restore the default. It is saved in `full_model_rescue` and survives
restarts. Restoring a whole profile also restores its rescue; restoring a single role does not.
The rescue is tried once, only after a role's normal chain (primary plus up to two configured fallbacks) is exhausted,
and covers experts, synthesis, repair and audit. When the pinned CPA group is unavailable it does not silently rotate
to IK; within one model call the existing endpoint retries still apply. It may retry a model that already appeared in
the normal chain with its own key group/effort, but it never loops back through the normal chain.
The original prompt, input and the normal chain's same-grade/cross-group checks are unchanged; the audit rescue still
excludes the synthesis/repair models and their same-base-model aliases. The synthesis rescue comes after the normal
chain and is also tried candidate by candidate; Jev keeps its own fallback rules.
Progress messages distinguish "primary succeeded / fallback succeeded / rescue succeeded / both the normal chain and the
rescue failed"; failures show the last model tried. The rescue cannot guarantee to overcome upstream rate limits,
timeouts or content refusals, and static settings or offline tests do not prove the real API succeeded.

**Full-model exclusion**: because of content refusals in this workflow, the standard `glm-5.3` no longer appears in
full-model analysis/review defaults, role pickers, rescue pickers or execution chains, and old buttons cannot select it
again. Only the exact model ID is excluded: `glm-5.3-flash` stays, and the ordinary tier registration and settings are
unchanged (since 2026-12-06 the full-model defaults contain no IK models at all).
Disabled fallbacks in old saved settings are cleared. A disabled primary is replaced first by a still-valid fallback;
if there is none, the role's new default primary is used. If that promotion leaves the first effective fallback in the
primary's group, the conflicting fallback is cleared. Other valid manual choices and empty slots are kept where possible;
the original database rows and historical reports are not overwritten, and an old disabled rescue reads the safe default.

- **Reasoning effort**: buttons show `中文 / API value` and are filtered by the current model's own capability table;
  visitors only see whichever of `关闭 / none`, `低 / low`, `普通 / medium`, `高 / high` the model registers.
  Admin levels:

  | Model | Levels |
  |-------|--------|
  | `gpt-6-astra` | `low` `medium` `high` `xhigh` `max` `ultra` (`ultra` is an extension measured on the current IK gateway) |
  | `gpt-5.6-sol` | `none` `low` `medium` `high` `xhigh` `max` `ultra` (`ultra` is an extension measured on the current IK gateway) |
  | `gpt-6-sol` | `none` `low` `medium` `high` `xhigh` `max` `ultra` |
  | `gpt-6.1-sol` | `low` `medium` `high` `xhigh` `max` (measured on the Mixed/Pro endpoints on 2026-10-04; none/minimal/ultra return 400) |
  | `claude-opus-5-5` / `claude-sonnet-5-5` | `low` `medium` `high` `xhigh` `max` (the official five levels; the IK-compatible path sends reasoning_effort) |
  | `gpt-5.6-terra` | `none` `low` `medium` `high` `xhigh` `max` |
  | `gpt-5.6-luna` | `none` `low` `medium` `high` `xhigh` `max` (`max` kept by admin request; the current official endpoint returns 400 for it) |
  | `glm-5.3` | `low` `high` `max` |
  | `glm-5.3-flash` | `low` `high` `max` (both endpoints completed requests on 2026-10-04; other values may fall back to max, so HTTP 200 does not prove a separate level) |
  | `grok-4.6` | `low` `medium` `high` `xhigh` |
  | `grok-4.7` | `low` `medium` `high` `xhigh` |
  | `gpt-6-luna` | `none` `low` `medium` `high` `xhigh` `max` |
  | `grok-4.5` | `low` `medium` `high` |
  | DeepSeek V4 series | `none` `low` `high` `max` |
  | `gemini-3.8-flash` | `low` `medium` `high` |
  | `gpt-6.2-sol` / `gpt-6.2-astra` (IK standard names and CPA `-cpa` aliases) | `low` `medium` `high` `xhigh` `max` |
  | `gpt-6.1-terra-cpa` | `none` `low` `medium` `high` `xhigh` `max` |
  | `gemini-4-argon` / `gemini-4-carbon` (including CPA `-high`) | `low` `medium` `high` |
  | `gemini-4-hydrogen` / `gemini-4-hydrogen-xhigh` | `low` `medium` `high` `xhigh` |
  | OpenRouter `-op` aliases | From OpenRouter metadata: Claude `low`–`max` (Haiku also `none`); Gemini `low`–`high`, Hydrogen / Neon up to `xhigh`; GPT same as the standard names but without `ultra`; Grok 4.7 / 4.6 up to `xhigh`, 4.5 up to `high` |

  Run `python -m scripts.probe_llm_efforts --models <model-id>` to send a minimal real request for each level; add
  `--all-endpoints` to check every key in the group. The output only contains the endpoint label, HTTP status, latency,
  response model and usage — never keys or answer text. `accepted_budget_exhausted` means the parameter was accepted and
  only the probe's output budget ran out; do not read it as the model/level being unavailable.
  `accepted` only proves the request returned normally; the model may ignore the parameter or map an unknown value to
  its default effort.
- **Multi-endpoint failover**: keys within a group rotate/switch automatically. When every key in a model's group is
  tripped or missing, the slot's fallback model is used (possibly in another key group). A bad endpoint trips the
  circuit breaker and recovers after a cool-down; trips and recoveries send Telegram alerts to admins.
- **Panel**: admins send `/llm` to pick a key group and then a model to test (one minimal request per key), toggle
  endpoints, tune breaker parameters, and choose the primary/fallback for each of the 12 slots (tap **🎚️主** (primary)
  / **🛟退** (fallback) to open the picker; the picker is folded by provider IK / CPA / OP — open a provider, then pick
  a model). **🛟 一键切到回退模型** (switch all to fallback) moves every current fallback into its primary slot, and
  **✨ 恢复模型默认** (restore model defaults) restores the defaults.

---

## 🎓 Visitor guide (step by step)

> This section is for **visitors**: you do not need to know any code or touch a server — if you can send a message on
> Telegram, you can use it. The whole flow is two things: **pick a match and get its ID, then let the bot analyze it**.

### Step 0: Get access

1. You need a Telegram account and the bot the admin gave you (an `@xxx_bot` link or username).
2. Open it and tap **Start** at the bottom, or just send `/start`.
3. If you are **not authorized yet**, the bot replies:

   > ⛔ 未授权。你的 chat_id 是 `123456789`，把它加入服务器 .env 的 TELEGRAM_ALLOWED_CHAT_IDS 即可。
   >
   > (Not authorized. Your chat_id is `123456789`; add it to TELEGRAM_ALLOWED_CHAT_IDS in the server's .env.)

   Send that number (your **chat_id**) to the admin and ask them to add it to the whitelist. Once added, send `/start`
   again and you will see the command menu. You only do this once.

> Your chat with the bot is **private**: other visitors cannot see what you sent or which reports you ran, and the admin
> cannot see your chat either — they can only see the report files your runs produce on the server.

### Step 1: Open the command menu

Once authorized, there is a **≡ menu button** at the bottom left of the chat, or type `/` in the input box: a list of
every available command pops up, and you just tap one instead of typing it. Send `/help` at any time to see all the
commands you can use.

### Step 2: Pick a match and note its ID (fixture_id)

Send `/fixtures` and the bot lists matches from **3 days ago to 3 days ahead**. Each line looks like this:

```text
🔵 1234567 06-19 03:00  USA vs Australia
✅ 1234560 06-18 22:00  Mexico vs South Africa
```

- The number at the start of the line (`1234567`) is the match's **fixture_id**; every command below uses it.
- 🔵 = **upcoming match**: use `/analyze` for a pre-match projection.
- ✅ = **started or finished match**: use `/review` for a post-match review.
- All times are **Beijing time**.
- Don't want to copy the ID by hand? Every match has a button under the list (upcoming: **🎯 精算 …** (analyze);
  started: **🔬 复盘 …** (review)), and tapping it is the same as sending the command. The buttons at the top switch
  between **未来** (upcoming) and **已开赛** (started); if a time or status looks wrong, tap **🔄 刷新** (refresh) to
  re-fetch the schedule. Each page holds 20 matches; longer lists are paged.

### Step 3 (the main part): let the bot analyze the match

#### 📊 `/analyze <ID>` — pre-match projection (most used)

Runs an analysis on a match that **has not started yet** (for example `/analyze 1234567`), in **two steps**:

1. **Look at the data first**: the bot sends the match's **odds movement** and **team fundamentals** (both teams' form,
   head-to-head, upcoming schedule, standings, plus an automatically written fundamentals read). This step does **not**
   use up your daily runs.
2. **Then choose how to run it**: the last message carries two buttons —
   - **🎯 预设精算** (preset): runs the standard SOP directly.
   - **✍️ 自定义侧重** (custom focus): after you pick a reasoning effort, a focus keyboard opens where you can pick
     several of 📊 大小球 (over/under) / 🎯 波胆 (correct score) / 🔥 激进 (aggressive) / 🛡 保守 (conservative)
     (aggressive and conservative are mutually exclusive), then tap **▶️ 开始精算** (start); or tap
     **✍️ 补充文字** (add a note) and **reply with one line** of information (such as "the home team's main striker
     is confirmed out" or "focus on the late-market move"). The report gets an extra "侧重专题" (focus topic) section at
     the end. Reply `取消` (cancel) if you change your mind.

   Then pick a **reasoning effort** for the current model (`中文 / API value`). Once you tap it the AI starts reasoning,
   which takes about **1–3 minutes**, with a step-by-step progress bar shown in place. When it finishes you get a full
   report (handicap reading, money flow, market moves, hypothesis matching, market-layer readings, final conclusion
   (signal strength + data quality) and betting decision).
   Section 7 also has a "影子倾向" (shadow lean) line: the model must pick one side of the Asian handicap main line and
   give a 50–100 confidence. It is **recorded only and never affects any decision or stake**; it collects samples to
   test whether the model's confidence has predictive value (shown in Telegram as usual, removed automatically when
   published to Ghost / WeChat).

> ⚠️ **Daily limit**: a visitor can run `/analyze` at most **10 times** a day (admins are unlimited). The count resets
> the next day. Viewing the data or opening the buttons without actually running does not count.

#### 🔍 `/review <ID>` — post-match review

Reviews a match that **has finished** (for example `/review 1234560`). The bot first **does not tell the AI the score**
and has it forecast from the odds movement alone, then reveals the real score for comparison and tells you which market
signals were right and which misled. It takes about 1–3 minutes and also counts toward your daily runs.

#### 🎰 `/parlay <ID1> <ID2> <ID3>` — 3-leg parlay analysis (Beta)

Judges a parlay of **three different** upcoming matches (for example `/parlay 158726 123548 223894`, separated by
spaces, no buttons). The bot **runs a single-match projection for each of the three on the spot**, extracts each leg's
edge, then makes a deterministic parlay judgment: only when **every leg has edge > 0 and evidence of at least "medium"**
does it say "可串" (parlay OK) and give the combined EV + a suggested stake (BCG 3-leg parlays get a ×1.15 boost); if
any leg falls short it says "拆单关" (split into singles). You receive 3 single-match reports + 1 parlay conclusion.

> ⚠️ **Beta feature**: the parlay judgment is still being refined, and results are for reference only.
> **Quota**: at most **2** parlays a day; each parlay **uses 3** projection runs (sharing the daily pool of 10 with
> `/analyze`). Only 3-leg parlays are supported (a 2-leg parlay has no ×1.15 boost and is mathematically not worth it).
> The three legs must be different matches.

#### 📡 `/live <ID>` — in-play alerts (matches in progress)

Send `/live 1234567` for a match **being played** and the bot watches it, pushing goals, line changes, sharp price moves
and suspensions/reopenings to you instantly, each with a short AI read. Send `/unlive <ID>` to unsubscribe and `/lives`
to see your subscriptions. You are unsubscribed automatically when the match ends. Each person can follow at most 3
matches at a time.

### Step 4: Helper commands (always available, do not use projection runs)

| Command | Purpose |
|---------|---------|
| `/coverage <ID>` | See **how much data has been collected** for the match: how many of the 10 time nodes were captured and which are missing. Many missing nodes means it is still early before kickoff and data has not built up yet. |
| `/export <ID>` | **Export every odds snapshot of the match as a CSV** for you to download. |
| `/status` | See which leagues and bookmakers are being scraped. |
| `/help` | List every command you can use. |

### FAQ

- **"⛔ 该命令仅管理员可用" (admin only)**: you tapped an admin/operations command such as `/leagues` or `/publish`.
  Visitors cannot use these; it does not affect analysis.
- **"fixture xxx 暂无盘口数据" (no odds data yet)**: the match is too early or too obscure and no odds have been
  scraped yet. Try again later.
- **"未配置模型" (model not configured)**: the admin has not opened a model for this tier to visitors yet; contact the admin.
- **"未找到 fixture" (fixture not found)**: the ID is wrong; run `/fixtures` again and check the number at the start of the line.
- **The report is slow**: 1–3 minutes is normal for reasoning models; the progress bar keeps moving, so please wait.

> In one line: `/fixtures` to pick a match and note its ID → `/analyze <ID>`, look at the data and tap a button to run
> the projection; use `/review <ID>` for finished matches and `/live <ID>` to follow matches in progress.

---

## Server deployment

### 1. Get the code

```bash
git clone <your-repo-url>
cd odds-bot
```

### 2. Install dependencies

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
# Bot only, without the legacy main.py (avoids pandas failing to install on older Python):
# pip install -r requirements-bot.txt
```

### 3. Configure .env (important: it is not in git — create it by hand)

```bash
cat > .env <<'EOF'
APIFOOTBALL_KEY=your-api-football-key
# Optional: enable the Telegram bot for remote control
TELEGRAM_BOT_TOKEN=token-from-@BotFather
TELEGRAM_ALLOWED_CHAT_IDS=your_chat_id,visitor_chat_id
# Optional: admins (can change league/bookmaker config, publish, run operations). If empty, everyone in ALLOWED is an admin.
TELEGRAM_ADMIN_CHAT_IDS=your_chat_id
# Optional: groups/channels to broadcast to after /publish, "label|chat_id" comma-separated (starting with -100)
# TELEGRAM_BROADCAST_TARGETS=group|-1001111111,channel|-1002222222

# LLM keys are configured by key group; comma-separated, format: group|key|base_url|label
# A group may repeat several keys, which the bot rotates within the group; a key must never be in more than one group.
LLM_ROUTE_ENDPOINTS=ik_gpt|<IK_GPT_KEY>|https://api.ikuncode.cc/v1|IK-GPT,ik_grok|<IK_GROK_KEY>|https://api.ikuncode.cc/v1|IK-Grok,ik_deepseek|<IK_DEEPSEEK_KEY>|https://api.ikuncode.cc/v1|IK-DeepSeek,ik_glm|<IK_GLM_KEY>|https://api.ikuncode.cc/v1|IK-GLM,ik_gemini|<IK_GEMINI_KEY>|https://api.ikuncode.cc/v1|IK-Gemini,ik_claude|<IK_CLAUDE_KEY>|https://api.ikuncode.ai/v1|IK-Claude,cpa_gpt|<CPA_GPT_KEY>|https://cpa.example.com:8443/v1|CPA-GPT,cpa_claude|<CPA_CLAUDE_KEY>|https://cpa.example.com:8443/v1|CPA-CLAUDE,cpa_gemini|<CPA_GEMINI_KEY>|https://cpa.example.com:8443/v1|CPA-GEMINI,op_gpt|<OP_GPT_KEY>|https://openrouter.ai/api/v1|OP-GPT,op_gemini|<OP_GEMINI_KEY>|https://openrouter.ai/api/v1|OP-Gemini,op_claude|<OP_CLAUDE_KEY>|https://openrouter.ai/api/v1|OP-Claude,op_grok|<OP_GROK_KEY>|https://openrouter.ai/api/v1|OP-Grok
# Replace the CPA address with your own and use a different key for each of the three CPA groups; delete groups you do not use.
# Each of the four OpenRouter groups uses its own key (scripts/set_openrouter_keys.ps1 writes them with hidden input).
# Separate with ASCII commas; do not paste Markdown link []() syntax into .env.
# Heavy-report output budget (reasoning tokens + visible answer). Default: 32000.
LLM_MAX_TOKENS=64000
# Optional per-model overrides; models not listed keep using LLM_MAX_TOKENS.
# LLM_MODEL_MAX_TOKENS=gpt-6.1-sol:128000,gpt-6.3-astra:128000,glm-5.3-flash:131072,claude-opus-5-5:128000,claude-sonnet-5-5:128000,claude-opus-5-5-high:128000,claude-sonnet-5-5-high:128000,gemini-4-argon-high:65536,gemini-3.8-flash-high:65536
# Estimated input-token warning threshold; it only warns and logs, never truncates, compresses or blocks a request.
LLM_INPUT_WARN_TOKENS=240000
# Optional per-model warning thresholds.
# LLM_MODEL_INPUT_WARN_TOKENS=gpt-6.1-sol:700000,gpt-6.3-astra:700000,glm-5.3-flash:700000,claude-opus-5-5:700000,claude-sonnet-5-5:700000,claude-opus-5-5-high:700000,claude-sonnet-5-5-high:700000,gemini-4-argon-high:700000,gemini-3.8-flash-high:700000
# Optional: heavy/full-model concurrency per key group, and the cache warm-up stagger in seconds (0 disables).
# LLM_GROUP_MAX_CONCURRENT=cpa_gpt:3,cpa_gemini:3,cpa_claude:2
# LLM_CACHE_WARMUP_SECONDS=25
# The legacy LLM_BASE_URL/LLM_API_KEY/LLM_ENDPOINTS no longer take part in routing at all (whether or not this new variable is set);
# leaving them causes no error, but the /llm panel asks you to delete them so nobody thinks they still apply.
# Admins send /llm to test by key group, toggle endpoints and tune circuit-breaker parameters live.
# After saving, run first: ./venv/bin/python -m bot.llm_client
# The static check never prints keys; issues must be empty and every group_counts entry you need must be at least 1.
# Optional: TypeSafe/Jev is independent of LLM_ROUTE_ENDPOINTS; keep it off until evaluated and separately approved.
# TYPESAFE_API_KEY=
# TYPESAFE_BASE_URL=
# TYPESAFE_MODEL=jev-1.13.0
# TYPESAFE_HTTP_TIMEOUT_SECONDS=5
# TYPESAFE_MAX_RETRIES=2
# TYPESAFE_RETRY_BUDGET_SECONDS=12
TYPESAFE_LESSON_MODE=off
TYPESAFE_DECISION_MODE=off
# Confidence thresholds have no defaults; active without an evaluated threshold falls back to shadow at startup.
# TYPESAFE_LESSON_MIN_CONFIDENCE=
# TYPESAFE_DECISION_MIN_CONFIDENCE=
# Layered betting decision (needs TYPESAFE_DECISION_MODE=active): off / observe / active
DECISION_V2_MODE=off

# Optional: publish reports to a Ghost blog with one tap (/publish)
# GHOST_ADMIN_API_KEY=id:secret     # created under Integrations in the Ghost admin
# GHOST_ADMIN_API_URL=https://<your-ghost-blog>
# GHOST_DEFAULT_VISIBILITY=paid     # public / members / paid (paywall: the section-7 conclusion is unlocked by paying)

# Optional: /wxpublish rewrites a report as a compliant fundamentals article saved as a WeChat draft (add the server's public IP to the account's IP whitelist)
# WECHAT_APPID=
# WECHAT_APPSECRET=
# WECHAT_DEFAULT_COVER=/path/to/cover.jpg   # drafts require a cover; this is the fallback
EOF
```

TypeSafe/Jev is an optional, separate decision service and not part of LLM routing. Both modes default to off, so no
request is made and nothing is charged. Shadow only records a comparison; the existing LLM result still applies. Active
requires an evaluated confidence threshold, otherwise it falls back to shadow at startup. Jev can only pick a candidate
ID; it never produces odds, probabilities, edge or stake. Keep the API key on the server only, and do not enable active
before offline evaluation and separate approval.

The candidate table's "资格" (eligibility) column is an internal filter field: `eligible` only means the row may take
part in selection, not that it is recommended. Telegram, Ghost and WeChat output hide this column automatically; an
excluded candidate keeps a Chinese "已排除" (excluded) note after its market. The original archive keeps the full
eligibility and machine decision data, and Jev selection, stakes and parlay extraction read it unchanged; old reports
are cleaned the same way when they are re-sent or published.

`TYPESAFE_DECISION_MODE` applies to the section-8 pick after the report is generated:
- `off`: the report keeps the model's own pick.
- `shadow`: the report is unchanged; Jev picks once in the background and only a `TYPESAFE_SHADOW` log line is written
  (hash + candidate ID, no report text).
- `active`: code keeps candidates that are eligible with edge > 0 (value bets), and Jev picks among them or PASS. With
  no positive edge, if an eligible candidate has edge ≥ `EXPLORE_MIN_EDGE` (default −3%), it becomes an
  **exploration bet** (flat `EXPLORE_STAKE`, default $1, at most `EXPLORE_DAILY_MAX` a day, never in a parlay);
  otherwise PASS. Data quality below 40 always means PASS.
  If Jev fails or its confidence is below the threshold, an explicit PASS in the original report is kept; otherwise the
  highest-edge candidate is used and the report says "Jev 未参与" (Jev did not participate). Code recomputes the stake
  per SOP 7.5 (k = signal-strength base k × data-quality factor; with no "verified" hypothesis in the registry, signal
  strength is capped at "weak"). The model's original pick is renamed "模型初选" (model's initial pick) and kept, and
  section 8 gets a `decision_final` comment that `/parlay` reads (stripped from Telegram and published output).

`DECISION_V2_MODE` (default `off`, effective only with `TYPESAFE_DECISION_MODE=active`) adds the layered pricing from
`docs/投注决策分层改造计划.md`: a real reference bookmaker per line, code-built home/away team-total rows, five-state
pricing, a fundamentals model that does not read odds, price sensitivity and five-state Kelly.
- `observe`: the prompt and sections 7 and 8 are unchanged and the old policy still makes the final pick; only a
  `pricing_v2` observation record is attached to `decision_final` (no extra Jev call, no exploration quota used).
- `active`: the writer model copies the program's candidate table, and the program makes the final pick from the
  candidates that pass rule B + PASS (at most one Jev call). Exploration is recorded only, never staked. If the
  report's candidate table does not match the program's table, it is an explicit PASS (`table_mismatch`). `/status`
  shows whether it is actually in effect.
Read-only replay of old reports: `python -B -m scripts.audit_decisions baseline --root report/2026/12`.

`SHADOW_LEAN_MODE` (default `on`) requires the "影子倾向" (shadow lean) line in section 7. In active mode, code parses
it and writes it, together with the actual writer model, into the `lean` / `writer_model` keys of `decision_final`; the
line is removed before Jev and parlay extraction and takes no part in any selection or stake. With `off`, the prompt does
not ask for the line, finalization does not write `lean`, and the full-model audit does not check for a missing line.
Statistics: `python -m scripts.backtest_reports lean`.

> If you do not need the Telegram bot, set only `APIFOOTBALL_KEY`; the daemon falls back to a pure scheduler.
> `odds.db` is created automatically on first run; there is no need to create it by hand.

#### Get a Telegram token and chat_id

1. In Telegram, find **@BotFather**, send `/newbot`, name it as prompted, and you get a **token** like `123456:ABC-DEF...`.
2. Get your own **chat_id**: send any message to your new bot, then open
   `https://api.telegram.org/bot<your-token>/getUpdates` in a browser and find `"chat":{"id":number}` — that number is it.
   (Or start the daemon and message the bot; it replies with your chat_id.)

### 4. Keep it running (tmux)

```bash
tmux new -s bot
source venv/bin/activate
python -m bot.daemon
# Press Ctrl+b then d to detach; the process keeps running on the server after you close your local computer
```

To look at it again: `tmux attach -t bot`

### Alternative: systemd (start on boot, restart on crash)

```ini
# /etc/systemd/system/odds-bot.service
[Unit]
Description=Odds polling daemon
After=network.target

[Service]
WorkingDirectory=/home/ubuntu/odds-bot
ExecStart=/home/ubuntu/odds-bot/venv/bin/python -m bot.daemon
Restart=always
User=ubuntu

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now odds-bot
journalctl -u odds-bot -f      # follow the logs
```

### Restart automatically when .env changes (whitelist edits apply on save)

After editing `.env` (especially the Telegram whitelist) the bot must be restarted for the change to apply.
`scripts/setup_env_watch.sh` makes systemd watch `.env` and restart the bot whenever it is saved:

```bash
bash scripts/setup_env_watch.sh          # install and self-check
bash scripts/setup_env_watch.sh --remove # uninstall
```

How it works: a systemd `path` unit watches `.env`, and any change triggers a one-shot service that runs
`restart odds-bot`. Set it up once and it stays in effect. More backup/restore scripts are in the `deploy/` directory.

---

## Managing leagues

Only edit `DEFAULT_ENABLED_LEAGUES` / `EXTRA_LEAGUES` in `bot/config.py` (key = league_id, value = (name, season)):
`DEFAULT_ENABLED_LEAGUES` are scraped from startup; `EXTRA_LEAGUES` are added to the optional pool but off by default,
and can be switched on in the Telegram bot's `/leagues`. While running, you can also add one with `/add <keyword>` or
`/add <id> <season>`. To find a new league's ID, run `python -m scripts.probe leagues`.

## Querying data

```bash
sqlite3 odds.db "SELECT count(*) FROM odds_history;"
sqlite3 odds.db "SELECT home_team, away_team, commence_utc FROM fixtures ORDER BY commence_utc LIMIT 10;"
```

---

## License

Released under the [MIT License](https://opensource.org/license/MIT). See [`LICENSE`](LICENSE) for details.

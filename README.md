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

</div>

A fully automated polling daemon built on **API-Football**: it periodically scrapes European odds,
Asian handicap, and over/under lines for watched leagues, stores them as a time series in SQLite,
and feeds them to an analysis SOP (see `CLAUDE.md`). Optionally it runs a Telegram bot for remote
control, in-play (live) alerts, and OpenAI-compatible LLM endpoints for pre-match projection,
post-match review, and one-click publishing to a Ghost blog or WeChat Official Account drafts.

> The legacy interactive script `main.py` (based on The Odds API) is kept and does not affect the daemon.

The Chinese README ([README.zh.md](README.zh.md)) is the most detailed version, including a
step-by-step guide for visitors.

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
├── config.py            # Leagues, bookmakers, polling intervals, node definitions, model tiers, quota guards
├── api_client.py        # API-Football request layer: key rotation + 429/401 retry + quota probe
├── db.py                # SQLite: schema / bulk insert / WAL / dedup / dynamic config
├── parser.py            # JSON→rows + Kelly index (full quarter-ball Asian handicap parsing)
├── scheduler.py         # APScheduler jobs A/B/C/D/E
├── fundamentals.py      # Fundamentals: fact table, form, H2H, schedule, standings, season stats,
│                        #   injuries, lineups — all cut off at kickoff
├── market_facts.py      # Market-layer facts (favourite side, Euro/Asian gap, odds-movement shape); pure functions
├── hypotheses.py        # Hypothesis triggers that can be decided from market facts alone; pure functions
├── hypothesis_settle.py # Settles hypotheses by final score (shared by /review and /hypstats)
├── goals_model.py       # Derives λ from over/under lines → score and goal-difference distributions
├── candidates.py        # Section-8 candidate table: prices, de-vigged probabilities, five-state edge
├── focus.py             # Custom-focus modes and free-text notes
├── analyzer.py          # Loads the SOP rules and runs projection / review / fundamentals preview
├── multi_analyzer.py    # Full-model cross analysis/review, independent audit, Jev finalization
├── full_model_settings.py # Full-model role defaults and fallback/effort validation
├── full_model_ui.py     # /llm panels for the two independent full-model profiles
├── typesafe_decisions.py # TypeSafe/Jev bounded decisions: section-8 pick, parlay extraction, lesson routing
├── parlay.py            # Deterministic 3-leg parlay judge (beta)
├── llm_client.py        # LLM endpoint failover + circuit breaker + tier routing
├── report_display.py    # Hides machine-only fields in Telegram/published output
├── report_paths.py      # Report archive layout (year / month / kickoff date)
├── ghost_publish.py     # Report → Ghost blog post (with paywall)
├── wechat_publish.py    # Report → compliant fundamentals article → WeChat draft (draft only)
├── lesson_archive.py    # Post-match review → case-lesson archive (deterministic, no LLM)
├── tgbot.py             # Telegram commands & inline panels
└── daemon.py            # Entry point: init → fetch fixtures → start scheduler (+ bot)
scripts/                 # Maintenance, calibration and API/LLM probe tools; see scripts/README.md
```

### Database tables

- `fixtures`: fixture metadata (teams, kickoff, league, status)
- `odds_history`: timestamped pre-match snapshots (European + Asian handicap + over/under + Kelly),
  used to rebuild the SOP 10-node timeline
- `live_odds_history`: in-play snapshots (minute, live score, main line, suspension), separate from pre-match data
- `watched_leagues` / `watched_bookmakers`: scraping config, toggled live from the bot
- `live_subscriptions`: who subscribed to which in-play match
- `analyze_usage`: per-visitor daily `/analyze` counter (persisted across restarts)
- `llm_settings` / `llm_endpoint_state` / `llm_runtime_state`: circuit-breaker parameters,
  endpoint switches and the 12 model slots (edited live in `/llm`, no restart)
- `full_model_routes`: manual model/effort overrides for full-model analysis and review
- `full_model_rescue`: each full-model profile's shared rescue model, effort and pinned key group

### Scheduled tasks

| Task | Frequency | Action |
|------|-----------|--------|
| A | Daily 02:00 / 14:00 (Beijing time) | Fetch the full season's fixtures for watched leagues → `fixtures` (also fixes placeholder kickoff times) |
| B | Every 1 hour | Latest odds for fixtures in the next 4 days → `odds_history` (covers the −72h opening node) |
| C | Every 15 min | Only fixtures within 2h of kickoff |
| D | Every 5 min | Final 30-minute sprint before kickoff |
| E | Every 1 min | In-play alerts: bulk-fetch live matches and push goals/line moves to subscribers |

> **Quota guards**: B/C/D and E each have a remaining-quota floor (B stops first, C/D and E last).
> Below the floor the round stops early and admins get a Telegram alert.
> Watched leagues/bookmakers live in the database and are toggled from the bot; changes apply immediately.

### Telegram bot (optional)

When `TELEGRAM_BOT_TOKEN` is set, the daemon also runs a Telegram bot with inline-button controls:

| `/fixtures` · Upcoming matches | `/llm` · Endpoint pool | `/status` · Enabled leagues and bookmakers |
|:------------------------------:|:----------------------:|:------------------------------------------:|
| [<img src="docs/screenshots/telegram-fixtures.png" width="260" alt="Upcoming matches with buttons to analyze a fixture">](docs/screenshots/telegram-fixtures.png) | [<img src="docs/screenshots/telegram-llm.png" width="260" alt="LLM key groups, models and endpoint health">](docs/screenshots/telegram-llm.png) | [<img src="docs/screenshots/telegram-status.png" width="260" alt="Enabled leagues and bookmakers">](docs/screenshots/telegram-status.png) |

| Command | Purpose |
|---------|---------|
| `/fixtures` | Fixtures from 3 days ago to 3 days ahead (✅ started → `/review`, 🔵 upcoming → `/analyze`) |
| `/coverage <fixture_id>` | Data collection progress across the 10 nodes |
| `/export <fixture_id>` | Export all odds snapshots of a fixture as CSV |
| `/analyze <fixture_id>` | Preview fundamentals + odds movement, then run the SOP (preset or custom focus) |
| `/parlay <id1> <id2> <id3>` | **(Beta)** 3-leg parlay: runs three single-match projections, then a deterministic judge |
| `/review <fixture_id>` | Post-match review: result-blind forecast first, then attribution against the final score |
| `/live <fixture_id>` / `/unlive` / `/lives` | Subscribe / unsubscribe / list in-play alerts |
| `/status` | Enabled leagues and bookmakers |
| `/leagues` `/bookmakers` | League / bookmaker toggle panels **(admin)** |
| `/add` `/remove` | Add (by keyword or `id season`) / remove watched leagues **(admin)** |
| `/publish` | Publish an archived report to Ghost **(admin)** |
| `/wxpublish` | Rewrite a report as a fundamentals-only article and save it as a WeChat draft (never sent) **(admin)** |
| `/lesson` | Archive a review as a case lesson **(admin)** |
| `/llm` | Endpoint tests, failover, circuit-breaker parameters, model slots, full-model settings **(admin)** |
| `/hypstats` | Hit rates of registered hypotheses since registration, with status suggestions (read-only) **(admin)** |

**`/analyze` runs in two steps.** First it shows the odds movement and fundamentals with a short
fundamentals read from the balanced tier (no quota used). The last message offers
**🎯 Preset** (standard SOP) or **✍️ Custom focus**: pick a reasoning effort, then any of four modes
(📊 over/under, 🎯 correct score, 🔥 aggressive, 🛡 conservative) and/or a free-text note. Focus adds a
`### 9.` section to the report but never changes the direction rules; data quality below 40 still means no bet.
Section 7 also carries a **shadow lean**: the model must pick one side of the handicap main line with a
50–100 confidence. It is recorded only, never changes any decision or stake, and is stripped from Ghost
and WeChat output. Reports are archived under `report/<year>/<month>/<date>/`.

**Two-tier permissions**: the bot only answers whitelisted chat IDs.
- `TELEGRAM_ALLOWED_CHAT_IDS`: everyone who may use the bot (admins + visitors). Visitors can query and analyze.
- `TELEGRAM_ADMIN_CHAT_IDS`: admins, who can also change config and run operations. If unset, all ALLOWED users are admins.
- Visitors use your LLM/API quota (10 `/analyze` runs per day by default; parlays cost 3 runs each, max 2 a day).
- **Visitor model slots are empty by default**: visitors get an "unconfigured model" error until an admin
  picks visitor models in `/llm`.

### Model tiers, key groups and fallbacks

LLM calls are routed by **tier**, not a hard-coded model. Each tier has an admin and a visitor role,
each with a **primary + fallback** model: 12 slots, switchable live in `/llm`.

| Tier | Used for | Pool (by provider) | Admin primary (fallback) | Visitor |
|------|----------|--------------------|--------------------------|---------|
| heavy | SOP projection (`/analyze` `/review` `/parlay`), lesson routing/archiving | IK 18, CPA 11, OpenRouter 15 | `gpt-6.2-astra-cpa` (`gemini-4-carbon-op`) | empty |
| balanced | Fundamentals preview, SEO/explainer text, WeChat article, lesson distilling, parlay extraction | IK 14, CPA 7, OpenRouter 12 | `gpt-6.2-sol-cpa` (`gemini-4-hydrogen-op`) | empty |
| light | In-play read (low effort, 30 s timeout) | IK `deepseek-v4.1-flash`; CPA `gpt-5.6-luna` `gpt-6-luna`; OpenRouter `gpt-6-luna-op` `claude-haiku-5-5-op` | `gpt-6-luna` (`deepseek-v4.1-flash`) | empty |

These are the values **✨ 恢复模型默认** (restore model defaults) writes back; they were re-set on
2026-12-06 from Artificial Analysis Intelligence Index v5.0.2 scores. The full list per tier is
`LLM_MODELS` in `bot/config.py` (also shown in the `/llm` picker). Fallbacks deliberately use a
**different key group** than the primary, so they still work when the primary's group is down.
OpenRouter fallbacks need account credit; with no credit they fail with HTTP 402.

**Key groups.** A key belongs to exactly one group, and a model routes only to its own groups:
- IK (IKuncode): `ik_gpt` `ik_grok` `ik_deepseek` `ik_glm` `ik_gemini` `ik_claude`. Standard model names
  (`gpt-6.2-sol`, `claude-opus-5-5`, `gemini-4-carbon`, …) route only to IK.
- CPA: `cpa_gpt` `cpa_claude` `cpa_gemini`. GPT uses local aliases `gpt-6-astra-cpa`, `gpt-6.1-sol-cpa`,
  `gpt-6.1-terra-cpa`, `gpt-6.2-sol-cpa`, `gpt-6.2-astra-cpa` and `gpt-6.3-astra-cpa`. The `-cpa` suffix
  is stripped upstream. Both Luna models use `cpa_gpt`. Claude/Gemini on CPA use the full IDs `claude-opus-5-5-high`,
  `claude-sonnet-5-5-high`, `gemini-4-argon-high`, `gemini-3.8-flash-high` and `gemini-4-hydrogen-xhigh`.
- OpenRouter: `op_gpt` `op_gemini` `op_claude` `op_grok`, base URL `https://openrouter.ai/api/v1`,
  one key per group. Models are `<standard name>-op` aliases (18 in total, e.g. `claude-fable-5-2-op`,
  `gemini-4-neon-op` and `gpt-6.3-astra-op`). Requests use OpenRouter IDs such as `openai/gpt-6.3-astra`.
  Write the keys with `scripts/set_openrouter_keys.ps1` (hidden input, backups, atomic replace).

Both GPT-6.3 Astra aliases are heavy-tier choices. They share the `gpt-6.3-astra` token settings in `.env`.

In Telegram, IK standard names are displayed as `xxx-ikun` and the two CPA-only Luna models as
`-cpa`; stored IDs, logs, `.env` keys and upstream names are unchanged.

**Concurrency, staggering and caching.** Heavy and full-model requests are capped per key group
(`LLM_GROUP_MAX_CONCURRENT`, default `cpa_gpt` 3, `cpa_gemini` 3, `cpa_claude` 2, other groups 2 per key);
extra requests queue. Light and balanced calls are not capped. When several projections start together on a
CPA or OpenRouter primary, the first goes immediately and the rest wait `LLM_CACHE_WARMUP_SECONDS`
(default 25, 0 disables) so they can reuse the cached rules prefix; IK groups use incremental staggering.
Claude via OpenRouter gets a cache breakpoint at the end of the system rules. Reviews queue one at a time
and yield to running projections.

**Reasoning effort** buttons show `中文 / API value` and only the levels registered for the current model;
visitors see at most `none / low / medium / high`. Probe real support with
`python -m scripts.probe_llm_efforts --models <model-id>` (add `--all-endpoints` to test every key).
An accepted request does not prove the model honours the level.

**Failover and panel.** Keys inside a group rotate; a failing endpoint trips a circuit breaker, cools
down and recovers, with Telegram alerts. If a model's whole group is unavailable, the slot's fallback model
is used. In `/llm`, admins test groups, toggle endpoints, tune breaker parameters, and pick each slot's
primary/fallback; the picker is folded by provider (IK / CPA / OP). **🛟 一键切到回退模型** copies every
fallback into its primary slot, and **✨ 恢复模型默认** restores the table above.

### Full-model cross analysis and review

Admins also see **🧪 全模型交叉精算** under `/analyze` and **🧪 全模型交叉复盘** under `/review`.
Nine expert roles, a final synthesis and an independent audit each have a primary, two optional
fallbacks and their own reasoning effort. Since 2026-12-06 the defaults (shared by analysis and review)
use only CPA GPT and OpenRouter models:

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

The OpenRouter part costs an estimated $2–3 per run. Rules that always apply:
- Fallbacks must share the primary's grade (flagship or fast), and the first effective fallback must leave
  the primary's key group.
- The models that actually wrote or repaired the report are removed from the audit chain, including
  provider aliases of the same base model. With no independent auditor, the report is marked as not passing
  audit; it is never self-audited.
- Expert directions follow the evidence layers: without a verified hypothesis or an explicit fundamentals
  override, code downgrades a module's direction to neutral. Fewer than 5 successful modules → no synthesis.
- Audit issues are blocker or minor; only blockers trigger one repair round, and the repaired report must pass checks.
- A shared **rescue model** (default `gpt-6.2-sol-cpa / high`, pinned to `cpa_gpt`) is tried once after a role's
  normal chain is exhausted; it never silently rotates to another group and never loops back.
- `glm-5.3` is excluded from full-model work (exact ID only; `glm-5.3-flash` and the ordinary tiers are unaffected).

Edit the profiles in `/llm` → `🎛️ 全模型精算配置` / `🎛️ 全模型复盘配置` → role → slot → model and effort.
Only manual overrides are stored (`full_model_routes`, `full_model_rescue`); each job takes one snapshot, so
later edits affect only later jobs. **↩️ 恢复本配置默认** resets a whole profile, including its rescue model.
Full-model review first runs a result-blind forecast, then reveals the score for attribution; archives use
`_consult.md` and `_review_consult.md`. The run takes about 10–20 minutes (review 20–40).

---

## Deployment

```bash
git clone <your-repo-url>
cd odds-bot
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt        # bot only: pip install -r requirements-bot.txt
```

Configure secrets (`.env` is not in git — create it manually):

```bash
cat > .env <<'EOF'
APIFOOTBALL_KEY=your-api-football-key
# Optional: Telegram bot
TELEGRAM_BOT_TOKEN=token-from-@BotFather
TELEGRAM_ALLOWED_CHAT_IDS=your_chat_id,guest_chat_id
TELEGRAM_ADMIN_CHAT_IDS=your_chat_id
# Optional: groups/channels for broadcasting after /publish ("label|chat_id", comma-separated)
# TELEGRAM_BROADCAST_TARGETS=group|-1001111111,channel|-1002222222

# LLM keys MUST be split by key group: group|key|base_url|label (comma-separated).
# A key belongs to one group only; several keys in one group rotate. Omit groups you do not use.
LLM_ROUTE_ENDPOINTS=ik_gpt|<IK_GPT_KEY>|https://api.ikuncode.cc/v1|IK-GPT,ik_grok|<IK_GROK_KEY>|https://api.ikuncode.cc/v1|IK-Grok,ik_deepseek|<IK_DEEPSEEK_KEY>|https://api.ikuncode.cc/v1|IK-DeepSeek,ik_glm|<IK_GLM_KEY>|https://api.ikuncode.cc/v1|IK-GLM,ik_gemini|<IK_GEMINI_KEY>|https://api.ikuncode.cc/v1|IK-Gemini,ik_claude|<IK_CLAUDE_KEY>|https://api.ikuncode.ai/v1|IK-Claude,cpa_gpt|<CPA_GPT_KEY>|https://cpa.example.com:8443/v1|CPA-GPT,cpa_claude|<CPA_CLAUDE_KEY>|https://cpa.example.com:8443/v1|CPA-CLAUDE,cpa_gemini|<CPA_GEMINI_KEY>|https://cpa.example.com:8443/v1|CPA-GEMINI,op_gpt|<OP_GPT_KEY>|https://openrouter.ai/api/v1|OP-GPT,op_gemini|<OP_GEMINI_KEY>|https://openrouter.ai/api/v1|OP-Gemini,op_claude|<OP_CLAUDE_KEY>|https://openrouter.ai/api/v1|OP-Claude,op_grok|<OP_GROK_KEY>|https://openrouter.ai/api/v1|OP-Grok
# Replace the CPA address and use a different key for each CPA and OpenRouter group.
# Heavy-report output budget (reasoning + visible answer). Default: 32000.
LLM_MAX_TOKENS=64000
# Optional per-model overrides. Both GPT-6.3 Astra aliases inherit the base ID's settings.
# LLM_MODEL_MAX_TOKENS=gpt-6.2-sol:128000,gpt-6.2-astra:128000,gpt-6.3-astra:128000,claude-opus-5-5:128000,gemini-4-carbon:65536,gemini-4-neon-op:65536
# Warn-only estimated input threshold; requests are never truncated or blocked.
LLM_INPUT_WARN_TOKENS=240000
# LLM_MODEL_INPUT_WARN_TOKENS=gpt-6.2-sol:700000,gpt-6.2-astra:700000,gpt-6.3-astra:700000,claude-opus-5-5:700000,gemini-4-carbon:700000
# Optional: per-group heavy concurrency and cache warm-up stagger (0 disables).
# LLM_GROUP_MAX_CONCURRENT=cpa_gpt:3,cpa_gemini:3,cpa_claude:2
# LLM_CACHE_WARMUP_SECONDS=25
# Legacy LLM_BASE_URL/LLM_API_KEY/LLM_ENDPOINTS are ignored; /llm asks you to delete them.
# Validate without printing keys: ./venv/bin/python -m bot.llm_client
# The issues list must be empty and every group your models need must show count >= 1.

# Optional Jev integration (independent of LLM_ROUTE_ENDPOINTS). Keep off until evaluated and approved.
# TYPESAFE_API_KEY=
# TYPESAFE_BASE_URL=
# TYPESAFE_MODEL=jev-1.13.0
TYPESAFE_LESSON_MODE=off
TYPESAFE_DECISION_MODE=off
# Thresholds have no defaults; active without an evaluated threshold falls back to shadow.
# TYPESAFE_LESSON_MIN_CONFIDENCE=
# TYPESAFE_DECISION_MIN_CONFIDENCE=
# Layered betting decision (needs TYPESAFE_DECISION_MODE=active): off / observe / active
DECISION_V2_MODE=off

# Optional: publish reports to Ghost (/publish)
# GHOST_ADMIN_API_KEY=id:secret
# GHOST_ADMIN_API_URL=https://<your-ghost-blog>
# GHOST_DEFAULT_VISIBILITY=paid     # public / members / paid (section 7 behind the paywall)

# Optional: /wxpublish saves WeChat drafts (add the server's public IP to the account's IP whitelist)
# WECHAT_APPID=
# WECHAT_APPSECRET=
# WECHAT_DEFAULT_COVER=/path/to/cover.jpg
EOF
```

TypeSafe/Jev is an optional, separate decision service. Both modes default to off, so no request or
charge occurs unless enabled. Jev only picks a candidate ID (or PASS); it never supplies odds,
probabilities, edge or stake. `TYPESAFE_DECISION_MODE` applies to the section-8 pick:
- `off`: the report keeps the model's own pick.
- `shadow`: the report is unchanged; Jev picks in the background and only a `TYPESAFE_SHADOW` log line is written.
- `active`: code keeps eligible rows with edge > 0 (value bets) and Jev picks among them or PASS. With no
  positive edge, an eligible row with edge ≥ `EXPLORE_MIN_EDGE` (default −3%) becomes a flat **exploration bet**
  (`EXPLORE_STAKE`, default $1, at most `EXPLORE_DAILY_MAX` a day, never in a parlay); otherwise PASS.
  Data quality below 40 always means PASS. If Jev fails or is below the threshold, an explicit original PASS
  is kept, otherwise the highest-edge row is used and the report says Jev did not participate. Code recomputes
  the stake (signal-strength base k × data-quality factor) and writes a `decision_final` comment that
  `/parlay` reads; Telegram and published output strip it.

`SHADOW_LEAN_MODE` (default `on`) requires the shadow-lean line in section 7. In active mode it is stored in
`decision_final` as `lean` / `writer_model` and removed before Jev or parlay extraction. Analyse it with
`python -m scripts.backtest_reports lean`.

`DECISION_V2_MODE` (default `off`, effective only with `TYPESAFE_DECISION_MODE=active`) adds the layered
pricing from `docs/投注决策分层改造计划.md`: per-line reference books, code-built team totals, five-state
pricing, an odds-free fundamentals model, price sensitivity and five-state Kelly. `observe` leaves prompts and
the final pick unchanged and only stores a `pricing_v2` record in `decision_final`; `active` lets the writer copy
the program table, picks from the rule-B pool (at most one Jev call), records exploration instead of staking it,
and writes an explicit PASS when the report's table does not match. `/status` shows whether it is in effect.
Replay archived reports with `python -B -m scripts.audit_decisions baseline --root report/2026/12`.

The candidate table's eligibility column is internal; Telegram, Ghost and WeChat output hide it.

> With only `APIFOOTBALL_KEY` set, the daemon runs as a pure scheduler. `odds.db` is created on first run.

Start it with tmux, or with systemd for auto-start and restart:

```bash
tmux new -s bot
source venv/bin/activate
python -m bot.daemon
# Ctrl+b then d to detach; tmux attach -t bot to return
```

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

`.env` changes (for example the Telegram whitelist) need a restart. `bash scripts/setup_env_watch.sh`
installs a systemd path unit that restarts the bot whenever `.env` is saved (`--remove` uninstalls it).
Backup and restore scripts are in `deploy/`.

---

## Managing leagues

Edit `DEFAULT_ENABLED_LEAGUES` (scraped from startup) or `EXTRA_LEAGUES` (available but off until enabled
in `/leagues`) in `bot/config.py`; format `league_id -> (name, season)`. At runtime, use
`/add <keyword>` or `/add <id> <season>`. Run `python -m scripts.probe leagues` to look up a league ID.

## Querying data

```bash
sqlite3 odds.db "SELECT count(*) FROM odds_history;"
sqlite3 odds.db "SELECT home_team, away_team, commence_utc FROM fixtures ORDER BY commence_utc LIMIT 10;"
```

---

## License

Released under the [MIT License](https://opensource.org/license/MIT). See [`LICENSE`](LICENSE) for details.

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

LLM calls are routed by **tier**, not a hard-coded model name. Each tier has an admin and a visitor role, and each
role has a **primary + fallback** model — 12 slots in total, switchable at any time in the `/llm` panel without a restart.

| Tier | Used for |
|------|----------|
| heavy | Main SOP projection (`/analyze` `/review` `/parlay`), lesson routing and archiving |
| balanced | Fundamentals preview, explainer sections, WeChat articles, lesson distilling, parlay extraction |
| light | In-play reads (low effort, 30 s timeout) |

- **Models**: the models available to each tier and the defaults are in `LLM_MODELS` in `bot/config.py` and in the
  `/llm` picker; **✨ 恢复模型默认** (restore model defaults) writes the defaults back. Visitor slots are empty by
  default, so visitors cannot run anything until an admin picks their models.
- **Key groups**: keys go in `LLM_ROUTE_ENDPOINTS` as `group|key|base_url|label`, grouped by provider and model family
  (IK `ik_*`, CPA `cpa_*`, OpenRouter `op_*`). A key belongs to exactly one group, and several keys in one group rotate.
  A model only routes to its own group; CPA and OpenRouter models use local aliases ending in `-cpa` / `-op`, which are
  swapped for the real upstream ID on request. A missing group is marked ❌ in `/llm`.
  `scripts/set_openrouter_keys.ps1` writes the OpenRouter keys with hidden input.
- **Fallback and failover**: each fallback defaults to a different key group from its primary, so it still works when
  the primary's whole group is down. Keys inside a group rotate; a failing endpoint trips a circuit breaker and recovers
  after a cool-down, with Telegram alerts to admins.
- **Reasoning effort**: buttons only show the levels registered for the current model (visitors at most `high`).
  `python -m scripts.probe_llm_efforts --models <model-id>` sends a minimal real request for each level; an accepted
  request does not prove the model honours the level.
- **Load control**: heavy and full-model requests are capped per key group (`LLM_GROUP_MAX_CONCURRENT`). When several
  projections start together, the later ones wait `LLM_CACHE_WARMUP_SECONDS` so they reuse the cached rule prefix.
  Reviews run one at a time.
- **Adding a model**: register it and its tiers in `LLM_MODELS`, add provider aliases to `LLM_MODEL_GROUP_OVERRIDES`,
  set its budgets in `.env` (`LLM_MODEL_MAX_TOKENS`, `LLM_MODEL_INPUT_WARN_TOKENS`), then restart.

**Full-model cross analysis and review** (admin): under `/analyze` and `/review`, admins can choose
**🧪 全模型交叉精算** / **🧪 全模型交叉复盘**. Nine expert roles each analyse one part, one model merges them, and a
different model audits the result; blocker issues trigger one repair round. Without a verified hypothesis or an explicit
fundamentals override, code downgrades expert directions to neutral, and a report is never audited by the model that
wrote it. A review first forecasts blind, then reveals the score for attribution. Each role has a primary, two fallbacks
and its own effort, edited in `/llm` → **🎛️ 全模型精算配置** / **🎛️ 全模型复盘配置**; a shared rescue model is tried
once when a role's chain is exhausted. A run takes about 10–20 minutes (review 20–40), archived with the suffix
`_consult.md` / `_review_consult.md`.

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

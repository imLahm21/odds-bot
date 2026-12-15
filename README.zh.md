<div align="center">

# odds-bot

**足球赔率轮询抓取与精算后台**

[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![SQLite](https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![API-Football](https://img.shields.io/badge/API--Football-v3-00A859)](https://www.api-football.com/)
[![Telegram](https://img.shields.io/badge/Telegram-Bot-26A5E4?logo=telegram&logoColor=white)](https://core.telegram.org/bots)
[![LLM](https://img.shields.io/badge/LLM-OpenAI--compatible-412991)](https://platform.openai.com/docs/api-reference)
[![License](https://img.shields.io/badge/License-MIT-yellow)](https://opensource.org/license/MIT)

[English](README.md) | [中文](README.zh.md)

<br>

<a href="docs/screenshots/telegram-fixtures.png"><img src="docs/screenshots/telegram-fixtures.png" width="320" alt="Telegram /fixtures：未来赛程列表与一键精算按钮"></a>

<sub><code>/fixtures</code> · 未来赛程：列出近期比赛，点下方按钮即可直接精算或复盘</sub>

</div>

基于 **API-Football** 的全自动轮询守护进程。定时抓取关注联赛的欧赔/亚盘/大小球盘口，
按时间序列存入 SQLite，供精算 SOP（见 `CLAUDE.md`）分析使用。可选挂接 Telegram bot 远程操控、
走地（滚球）实时播报，以及 OpenAI 兼容的 LLM 端点做赛前精算 / 赛后复盘 / 一键发布到博客。

> 旧的交互式查询脚本 `main.py`（基于 The Odds API）仍保留，与新守护进程互不影响。

## 功能介绍

- **📈 赔率自动抓取**：五档定时任务从开球前 4 天一直抓到临场，覆盖欧赔、亚盘、大小球、双进、
  主/客队大小球和凯利指数，按 10 个时间节点存成时间序列。
- **📋 基本面采集**：近况、交锋、赛程、积分榜、赛季统计、伤停、首发，全部截至开球前，关键数字由代码算成事实表。
- **📊 赛前精算 `/analyze`**：LLM 按 SOP 规则库输出 8 节报告；候选玩法的取价、去抽水概率、五态 edge 和注额都由代码计算。
- **🔍 赛后复盘 `/review`**：先不告诉模型比分做一次盲推，再揭晓比分做归因，假设按比分自动结算。
- **🧪 全模型交叉精算 / 复盘**（管理员）：9 个专家职责 + 合并 + 独立审计，每个职责可单独配模型、回退和推理强度。
- **🎰 3串1 串关**（Beta）与 **📡 走地实时播报**：进球、盘口线变动、封盘即时推送。
- **🤖 多 LLM 路由**：重 / 平衡 / 轻三档模型，按密钥授权组隔离，自动故障转移与熔断，在 `/llm` 面板免重启切换。
- **📝 一键发布**：报告发到 Ghost 博客（可设付费墙），或改写成纯基本面文章存为微信公众号草稿。
- **🔐 两级权限**：管理员可改配置和运维；访客只能查询和分析，按天限次。

> 只想用 bot？看 [🎓 访客使用教程](#-访客使用教程保姆级)。想自己部署？看 [服务器部署](#服务器部署)。

---

## ⚠️ 重要声明

使用本项目前请务必阅读：

- **📚 仅供学习研究**：本项目仅用于技术学习与研究，不构成任何博彩建议、投资指导或下注推荐。
- **⚖️ 合规使用**：请在符合你所在国家/地区法律法规的前提下使用，严禁用于任何非法用途。
- **🧾 免责声明**：因使用本项目导致的任何资金损失、账号封禁、服务中断、数据丢失或其它直接/间接损害，作者概不负责。
- **🔑 第三方服务**：你需自行申请并遵守所配置的第三方 API（API-Football、LLM 平台、Telegram、Ghost 等）的服务条款，所有密钥由你自行管理。

---

## 架构

```
bot/
├── config.py        # 联赛清单(league_id+season)、关注庄家、轮询间隔、节点定义、
│                    #   三档模型/额度护栏——增删联赛与调参数改这里
├── api_client.py    # API-Football 请求层：key 轮换 + 429/401 重试 + 额度探测
├── db.py            # SQLite：建表 / 批量插入 / WAL / 去重 / 动态配置
├── parser.py        # JSON→行解析 + 凯利计算（亚盘文本解析含完整 1/4 盘）
├── scheduler.py     # apscheduler 五档定时任务 A/B/C/D/E
├── fundamentals.py  # 基本面采集：事实表 + 近况/交锋/赛程/积分榜（主客场分项）/赛季统计/伤停/首发，全部截至开球前 → 文本喂 /analyze
├── market_facts.py  # 市场层事实：热门方、欧亚差、水位走势形状等机械定义（纯函数）
├── hypotheses.py    # 假设触发判定：只覆盖能用盘口事实机判的假设（纯函数）
├── hypothesis_settle.py # 假设按比分结算，复盘与 /hypstats 共用
├── goals_model.py   # 从大小球盘口反推 λ，给出比分与净胜球分布
├── candidates.py    # 第 8 节候选表：取价、去抽水、五态 edge 全部由代码计算
├── focus.py         # 自定义侧重：按钮模式与补充文字的编码、解析
├── analyzer.py      # 读全量 SOP 规则 + 调 LLM 跑精算/复盘/基本面预分析
├── multi_analyzer.py # 全模型交叉精算/复盘、独立审计与 Jev 定稿
├── full_model_settings.py # 模型分工默认值及回退/强度校验
├── full_model_ui.py # /llm 两套独立的全模型配置面板
├── typesafe_decisions.py # TypeSafe/Jev 有界决策：第 8 节定稿 / 串关抽取 / 教训路由
├── parlay.py        # 3串1 串关确定性裁判（Beta）
├── llm_client.py    # 多 LLM 端点故障转移 + 熔断器 + 三档模型路由
├── report_display.py # 展示层：TG 与发布时隐藏机器字段，归档保留原文
├── report_paths.py  # 报告归档目录（年 / 月 / 开球日期）
├── ghost_publish.py # 精算报告 → Ghost 博客发布（含付费墙）
├── wechat_publish.py # 精算报告 → 合规基本面文章 → 微信公众号草稿（只存草稿）
├── lesson_archive.py# 赛后复盘 → 实战教训归档（确定性落盘，不碰 LLM）
├── tgbot.py         # Telegram bot 命令与内联面板
└── daemon.py        # 入口：初始化→拉赛程→启动调度器(+bot)
scripts/             # 本地维护、校准和 API/LLM 探针工具；清单见 scripts/README.md
```
### 数据库表

- `fixtures`：赛程基本面（对阵、开球时间、联赛、状态）
- `odds_history`：带时间戳的赛前盘口快照（欧赔 + 亚盘 + 大小球 + 凯利），是重建 SOP 10 节点的核心
- `live_odds_history`：走地（滚球）快照（分钟数 + 实时比分 + 主盘口线 + 封盘状态），独立于赛前表
- `watched_leagues` / `watched_bookmakers`：动态抓取配置，由 TG bot 实时开关
- `live_subscriptions`：谁订阅了哪场比赛的走地实时播报
- `analyze_usage`：访客每日 `/analyze` 用量计数（持久化，防重启清零）
- `llm_settings` / `llm_endpoint_state` / `llm_runtime_state`：LLM 熔断参数、端点开关、三档模型选定（`/llm` 面板实时改，免重启）
- `full_model_routes`：全模型精算/复盘的模型和强度手动覆盖，与普通三档设置独立
- `full_model_rescue`：精算/复盘各自的公共兜底模型、强度和固定授权组

### 五档定时任务

| 任务 | 频率 | 动作 |
|------|------|------|
| A | 每日 02:00 / 14:00（北京时间） | 拉关注联赛完整赛季赛程 → `fixtures`（可纠正移出短期窗口的占位时间） |
| B | 每 1 小时 | 抓未来 4 天比赛最新赔率 → `odds_history`（覆盖 -72h 初盘①）|
| C | 每 15 分钟 | 仅抓开球前 2h 内的比赛（临场高频）|
| D | 每 5 分钟 | 开球前 30min 冲刺窗口，采封盘前知情资金异动 |
| E | 每 1 分钟 | 走地实时播报：Bulk 抓进行中比赛，按订阅推送进球/盘口异动 |

> **额度护栏**：赛前 B/C/D 与走地 E 各有分级 floor（B 最先停、临场 C/D 与走地 E 最后停），
> 当日剩余额度低于阈值时本轮提前中止并 TG 告警管理员，优先保住临场/走地高频抓取。
>
> 关注的联赛/庄家存在数据库的 `watched_leagues` / `watched_bookmakers` 表，
> 由 Telegram bot 实时开关，调度器每次抓取时读取——点完即时生效，无需重启。

### Telegram bot（可选）

配置了 `TELEGRAM_BOT_TOKEN` 时，守护进程会同时跑一个 TG bot，用内联按钮实时操控：

| `/llm` · 端点池 | `/status` · 已启用的联赛和庄家 |
|:---------------:|:----------------------------:|
| [<img src="docs/screenshots/telegram-llm.png" width="260" alt="LLM 密钥授权组、模型与端点状态">](docs/screenshots/telegram-llm.png) | [<img src="docs/screenshots/telegram-status.png" width="260" alt="当前启用的联赛和庄家">](docs/screenshots/telegram-status.png) |

| 命令 | 作用 |
|------|------|
| `/fixtures` | 过去 3 天 ~ 未来 3 天赛程（✅已开赛可 `/review` / 🔵未来可 `/analyze`）|
| `/coverage <fixture_id>` | 看某场数据采集进度：10 节点抓了几个、缺哪些、各节点快照×庄家数、距开球时长 |
| `/export <fixture_id>` | 导出某场全部盘口快照为 CSV 文件 |
| `/analyze <fixture_id>` | 先看基本面+盘口走势，再点按钮选**预设**或**自定义侧重** + 推理档位跑 SOP 预测 |
| `/parlay <id1> <id2> <id3>` | **（Beta）** 3串1 串关分析：现场跑 3 场单场精算 → 确定性裁判（每腿 edge>0 且证据≥中才可串）|
| `/review <fixture_id>` | 对**已结束**的比赛做盘口复盘：实时拉最终比分 + 全程盘口走势 → LLM 事后归因 |
| `/live <fixture_id>` | 订阅某场走地实时播报（进球/盘口异动即时推送）|
| `/unlive <fixture_id>` | 退订某场走地播报 |
| `/lives` | 查看我当前订阅的走地比赛 |
| `/status` | 当前启用了哪些联赛/庄家 |
| `/leagues` | 联赛开关面板（点按钮 ✅启用/⬜停用）**（管理员）** |
| `/bookmakers` | 庄家开关面板 **（管理员）** |
| `/add <关键词>｜<id> <season>` | 按关键词搜索或按 league_id 新增关注联赛 **（管理员）** |
| `/remove <id>` | 删除关注联赛 **（管理员）** |
| `/publish` | 把历史归档报告发布到 Ghost 博客 **（管理员）** |
| `/wxpublish` | 把报告改写成纯基本面的合规文章，存为微信公众号草稿（只存草稿，不群发）**（管理员）** |
| `/lesson` | 把历史复盘归档为实战教训 **（管理员）** |
| `/llm` | LLM 端点测试 / 故障转移 / 熔断参数 / 三档模型及全模型精算、复盘设置 **（管理员）** |
| `/hypstats` | 补取比分并统计假设登记后的样本命中率、给出状态建议（不写登记表）**（管理员）** |

> **`/analyze` 两步式**：第一步读库展示盘口走势预览 + 拉基本面（用轻量模型先出一份基本面研判，不耗重档）；
> 末条消息带两个内联按钮——【🎯 预设精算】直接按标准 SOP 跑；【✍️ 自定义侧重】
> 先选一档**推理强度**，再在侧重键盘上多选模式或补充一句文字（伤停消息、想深挖的节点、情景假设），
> 侧重任务放在输入末尾，报告在第 8 节后新增 `### 9. 侧重专题`；预设精算的提示词与决策不受影响。
> 然后跑重档模型（流式，实时播报进度）并归档到 `report/<年>/<月>/<日期>/`。
> **四种侧重模式**（由代码执行，均不改方向判定规则，数据质量 <40 仍一律空仓）：
> 📊 大小球——注入总进球分布，定稿优先在大小球候选里选；🎯 波胆——注入比分概率表与公平赔率（无报价，不进候选、不算 edge）；
> 🔥 激进——价值注凯利分数 ×`FOCUS_AGGRESSIVE_K_MULT`（默认 2，上限 1/2）；
> 🛡 保守——价值注凯利分数 ×`FOCUS_CONSERVATIVE_K_MULT`（默认 0.5），且不下探索注。
> **`/review`** 与 `/analyze` 完全独立：先不告诉 AI 比分、只给盘口走势正向推一遍，再揭晓真实比分做对照，
> 报告归档为 `report/<年>/<月>/<日期>/<主队>_vs_<客队>_review.md`。

**安全与两级权限**：bot 只响应 `.env` 白名单里的 chat_id，其他人发消息会被告知
自己的 chat_id 但无法操控。未配置白名单时拒绝所有人。

- `TELEGRAM_ALLOWED_CHAT_IDS` — 能用 bot 的全体（管理员 + 访客）。**访客**只能
  查询与分析：`/fixtures` `/coverage` `/export` `/analyze` `/review` `/live` `/unlive` `/lives` `/status`。
- `TELEGRAM_ADMIN_CHAT_IDS` — **管理员**，在访客权限之上额外可改配置与运维：
  `/leagues` `/bookmakers` `/add` `/remove` `/publish` `/wxpublish` `/lesson` `/llm` `/hypstats`（及对应的开关按钮）。
- 向后兼容：不配 `TELEGRAM_ADMIN_CHAT_IDS` 时，`ALLOWED` 全员视为管理员（旧行为）。
- 给别人开放用：把对方 chat_id 加进 `TELEGRAM_ALLOWED_CHAT_IDS`（**不要**加进 ADMIN），
  他即成访客——能选比赛跑 `/analyze`、`/review`、订阅走地，但碰不到你的联赛/庄家配置。
  注意：访客跑精算会消耗你的 LLM/API 额度；各人与 bot 的私聊互相独立、互不可见。
- 访客的三档模型默认**留空**：要让访客能跑 `/analyze`、`/review` 和走地研判，先在 `/llm`
  给对应的访客槽选模型（见下节）。

### 三档模型、密钥授权组与回退

LLM 精算按**档位**（而非写死模型名）路由，每档分管理员/访客两个角色，每个角色各有
**主模型 + 回退模型**，共 12 个槽位，运行时可在 `/llm` 面板随时切换、免重启：

| 档位 | 用途 | 可选池（按供应商） | 管理员主模型（回退） | 访客 |
|------|------|------------------|--------------------|------|
| 重档 heavy | 主 SOP 精算（`/analyze` `/review` `/parlay`）、教训路由与归档 | IK 18 个、CPA 11 个、OpenRouter 15 个 | `gpt-6.2-astra-cpa`（`gemini-4-carbon-op`） | 留空 |
| 平衡 balanced | 基本面预分析、SEO/科普段、公众号文章、教训提炼、串关抽取 | IK 14 个、CPA 7 个、OpenRouter 12 个 | `gpt-6.2-sol-cpa`（`gemini-4-hydrogen-op`） | 留空 |
| 轻档 light | 走地实时研判（low 强度、30 秒超时） | IK `deepseek-v4.1-flash`；CPA `gpt-5.6-luna` `gpt-6-luna`；OpenRouter `gpt-6-luna-op` `claude-haiku-5-5-op` | `gpt-6-luna`（`deepseek-v4.1-flash`） | 留空 |

各档完整模型列表以 `bot/config.py` 的 `LLM_MODELS` 与 `/llm` 选择器为准。

表中是「✨ 恢复模型默认」写回的值（2026-12-06 按 Artificial Analysis 智能指数 v5.0.2 重定）。
访客三档主模型与回退默认**留空**＝不开放：访客调用直接报「未配置模型」，管理员在 `/llm`
面板给访客槽选了模型才开放；访客主模型菜单里的「🚫 访客留空」可再次关闭。

**按用途分池**：`/llm` 面板的模型选择器只列目标档允许的模型。为保留现有 balanced
默认/回退，`gpt-5.6-terra`、`deepseek-v4.1-flash` 与 `glm-5.3-flash` 同时开放给 heavy 和 balanced；light
除 `deepseek-v4.1-flash`（走地回退，三档都开放）外严格隔离，不会把重档推理模型塞进走地 1min 循环。
在 `bot/config.py` 的 `LLM_MODELS` 登记新模型及档位，供应商别名还需在 `LLM_MODEL_GROUP_OVERRIDES` 登记授权组。
在部署 `.env` 的 `LLM_MODEL_MAX_TOKENS` 和 `LLM_MODEL_INPUT_WARN_TOKENS` 中可用基础模型 ID 为多个别名统一配置。
代码更新后重启进程加载模型清单，之后可在面板内免重启切换模型。
输出预算是 reasoning token 与正文的合计上限，输入预警线只做提醒；显式传入的任务输出预算优先。

**密钥按授权组隔离**：不同模型家族（GPT/Grok/DeepSeek/GLM/Gemini/Claude）通常需要不同的密钥——
一条只授权 GPT 的密钥请求 Grok 必然 403。每个模型按名字前缀自动归到对应授权组
（`ik_gpt`/`ik_grok`/`ik_deepseek`/`ik_glm`/`ik_gemini`/`ik_claude`），已列出的 CPA 模型还可走
`cpa_gpt`/`cpa_claude`/`cpa_gemini`。一条密钥只属于一个组，CPA 三组也须分别使用不同的 Key。
组内可配多条密钥轮转。缺组时该组模型在 `/llm` 面板标 ❌，可用回退模型顶上。

**CPA 接入**：供应商按模型名分离，一个模型名只属于一个授权组。两款 Luna 统一走 `cpa_gpt`，
旧 `openai_gpt` 组已移除。GPT 的标准名（`gpt-6-astra`、`gpt-6.1-sol` 等）只走 IK；CPA 的 GPT
用本地别名 `gpt-6-astra-cpa`、`gpt-6.1-sol-cpa`、`gpt-6.1-terra-cpa`、`gpt-6.2-sol-cpa`
（heavy / balanced）、`gpt-6.2-astra-cpa` 和 `gpt-6.3-astra-cpa`（均仅 heavy），只走 `cpa_gpt`，请求时自动换回
上游真实模型名（去掉 `-cpa`）；别名未单列 token 预算时沿用上游同名模型的配置。
IK 也提供 GPT-6.2：标准名 `gpt-6.2-sol`（heavy / balanced）、`gpt-6.2-astra`（仅 heavy）只走 `ik_gpt`，
强度与 CPA 别名相同（low~max），面板显示为 `-ikun`；两边共用 `.env` 里 `gpt-6.2-*` 的预算。
Claude / Gemini 按真实模型 ID 分开：标准名只走 IK（IK 的 Gemini 4 有 `gemini-4-argon`、
`gemini-4-carbon`、`gemini-4-hydrogen`）；以下五个变体仅走 CPA。

| CPA 专用模型 ID | 密钥组 | 可选档位 | 输出预算示例 | 输入预警线示例 |
|---|---|---|---:|---:|
| `claude-opus-5-5-high` | `cpa_claude` | heavy | 128000 | 700000 |
| `claude-sonnet-5-5-high` | `cpa_claude` | heavy / balanced | 128000 | 700000 |
| `gemini-4-argon-high` | `cpa_gemini` | heavy / balanced | 65536 | 700000 |
| `gemini-3.8-flash-high` | `cpa_gemini` | heavy / balanced | 65536 | 700000 |
| `gemini-4-hydrogen-xhigh` | `cpa_gemini` | heavy / balanced | 65536 | 700000 |

选中哪个 ID，请求就原样发送该 ID，不剥离或自动追加后缀。推理强度仍独立传入 `reasoning_effort`；
新变体暂沿用基础模型的本地强度选项，CPA 实际是否接受并落实各档需独立探针验证。
预算数值是配置示例，不代表已验证的上游模型上限。新增选项追加到菜单末尾，保留原编号及已有槽位选择。
仅启用 CPA 时，请在 `/llm` 手动把需要的 Claude / Gemini 主模型和回退模型改选为对应 `-high` 项；
密钥组测试菜单也会分别列出 IK 标准名和 CPA 变体。
`xhgj-v1-flash` / `xhgj-v1-pro` 不登记。管理员的轻档默认使用 `gpt-6-luna`。
部署后首次启动仅把轻档主/回退槽位中保存的 `gpt-5.6-luna` 一次性迁移为 `gpt-6-luna`，
保留其他模型选择及空回退；之后再手动选择模型，重启不会重复覆盖。

**OpenRouter 接入**：四个组 `op_gpt`/`op_gemini`/`op_claude`/`op_grok`，Base URL 填
`https://openrouter.ai/api/v1`。四组各用一条独立 Key（同一 Key 不能跨组；可在 OpenRouter 后台给每条 Key
单独设额度上限）。Key 用本地 PowerShell 脚本写入本地与服务器 `.env`（隐藏输入、自动备份、原子替换）：
`powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\set_openrouter_keys.ps1 -SshTarget ubuntu@<服务器IP> -SshPort <端口>`（仓库在 Google Drive 盘上时 RemoteSigned 会拒绝直接运行，`-ExecutionPolicy Bypass` 只对这一次进程生效、不改系统设置）。模型用本地别名「标准名 + `-op`」（如 `gpt-6.1-sol-op`、`claude-opus-5-5-op`），
只走对应 `op_*` 组，请求时换成 OpenRouter 的 ID（如 `openai/gpt-6.1-sol`、`anthropic/claude-opus-5.5`）。
别名未单列 token 预算/预警线时，沿用标准名（去掉 `-op`）的配置；全模型防自审也把它与 IK/CPA 同款视为同一模型。
强度选项取自 OpenRouter 模型元数据 `reasoning.supported_efforts`。共 18 个，涵盖
GPT-6 Astra / 6.1 Sol / 6.1 Terra / 6 Sol / 6 Luna / 6.3 Astra，Gemini 4 Carbon / Argon / Hydrogen / Neon、3.8 Flash，
Claude Fable 5.2 / Opus 5.5 / Sonnet 5.5 / Haiku 5.5，Grok 4.7 / 4.6 / 4.5。档位沿用标准名；
Fable 5.2 仅重档，Haiku 5.5 与 GPT-6 Luna 仅轻档。Gemini 4 Neon（`gemini-4-neon-op`，2026-11-22 追加）
只有 OpenRouter 提供，开放重档和平衡档，强度 low~xhigh。

`gpt-6.3-astra-op` 仅开放重档，发送 `openai/gpt-6.3-astra`。它与 CPA 别名共用 `.env` 中 `gpt-6.3-astra` 的 token 预算和预警线。

**面板显示名**：TG 的 `/llm` 面板、全模型配置和密钥组测试里，IK 标准名显示为 `xxx-ikun`
（如 `gemini-3.8-flash-ikun`），CPA 独有的两款 Luna 显示为 `gpt-6-luna-cpa` / `gpt-5.6-luna-cpa`。
这只是显示：数据库里保存的选择、日志、`.env` 键名和发给上游的模型名都仍是原 ID。

**Claude 接入**：`ik_claude` 使用 IK 的 OpenAI 兼容接口 `/v1/chat/completions`，
复用现有阻塞/流式客户端。Base URL 填 `https://api.ikuncode.ai/v1`，不要填完整 `/messages`
地址。Opus 5.5 开放重档，Sonnet 5.5 开放重档和平衡档。
管理员提供五档，访客仍只提供 low/medium/high。全模型精算、复盘采用下述独立配置。

**回退模型**默认刻意选与主模型**不同密钥组**的同档模型（如重档管理员主 `gpt-6.2-astra-cpa`
走 `cpa_gpt`、回退 `gemini-4-carbon-op` 走 `op_gemini`），这样主组整组挂掉（限流/密钥失效/熔断）
时才有逃生价值。轻档管理员回退 `deepseek-v4.1-flash` 走 `ik_deepseek`。
OP 回退依赖 OpenRouter 账户余额，余额不足时回退会报 402。

**并发、错峰与输入缓存**：重档与全模型请求按授权组限并发（`LLM_GROUP_MAX_CONCURRENT`，默认
`cpa_gpt` 3、`cpa_gemini` 3、`cpa_claude` 2，其他组按每条 key 2 路），超出的排队，不直接撞上游限流；
轻档与平衡档不占名额。连点多场精算时，若重档主模型在 CPA / OpenRouter 组，第一场立即发，其余等第一场发出
`LLM_CACHE_WARMUP_SECONDS`（默认 25 秒，设 0 关闭）后再发，以吃到第一场写入的规则库前缀缓存；IK 组按递增错峰。
经 OpenRouter 调 Claude 时在规则库 system 末尾打缓存断点，5 分钟内再次使用按 0.1 倍输入价读缓存
（首次写入为 1.25 倍）。`/review` 复盘单线排队（每人最多排 20 个），有精算在跑时先让路。

**全模型交叉精算**：管理员在 `/analyze` 中可选择 `🧪 全模型交叉精算`，再选择标准精算或
自定义侧重。共 9 个专家职责、最终合并、最终审计；不是强制调用所有已注册型号。
默认由 `gpt-6.2-astra-cpa` 合并、`claude-fable-5-2-op` 独立审计。默认只用 CPA 的 GPT 与 OpenRouter
（2026-12-06 按 Artificial Analysis 指数 v5.0.2 重定，精算与复盘共用）：读整份 CSV 的职责优先 CPA，
基本面主分析 Opus、复核 Carbon，盘口主分析 GPT-6.2 Sol、反方 Neon，风险复核 Astra，
跨市场 Hydrogen，教训匹配 Sonnet，数据审计与数字整理用快速档 Terra。OP 部分每次约 $2~3（估算）。
每个职责可设置主模型、
两个可选回退及各自推理强度，同级和第一有效回退跨授权组的校验仍保留。
逐模型输出预算仍由 `.env` 读取。专家模块、合并、审计与修复都按模型逐个流式调用；
合并正文不实时展示给用户，某个模型中途出错（含已产出部分正文）就换下一个候选重写，
单个职责的模型链总时限 `FULL_CONSULT_ROLE_DEADLINE`（默认 900 秒）。整次耗时约 10~20 分钟。
专家模块按证据四层给方向：无「已验证」假设或基本面明文覆盖时，代码把模块方向降级为 neutral，
引文不在输入原文里的标为未核实；成功模块少于 `FULL_CONSULT_MIN_OK_MODULES`（默认 5）时不进入合并。
审计问题分 blocker / minor，只有 blocker 触发一轮修复；修复稿须通过验收（长度、确定性问题不增加、
第 8 节候选表可解析）才替换原稿，审计未通过时先单独发一条提示。
实际合并/修复模型从后续审计链中排除，CPA `-high` 与 IK 对应标准名按同一基础模型处理。
没有独立审计模型时明确标记审计未通过，绝不退回自审。
归档继续使用 `_consult.md` 后缀；末尾「全模型执行记录」显示实际模型、强度及故障转移。

**全模型交叉复盘**：管理员在 `/review` 中可选择 `🧪 全模型交叉复盘`，并选择标准或
自定义侧重。第一阶段由全模型在看不到比分和基本面的前提下盲推；盲推完成后才揭晓赛果、
拉取基本面，由全部模型分模块归因，最后仍由合并模型链合并、审计模型链审计。合并档使用
`_review_consult.md` 后缀，不覆盖旧版 `_review.md`。复盘第 4、5 节的假设结论由代码按比分结算后注入
（「假设结算」表，单模型复盘同样适用）；复盘第一阶段盲推不占当日探索注额度。两步合计约 20~40 分钟。

**手动调整与持久化**：`/llm` → `🎛️ 全模型精算配置` / `🎛️ 全模型复盘配置` → 职责 → 模型及强度。
选择强度后才一并保存；「模型默认」表示不发送参数，与 `none` 不同。只显示本地模型表允许的值，
并不等于上游已经实测支持，尤其 CPA 的独立强度参数应另做密钥组探针验证。
两套配置独立存入 `odds.db.full_model_routes`，不修改普通重/平衡/轻档；默认值在代码中，
仅存手动覆盖，重启保留。支持确认后恢复单个职责或整套配置默认；切换主模型等级前应清空不兼容回退。
一次任务使用一份快照，复盘两阶段共用同一份复盘配置，中途修改只影响下一次任务。
精算及复盘第一阶段盲推，在审计修复后共用普通精算的 Jev 有界定稿逻辑，遵守现有开关和置信度阈值；
第二阶段不重新选择或改写盲推。保留旧按钮回调及归档后缀，不改写历史文件。

**公共兜底**：每套配置另有一个共享兜底，默认 `gpt-6.2-sol-cpa / high`，明确限定 `cpa_gpt`。
进入 `/llm` → 全模型精算/复盘配置 → `🛟 公共兜底模型 / 授权组 / 强度`，可调整三项、关闭或恢复默认；
保存在 `full_model_rescue`，重启保留。恢复整套配置会同时恢复公共兜底，恢复单职责不影响公共兜底。
职责常规链（主模型及已配置的两级回退）耗尽后才追加一轮兜底，覆盖专家、合并、修复和审计。
固定 CPA 组不可用时不会静默轮转到 IK；一轮模型调用内部仍沿用既有端点重试机制。
允许按独立的授权组/强度再试常规链里出现过的型号，但不会循环重跑常规链。
原提示词、输入和常规链的同级/跨组校验不变；审计兜底仍排除合并/修复模型及其同基础模型别名。
合并的公共兜底排在常规链之后，同样按逐个候选执行；Jev 仍使用自己的回退规则。
进度会区分「主模型成功 / 回退成功 / 公共兜底成功 / 常规链与公共兜底均失败」；失败展示最后尝试模型。
兜底不能保证消除上游限流、超时或内容拒绝，静态设置与离线测试不代表真实接口已成功。

**全模型专用排除**：因本工作流出现内容拒绝，标准 `glm-5.3` 不再进入全模型精算/复盘的默认、
职责选择器、公共兜底选择器或执行链；旧按钮也不能重新选入。仅按完整模型 ID 排除，
`glm-5.3-flash` 仍保留，普通三档模型注册和配置不变（2026-12-06 起的全模型默认已不含任何 IK 模型）。
旧存档中的禁用回退会清空；禁用主模型优先由原可用回退晋升，没有时使用该职责的新默认主模型。
若晋升使第一有效回退与主模型同组，则清理冲突回退。其他有效手动选择和空槽尽量保留，
原始数据库行与历史报告不覆盖；旧的禁用兜底会改读安全默认值。

- **推理强度**：按钮采用“中文 / API 原值”，并按当前模型的独立能力表过滤；访客只可见
  `关闭 / none`、`低 / low`、`普通 / medium`、`高 / high` 中该模型实际登记的档位。
  管理员档位如下：

  | 模型 | 可选档位 |
  |------|----------|
  | `gpt-6-astra` | `low` `medium` `high` `xhigh` `max` `ultra`（`ultra` 为当前 IK 网关实测扩展） |
  | `gpt-5.6-sol` | `none` `low` `medium` `high` `xhigh` `max` `ultra`（`ultra` 为当前 IK 网关实测扩展） |
  | `gpt-6-sol` | `none` `low` `medium` `high` `xhigh` `max` `ultra` |
  | `gpt-6.1-sol` | `low` `medium` `high` `xhigh` `max`（2026-10-04 Mixed/Pro 两条端点实测；none/minimal/ultra 返回 400） |
  | `claude-opus-5-5` / `claude-sonnet-5-5` | `low` `medium` `high` `xhigh` `max`（官方五档；IK 兼容路径发送 reasoning_effort） |
  | `gpt-5.6-terra` | `none` `low` `medium` `high` `xhigh` `max` |
  | `gpt-5.6-luna` | `none` `low` `medium` `high` `xhigh` `max`（`max` 按管理要求保留；当前官方端点实测返回 400） |
  | `glm-5.3` | `low` `high` `max` |
  | `glm-5.3-flash` | `low` `high` `max`（2026-10-04 两条端点均完成请求；其他值可能回落 max，不能以 HTTP 200 判为独立强度） |
  | `grok-4.6` | `low` `medium` `high` `xhigh` |
  | `grok-4.7` | `low` `medium` `high` `xhigh` |
  | `gpt-6-luna` | `none` `low` `medium` `high` `xhigh` `max` |
  | `grok-4.5` | `low` `medium` `high` |
  | DeepSeek V4 系列 | `none` `low` `high` `max` |
  | `gemini-3.8-flash` | `low` `medium` `high` |
  | `gpt-6.2-sol` / `gpt-6.2-astra`（IK 标准名与 CPA `-cpa` 别名） | `low` `medium` `high` `xhigh` `max` |
  | `gpt-6.1-terra-cpa` | `none` `low` `medium` `high` `xhigh` `max` |
  | `gemini-4-argon` / `gemini-4-carbon`（含 CPA `-high`） | `low` `medium` `high` |
  | `gemini-4-hydrogen` / `gemini-4-hydrogen-xhigh` | `low` `medium` `high` `xhigh` |
  | OpenRouter `-op` 别名 | 取自 OpenRouter 元数据：Claude `low`~`max`（Haiku 另有 `none`）；Gemini `low`~`high`，Hydrogen / Neon 到 `xhigh`；GPT 与标准名一致但无 `ultra`；Grok 4.7 / 4.6 到 `xhigh`，4.5 到 `high` |

  可运行 `python -m scripts.probe_llm_efforts --models <模型ID>` 逐档发送最小真实请求；
  如需核对同组每条 key，追加 `--all-endpoints`。输出仅含端点标签、HTTP状态、延迟、
  响应模型及 usage，不输出密钥或回答正文；`accepted_budget_exhausted` 表示参数已被接受、
  只是探针输出预算不足，不应误判成模型/强度不可用。
  `accepted` 仅证明请求正常返回；模型可能忽略参数或将未知值回落到默认强度。
- **多端点故障转移**：同组内多条密钥自动轮转/切换；某模型所在组全部熔断/无密钥时，
  自动升级到该槽位设定的回退模型（可能落到另一个密钥组）。坏端点触发熔断后冷却自动
  恢复，熔断/恢复会 TG 告警管理员。
- **面板操作**：管理员发 `/llm` 可先选密钥组、再选一个模型测试（每条 key 一次最小请求），
  也可开关端点、调熔断参数，
  并给 12 个槽位分别选主/回退模型（点「🎚️主」/「🛟退」进选择器；选择器先按 IK / CPA / OP
  分组折叠，点开供应商再选模型）；
  「🛟 一键切到回退模型」把当前回退值批量搬进主槽，「✨ 恢复模型默认」还原。

---

## 🎓 访客使用教程（保姆级）

> 这一节是写给**访客**看的：你不需要懂代码、不用碰服务器，只要会用 Telegram 发消息就行。
> 整个流程就两件事——**先挑一场比赛拿到它的编号，再让 bot 帮你分析**。

### 第 0 步：拿到访问权限

1. 你需要有 Telegram 账号，并找到管理员给你的那个 bot（一个 `@xxx_bot` 的链接或用户名）。
2. 点开它，按底部的 **Start / 开始** 按钮，或直接发一句 `/start`。
3. 如果你**还没被授权**，bot 会回一句：

   > ⛔ 未授权。你的 chat_id 是 `123456789`，把它加入服务器 .env 的 TELEGRAM_ALLOWED_CHAT_IDS 即可。

   把这串数字（你的 **chat_id**）发给管理员，请他加进白名单。加好后你再发 `/start`，
   就能看到命令菜单了。这一步只需做一次。

> 你和 bot 的对话是**私密的**，别的访客看不到你发了什么、跑了什么报告；管理员也看不到你的聊天内容，
> 只能在服务器上看到你跑出来的报告文件。

### 第 1 步：打开命令菜单

授权成功后，在聊天框左下角会有一个 **≡ 菜单按钮**，或者你在输入框打一个 `/`，
就会弹出所有可用命令的列表，点一下即可，不用手敲。随时发 `/help` 可以看到你能用的全部命令说明。

### 第 2 步：挑一场比赛，记下它的编号（fixture_id）

发送 `/fixtures`，bot 会列出**过去 3 天到未来 3 天**的比赛，每行长这样：

```text
🔵 1234567 06-19 03:00  USA vs Australia
✅ 1234560 06-18 22:00  Mexico vs South Africa
```

- 行首那串数字（`1234567`）就是这场比赛的 **fixture_id**，后面所有命令都要用它。
- 🔵 = **未来的比赛**，可以用 `/analyze` 做赛前精算预测。
- ✅ = **已经开赛/结束的比赛**，可以用 `/review` 做赛后复盘。
- 时间都是**北京时间**。
- 不想手抄编号：列表下方每场都有一个按钮（未来的是「🎯 精算 …」，已开赛的是「🔬 复盘 …」），
  点一下等同于发对应命令。顶部按钮可在「未来 / 已开赛」之间切换；时间或状态不对时点「🔄 刷新」重拉赛程。
  每页 20 场，超过会分页。

### 第 3 步（核心）：让 bot 分析这场比赛

#### 📊 `/analyze <编号>` — 赛前精算预测（最常用）

对一场**还没开打**的比赛跑分析（如 `/analyze 1234567`），分**两步**进行：

1. **先看数据**：bot 先发来这场的**盘口走势**和**球队基本面**（两队近况、历史交锋、未来赛程、积分榜，
   附一份自动生成的基本面研判），这一步**不消耗**你的次数。
2. **再选怎么跑**：最后一条消息带两个按钮——
   - **🎯 预设精算**：直接按标准 SOP 流程跑。
   - **✍️ 自定义侧重**：选完推理强度后弹出侧重键盘，可多选 📊 大小球 / 🎯 波胆 / 🔥 激进 / 🛡 保守
     （激进与保守二选一），点「▶️ 开始精算」；或点「✍️ 补充文字」再**回复一句**信息
     （比如「主队主力前锋确认缺阵」「重点看临场④的异动」）。报告末尾会多一节「侧重专题」。不想跑了就回 `取消`。

   选完再按当前模型选择一档**推理强度**（中文 / API 原值），点了 AI 就开始推理，约 **1~3 分钟**，
   期间会原地显示步骤进度条。跑完发来一份完整精算报告（盘口定性、资金流向、操盘手法、
   假设匹配、市场层读数、最终结论（信号强度 + 数据质量）、投注决策）。
   第 7 节另有一行「影子倾向」：模型在亚盘主线两侧强制选一边并给 50~100 的置信度，
   **只作记录、不影响任何判定与注额**，用来攒样本检验模型的把握有没有预测力
   （TG 里照常显示，发布到 Ghost / 微信时自动去掉）。

> ⚠️ **每日次数限制**：访客每天最多跑 **10 次** `/analyze`（管理员不限）。次数用完次日自动恢复。
> 只看数据、点开按钮但没真正跑，不算次数。

#### 🔍 `/review <编号>` — 赛后复盘

对一场**已经结束**的比赛做复盘（如 `/review 1234560`）。bot 会先**不告诉 AI 比分**、
只给盘口走势让它正向推一遍预判，再揭晓真实比分做对照，告诉你哪些盘口信号准了、哪些误导了。
约 1~3 分钟，同样计入每日次数。

#### 🎰 `/parlay <编号1> <编号2> <编号3>` — 3串1 串关分析（Beta）

对**三场不同的**未开赛比赛做串关判断（如 `/parlay 158726 123548 223894`，空格分隔、无按钮）。
bot 会**现场把三场各跑一遍单场精算**，逐腿抽出 edge，再做一次确定性串关裁判：
**每腿 edge>0 且证据达「中」以上**才判「可串」并给合并 EV + 建议注额（BCG 3串1 享 ×1.15 增益）；
任一腿不达标就判「拆单关」。跑完你会收到 3 份单场报告 + 1 份串关结论。

> ⚠️ **Beta 实验功能**，串关判定仍在打磨、结果仅供参考。
> **配额**：串关每天最多 **2 次**；每跑一次**扣 3 次**精算额度（与 `/analyze` 共享每天 10 次的额度池）。
> 只做 3串1（2串1 无 ×1.15 增益，数学上不划算）。三腿必须是不同比赛。

#### 📡 `/live <编号>` — 走地实时播报（进行中的比赛）

对一场**正在踢**的比赛发 `/live 1234567`，bot 会盯着它，进球、盘口线变动、水位剧变、
封盘/开盘时即时推送给你，并附一句轻量 AI 研判。发 `/unlive 编号` 退订，`/lives` 看当前订阅。
比赛结束会自动退订。每人最多同时订阅 3 场。

### 第 4 步：辅助查询命令（随时可用，不消耗精算次数）

| 命令 | 作用 |
|------|------|
| `/coverage <编号>` | 看这场**数据采集到什么程度**了：10 个时间节点抓到了几个、缺哪些。缺得多说明赛前太早、数据还没攒够。 |
| `/export <编号>` | 把这场**全部盘口快照导出成 CSV** 发给你下载。 |
| `/status` | 看当前在抓哪些联赛、哪些庄家。 |
| `/help` | 列出你能用的所有命令。 |

### 常见疑问

- **「⛔ 该命令仅管理员可用」**：你点到了 `/leagues`、`/publish` 等管理/运维命令，访客用不了，不影响做分析。
- **「fixture xxx 暂无盘口数据」**：这场太早或冷门，还没抓到盘口。过一阵再试。
- **「未配置模型」**：管理员还没给访客开放这一档的模型，请联系管理员。
- **「未找到 fixture」**：编号打错了，先 `/fixtures` 重新确认行首的数字。
- **报告跑得慢**：推理模型 1~3 分钟正常，进度条会动，耐心等。

> 一句话速记：`/fixtures` 挑场记编号 → `/analyze 编号` 看数据点按钮跑预测；已结束的用 `/review 编号` 复盘；进行中的用 `/live 编号` 盯盘。

---

## 服务器部署

### 1. 拉代码

```bash
git clone <your-repo-url>
cd odds-bot
```

### 2. 装依赖

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
# 只跑 bot、不用旧 main.py（避免 pandas 在旧 Python 上装不上）：
# pip install -r requirements-bot.txt
```

### 3. 配置 .env（关键：不在 git 里，需手动建）

```bash
cat > .env <<'EOF'
APIFOOTBALL_KEY=你的API-Football密钥
# 可选：启用 Telegram bot 远程操控
TELEGRAM_BOT_TOKEN=从@BotFather获取的token
TELEGRAM_ALLOWED_CHAT_IDS=你的chat_id,访客的chat_id
# 可选：管理员（能改联赛/庄家配置、发布、运维）。留空则 ALLOWED 全员皆管理员。
TELEGRAM_ADMIN_CHAT_IDS=你的chat_id
# 可选：/publish 成功后可广播的群/频道，格式「标签|chat_id」逗号分隔（-100 开头）
# TELEGRAM_BROADCAST_TARGETS=群聊|-1001111111,频道|-1002222222

# LLM 密钥按授权组配置；逗号分隔，格式：group|key|base_url|标签
# 同一组可重复多条 key，bot 只在组内轮转；一条 key 不得重复放进多个组。
LLM_ROUTE_ENDPOINTS=ik_gpt|<IK_GPT_KEY>|https://api.ikuncode.cc/v1|IK-GPT,ik_grok|<IK_GROK_KEY>|https://api.ikuncode.cc/v1|IK-Grok,ik_deepseek|<IK_DEEPSEEK_KEY>|https://api.ikuncode.cc/v1|IK-DeepSeek,ik_glm|<IK_GLM_KEY>|https://api.ikuncode.cc/v1|IK-GLM,ik_gemini|<IK_GEMINI_KEY>|https://api.ikuncode.cc/v1|IK-Gemini,ik_claude|<IK_CLAUDE_KEY>|https://api.ikuncode.ai/v1|IK-Claude,cpa_gpt|<CPA_GPT_KEY>|https://cpa.example.com:8443/v1|CPA-GPT,cpa_claude|<CPA_CLAUDE_KEY>|https://cpa.example.com:8443/v1|CPA-CLAUDE,cpa_gemini|<CPA_GEMINI_KEY>|https://cpa.example.com:8443/v1|CPA-GEMINI,op_gpt|<OP_GPT_KEY>|https://openrouter.ai/api/v1|OP-GPT,op_gemini|<OP_GEMINI_KEY>|https://openrouter.ai/api/v1|OP-Gemini,op_claude|<OP_CLAUDE_KEY>|https://openrouter.ai/api/v1|OP-Claude,op_grok|<OP_GROK_KEY>|https://openrouter.ai/api/v1|OP-Grok
# CPA 地址换成自己的地址，三组分别填不同 Key；未使用的组整条删除。
# OpenRouter 四组各用一条独立 Key（可用 scripts/set_openrouter_keys.ps1 隐藏输入写入）。
# 使用英文逗号分隔，不要把 Markdown 链接的 []() 复制进 .env。
# 重档报告输出预算（推理 token + 可见正文），不写时默认 32000。
LLM_MAX_TOKENS=64000
# 可选：按模型覆盖；没有列出的模型继续使用 LLM_MAX_TOKENS。
# LLM_MODEL_MAX_TOKENS=gpt-6.1-sol:128000,gpt-6.3-astra:128000,glm-5.3-flash:131072,claude-opus-5-5:128000,claude-sonnet-5-5:128000,claude-opus-5-5-high:128000,claude-sonnet-5-5-high:128000,gemini-4-argon-high:65536,gemini-3.8-flash-high:65536
# 输入 token 估算预警线；仅提醒和记录，绝不截断、压缩或阻止请求。
LLM_INPUT_WARN_TOKENS=240000
# 可选：按模型设置预警线。
# LLM_MODEL_INPUT_WARN_TOKENS=gpt-6.1-sol:700000,gpt-6.3-astra:700000,glm-5.3-flash:700000,claude-opus-5-5:700000,claude-sonnet-5-5:700000,claude-opus-5-5-high:700000,claude-sonnet-5-5-high:700000,gemini-4-argon-high:700000,gemini-3.8-flash-high:700000
# 可选：重档/全模型按授权组的并发上限，与缓存预热错峰秒数（0 关闭）。
# LLM_GROUP_MAX_CONCURRENT=cpa_gpt:3,cpa_gemini:3,cpa_claude:2
# LLM_CACHE_WARMUP_SECONDS=25
# 旧 LLM_BASE_URL/LLM_API_KEY/LLM_ENDPOINTS 已彻底不参与路由（无论是否设置这个新变量都一样）；
# 留着不会报错，但 /llm 面板会提示删除，避免误以为它们仍生效。
# 管理员发 /llm 可按密钥组测试、开关端点并实时调整熔断参数。
# 保存后先运行：./venv/bin/python -m bot.llm_client
# 静态检查不会显示密钥；issues 应为空，需要使用的 group_counts 都应至少为 1。
# 可选：TypeSafe/Jev 独立于 LLM_ROUTE_ENDPOINTS；评测及单独批准前保持 off。
# TYPESAFE_API_KEY=
# TYPESAFE_BASE_URL=
# TYPESAFE_MODEL=jev-1.13.0
# TYPESAFE_HTTP_TIMEOUT_SECONDS=5
# TYPESAFE_MAX_RETRIES=2
# TYPESAFE_RETRY_BUDGET_SECONDS=12
TYPESAFE_LESSON_MODE=off
TYPESAFE_DECISION_MODE=off
# 置信度阈值不提供默认值；active 未配置经评测阈值时启动会降级为 shadow。
# TYPESAFE_LESSON_MIN_CONFIDENCE=
# TYPESAFE_DECISION_MIN_CONFIDENCE=
# 投注决策分层（需 TYPESAFE_DECISION_MODE=active）：off / observe / active
DECISION_V2_MODE=off

# 可选：把精算报告一键发布到 Ghost 博客（/publish）
# GHOST_ADMIN_API_KEY=id:secret     # Ghost 后台 Integrations 里生成
# GHOST_ADMIN_API_URL=https://<your-ghost-blog>
# GHOST_DEFAULT_VISIBILITY=paid     # public / members / paid（付费墙：第7节结论付费解锁）

# 可选：/wxpublish 把报告改写成合规基本面文章存公众号草稿（服务器公网 IP 须加入公众号 IP 白名单）
# WECHAT_APPID=
# WECHAT_APPSECRET=
# WECHAT_DEFAULT_COVER=/path/to/cover.jpg   # 草稿必填封面，用它兜底
EOF
```

TypeSafe/Jev 是独立的可选决策服务，不属于 LLM 路由。两个模式默认均为 off，不会发起请求或产生费用。
Shadow 只记录比较，现有 LLM 结果仍然生效。Active 必须配置经评测的置信度阈值，否则启动时会降级为 shadow。
Jev 只能选择候选 ID，不能生成赔率、概率、edge 或注额。API Key 只放在服务器；离线评测和单独批准前不要启用 active。

候选表的“资格”列是内部筛选字段，`eligible` 仅表示可参与筛选，不代表建议下注。
Telegram、Ghost 和微信发布流程会自动隐藏该列；被排除的候选在玩法后保留中文“已排除”提示。
原始归档保留完整资格和机器决策数据，Jev 筛选、注额及串关读取不变；旧报告再次发送或发布时同样清理展示。

`TYPESAFE_DECISION_MODE` 作用于报告生成后的第 8 节选中项：
- `off`：报告保持模型自己的选择。
- `shadow`：报告不变，后台让 Jev 选一次，只记 `TYPESAFE_SHADOW` 日志（哈希 + 候选 ID，不含报告正文）。
- `active`：代码筛出 eligible 且 edge>0 的候选（价值注），Jev 在其中 + PASS 里选；无正 edge 时，若有 eligible 候选 edge ≥ `EXPLORE_MIN_EDGE`（默认 −3%）则下**探索注**（固定平注 `EXPLORE_STAKE`，默认 $1，每日 ≤ `EXPLORE_DAILY_MAX` 注，不可串关），否则 pass；数据质量 < 40 一律 pass。
  Jev 失败或置信度低于阈值时，若原报告已明确判 PASS 则保留 PASS，否则退回 edge 最高项，报告注明「Jev 未参与」。注额由代码按 SOP 7.5 重算（k = 信号强度基础 k × 数据质量系数；假设登记表没有「已验证」假设时信号强度上限为「弱」），
  模型原选择改名为「模型初选」保留，第 8 节写入 `decision_final` 注释供 `/parlay` 读取（TG/发布出口会剥掉）。

`DECISION_V2_MODE`（默认 `off`，仅在 `TYPESAFE_DECISION_MODE=active` 时生效）接入 `docs/投注决策分层改造计划.md`
的分层定价：逐线真实取价庄、代码生成的主客队进球行、五态定价、不读赔率的基本面模型、报价敏感度与五态凯利。
- `observe`：提示词与第 7、8 节原样，旧策略定稿不变，只在 `decision_final` 附 `pricing_v2` 观察记录（不多调 Jev、不占探索额度）。
- `active`：出稿模型照抄程序候选表，程序在规则 B 通过的候选 + PASS 中定稿（最多一次 Jev），探索只记录不下注，
  正文候选表与程序表对不上时明确 PASS（`table_mismatch`）。`/status` 会显示是否实际生效。
旧报告只读复算：`python -B -m scripts.audit_decisions baseline --root report/2026/12`。

`SHADOW_LEAN_MODE`（默认 `on`）：要求报告第 7 节写「影子倾向」行。active 模式下代码把它解析后连同实际出稿模型
写进 `decision_final` 的 `lean` / `writer_model` 键，喂给 Jev 与串关抽取前会先剥掉该行，不参与任何选择与注额；
`off` 时提示词不要求这一行、定稿不写 `lean`、全模型审计不检查缺行。统计见 `python -m scripts.backtest_reports lean`。

> 不需要 Telegram bot 就只填 `APIFOOTBALL_KEY`，守护进程会自动退化为纯调度器模式。
> `odds.db` 会在首次运行时自动创建，无需手动建。

#### 拿 Telegram token 和 chat_id

1. 在 Telegram 找 **@BotFather**，发 `/newbot`，按提示起名，拿到形如 `123456:ABC-DEF...` 的 **token**。
2. 拿你自己的 **chat_id**：先给你新建的 bot 发任意一条消息，然后浏览器打开
   `https://api.telegram.org/bot<你的token>/getUpdates`，找到 `"chat":{"id":数字}`，那个数字就是。
   （或者直接启动守护进程后给 bot 发消息，它会回复告诉你 chat_id。）

### 4. 后台保活（tmux）

```bash
tmux new -s bot
source venv/bin/activate
python -m bot.daemon
# 按 Ctrl+b 然后 d 挂起；关掉本地电脑后进程继续在云端运行
```

重新查看：`tmux attach -t bot`

### 备选：systemd（开机自启、崩溃自动重启）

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
journalctl -u odds-bot -f      # 看日志
```

### 改 .env 自动重启（白名单保存即生效）

改 `.env`（尤其是 TG 白名单）后必须重启 bot 才生效。用 `scripts/setup_env_watch.sh` 让 systemd
监听 `.env`，保存即自动重启：

```bash
bash scripts/setup_env_watch.sh          # 安装并自检
bash scripts/setup_env_watch.sh --remove # 卸载
```

原理：一个 systemd `path` 单元盯住 `.env`，文件一变就触发一次性 service 去 `restart odds-bot`。
配一次永久生效。更多备份/恢复脚本见 `deploy/` 目录。

---

## 增删联赛

只改 `bot/config.py` 的 `DEFAULT_ENABLED_LEAGUES` / `EXTRA_LEAGUES`（key=league_id，value=(中文名, season)）：
`DEFAULT_ENABLED_LEAGUES` 开机即抓，`EXTRA_LEAGUES` 写入可选池但默认停用、TG bot `/leagues` 点开即用。
运行中也可直接用 `/add <关键词>｜<id> <season>` 增加。需要新联赛的 ID 时，跑 `python -m scripts.probe leagues` 实测查出。

## 查数据

```bash
sqlite3 odds.db "SELECT count(*) FROM odds_history;"
sqlite3 odds.db "SELECT home_team, away_team, commence_utc FROM fixtures ORDER BY commence_utc LIMIT 10;"
```

---

## 许可证

基于 [MIT 许可证](https://opensource.org/license/MIT) 发布，详见 [`LICENSE`](LICENSE)。

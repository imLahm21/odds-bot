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

LLM 调用按**档位**（而非写死模型名）路由。每档分管理员/访客两个角色，每个角色各有**主模型 + 回退模型**，
共 12 个槽位，可在 `/llm` 面板随时切换、免重启。

| 档位 | 用途 |
|------|------|
| 重档 heavy | 主 SOP 精算（`/analyze` `/review` `/parlay`）、教训路由与归档 |
| 平衡 balanced | 基本面预分析、SEO/科普段、公众号文章、教训提炼、串关抽取 |
| 轻档 light | 走地实时研判（low 强度、30 秒超时） |

- **模型清单**：各档可选模型和默认值以 `bot/config.py` 的 `LLM_MODELS` 与 `/llm` 选择器为准，
  「✨ 恢复模型默认」可写回默认值。访客槽位默认留空，管理员在 `/llm` 给访客选了模型才开放。
- **密钥授权组**：在 `.env` 的 `LLM_ROUTE_ENDPOINTS` 里按 `group|key|base_url|标签` 配置，按供应商和模型家族分组
  （IK `ik_*`、CPA `cpa_*`、OpenRouter `op_*`）。一条密钥只属于一个组，同组多条密钥轮转。
  模型只走自己的组；CPA 和 OpenRouter 用 `-cpa` / `-op` 结尾的本地别名，请求时换回上游真实 ID。
  缺组时该组模型在 `/llm` 标 ❌。OpenRouter 密钥可用 `scripts/set_openrouter_keys.ps1` 隐藏输入写入。
- **回退与故障转移**：回退模型默认与主模型不在同一授权组，主组整组不可用时仍能顶上。组内密钥自动轮转；
  坏端点触发熔断、冷却后自动恢复，熔断与恢复都会 TG 告警管理员。
- **推理强度**：按钮只显示当前模型登记过的档位（访客最多到 `high`）。
  `python -m scripts.probe_llm_efforts --models <模型ID>` 会逐档发最小真实请求；请求被接受不代表模型真的按该档执行。
- **并发与缓存**：重档和全模型请求按授权组限并发（`LLM_GROUP_MAX_CONCURRENT`）；连点多场精算时，
  后面的请求等待 `LLM_CACHE_WARMUP_SECONDS` 再发，以复用规则库缓存。`/review` 单线排队。
- **新增模型**：在 `LLM_MODELS` 登记模型及档位，供应商别名在 `LLM_MODEL_GROUP_OVERRIDES` 登记授权组，
  在 `.env` 的 `LLM_MODEL_MAX_TOKENS` / `LLM_MODEL_INPUT_WARN_TOKENS` 设预算，然后重启。

**全模型交叉精算 / 复盘**（管理员）：在 `/analyze`、`/review` 里可选「🧪 全模型交叉精算」/「🧪 全模型交叉复盘」。
9 个专家职责各分析一块，由一个模型合并，再由另一个模型独立审计；审计发现 blocker 时修复一轮。
没有「已验证」假设或基本面明文覆盖时，代码把专家方向降为 neutral；报告绝不由写稿模型自审。
复盘先盲推、再揭晓比分归因。每个职责有主模型、两个回退和各自的推理强度，在 `/llm` →「🎛️ 全模型精算配置」/
「🎛️ 全模型复盘配置」里调整；职责的模型链全部失败时再试一次公共兜底模型。
一次约 10~20 分钟（复盘 20~40 分钟），归档后缀为 `_consult.md` / `_review_consult.md`。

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

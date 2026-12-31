# 工具脚本

所有命令都从项目根目录运行。Python 工具统一使用 `python -m scripts.<模块名>`，
避免脚本移动后出现导入路径或相对路径错误。

| 脚本 | 用途 | 常用命令 |
|---|---|---|
| `build_calibration.py` | 从 `竞彩.xlsx` 重算置信度、方向命中率和 ROI 校准表 | `python -m scripts.build_calibration --out scripts/output/calibration_out.md` |
| `backtest_reports.py` | 历史报告回测：特征抽取、补比分、命中率 / ROI，影子倾向置信度检验 | `python -m scripts.backtest_reports lean` |
| `confidence_audit.py` | 置信度研究：封存原稿、只读盘点、补常规时间赛果、预登记与检验 | `python -B -m scripts.confidence_audit freeze --root report --store data/confidence` |
| `data_progress.py` | 三项数据收集进度：盘路假设、模型置信度（A）、正式选项可靠性（B），TG `/hyp_conf_pick` 的正文 | `python -B -m scripts.data_progress --db live_copy.db` |
| `dump_catalog.py` | 从缓存或 API-Football 导出联赛与博彩公司目录 | `python -m scripts.dump_catalog` |
| `probe.py` | API-Football 套餐、联赛、赛程和盘前赔率结构探针 | `python -m scripts.probe leagues` |
| `probe_live.py` | 滚球盘口和滚球 bet 类型探针 | `python -m scripts.probe_live` |
| `probe_ah_sign.py` | 复核亚盘 value 的主客队符号约定 | `python -m scripts.probe_ah_sign` |
| `probe_llm.py` | LLM 连通性、档位、完整报告和端点池诊断 | `python -m scripts.probe_llm pool heavy` |
| `probe_llm_efforts.py` | 逐模型、逐端点验证 reasoning effort | `python -m scripts.probe_llm_efforts --help` |
| `convert_wechat_copy_ready.ps1` | 把文章 HTML 转成微信公众号可复制编辑版本 | `pwsh -File scripts/convert_wechat_copy_ready.ps1 ...` |
| `setup_env_watch.sh` | 在服务器安装 systemd `.env` 变更监听 | `bash scripts/setup_env_watch.sh` |

## 输出目录

`scripts/output/` 保存脚本生成的本地结果：

- `calibration_out.md`：当前校准结果快照，已纳入 Git。
- `catalog_leagues.txt`、`catalog_bookmakers.txt`：可重新生成的本地目录，继续由 `.gitignore` 排除。

API 探针的原始 JSON 继续写入项目根目录的 `probe_samples/`，该目录不纳入 Git。

`build_calibration.py` 的完整参数和统计口径见 [build_calibration.md](build_calibration.md)。

## 影子倾向置信度检验（`backtest_reports lean`）

报告第 7 节的「影子倾向」行（亚盘主线强制选边 + 50~100 置信度）只记录、不影响注额，
数据落在第 8 节 `decision_final` 的 `lean` 与 `writer_model` 键（仅 `TYPESAFE_DECISION_MODE=active` 时写入）。
检验口径是预登记的，见 `rules/风控验证/reference_staking_kelly.md` 7.4 与 `docs/置信度影子倾向计划.md`。

```bash
python -m scripts.backtest_reports extract                                # 报告 → features.json（含 lean）
python -m scripts.backtest_reports results                                # 按比赛日补比分（有缓存不重复请求）
python -m scripts.backtest_reports lean                                   # 定线期：只看置信度分布，给建议检验线 T
python -m scripts.backtest_reports lean --threshold 65 --since 2026-12-01 # 检验期：H-CONF01 达标 / 否决 / 继续观察
```

- `--threshold 0`（默认）是定线期：前 60 场已结算样本只看分布，输出不含任何命中率或 ROI；
  建议线 T 需人工确认后连同起算日期写进 7.4，之后不改。
- 按「出稿模型｜输入版本｜评分版本」分组：输入版本与评分版本取报告 `rules_manifest` 里
  CLAUDE.md 与资金规则的指纹（`4f1d6b68`→`fund/1`、`d60964b5`、`5026c0f2`→`fund/2`，都是 `lean/1`），
  未知指纹记 `unknown`。每组只用本组前 60 场定线；多组时「全部」只报份数与分布，不给混合建议线。
- `--threshold T` 必须同时给 `--since`。多组时只列各组覆盖，用 `--writer-model` / `--input-version` /
  `--lean-version` 选出唯一一组后才给「旧版历史复核」结论；模型缺失或版本未知不出裁决。
  旧版 50% 命中率否决只作历史复现，新研究走下一节的 `confidence_audit`。
- 只统计 `_report.md`（复盘 `_review.md`、盲推 `_review_blind.md` 按文件名排除）；
  同一场同一组的重复报告（管理员 + 访客）只算一份。旧 `features.json` 缺版本字段时记 unknown，请重新 extract。
- 结果写入 `scripts/output/backtest/lean.md`；没有任何带 `lean` 的报告时输出「暂无样本」并正常结束。

## 置信度研究存档与盘点（`confidence_audit`）

口径见 `docs/置信度评分与决策可靠性改造计划.md`。研究目录（如 `data/confidence/`，已被 Git 忽略）结构：
`records/` 不可变原稿、`results/` 核对后的常规时间赛果、`runs/<run>/` 每次盘点、`locks/` 与 `evaluations/` 留给检验。

```powershell
python -B -m scripts.confidence_audit freeze --root report --store data/confidence-local
python -B -m scripts.confidence_audit inventory --store data/confidence-local --run local01 --fixtures-cache scripts/output/backtest/fixtures_by_date --scores-cache scripts/output/hypotheses/scores_by_date
python -B -m scripts.confidence_audit scores --store data/confidence-local --run local01
```

- `freeze` 只读报告根目录（可重复 `--root`），排除复盘、盲推、全模型复盘、串关汇总与 `wechat_ready`，
  把带合法末条 `decision_final/1` 的 `*_report.md` / `*_consult.md` 按原始字节封存；重跑不重复、不覆盖，
  缺定稿、仅正文分数、旧置信度、末条损坏分别计数且不封存。旧报告来源记 `legacy_report`，不冒充新普通精算。
- `inventory` 每次用新的 `--run` 名，输出 `inventory.md`、`samples.jsonl`、`gaps.jsonl`、`inputs.json`。
  比赛身份按快照引用 / 定价输入核对，无 ID 时按东八区开球日期 + 主客队名在只读库（`--db`）和旧赛程缓存里精确匹配，
  歧义、互换、冲突只记缺口。影子倾向须在第 8 节原表按原始 ID 对上首对镜像让球主线才算 `verified`。
  输出不含比分、输赢、命中率、盈亏或 ROI，只给赛果「是否可用」的原因码。
- `scores` 默认离线，只把旧缓存里能确认的常规时间比分复制进 `results/`；`--fetch --limit N` 是唯一联网入口，
  只在获授权补比分时使用。已有结果零请求，失败或 ID 不符不写文件。补完后用新的 run 名重做 `inventory`。
- 线上开 `CONFIDENCE_MODE=record|display` 后，每次普通精算 / 全模型精算 / 串关单腿定稿都会多存一条在线记录
  （含真实定稿时刻）；`inventory` 同时给出 A 与 V2 定价的对齐、B「正式选项复核」各状态、两者关系与覆盖率。

### 预登记与检验（`register` / `evaluate`）

```text
python -B -m scripts.confidence_audit register --store data/confidence --run {盘点名} --study direction01 --track A --group {A组ID}
python -B -m scripts.confidence_audit register --store data/confidence --run {盘点名} --study reliability01 --track B --group {指定玩法B组ID}
python -B -m scripts.confidence_audit evaluate --store data/confidence --run {最新盘点名} --study direction01
```

- `inventory` 另写 `groups.json`：A 组 = 场景、出稿模型、输入与规则指纹、决策模式、定价版本、评分版本；
  B 组再加分级版本、筛选政策、权重与玩法。`group_id` 是排序后组字段 JSON 的 SHA-256 前 16 位。
- `register` 默认只打印草案（建议门槛：100 场、20 个比赛日，A 每个分值至少 10 场且至少两个分值，
  B 稳健与敏感各至少 20 场，种子 20261214、2000 次）。组里还没有真实记录时只列采集缺口。
  用户确认后在同一命令末尾加 `--commit-lock` 才创建 `locks/<study>.json`（只建本地文件，不做 git commit），
  已存在拒绝覆盖，改口径另起 study_id。
- `evaluate` 默认只报进度。只计入锁定之后完成且开球更晚、已确认赛前的在线报告，每场取首次完成的一份；
  截在首次满足全部门槛的完整 UTC 日末。锁被改、窗口未满、窗口内缺核对比分时都不显示结果；
  窗口完整后加 `--reveal` 计算一次，写 `evaluations/<study>/cohort.json`、`evaluation.json`、`evaluation.md`。
  新报告晚到不改写已揭晓窗口；比分订正写 `evaluation.r2.*` 并保留初版。全程零网络请求。
- A1：`x=(conf−50)/5`、`m=W_base−L_base`、`y=r−m`，看 y 对 x 的斜率及比赛日成组抽样区间与前后半期；
  B1：稳健组与敏感组单位参考盈亏之差。均为参考价模拟，结论末尾列「是否值得另做 C 试验」，本工具不接入 C。

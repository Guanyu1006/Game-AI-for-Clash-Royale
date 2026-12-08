# crforge 研发工作区

后续的策略网络、教师采集、训练和评测使用 crforge。现有模型和结果锁定在 **crforge `1f4243c4`、游戏数据 `16.635.8`、TowerBench `a38524bb`**。正式对局每 5 tick 决策一次，指令延迟 20 tick，比赛采用固定的 11 级规则。迁移到新卡表时，先在独立实验中核对动作掩码、重放、卡组划分和时延，再生成对应数据。[crforge 上游源码](https://github.com/voonhous/crforge/tree/1f4243c4aec474199ba83edc329b651686c350c6) · [固定评测器](https://github.com/ofthevalley/towerbench-eval/tree/a38524bb84cc50879ad7b4d152b5cdc4bdaae972) · [TowerBench 运行规则](https://ofthevalley.cc/towerbench/getstarted.html)

## 代码与数据在哪

| 位置 | 用途 | 入口 |
| --- | --- | --- |
| GitHub `main` | 项目源码、训练协议、依赖版本、审查过的小样例和验收摘要 | `arena_lab/`、`tools/crforge/`、`docs/audits/crforge-20261208/` |
| Codespaces | 改代码、协作审查、CPU 测试、复现旧工作台的可移植样例 | `.venv-cloud/bin/python tools/cloud/workspace.py doctor`、`test`、`infer`、`infer-gru` |
| 学校项目 | 完整的 Java 21 / Python 3.12 / crforge 环境、强陪练、全量语料、权重、GPU 训练和整局评测 | `code/arena_lab/run_towerbench.sh`、`.venv312/bin/python`、`outputs/` |
| Windows | 本地开发、查看回放和采用各自版本的历史入口 | `run_play.ps1`、`run_platform.ps1`、`run.ps1`、`phase2.ps1` |

Codespaces 默认仅初始化 `.venv-cloud` 开发环境。需要运行历史工作台时，显式执行 `.venv-cloud/bin/python tools/cloud/workspace.py restore`，从 Git 中的 `shared_assets/` 校验并恢复小型离线样例。新模型的整局模拟、教师回放缓存和正式训练由学校环境执行。`royale_ai`、`royale_lab`、`royale_phase2` 和 `royale_phase3` 的历史结果以各自的引擎和评测口径解释。

发布到 GitHub 的实验材料只包含代码、文档和小型验收数据。学校项目根目录设为 `ROYALE_PROJECT`，其 `src/` 包含已锁定的上游引擎和模型代码，`cache/game/tables/16.635.8/` 保存配套卡表，`checkpoints/` 保存公开教师权重。复制科研环境时，`requirements-towerbench.txt` 记录 Python 依赖；引擎 JAR、卡表、权重和训练语料从学校项目读取。

## 正式实验目录

以下相对路径从学校项目根目录解析。

| 目录 | 内容 |
| --- | --- |
| `outputs/royale-v1-20261207/` | 第一版独立策略、混合陪练、调试轨迹和封存赛 |
| `outputs/royale-base-v2-20261207/` | 5 千/2 万局语料、整局缓存、两档容量、验证和训练断点 |
| `outputs/royale-base-v2-review-20261208/` | 统一轮次复评、第一轮交锋塔血分析与逐局补测 |
| `outputs/royale-expert-corpus-20261208/raw/` | 两份完整公开真人回放和校验清单 |
| `outputs/royale-expert-corpus-20261208/human/` | 1.2 万局真人优先包和 CRL 逐局索引 |
| `outputs/royale-expert-corpus-20261208/ai-novel/` | 512 局同版本训练对局与 32 局验证对局，`cache/clean-index.json` 含 320/14 局严格子集 |
| `outputs/royale-expert-corpus-20261208/pilot-run/` | 192 局真人重建和标签试验 |

阶段性主基座为 **1,405 万参数、2 万局、第 6 遍**。两个已完成种子的权重在 `outputs/royale-base-v2-20261207/runs/base-20000-401/epoch-06.pt` 和 `runs/base-20000-647/epoch-06.pt`。报告记录了按验证损失选模与统一第 6 遍的两套结果。新对照使用原卡组分区，整局、换边配对和动作分支随其所属分区保留。[基座实验报告](ROYALE_BASE_V2_RESULTS_ZH.md) · [公开验收摘要](audits/crforge-20261208/)

## 从学校环境运行

从项目根目录启动，包装器会使用项目内的 `.venv312`、固定上游依赖和已安装的 Java。

```bash
cd "$ROYALE_PROJECT"
bash code/arena_lab/run_towerbench.sh base status --out outputs/royale-base-v2-20261207
ROYALE_DEVICE=cpu bash code/arena_lab/run_towerbench.sh spar \
  --checkpoint checkpoints/lily-ppo-verified.pt --device cpu --opponent lily-il \
  --decks 3 119 --out outputs/crforge-smoke
```

`base-corpus` 生成正式教师语料，`base` 管理训练与开发赛，`base-window` 管理限时断点，`base-study` 管理容量与数据量对照。已有实验的模型、指标、状态与哈希在对应 `outputs/` 下读取。新实验使用单独的 `--out`。

真人数据工具放在 `tools/crforge/`。从学校项目根目录用 `PYTHONPATH="$PWD/code:$PWD/src/towerbench-lily"` 调用 `.venv312/bin/python -m tools.crforge.<模块>`。学校已有的真人试验把 PyArrow 安装在对应实验的 `pilot-deps/`，使用旧环境时可把该目录追加到 `PYTHONPATH`。`ROYALE_EXPERT_CORPUS` 可设定目标语料目录，`ROYALE_BASE_CORPUS` 指向上轮语料。

| 模块 | 作用 |
| --- | --- |
| `fetch_replays` | 按固定版本与哈希获取公开真人回放 |
| `index_human`、`materialize_priority` | 排除冻结评测牌组、索引双边动作并导出优先包 |
| `index_crl` | 核对职业选手、逐局卡组和官方回放跳转 |
| `collect_novel_ai`、`clean_ai_corpus` | 补采覆盖缺口、重放、生成严格的同版本训练索引 |
| `make_human_pilot`、`audit_human_pilot` | 准备开源转换器的输入并逐局验收重建结果 |

真人公开回放记录原始出牌时刻、位置和终局。基座的中间状态需要逐局重建和验收。1.2 万局优先包保留原始动作，192 局试跑中 77 局同时通过动作和终局核对，26 局具备完整合法的 250 毫秒标签。[真人覆盖核验](audits/crforge-20261208/human-audit.json) · [真人重建核验](audits/crforge-20261208/human-reconstruction.json)

## 下载和取用数据

工作区只需保留此说明和 `tools/crforge/sources/` 的固定版本清单。完整真人回放已校验后存放在学校的 `outputs/royale-expert-corpus-20261208/raw/`。需要重新获取时，在保存语料的机器执行以下命令。脚本按公开版本锁定文件，逐份验证字节数和哈希，已有正确文件会复用。[11 月真人档案](https://huggingface.co/datasets/A1A2CV3/IL_Replay_1115) · [原版真人档案](https://huggingface.co/datasets/VanguardX101/IL_Replay)

```bash
cd "$ROYALE_PROJECT"
export PYTHONPATH="$PWD/code:$PWD/src/towerbench-lily"
.venv312/bin/python -m tools.crforge.fetch_replays nov15
.venv312/bin/python -m tools.crforge.fetch_replays original
```

公开教师权重从固定版本的 Lily 项目取得。`arena_lab/towerbench_trial.py` 记录两份权重的 SHA-256，`arena_lab/v1_run.py` 记录学校程序使用的文件名。我们训练的基座、冻结赛程、严格 AI 语料和回放从上表中的学校目录取用。选择单个权重或语料分片即可进行本地调试。已存在的 Codespace 只需同步 Git 主线和按需恢复小样例。[教师权重说明](https://github.com/ofthevalley/clash-ai/blob/f7201eea9c9bf0d77805d5c60bbbbee197369a6b/checkpoints/README.md)

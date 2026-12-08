# 从公开高手陪练到可复核的皇室战争 AI

> 可运行入口与实验文件位置见[crforge 研发工作区](CRFORGE_WORKSPACE_ZH.md)。文中 `outputs/` 下的完整实验文件存放在相应的学校项目目录。

2026-12-07 · TowerBench 通用卡组赛道 · 内部开发实验

**现在有一份能直接和公开高手 AI 对打的权重。** 在 72 局封存测试中，微调候选赢了 37 局，原版 Lily IL 在完全相同的赛程上赢了 40 局。候选能稳定击败规则陪练，也能从 Lily PPO 手中拿到胜局。本轮未达到策略晋升条件，原版继续担任基线。学校服务器和本地均已保存可运行候选。[候选权重](../outputs/towerbench_20261207/candidate.pt) · [完整测试结果](../outputs/towerbench_20261207/league-v1/results.json)

## 独立对局结果

| 测试对手 | 原版 Lily IL 胜／平／负 | 微调候选胜／平／负 | 候选得分率 | 相对原版 |
|---|---:|---:|---:|---:|
| crforge 规则陪练 | 23／0／1 | 22／0／2 | 91.7% | −4.2 个百分点 |
| Lily IL | 11／0／13 | 8／0／16 | 33.3% | −12.5 个百分点 |
| Lily PPO | 6／0／18 | 7／0／17 | 29.2% | +4.2 个百分点 |
| **三类等权合计** | **40／0／32** | **37／0／35** | **51.4%** | **−4.2 个百分点** |

原版得分率 55.6%。配对差的 95% bootstrap 区间为 **−15.3 至 +6.9 个百分点**。对 Lily PPO 多赢一局，还不足以判定对强敌有改善。第一轮验证为 10 胜 14 负，第二轮为 15 胜 9 负，依约选择第二轮后封存测试。这批结果也说明只看验证胜率会高估本次微调。[测试前权重锁定记录](../outputs/towerbench_20261207/league-v1/selection-before-test.json)

第一轮 36 局采得 27,891 次学习决策，第二轮 48 局采得 35,400 次，共 63,291 次，包含每席每局的预热动作。144 局测试全部自然终局，双方非法动作与策略异常均为零。候选 52,172 次计时决策、原版 51,349 次计时决策均无超时。候选所有测试局中最高的单局延迟 P95 为 9.91 ms。训练、验证和测试共 276 局均已从动作记录独立重放，每 100 tick 及终局的观测哈希、终局时刻与皇冠全部吻合。[训练回执一](../outputs/towerbench_20261207/league-v1/r1-train.json) · [训练回执二](../outputs/towerbench_20261207/league-v1/r2-train.json) · [276 局回放核验](../outputs/towerbench_20261207/league-v1/all-replays.json)

## 从团队现有成果接起

GitHub 的三个开发分支均已并入 `main`。本次对齐到 `2c7cb6f`，相对前次迁移基点 `2d4b0a6` 有 18 个提交。外层 Windows 工作目录补入 1,048 个文件、更新 28 个文件。遇到的三处本地差异中，研究索引做了合并，基准设计文档与 APK 构建脚本在上游都没有增量。Git 历史可在同目录的 `Game-AI-for-Clash-Royale/` 检出中查看。[同步清单](../outputs/towerbench_20261207/sync.json) · [团队上游提交](https://github.com/Guanyu1006/Game-AI-for-Clash-Royale/commit/2c7cb6faef82a4c9e84ab23c8d5b8fac5d8af4e8)

团队此前在 RoyaleSim 0.1.51 得到 130 局可逐步重放的教师轨迹，收集了 70 局可核对排名的高手录像。人类录像缺少同版本、逐步确认的动作与状态。此前 24 局 PPO 训练后的候选在 450 局冻结对照中未晋升。Android 路径已有两次经原生回执确认的出牌，记录止于一局中的一段。我们保留这三组证据，在邀请方使用的 crforge 引擎里重新训练和衡量对战能力。[团队交付与原始结果](ARENA_NEXT_DELIVERY_ZH.md)

## 陪练与模型

| 角色 | 本次用途 | 可以回答的问题 |
|---|---|---|
| Lily IL | 公开初始化、训练对手、冻结基线 | 自己的训练为已有能力增加了多少 |
| Lily PPO | 固定权重的较强神经网络陪练 | 面对更强策略还能否取得整局胜利 |
| crforge ScriptedBot | 引擎自带规则陪练 | 模型能否稳定兑现基本对局优势 |
| 第一轮策略快照 | 第二轮的冻结自博弈对手 | 学习时增加与自己当前打法相近的对手 |

两份 Lily 权重逐一通过榜单登记的 SHA-256。每局双方权重均固定，每轮打完才更新学习方。FirstLight Everlight 和 RoyaleFish v275 是后续可引入的异构对手。此次固定评测版本的比赛清单将两者的跨引擎适配器标为未公开。要复现榜上版本，还需要对应适配器。两者均未计入本次陪练或战绩。[公开权重](https://github.com/ofthevalley/clash-ai/tree/lily/checkpoints) · [该批次对手清单](https://github.com/ofthevalley/towerbench-eval/blob/a38524bb84cc50879ad7b4d152b5cdc4bdaae972/results/run3/new-pairs/manifest.json)

策略沿用 Lily 的实体 Transformer。它能看到本方手牌、圣水、场上可见单位、双方塔况和最近可见的对手出牌。对手圣水字段是从本方所见推算的数值。行动时读取本方观测和合法动作掩码，先选等待、手牌槽或技能，出牌时再采样落点。本轮开放等待、选卡和局面价值三个输出头，共 444,675 个参数。落点、技能和编码器继承公开权重。原模型还带有对手手牌和下一张卡的预测头。本轮冻结两者，并单独检验了前者。[Lily 网络结构](https://github.com/ofthevalley/clash-ai/blob/f7201eea9c9bf0d77805d5c60bbbbee197369a6b/clashai/model/net.py) · [引擎观测规则](https://github.com/voonhous/crforge/blob/1f4243c4aec474199ba83edc329b651686c350c6/docs/environment.md)

训练监督来自实际终局。胜、平、负分别取 +1、0、−1，按每次决策 0.9995 折扣。值函数拟合这个回报，策略用截断概率比更新并约束其偏离采样策略的程度。每轮用完全部有效整局，优化三遍。采集特征时关闭墙钟超时弃权，游戏中的出牌时机和执行延迟照常生效。验证与测试均启用 250 ms 超时弃权。[训练实现](../arena_lab/towerbench_learning.py) · [训练赛程与晋升条件](../arena_lab/towerbench_trial.py)

## 如何衡量棋力

| 条件 | 本次设定 |
|---|---|
| 引擎与数据 | crforge `1f4243c`，游戏数据 `16.635.8`，评测器 `a38524b`，观测 schema 4，合法动作规则 2 |
| 对局节奏 | 双方等级 11，每 5 tick（0.25 秒）决策，指令 20 tick 后执行，常规 180 秒，可延长至 300 秒 |
| 实时条件 | 验证与测试每席每局首个决策预热，后续超过 250 ms 由评测器执行等待，计入超时 |
| 卡组隔离 | 从 200 套公开卡组按卡牌、形态和塔兵分组，再划分为 140 套训练、30 套验证、30 套测试。具体抽到的卡组随赛程保存 |
| 配对 | 一个配对含两局，种子和座位上的卡组固定，模型互换座位。对照模型与候选用同一赛程和逐席随机数初始化 |
| 模型选择 | 两轮候选各打 24 局验证，按三种对手等权平均得分选轮次，平分取较早轮。锁定候选和权重哈希后才运行测试 |
| 测试 | 每个模型对三种对手各打 12 对，即 72 局。每局胜 1 分、平 0.5 分、负 0 分。对每种对手分别以换边对局为簇重采样，再等权合并 10,000 次，估计候选相对原版的得分差和 95% 区间 |
| 晋升 | 预设条件是配对得分差 95% 区间下界大于零、两组各对手的对局均有效、测试策略超时比例不超过 5%，且抽检回放全部一致 |

本次的独立性覆盖新微调过程中的卡组与对局。公开 Lily 原始训练对这些卡组的接触情况未知。三种测试对手均已出现在训练中，能衡量新卡组和种子上的表现。泛化到陌生策略还需保留第四种独立对手。区间反映本次固定权重与赛程抽样的误差，训练随机种子只运行了一次。

邀请网站首页目前展示固定卡组的专精榜。我们的目标是通用榜，正式赛事有 200 套卡组，每对模型 50 个换边配对、公共随机数承诺和完整对手循环，并以 Lily IL 为 1000 分锚点拟合 Elo。本次用私人预设种子和学校共享硬件，结果以分对手胜平负和配对差报告。[通用榜](https://ofthevalley.cc/towerbench/zh/generalists.html) · [评测、回放与评分规则](https://github.com/ofthevalley/towerbench-eval/tree/a38524bb84cc50879ad7b4d152b5cdc4bdaae972)

## 它能估局面、读对手吗

在候选已打过的 24 局**验证**录像中，同一席位、同一个时刻分别让原版和候选估值。每个完整局面只给模型看本方观测，先产生估值和四张对手手牌预测，再读取对手实际手牌计分。对照采用 crforge 的公开卡序推断器，它根据对手已经亮过的卡和最近出牌推回手牌，对尚无法确定的槽位留空。每个取样点均与原对局哈希一致。[诊断实现](../arena_lab/towerbench_probe.py) · [逐局预测与真值计分](../outputs/towerbench_20261207/league-v1/validation-probe-cycle.json)

| 游戏时刻 | 仍在进行的局数 | 原版估值均方误差 ↓ | 候选估值均方误差 ↓ | 继承的预测头命中真实手牌 ↑ | 仅靠公开卡序能确定 ↑ |
|---|---:|---:|---:|---:|---:|
| 30 秒 | 24 | 0.239 | 0.176 | 60/96（62.5%） | 3/96（3.1%） |
| 90 秒 | 21 | 0.218 | 0.190 | 84/84（100%） | 56/84（66.7%） |
| 150 秒 | 19 | 0.204 | 0.159 | 76/76（100%） | 59/76（77.6%） |

估值先用 `(v+1)/2` 映射成对终局得分的估计，再与这局真实结局比较。恒猜 0.5 的误差在三个时点均为 0.25。候选在这些验证轨迹的估值误差较低，封存实战的得分则略低。现有选卡器也没有在决策时搜索多个未来局面。手牌命中统计四张预测覆盖多少真实卡，越到后期公开轮转信息越充分。后两个时点只覆盖尚在进行的 21 和 19 局。该预测头沿用自 Lily，这个小样本无法证明它在陌生卡组上也能达到同样精度，更不能直接推断对方下一步会出哪张牌。

## 运行与回看

学校已有完整环境，项目路径是 `$ROYALE_PROJECT`。下面的命令用候选与 Lily PPO 在 3 号卡组（2.6 速猪）和 119 号卡组（天狗气球）上交换座位。`--out` 取一个新目录名，结果和两份观看器文件会一起保存。

```bash
cd $ROYALE_PROJECT
bash candidate/arena_lab/run_towerbench.sh spar \
  --checkpoint outputs/league-v1/r2.pt --opponent lily-ppo \
  --decks 3 119 --seed 912071 --device cpu --viewer-arena TrainingCamp \
  --out outputs/my-hog-lava-pair
```

已实际运行的一对示例中，候选拿速猪打到 274.65 秒，以 0∶1 负于 Lily PPO。换到天狗气球后打到 127 秒，以 0∶3 告负。两局都保留，可以看它在哪种局面下丢塔。使用 crforge 16.635.8 数据对应的桌面回放查看器打开 `.replay.json`。独立回读复现了两局的 107 和 32 条指令以及全部决策步状态。它们是按指定卡组额外打的演示局。[速猪视角对局](../outputs/towerbench_20261207/spar-hog-lava/g0.replay.json) · [天狗气球对局](../outputs/towerbench_20261207/spar-hog-lava/g1.replay.json) · [回读记录](../outputs/towerbench_20261207/spar-hog-lava/viewer-readback-replay.json) · [上游观看器说明](https://github.com/voonhous/crforge/tree/1f4243c4aec474199ba83edc329b651686c350c6#watching-a-replay)

要更换陪练，可将 `--opponent` 设为 `lily-il` 或 `scripted`。省略 `--decks` 会用种子从 200 套卡组中抽两套。原版基线权重在学校项目的 `checkpoints/lily-il.pt`，候选的 SHA-256 是 `248009b0ee4a7594c4982911425803408940769f7a4073ce502b80f3717261f2`，可以直接使用评测器的 `towerbench.bots.clashai_net:make` 加载。本地仅复核数据和权重时，Python 3.11 以上的标准库即可运行下列命令。[依赖与固定版本](../requirements-towerbench.txt) · [协议与全部赛程](../outputs/towerbench_20261207/league-v1/protocol.json)

```powershell
.\.venv-cloud-verify\Scripts\python.exe -B -m arena_lab.towerbench_audit `
  --run outputs/towerbench_20261207/league-v1 --pool outputs/towerbench_20261207/decks.json `
  --checkpoint outputs/towerbench_20261207/candidate.pt `
  --out outputs/towerbench_20261207/verification/local-audit.json
```

按原预算复现训练的命令如下。新运行使用独立输出目录。原运行把进程绑定到两个逻辑核心，在一张 RTX 4090 上限制 PyTorch 分配器为 8% 显存，12 个游戏环境合批。共享服务器的墙钟延迟可能变化，超时按等待处理。[硬件记录](../outputs/towerbench_20261207/verification/final-hardware.json) · [原始运行日志](../outputs/towerbench_20261207/verification/league-v1.log)

```bash
bash candidate/arena_lab/run_towerbench.sh train \
  --install src/crforge/env/build/install/env --tables cache/game/tables/16.635.8 \
  --pool src/towerbench-eval/pool/decks.json --il checkpoints/lily-il.pt \
  --ppo checkpoints/lily-ppo-verified.pt --device cuda --envs 12 --seed 7401207 \
  --train-pairs 6 --validation-pairs 4 --test-pairs 12 --out outputs/my-league-run
```

团队上游工作台另行在 Linux 项目环境中完成 633 项测试，555 项通过、78 项跳过。Windows 的资产检查有 572 个文件通过哈希校验，直接运行 Linux 云测试时有 49 个系统调用或符号链接权限错误。新候选的训练与对局验收均在学校 Linux 项目内完成。原生手机上的视觉、触控和实战水平仍需实际测量。[Linux 测试记录](../outputs/towerbench_20261207/verification/team-tests-local-media.log) · [Windows 检查](../outputs/towerbench_20261207/windows-cloud-tests.log)

## 下一轮最值得验证什么

规则陪练已经输了 22/24 局，继续增加同一类对手贡献的信息有限。我会优先固定一个打法不同的可复现强策略作封存对手，训练侧再加入独立高手与历史快照。最小的建模对照是让新策略同时学习选卡和落点，并与本次仅更新等待、选卡和价值的版本同预算对打。要测局面推演的增益，可以离线仅从可见出牌采样若干可能手牌，比较候选落点的短时防守或反击结果，再把选择蒸馏回满足 250 ms 的策略。每个改动用新赛程换边验证，原封存测试继续留作历史证据。

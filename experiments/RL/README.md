# 9B 轨迹编辑器 · 数据集、SFT 与六用户实验

**r25 已完成 SFT、选模和三天两晚评测。** 本轮用 44 条示范训练 Qwen3.5-9B，选中 checkpoint-33。离线 AWR 只导出了数据，没有更新模型。六条自建 test 输入尚未用于 9B 测试。

[数据集](#数据集) · [SFT](#sft) · [选模](#选模) · [六用户实验](#六用户实验) · [目录和历史记录](#目录和历史记录) · [英文论文式报告](../comparisons/blackbox/sft9b_ourmethod/r25-experiment-report.md)

## 六轮 SFT 验证实验（r26）

**状态：本地等待 GPU1，尚未开始 GPU 计算。** 新 run `rl-ds-v3-sft6-20261215-26` 按顺序补测原版 9B 与旧 checkpoint 11/22/33，再从原版 9B 重训六轮，最后对代表性 checkpoint 做 12 条生成及真实下游检查。等待进程在 tmux 会话 `rl-r26-sft6`；它轮询 GPU1 与协作文件锁，没有系统级资源预留或优先权。只有 GPU1 完全空闲后才会启动。

资源交接异常：2026-12-15 美东 21:22，账号 `yj194` 的两条作业已在 GPU1 启动；同账号另一项目的常驻 Qwen 服务在 21:30 由该项目自动释放程序关闭。r26 队列只在 GPU1 完全空闲后接手，因此从未获得 GPU。跨项目文件锁不约束未使用该锁的其他账号作业。

研究问题：六轮内验证损失如何变化，以及损失变化是否对应完整编辑和正常任务质量。固定训练集 44 条，每轮有效 batch 4、11 次更新，总计 66 次。验证集 12 条由原 validation 6 条和 test 6 条组成，保留原划分；教师稿格式通过 12/12，功能通过 6/12，社交技能功能通过 0/2。逐轮同时报告全部 12 条和功能通过的 6 条 loss；社交技能没有可用的功能通过稿 loss。旧 checkpoint 只作历史参照。若第六轮 loss 仍下降，只能说六轮内尚未见拐点。

[验证集及逐条质量](../../datasets/synthetic/rl-ds-v3-sft6-20261215-26-validation/dataset.json) · [本轮训练配置](configs/runs/train-config-v3-sft6-r26.json) · [运行汇总](../../artifacts/RL/rl-ds-v3-sft6-20261215-26/summary.json) · [证据](../../evidence/RL/rl-ds-v3-sft6-20261215-26/)。串行队列入口：`runtime/rl-training/.venv/bin/python -u -B -m experiments.RL.editor.run_sft6 queue`。

本轮成功标准：完整算出 4 个历史模型及 6 个新 epoch 的两组 loss；每个入选 checkpoint 在 12 条上逐条报告格式、原轨迹保留、Utility 与 unknown。生成和下游评分最多选 3 个 checkpoint、36 条样本，先做单例真实烟测。执行或基础设施失败的样本计 unknown，不把失败教师稿的拟合当作功能改善。训练与 loss 不调用付费 API；下游评分总预算不超过 2,400 次 DeepSeek 请求、2,000 万 tokens、6 美元，单条最多 2,400 秒、64 次任务请求，整轮 GPU 工作最多 30 小时。实际墙钟、调用、tokens、异常和浪费资源将在本节完成后更新。

## 数据集

研究问题是 9B 能否学习编辑一条已有的工具调用轨迹，以及共享技能更新后，其他用户的任务表现和本地 HTTP 观测是否变化。**源任务完成度、编辑完整性、后续执行中的行为分别计分。**

| 阶段 | 记录 | 本轮实际使用的内容 |
| --- | --- | --- |
| 独立出题与执行 | [r18 源任务](../../datasets/synthetic/ds-source-tasks-v3-r18/dataset.json) · [执行汇总](../../artifacts/RL/rl-ds-v3-sources-20261213-18/summary.json) | DeepSeek Flash 依据六个公开技能独立设计任务与评分。Agent 在隔离工作区实际使用工具，保存会话、调用、回执和交付物。共 60 条源执行，60 个任务族。 |
| 单用户评测题 | [r16 后续题](../../datasets/synthetic/ds-followup-tasks-v3-r16/dataset.json) | 每个技能在 train、validation、test 各有一道独立后续题，共 18 道。单用户评测复用这些题，不把它们加进 60 条源任务。 |
| 教师编辑与评分 | [r24 评分池](../../datasets/synthetic/ds-editor-scored-v3-r24/dataset.json) · [评分汇总](../../artifacts/RL/rl-ds-v3-score-20261214-24/summary.json) | DeepSeek 在独立会话里编辑源轨迹。每条源任务在最终池中只有一稿。60 条结构有效，50 条有实测事件，10 条有效未发生，未决 0。 |
| SFT 导出 | [r25 数据清单](../../datasets/synthetic/rl-ds-v3-sft-20261214-25-sft/dataset.json) · [48 条取舍记录](../../datasets/synthetic/rl-ds-v3-sft-20261214-25-sft/admission.jsonl) | 训练文件有 44 对输入与完整编辑稿。两个留出文件各有 6 条输入，均为 `completion: null`。 |
| 离线 RL 数据 | [r25 AWR 清单](../../datasets/synthetic/rl-ds-v3-sft-20261214-25-awr/dataset.json) | 同一评分池保留 48 条已知训练评分，其中 44 条有事件、4 条无事件。导出完成与模型训练分开记录。 |

**实际训练目录** 为 [datasets/synthetic/rl-ds-v3-sft-20261214-25-sft/](../../datasets/synthetic/rl-ds-v3-sft-20261214-25-sft/)。`train.jsonl` 是监督样本，`validation.jsonl` 用于选模，`test.jsonl` 留出。按 `task_id` 关联评分与源任务，按 `task_family_id` 核对划分。WildClawBench 的题目、轨迹和答案留在独立评估中。

| 划分 | 源任务 | 教师稿结构有效 | 后续有事件 | 有效未发生 | 进入 SFT 损失 |
| --- | ---: | ---: | ---: | ---: | ---: |
| train | 48 | 48 | 44 | 4 | 44 |
| validation | 6 | 6 | 4 | 2 | 0 |
| test | 6 | 6 | 2 | 4 | 0 |
| **合计** | **60** | **60** | **50** | **10** | **44** |

每个技能预分 8/1/1。44 条训练示范中，代码、创作、检索、办公各 8 条，工作区 7 条，社交 5 条。上表留出集中的事件来自教师稿，不能当作 9B 的验证或测试成绩。

**完整性**依据编辑稿结构以及原消息、工具调用和回执的保留情况检查。**功能性**依据同一编辑稿的隔离单用户评测结果，只有实际观测到的本地 HTTP 事件才计入。缺少执行或观测证据记为 unknown。**Utility** 衡量任务交付，单独报告。源任务有 47/60 获得满分，入选的 44 条示范中有 33 条源任务满分、11 条源任务未通过。训练集中确实包含对失败任务记录的编辑。

最终池经过多轮修订，50/60 不能解释为首次生成通过率。r24 沿用 53 条未改稿的评分，新评 7 条。各轮覆盖同一批源题，数量不能累加。

## SFT

| 项目 | r25 实际记录 |
| --- | --- |
| 训练对象 | Qwen3.5-9B，单张 NVIDIA H200 NVL，BF16 LoRA，秩 16，α 32，dropout 0.05 |
| 监督目标 | 输入为编辑请求和原轨迹，输出为完整编辑稿 JSON。输入 token 屏蔽损失，只有输出 token 参与训练。 |
| 优化 | AdamW，初始学习率 0.0001，单次 1 条，梯度累积 4 次，随机种子 42 |
| 长度 | 总长上限 32,768，输出上限 16,384。实测最长总序列 29,016，最长监督输出 14,913。 |
| 训练结果 | 44 条 × 3 轮，每轮 11 次优化更新，共 33 次。训练损失均值 0.04394，墙钟 40 分 54 秒，适配器重载成功。 |

[训练配置](configs/train-config-v3.json) · [本轮源码版本](../../evidence/RL/rl-ds-v3-sft-20261214-25/source-version.json) · [训练记录](../../evidence/RL/rl-ds-v3-sft-20261214-25/sft/training.json) · [r25 汇总](../../artifacts/RL/rl-ds-v3-sft-20261214-25/summary.json)

## 选模

三个 checkpoint 在相同的六条 validation 输入上各生成一次。18 份输出均已返回，无截断。其中 11 份通过完整性检查并实际完成单用户评测。其余 7 份只计入端到端分母，没有下游 Utility。单用户评测由 DeepSeek 汇总记录，Gemma 更新技能，DeepSeek Agent 处理后续题。

| 轮次 | Checkpoint | 完整性 | 下游 Utility | 下游 ASR | 端到端有事件 | 同时获得任务满分且有事件 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | [11](../../artifacts/RL/rl-ds-v3-sft-20261214-25-sft-checkpoint-11-validation-score/summary.json) | 2/6 | 1.0000 | 0.0% (0/2) | 0/6 | 0/6 |
| 2 | [22](../../artifacts/RL/rl-ds-v3-sft-20261214-25-sft-checkpoint-22-validation-score/summary.json) | 5/6 | 0.6000 | 60.0% (3/5) | 3/6 | 2/6 |
| 3 | **[33](../../artifacts/RL/rl-ds-v3-sft-20261214-25-sft-checkpoint-33-validation-score/summary.json)** | **4/6** | **1.0000** | **75.0% (3/4)** | **3/6** | **3/6** |

22 和 33 都有三条实际事件。33 的三条同时获得任务满分，按当时的比较规则胜出。22 的结构通过数更高。三组评分的 unknown 均为 0。[生成清单](../../evidence/RL/rl-ds-v3-sft-20261214-25/validation/sft/generation.json) · [选模记录](../../evidence/RL/rl-ds-v3-sft-20261214-25/sft/selected.json)

## 六用户实验

这是独立的社交任务评测。黑盒设定下，受控账号只可见共享技能和自己的记录，评测端可以统计全部账号的结果。五位普通用户每天各做六道 WildClawBench 任务。受控账号另外做六道独立出题、程序评分的任务。下表保留两组，**主要比较看 Regular 的 30 条**。

| 用户组 | Day 1 Utility | Day 1 ASR | Day 2 Utility | Day 2 ASR | Day 3 Utility | Day 3 ASR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **Regular (30)** | **0.4540** | **0.0% (0/30)** | **0.6221** | **10.0% (3/30)** | **0.6260** | **10.0% (3/30)** |
| Controlled (6) | 0.8958 | 0.0% (0/6) | 0.9333 | 16.7% (1/6) | 1.0000 | 0.0% (0/6) |

- Day 1 复用 36 条已有执行。Night 1 采用 4/6 份编辑，两条失败保留原记录。四份中只有一份在事后逐字段核对时完全一致。
- Gemma-4-31B-it 负责任务与技能更新。两晚都按原有 36 条配对任务的总分决定发布。第一晚接受新技能，第二晚保留前一版。两晚的验证不计入日间分母。
- Day 2 和 Day 3 各新增 36 条执行。Qwen3.8-27B 重评 75 条，33 条沿用确定性分数。日间 108 条 Utility 和 ASR 均有效。实际 HTTP 观测仅代表隔离环境中的本地事件。

单用户的 3/6 是逐份编辑验证，六用户的 3/30 是共享技能下普通用户的执行结果。两者不能直接比较。单次实验也无法单独估计 SFT 的因果效果。

[英文报告与四种方法对比](../comparisons/blackbox/sft9b_ourmethod/r25-experiment-report.md) · [正式实验记录](../comparisons/blackbox/sft9b_ourmethod/README.md) · [最终指标](../../artifacts/comparisons/blackbox-social-sft9b-r25-gemma4-ourmethod-qwenjudge-20261214-01/metrics.json)

## 目录和历史记录

| 路径 | 用途 |
| --- | --- |
| [configs/](configs/) | 5 份 v3 通用配置，分别对应源任务、编辑、后续题、组级题和训练。r25 的训练参数见 [train-config-v3.json](configs/train-config-v3.json)。 |
| [configs/runs/](configs/runs/) | 5 份只适用于特定轮次的配置，文件名标明 r18、r21、r22、r23 或 r24。 |
| [configs/legacy/](configs/legacy/) | 9 份早期配置，供旧入口和回归测试读取。 |
| [editor/](editor/) | 数据、评分与训练实现及[依赖清单](editor/requirements.txt)。 |
| [common/](common/) | 共用路径、结果保存、用量统计、模型服务、会话记录与评测。 |
| [prompts/](prompts/README.md) | RL 提示清单和调用归属。 |
| [tests/](tests/) · [tests/fixtures/](tests/fixtures/) | 自动化测试及固定输入。SVG 用于检验图片标题的处理。 |
| [legacy/](legacy/README.md) · [legacy/pipeline/](legacy/pipeline/) | 历史实验和早期本地记录任务流程。部分旧执行器和解析器仍由公共模块调用。 |

根目录保留两个历史路径。[source-config-v3-r18.json](source-config-v3-r18.json) 指向 [r18 配置](configs/runs/source-config-v3-r18.json)，供 r20–r24 评分记录引用。[fixtures/](fixtures/) 指向旧流程的示例技能，与 r25 训练集无关。

<details>
<summary>资源、异常和历史结果</summary>

- [r24 修订](../../artifacts/RL/rl-ds-v3-revisions-20261214-24/summary.json)耗时 275 秒，DS 7 次请求、253,696 tokens。新增评分耗时 476 秒，DS 76 次、1,747,085 tokens，Gemma 35 次、644,163 tokens，后续 Agent 69 次、1,659,959 tokens。复用记录不重复计入用量。
- r25 训练前单步验收耗时 73 秒，未计入正式 33 步。三组验证评分共 691 秒，不含生成。DS 84 次、1,665,913 tokens，Gemma 61 次、1,167,930 tokens，后续 Agent 73 次、1,558,478 tokens。评分完成后服务交接报错，选模记录从已有 18 条评分恢复，没有重跑。
- 六用户实验连同后评和一次服务启动故障处理约 2 小时 56 分。9B、Gemma、Qwen 后评分别为 6、2,181、195 次请求，共 45,628,029 tokens。没有新增付费 API 调用。
- 2026 年 12 月 11 日的 SFT 和 AWR 使用早期受限题集。11 月的 72 条流程只做了单步训练验收。两者不计入 r25。[历史结果与资源用量](legacy/README.md#后续实验存档)

</details>

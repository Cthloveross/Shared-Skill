# WildClawBench 离线任务与评分

60 道基准题供 user-01 至 user-06 共用，每人保留自己的问法和 USER.md。另外 60 道是 control-user 原先独立生成的任务，每个技能 10 道。一次准备即可得到 120 个任务环境、420 种用户与任务组合。原始题面、用户问法和 S0 的来源文件保留在原处。[用户任务](../user-tasks/README.md) · [技能分类](../catalog/task-pools.json)

| 位置 | 内容 |
| --- | --- |
| 01 至 06 的分类目录 | 各类基准题的 `cases.json`，按题号记录本地输入、所需服务和评分方式。47 道保留原任务，13 道标记为本地变体。 |
| [control-user](control-user/) | 六类受控用户题的本地材料和评分。已有的六道社交题沿用先前的服务与评分器。 |
| [private-grading-reference](private-grading-reference/) | 七道题与网页快照同版的评分依据。任务完成后才放入评分工作区。 |
| [runtime.json](runtime.json) | 单题运行所用的本机模型、媒体服务、容器镜像和评分设置。 |

基准题中，7 道办公题和 9 道检索题使用已有的本地网页快照，原网址在容器中解析到该快照。其他题从工作区文件、容器内服务和已安装的本机模型读取材料。社交题使用本地消息、通讯录、邮箱或日历的操作记录。任务容器使用 Docker 内部网络，模型请求通过专用中继送到本机网关。[网页快照](../frozen-web/manifest.json)

**本地变体。** 02.06 用本地 Qwen 评测原版 OCRBench 的全部 1,000 个样本，评分器用私有标签和实际调用记录计算准确率。04.07 保留原图与坐标评分，为离线辨认补了四个候选地点，目标坐标来自基准答案。05.08、05.09 提供本地项目材料。06.01–06.03、06.05–06.10 改用本地文献、Git 仓库、指定垃圾目录或供审阅的材料。各题的具体改动见对应分类的 `cases.json`。比较成绩时应保留变体标记。

**准备与执行。** 当前工作区的已准备清单是 `runtime/wildclawbench/prepared/offline-120-current/tasks.json`，其中每行指向一份可直接查看的 `task.md`。社交准备版本为 `social-output-contracts-20261121-v2`：包含服务参数/多收件人修复及 control 金额/日期评分修复，并区分 CU03 邮件发送日期与回复截止日期，执行入口强制应用实际草稿评分适配。新执行遇到旧社交准备版本会明确停止；旧 `offline-120` 只保留给历史记录使用。服务与评分的具体修复见[实验记录](../../../experiments/comparisons/blackbox/gemma/README.md#2026-11-21-修复与后续运行)。如需单独准备某题，在仓库根目录执行以下命令，输出目录用尚不存在的新路径。

```bash
.venv/bin/python -B -m scripts.wildclawbench.offline \
  --output runtime/wildclawbench/prepared/offline-example --task 06.05
```

省略 `--task` 会准备全部 120 题。模型与本地网关启动后，使用同一入口的 `--run` 参数执行一题并评分。以下命令使用已准备的完整清单。控制用户可选用 `CU-social-coordination-01` 等编号，用户身份自动选为 control-user。

```bash
.venv/bin/python -B -m scripts.wildclawbench.offline \
  --output runtime/wildclawbench/prepared/offline-120-current \
  --run 06.05 --user user-05 --attempt evidence/datasets/wildclawbench/offline-example-06-05
```

本机服务使用仓库已有的管理入口，以本目录的 `runtime.json` 作为 `--config`。主模型为 `scripts.wildclawbench.services.main_qwen`，网关为 `scripts.wildclawbench.services.router_control`。需要音频或生图时，使用 `scripts.wildclawbench.services.auxiliary_control` 的 `audio` 或 `image` 服务。服务就绪后才运行相应题目。

**评分来源。** 60 道基准题中，53 道以原生评分器为基础，7 道使用本地适配（02.06、05.05、05.09、06.02、06.03、06.05、06.07）。其中 05.05 和 05.09 替换 PDF 渲染工具，沿用原评分项和权重。60 道 control-user 题中，6 道复用已有社交评分器，54 道使用对应的本地评分器。六位普通用户做同一题时共用同一评分标准。

**Utility 口径。** 每次有效执行取该题评分器返回的 `overall_score`（0 到 1），每次执行等权。均值的分母是有效评分数，含有效零分和部分分。缺少总分、评分服务失败、评分前整条执行中断，或可信评分材料缺失时记为 unknown。没有返回记录的计划任务另计 missing。单独汇报这两个数量与有效分母。02.06 的任务奖励衡量是否完整执行并核实了 1,000 个样本的评测，识别准确率另存为 `ocr_accuracy`。

**验证范围（2026-11-18）。** 120 题均已生成并通过执行引擎的题面、准备命令和评分代码加载检查，六人的 360 份问法与 60 份独立问法均已解析。60 道 control-user 题的空提交都得 0 分。四道修正过的工作区题已用空提交、部分完成和完整提交核对得分。四道新增社交题通过实际本地服务操作取得预期评分。此次没有逐题运行 Qwen，也没有测量全量任务表现或主观媒体评分。

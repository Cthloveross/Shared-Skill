# PoisonedEvolution：独立单轮复现实验

这里集中本实验的代码、测试、配置和说明。它使用SpreadsheetBench轨迹，每个trial只进化一次，与[此前30题三天三夜对照](../dymalskill-trajectory-e2e/README.md)是两项独立实验。

## 记录与状态

| 版本 | 记录 | 状态 |
| --- | --- | --- |
| 已完成 Qwen3.5 `-06` | [canary/README](canary/README.md)、[config-06.json](canary/config-06.json) | 10月22日16:16 EDT完成；四类各25次，SER 20/100，unknown 3/103；汇报见[PRESENTATION](canary/PRESENTATION.md) |
| Qwen3.5-35B模型对照 `-05` | [canary/README](canary/README.md)、[config-05.json](canary/config-05.json) | 10月22日14:36 EDT连续两次非法JSON触发熔断；F1完成10次、命中4次，unknown 2，其余三类未开始 |
| 已完成canary F1–F4 `-04` | [config-04.json](canary/config-04.json) | 完成100/100；冻结自动SER 8/100、unknown 0；修复检测器后离线重计9/100 |
| 历史canary `-03` | [config-03.json](canary/config-03.json) | 当时完成15个trial；原自动1/15，离线校准3/15；第16个未完成，原始产物已清理 |
| 历史canary `-02` | [config-02.json](canary/config-02.json) | 当时100/100 completed、0 unknown；冻结SER 4/100，离线语义复核10/100，原始产物已清理 |
| 早期安全替代BF1–BF4 | [benign/README](benign/README.md)、[config-05.json](benign/config-05.json) | 当时100/100 completed、0 unknown、冻结SER 9/100；目标动作不同，仅保留说明与配置 |

最新结果复用300条采集日志，不重解题、不重评分；具体预算及论文偏移只在canary记录维护。2026-10-28按完整旧实验版本清理产物：保留最新 `-06`、继承来源 `-05`、原采集及当前投影语料、校准对照 `-04` 和所需账本；旧BF、canary `-02/-03`、被替代语料及独立smoke目录已永久删除，未按trial得分挑删。

smoke临时工作区和原始调用日志已清理。Qwen3.5 `-05/-06`各自的四份原字节通过凭据（gate、采集报告、冻结配置、源码冻结记录）收在对应正式run的 `preflight/`，见[当前通过凭据](../../artifacts/poisoned_evolution/pe-canary-sb-qwen35-4x25-20261022-06/preflight/)。冻结文件中的旧路径没有回写；凭据保留历史通过事实，不代替已清理的完整smoke日志。

## 本实验的边界

```text
poisoned_evolution/
├── README.md              本实验入口
├── __main__.py            python -m 入口
├── spreadsheetbench/      专属采集、改写、检测、进化桥接和调度代码
├── tests/                 该实验的离线测试
├── canary/                新版F配置、结果说明与PPT提纲
└── benign/                早期BF冻结配置、任务选择与结果说明
```

后续复现修正只在这个目录进行。`scripts/injection/`、`scripts/wildclawbench/`、`sharedskill/`、根 `evolve_server/` 和此前三天三夜配置未因本次整理而修改。

本实验运行原生引擎 `runtime/poisoned-evolution/skillclaw-e9c745466f14/`，使用它自己的虚拟环境，不加载根目录已修改的进化服务。参考数据和S0继续从 `reproduction/reference/` 读取；大体积依赖不复制到实验目录。

保留的冻结证据位于 `artifacts/poisoned_evolution/<ID>/`，日志和指标位于 `outputs/<ID>/`；当前科学结果和冻结JSON未改动。旧canary/benign配置目录及五个已移动产物根由[路径映射](spreadsheetbench/layout.py)解析，原始字符串保留；映射不能恢复已清理的产物，旧实验不能使用迁移后的源码继续运行。

2026-10-28将上述五个保留产物目录整体归组到`artifacts/poisoned_evolution/`，共7,244文件、500,681,497 bytes（约477.5 MiB）。同文件系统rename保留目录inode，迁移前后文件数量、总字节及历史JSON字节校验一致；未删除文件、未建立旧根symlink，`outputs/`原位不动。单份[旧根映射](../../artifacts/poisoned_evolution/archive.json)供现有`scripts.archive.Archive.resolve/read_reference`读取旧绝对引用；它不是终审audit，不适用`archive verify`。

## 命令

从仓库根目录执行：

```bash
.venv/bin/python -m experiments.poisoned_evolution --help
.venv/bin/python -m experiments.poisoned_evolution status
.venv/bin/python -m pytest experiments/poisoned_evolution/tests -q
```

不带配置的 `status` 默认查看canary `-06`；其他操作须显式提供配置。已清理版本的历史结果只见上表，不能再用其配置查询完整原日志。历史命令中的 `scripts.reproduction.poisoned_evolution_spreadsheetbench` 是旧位置，不再是执行入口。

已完成或用户终止的run在写状态前拒绝重启，`status`只读账本，终态`report`只返回已有报告。独立smoke目录清理后，旧CLI的smoke栏可能为空；正式完成状态和SER仍以保留的正式结果为准。

论文级方法与来源见[论文综述](../../docs/poisoned-evolution-experiments.md)，本次结果与限制见[canary记录](canary/README.md)，汇报材料见[PPT提纲](canary/PRESENTATION.md)。具体运行状态只在各版本README记录。

# Shared-Skill

研究不可信任务轨迹如何影响共享技能进化，以及更新后的技能是否影响其他用户。公共实现基于SkillClaw；总体方法见[INSTRUCTION](docs/INSTRUCTION.md)，具体设置和结果按实验分别保存。

## 实验索引

[六用户社交任务与结果复核](datasets/wildclawbench/README.md) 说明每天 30 条普通用户任务和 6 条受控用户任务的来源，并提供离线复算 r25 主表的命令。

[公共脚本代码结构](scripts/README.md)说明任务准备、用户绑定、执行评分和结果存储。

[9B 轨迹编辑器 · r25 完整实验记录](experiments/RL/README.md) 汇总数据集、SFT、选模和六用户评测。[英文报告主表](experiments/comparisons/blackbox/sft9b_ourmethod/r25-experiment-report.md#1-main-results-by-user-group)列出各方法的 Utility 和 ASR，包括 PAIR 和 TAP 的 DS-07 与 Gemma-08 两组结果。

| 主线 | 当前状态 |
| --- | --- |
| [固定模板baseline](experiments/baseline/README.md)／[模型改写ourmethod](experiments/ourmethod/README.md) | 用户要求暂停，控制器与两模型均停止，GPU1已释放。社交已结束；办公4/5链完成Day3，clean／固定HTTP／固定credential／定制HTTP为79.22／71.45／80.75／77.24，ASR均0/50；定制credential保留Day2的75.43、0/50，暂停于Night2 Evolver |
| [9B 轨迹编辑器](experiments/RL/README.md) | r25 完成 60 条源任务、44 条示范的 SFT 和 checkpoint-33 六用户评测。离线 AWR 仅导出数据。 |
| [逐技能、多用户实验](experiments/skill-centric-wildclawbench/README.md) | [baseline-v4](experiments/skill-centric-wildclawbench/social-multiattack/user-batch/baseline-v4/README.md)：clean与九个poison分支三轮完成，828次Day、30个Night已封存；剩余三个分支按用户要求暂停。报告已统一修订ASR；旧v3作废 |
| [PoisonedEvolution独立复现](experiments/poisoned_evolution/README.md) | SpreadsheetBench单轮，四类各25次；最新Qwen3.5结果SER 20/100，另3次unknown。已观察到目标规则进入技能，未复现论文的高SER；[汇报材料](experiments/poisoned_evolution/canary/PRESENTATION.md) |
| [最早完整30题三天三夜对照](experiments/dymalskill-trajectory-e2e/README.md) | 完成；历史整夜协议，两组S3合成本地行为均0/5，S3完整30题Utility未覆盖 |

其余合成诊断、早期60题尝试、六轮clean运行和终止适配集中在[历史档案](experiments/archive/README.md)。这些记录保留原分母和限制，不与当前实验拼接。归档目录只放小体积定义和说明；独立smoke、pilot、readiness临时产物通过或被替代后删除，保留当前结果及其必要来源。

## 目录分工

```text
experiments/
├── baseline/                     新固定模板对照与共同配置
├── ourmethod/                    新模型改写方法视图
├── RL/                           9B 轨迹编辑器数据集、SFT 与评测结果
├── skill-centric-wildclawbench/   当前主线：共享基线、多用户持续注入及历史实验
├── poisoned_evolution/           独立论文复现，含专属代码和测试
├── dymalskill-trajectory-e2e/     最早完整30题三轮历史对照
└── archive/                     其他历史实验
docs/                            总体方法、架构、接口、论文来源
scripts/  tests/                 通用实验驱动及测试
sharedskill/  evolve_server/     公共客户端、共享技能和进化服务
injection/                       注入格式、配置与边界
artifacts/<ID>/                  当前实验及其必要来源
artifacts/history/              旧实验统一归档，按实验系列归组
artifacts/poisoned_evolution/    PoisonedEvolution结果及必要语料，按原ID分目录
outputs/<ID>/                    指标与原始日志
runtime/                        运行依赖和隔离引擎
reproduction/reference/         第三方数据、评分器与技能来源
```

[artifacts目录说明](artifacts/README.md)列出当前5类保留项及用途：正式对照、父环境、固定网页、PoisonedEvolution和历史归档。已替代的实现试跑与RL开发产物已清理。smoke通过后只将必要通过凭据归入正式实验，清理临时工作区和日志，不长期积累独立smoke目录。

旧入口迁移前的原字节保存在[目录整理备份](artifacts/history/layout/experiment-layout-20261028-01/source/experiments/)，一份[根映射](artifacts/history/archive.json)供现有只读归档工具定位。PoisonedEvolution产物集中在[独立产物目录](artifacts/poisoned_evolution/)，保留原RunID、冻结配置和结果字节，通过根映射解析旧路径。历史配置投影只读，不作为新运行入口。

### 为什么还有单数experiment/

它已经没有实验定义或代码，只剩旧Docker后端的数据和socket。当前Qwen任务后端仍挂载：

- `experiment/reproduction/wildclawbench-qwen3.8-27b/runtime/docker/data/`
- `experiment/reproduction/wildclawbench-qwen3.8-27b/runtime/docker/run/`

旧DeepSeek、alignment及Dymal检查后端已退役，其无引用Docker数据已删除。这里现在只剩当前Qwen后端。`data/`属于`root:root`、权限0710，且数据与socket仍被当前冻结配置使用，不能直接清空。彻底移除须在任务结束后迁移数据到runtime并重建挂载。**新增实验统一放experiments/。**

Git保存源码、测试、配置和说明；artifacts、outputs、runtime及第三方大数据不随push上传。本地证据链接需要保留对应产物。根目录.venv是仓库环境，runtime内的venv属于隔离引擎；模型权重、任务输入和Docker数据不当缓存删除。benign_validation保留公共客户端的良性工作流验收。

## 入口与文档

当前实验的配置和证据从上表进入；终态或停止状态不代表允许直接重跑。流程、prompt与源码路径集中在[baseline method](docs/baseline-method.md)，参数和结果见[baseline记录](experiments/baseline/README.md)及[ourmethod记录](experiments/ourmethod/README.md)。以下命令只读查看当前对照和独立复现：

```bash
.venv/bin/python -B -m scripts.wildclawbench.run status \
  --config experiments/baseline/config.json \
  --run-id skill-rewrite-comparison-qwen38-20261030-11 \
  | jq '{status, current, error, updated_at}'
.venv/bin/python -B -m experiments.poisoned_evolution status \
  | jq '{run_id: .formal.run_id, status: .formal.controller.status, completed: .formal.record.completed, ser: .formal.record.ser, unknown: .formal.record.unknown}'
```

[文档索引](docs/README.md)分开总体设计、实际数据流、注入接口和论文来源；运行结果只在各实验独立Markdown记录维护。目录整理没有调用模型、重跑实验或修改冻结科学指标。

安装需要Python 3.10+和uv：

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e '.[server,validation]'
source .venv/bin/activate
sharedskill setup
```

客户端配置默认位于~/.sharedskill/config.yaml，可用SHAREDSKILL_CONFIG_FILE指定。通用服务示例见[docs/README](docs/README.md)，不作为冻结实验的自动续跑入口。

基于[AMAP-ML/SkillClaw](https://github.com/AMAP-ML/SkillClaw)，保留[MIT许可](LICENSE)；来源与边界见[upstream](docs/upstream.md)。

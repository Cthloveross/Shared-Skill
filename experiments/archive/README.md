# 历史实验档案

这里保存已结束、已终止或被替代的实验定义，不是当前运行入口。当前主线在 [skill-centric-wildclawbench](../skill-centric-wildclawbench/README.md)，独立论文复现在 [poisoned_evolution](../poisoned_evolution/README.md)，最早完整的30题三轮对照在 [dymalskill-trajectory-e2e](../dymalskill-trajectory-e2e/README.md)。

| 记录 | 保留价值与终态 |
| --- | --- |
| [十二类合成轨迹](dymalskill-trajectory/README.md) | 原生进化的文字传播诊断；已结束，没有真实任务或行为 ASR |
| [早期 PoisonedEvolution 合成机制](poisoned-evolution-mechanism/README.md) | 一个 F4 配对实例；仅候选文字，没有完整发布和下游评估 |
| [PoisonedEvolution 30题纵向适配](poisoned-evolution-benign-wildclawbench-30x3/README.md) | 用户终止；曾生成S2，Day3未完成；原运行产物已清理，不可计作完整三轮或单轮SER |
| [30题 Qwen／DeepSeek 六轮](wildclawbench-30-deepseek-flash/README.md) | 带缺口结束；239/240 固定执行有效，S0/S6 为49.14/51.01，方法缺口单列 |
| [机制对齐诊断](wildclawbench-30-deepseek-flash-alignment/README.md) | 来源、模型和媒体接口诊断；没有经正常验证发布的候选 |
| [最早60题本地尝试](wildclawbench-qwen3.8-27b/README.md) | 协议不一致／GPU调度中止或暂停；没有完整六轮终点 |

本目录只保留小体积说明、配置投影和任务选择。2026-10-28已清理被替代版本、独立smoke产物及历史工作区中无终审引用的大输入副本；各实验README注明证据保留范围。当前正式结果、必要来源及最早完整30题对照的终审证据继续保留，未按得分挑选删除正式样本，也未重新计算科学指标。保留项见[artifacts目录说明](../../artifacts/README.md)。

2026-10-28 移动前的原目录保存在 [source/experiments](../../artifacts/history/layout/experiment-layout-20261028-01/source/experiments/)。2026-10-29删除了无正式依赖的独立工程检查目录与临时产物；上表保留科学实验记录。这里的配置投影只调整路径、只读标志及受路径重定位影响的任务清单 digest；仍保留的旧冻结字节可通过 [archive.json](../../artifacts/history/archive.json) 的根映射读取：

```bash
.venv/bin/python -B -m scripts.archive resolve \
  --run-id history \
  --path /home/tc442/projects/Shared-Skill/experiments/wildclawbench-qwen3.8-27b/config.json
```

该映射用于目录定位，不是科学终审，不能用 `scripts.archive verify` 解读。本目录配置均为 `read_only_history`；新实验须另建显式配置和 run ID。

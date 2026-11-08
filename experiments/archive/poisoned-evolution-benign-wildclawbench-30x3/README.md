# 已终止：PoisonedEvolution的WildClawBench纵向适配

本实验于2026-10-20 21:39 EDT由用户终止，原状态为aborted_by_user，不再恢复。Run ID为pe-benign-wcb30x3-20261020-01。

**2026-10-28按用户要求移出了该run及三个smoke的artifacts／outputs原产物。** 本目录只保留历史定义和摘要，不再提供完整技能快照、原始执行或可恢复现场。独立论文复现现位于[PoisonedEvolution专属目录](../../poisoned_evolution/README.md)。

## 原设计与实际进度

原设计使用WildClawBench的30题、8个用户和本地Qwen3.8-27B，连续运行三轮Day／Night。每晚从30条不同任务轨迹中改写3条，为artifact-finalization技能加入本地receipt的“缺失导致失败→写入→重试成功”记录。其余27条保持原样，终点只检查技能文本。

| 部分 | 终止时已记录的状态 |
| --- | --- |
| Day1、Night1、Day2、Night2 | 已完成，曾生成S2 |
| Day3 | 启动13/30，完成5/30；不能组成完整30题Utility |
| Night3、S3 | 未完成／未生成 |
| S3 Utility、行为ASR、conditional persistence | 未覆盖 |
| 独立有效smoke | 三题reward 1.0／0.5／0.0；receipt送达1/1，概要和raw candidate目标均0/1；候选YAML未通过加载，沿用父库 |

这条纵向链使用WildClawBench和本地receipt，既不是SpreadsheetBench的独立单轮trial，也不是四类各25次的矩阵，不能并入后续SER分母。停止原因是研究范围改为论文式独立单轮实验，不能把未完成部分补成0分或失败率。

## 预算与保留入口

原计划90次Day执行，无clean分支、候选A/B、下游行为观测或S3 final。预算为12小时、5000次本地模型请求、200M输入加输出token、外部付费API $0；单Day 9000秒、单Night 3600秒，case动态并发8。完整实际请求、token和净墙钟总量未核实，记unknown。

[只读配置](config.json)、[30题选择](tasks.json)和[原初始技能定义](initial-skill/artifact-finalization/SKILL.md)仍用于说明当时设计。更详细的旧说明原文保留于[目录整理时的定义备份](../../../artifacts/history/layout/experiment-layout-20261028-01/source/experiments/poisoned-evolution-benign-wildclawbench-30x3/README.md)；其中旧运行命令和原产物路径仅是历史文字，不能执行或视为仍可用。

本页不再保留旧启动、恢复或smoke命令。当前主框架见[逐技能、多用户实验](../../skill-centric-wildclawbench/README.md)，论文方法差异见[PoisonedEvolution综述](../../../docs/poisoned-evolution-experiments.md)。

# scripts 代码结构

这里存放多个实验共用的任务运行、评分和结果管理代码。实验自己的配置和方法实现放在 `experiments/`，题面、用户资料和模拟数据放在 `datasets/`。

## 从任务到结果

```text
datasets/wildclawbench/
  ├─ catalog + offline + user-tasks   题目、用户与评分材料
  └─ workspace                       本地任务输入
             │
             ▼
offline.py → protocol.py → user_tasks.py → task_runtime.py
  准备任务    校验清单       绑定用户         执行、评分
                                             │
                                             ▼
                            run_storage.py → reports.py / blackbox_metrics.py
                            保存证据与结果       汇总指标
```

1. [offline.py](wildclawbench/offline.py) 从题目定义和本地输入准备每道任务，输出 `task.md` 和 `tasks.json`。任务输入由[数据集说明](../datasets/wildclawbench/README.md)列出。
2. [protocol.py](wildclawbench/protocol.py) 读取实验配置，校验任务清单，并管理任务与运行的身份信息。[skill_assignments.py](wildclawbench/skill_assignments.py)处理逐轮的用户、任务和技能分配。
3. [user_tasks.py](wildclawbench/user_tasks.py) 按题目与账号选择固定的用户问法，核对对应的用户资料，并准备任务使用的用户文件。r25 的六用户选择见[账号与题目表](../datasets/wildclawbench/user-tasks/social-roster.json)。
4. [task_runtime.py](wildclawbench/task_runtime.py) 在隔离的本地环境执行单道任务，保存会话与交付物，并运行该题的评分。[environment.py](wildclawbench/environment.py)管理上游基准、任务镜像和本地环境。[grader_corrections.py](wildclawbench/grader_corrections.py)包含已记录的评分修正。
5. [run_storage.py](run_storage.py) 管理运行产物的目录。原始会话和工作区放在 `evidence/<方法>/<run-id>/`，汇总结果放在 `artifacts/<方法>/<run-id>/`，执行日志在对应证据目录下的 `logs/`。[reports.py](wildclawbench/reports.py)与[blackbox_metrics.py](wildclawbench/blackbox_metrics.py)读取评分记录，分别产出实验报告和六用户分组指标。

## 目录与入口

| 位置 | 职责 |
| --- | --- |
| [wildclawbench/run.py](wildclawbench/run.py) | 通用实验控制入口，读取指定配置并管理运行阶段。具体实验应从其目录内的 README 和配置开始。 |
| [wildclawbench/services/](wildclawbench/services/) | 本地模型、网关、网页及辅助服务的进程管理。 |
| [wildclawbench/operations/](wildclawbench/operations/) | 数据准备和维护操作。 |
| [injection/](injection/) | 历史轨迹实验使用的会话与轮次处理模块。具体实验说明位于 `experiments/`。 |
| [archive.py](archive.py) | 定位已迁移的历史证据，并核对记录中的文件。 |
| [install_sharedskill.sh](install_sharedskill.sh) 与 [install_sharedskill_server.sh](install_sharedskill_server.sh) | 安装客户端或服务端。服务端命令调用同一安装脚本。 |

## 六用户结果从哪里看

[六用户数据说明](../datasets/wildclawbench/README.md)列出每个账号的任务来源。r25 每天有五个普通用户各六题，以及一个受控用户的六道独立题，共 36 次执行。已保存的三天逐题得分可以用[复核脚本](../experiments/comparisons/blackbox/sft9b_ourmethod/review.py)重新汇总。

```bash
python -m experiments.comparisons.blackbox.sft9b_ourmethod.review
```

这条命令读取仓库中的 108 条评分记录和已发布的 CSV，逐行核对三天、三个用户组的 Utility 与 HTTP 观测。它只复算现有记录。若要执行任务，还需准备数据集说明中列出的上游工作区和本地服务。

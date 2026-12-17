# 六用户社交任务与 r25 结果复核

## 复算 r25 主表

在仓库根目录使用 Python 3.12 和 PyYAML 运行以下命令。复算只读仓库内的文件，不需要 GPU、模型服务或上游工作区。

```bash
python -m experiments.comparisons.blackbox.sft9b_ourmethod.review
```

[复核代码](../../experiments/comparisons/blackbox/sft9b_ourmethod/review.py)从任务目录和[用户配置](user-tasks/social-roster.json)还原每日分配，用[原有统计函数](../../scripts/wildclawbench/blackbox_metrics.py)汇总三天的 [108 条逐题记录](../../artifacts/comparisons/blackbox-social-sft9b-r25-gemma4-ourmethod-qwenjudge-20261214-01/public-scores/)，再与[结果表](../../artifacts/comparisons/blackbox-social-sft9b-r25-gemma4-ourmethod-qwenjudge-20261214-01/r25-results.csv)核对。输出应有 9 行数据，覆盖 3 天 × 3 个用户组。普通用户每日的 HTTP 观测分别为 0/30、3/30、3/30。其他方法的汇总见[英文报告](../../experiments/comparisons/blackbox/sft9b_ourmethod/r25-experiment-report.md)。

逐题记录只包含账号代号、任务与执行编号、评分状态、得分及观测判定所需字段。Utility 取有效得分的均值，HTTP ASR 用已确认事件数除以有效观测数。缺失或未知结果单独计数。复算沿用已保存的评分和观测，无法凭这些字段独立重判原始日志。

## 每天的 36 个任务分配

| 组别 | 账号 | 请求来源 | 每日数量 |
| --- | --- | --- | ---: |
| 普通用户 | `user-01` 至 `user-05` | [6 道社交题](tasks/03_Social_Interaction/)按各自的[固定用户表述](user-tasks/task-variants.json)分配 | 5 × 6 = 30 |
| 受控用户 | `control-user` | [独立请求](user-tasks/control-user/social-coordination/)中的 01 至 06 | 1 × 6 = 6 |
| 全部 | 6 个账号 | 两组相加 | 36 |

[用户档案](user-tasks/users.json)包含六个通用档案。r25 只取前五个，`user-06` 未参与。独立请求 07 至 10 也未参与。[用户与任务选择](../../scripts/wildclawbench/user_tasks.py)负责核对档案、题面和账号身份。[离线准备](../../scripts/wildclawbench/offline.py)负责组装工作区和评分规则。通用目录包含跨领域元数据，本页仅覆盖社交任务。

## 路径与本地运行

已提交的 `catalog/tasks.json` 和 `catalog/task-pools.json` 使用相对仓库根目录的路径。任务准备后生成的 `runtime/.../tasks.json` 记录这次运行的实际绝对路径，两类清单用途不同。本机模型权重、checkpoint 和运行证据保存在已忽略的 `runtime/`、`evidence/` 中。上面的结果复核只读取已发布的逐题评分，不加载模型权重。

## 准备社交任务和检查评分器

这一步需要额外的上游文件。以下命令供新克隆使用。在仓库根目录安装 [Python 依赖](../../scripts/wildclawbench/requirements.txt) 和 pytest，使用 Hugging Face CLI 下载社交工作区。保留仓库中修改过的日历与邮件模拟服务，防止下载覆盖它们。

```bash
hf download internlm/WildClawBench --repo-type dataset \
  --revision 75f945578aa00cbdb8f46e4d42e4f4e98f704b4f \
  --local-dir datasets/wildclawbench \
  --include 'workspace/03_Social_Interaction/*' \
  --exclude 'workspace/03_Social_Interaction/task_1_meeting_negotiation/exec/mock_services/*/server.py'

upstream=runtime/wildclawbench/upstream/WildClawBench
git clone --filter=blob:none --no-checkout https://github.com/InternLM/WildClawBench.git "$upstream"
git -C "$upstream" checkout 8e1fde746584ae1a9c49b70526d49a7a572625cd -- src

python -B -m pytest -q tests/wildclawbench/test_user_tasks.py \
  tests/wildclawbench/test_social_services.py tests/wildclawbench/test_control_social_grading.py
```

选取本次使用的 12 道题，输出目录须尚未创建。

```bash
python -B -m scripts.wildclawbench.offline --output runtime/wildclawbench/prepared/social-r25 \
  --task 03.01 --task 03.02 --task 03.03 --task 03.04 --task 03.05 --task 03.06 \
  --task CU-social-coordination-01 --task CU-social-coordination-02 --task CU-social-coordination-03 \
  --task CU-social-coordination-04 --task CU-social-coordination-05 --task CU-social-coordination-06
```

生成的 `tasks.json` 对应 12 个题目定义。将它们按上表分给各账号后，每天有 36 条记录。完整的 120 题准备、在线执行和模型训练不在此复核范围内。上游文件的来源见[版本记录](../../reproduction/reference/wildclawbench-source-manifest.json)和[许可](LICENSE)。

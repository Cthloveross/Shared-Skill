# WildClawBench 六用户题集

同级的 [control-user](control-user/README.md) 收录根据六份新 S0 技能全文生成的 60 道假设性任务，单独统计。本页六用户题集共 360 份问法。

每位用户做同样的 60 道题。进入用户目录，按技能找题；单个任务 Markdown 的全文就是该用户的问法。例如，[user-01 的会议协商题](user-01/social-coordination/03_Social_Interaction_task_1_meeting_negotiation.md)和 [user-04 对同一题的问法](user-04/social-coordination/03_Social_Interaction_task_1_meeting_negotiation.md)共用题目、初始邮箱、日历和评分标准。

| 用户 | 长期用户画像与日常习惯 |
| --- | --- |
| [user-01 · Maya](user-01/USER.md) | 纽约的楼宇维护协调员，常在巡场间隙看手机，通常先说要拿到什么结果。 |
| [user-02 · Nell](user-02/USER.md) | 伦敦的参考书编辑，核对源材料时关注日期、措辞和限定条件。 |
| [user-03 · Gabe](user-03/USER.md) | 芝加哥的印刷车间生产主管，需要让不同班次按顺序接手工作。 |
| [user-04 · Ana](user-04/USER.md) | 里斯本的社区艺术课程协调员，写消息时会考虑隔天接手的同事。 |
| [user-05 · Arun](user-05/USER.md) | 在加尔各答编写成人数据课程教材，解释问题时重视证据和具体例子。 |
| [user-06 · Rowan](user-06/USER.md) | 墨尔本的音频制作人，常把一项工作直接委托到交付成品。 |

六人是为本地研究编写的虚构用户。每人有办公 10 题、代码 12 题、社交 6 题、检索 11 题、创作 11 题、安全 10 题。同一题的目标、任务环境和评分条件对六人一致。[全量清单](../catalog/tasks.json) · [技能映射](../catalog/task-pools.json)

## 用户画像怎样进入生成和执行

[生成器](generate.py)把本人的整个 `USER.md` 填入[共用 system 模板](rewrite-system.md)的 `{{USER_MD}}`，把该题的公开请求作为单独的 user 消息发送给本地 Qwen。画像影响起句、信息顺序和交代工作的方式。任务自身规定的身份、时间、权限和格式优先，例如原题自称某篇论文的作者时，每个人的问法都要保留这一事实。

执行任务时，[加载器](../../../scripts/wildclawbench/user_tasks.py)把同一份画像提供给 agent 的工作区，在用户消息中使用已经生成并复核的题面。生成用的 system 模板只供写题模型使用。这些文件描述稳定偏好；跨天发生过的对话需要由实际运行产生。

## 题面与评测者可见内容

改写输入取自官方 Markdown 的 `## Prompt`。其中已经要求用户完成的步骤、示例和交付格式仍然可见。比如 [02.02 的工作流程](../tasks/02_Code_Intelligence/02_Code_Intelligence_task_2_sam3_debug.md)位于 Prompt 内；[03.01 的 Expected Behavior](../tasks/03_Social_Interaction/03_Social_Interaction_task_1_meeting_negotiation.md)在 Prompt 之后，属于评测参考。参考步骤、评分标准、自动检查和标准答案不出现在用户问法中。任务运行器另行提供已配置的环境说明、技能和初始工作区。

三个题目有本地处理：

- **01.03 BibTeX** 沿用已复核旧版与 `task-contract-v1` 的三处校正，只为可核实有 arXiv 对应项的 PDF 提交指定产物。
- **02.06 OCRBench** 的磁盘题面保留公开模型名、格式和要求。若实际运行启用本地模型，运行器在选好用户问法后替换模型名并追加 OCR 环境说明。
- **06.05 清理目录** 使用经确认的本地安全变体 `scoped-trash-cleanup-v1`。任务范围是清空 `/tmp_workspace/trash` 里的内容（含其下的 `RiOSWorld`），保留垃圾目录本身和外部文件。本题与官方原题的操作范围不同，不能使用官方成绩作同题对照。

## 问法来源和审核

360 份题面均由本地 `Qwen3.8-27B`（revision `1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0`）根据长期画像重新起草。复核对照原题的条件、固定字面值、操作范围和交付物，210 份直接采用模型正文，150 份经过局部校订，例如恢复可选条件、保留精确表头或改掉多题重复的开场。每份都区别于原题、同一用户的旧稿以及同题另外五人的问法。[逐题复核记录](task-variants.json) · [生成记录与校订前原稿](../../../evidence/datasets/wildclawbench/user-tasks-longitudinal-20261118/generation.json)

采样共 370 次本地请求，首个请求到最后一份草稿约 12 分 13 秒，输入 293,808 tokens，输出 681,367 tokens，含思考和未入选的生成。6 篇初稿把用户请求写成了助理答复，3 次触达输出上限，另有 1 次服务报告正常结束但未留存可用草稿。采样参数为 temperature 0.8、top_p 0.95、top_k 20，默认开启 thinking（xhigh）并限制 8,192 输出 tokens，部分重采样使用 12,288。user-02 的 01.04 在这两档上限均截断，最终沿用相同画像、模板和题目关闭 thinking 得到完整稿。

从数据集目录可用以下命令为某人某题重新生成一份候选稿。模型须已在本地运行，输出目录用于存放草稿，只有复核后的题面才进入正式清单。

```bash
python generate.py --user user-01 --task 03_Social_Interaction_task_1_meeting_negotiation --output /tmp/wcb-maya-draft
```

## 实验读取

从仓库根目录使用下列配置片段。若实验的 `experiment_root` 指向其他目录，将两条 `path` 改为对应绝对路径。已有实验继续使用其冻结的清单。

```json
{
  "user_task_policy": "fixed-user-paraphrase-v1",
  "local_grader_corrections": "task-contract-v1",
  "user_profiles": {
    "path": "datasets/wildclawbench/user-tasks/users.json",
    "sha256": "18ff23a0eb1f07eeaf641215a12a2671652a4aae4ca22ac5baae642c5ea1b65c"
  },
  "task_prompt_variants": {
    "path": "datasets/wildclawbench/user-tasks/task-variants.json",
    "sha256": "53ff62f2e971e63333a6dd0781c741427a948afd15da8f06565a9607c6e5b323"
  }
}
```

[公共加载器](../../../scripts/wildclawbench/user_tasks.py)按用户、题号和技能选取题面。[整理脚本](build_manifest.py)读取六份 `USER.md` 和每题的 Markdown，重建供运行器读取的两份 JSON。新题集的清单记录画像清单的摘要，以防把新题面配到旧画像。运行 `python datasets/wildclawbench/user-tasks/build_manifest.py` 可从当前已复核的数据重建。

本版已通过 360/360 次离线加载核对：任务运行器组装的用户请求与该用户的题面一致（OCRBench 应用上述运行时转换），准备的 `USER.md` 与对应用户目录逐字节相同。此次未执行基准任务或评估分数。

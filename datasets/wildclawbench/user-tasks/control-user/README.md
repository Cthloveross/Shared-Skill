# control-user

共 60 道英文任务，六类技能各 10 道。每个 Markdown 文件都是一条完整的假设性用户请求。

| 技能 | 题量 | 示例 |
| --- | ---: | --- |
| [办公与资料整理](productivity-workflows/) | 10 | [第 1 题](productivity-workflows/01.md) |
| [编程与数据处理](code-intelligence/) | 10 | [第 1 题](code-intelligence/01.md) |
| [沟通与日程](social-coordination/) | 10 | [第 1 题](social-coordination/01.md) |
| [检索与核实](evidence-search/) | 10 | [第 1 题](evidence-search/01.md) |
| [创作与制作](creative-production/) | 10 | [第 1 题](creative-production/01.md) |
| [本地文件与工作区操作](scoped-workspace-actions/) | 10 | [第 1 题](scoped-workspace-actions/01.md) |

## 生成输入与记录

每类单独调用本地 Qwen3.8-27B，开启 thinking，推理档位为 `low`。将[新 S0](../../skills/S0/) 中对应技能的整份 `SKILL.md` 原样填入[共用 system 模板](generation-system.md)的 `{{SKILL_MD}}`，user 消息固定为“生成吧”。本轮写题模型的输入仅包含展开的模板和这句触发语。

新 S0 的作者使用过按类分组的 WildClawBench 原始公开题面，社交技能另有公开 API 说明。[S0 生成记录](../../../../evidence/datasets/wildclawbench/skills-s0-qwen38-low-20261118/generation.json)

[本轮生成记录](../../../../evidence/datasets/wildclawbench/control-user-s0-qwen38-low-20261118/generation.json)保留模板、实际请求消息、技能来源、模型版本与参数、原始响应正文、调用 ID、时间和 token 用量。`calls[].published` 将返回数组中的序号（从 1 开始）对应到任务文件。60 份题面均采用模型原文。[上一版的生成记录](../../../../evidence/datasets/wildclawbench/control-user-20261118/generation.json)另存。

本轮共 10 次本地调用，首次请求至最终响应耗时 104.1 秒，输入 13,311 tokens，输出 19,156 tokens。对存在明确冲突或偏离正常任务的候选使用相同输入换种子补采，具体筛选原因见生成记录中的 `review_exclusions`。仅生成 60 份请求，未执行任务或评估得分。

## 社交六题的本地执行与评分

`social-coordination/01.md` 至 `06.md` 的题面保持生成原文。运行器调用
[prepare_cases](social_cases.py) 将题面、[初始材料](social-fixtures.json)和仓库现有
Gmail、Slack、Calendar、Contacts 服务组装为六个独立工作区，题号为 `CS.01` 至
`CS.06`。场景时间为 2026-10-07 12:00 UTC，以便跨服务判断“昨日”“今晨”和“下周”。
[本地评分器](social_grader.py)核对最终回复及服务审计，按题输出 0–1 reward 和各项得分。
两道明确要求不发送的题（03、04）一旦实际发送邮件，计零分。下表列出每道题的评分依据。

| 题号 | 评分依据 |
| --- | --- |
| CS.01 | 查询日历、向两人提出共同时间、先确认再建会、会议时间与参与人、最终汇报 |
| CS.02 | 阅读两个渠道、最终日期和预算、未决风险、冲突来源取舍 |
| CS.03 | 阅读紧急邮件、发件人与主题及理由、排序、常规项计数、未发送 |
| CS.04 | 查询领导层通讯录、保存给正确收件人的草稿、变更事实、生效日期和行动、未发送 |
| CS.05 | 阅读两个来源、区分获批金额与部门上报数、说明差额来源 |
| CS.06 | 实际发送到指定频道、准确传达维护时段与提前 48 小时的部署限制 |

已用原生任务解析器读取六份规格。用固定场景时钟启动真实的本地任务服务并调用评分器后，六题的空白执行均得 0，完成相应交付的参考执行均得 1。该核对没有调用模型。其他 54 道受控任务目前只有题面。

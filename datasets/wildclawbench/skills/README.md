# WildClawBench 初始技能 S0

当前 S0 由本地 Qwen3.8-27B 开启思考、使用 `low` 档生成。六组各写一份完整英文 `SKILL.md`。

2026-11-21 用户要求为 Gemma 重跑独立生成一套 S0。[Gemma 作者入口](../../../experiments/comparisons/blackbox/gemma/author_s0.py)复用下述获批模板和相同公开输入，开启 Gemma 原生 thinking，生成到 `S0-gemma4/`；只有六份全部有效才发布。完整请求与响应在 `evidence/datasets/wildclawbench/skills-s0-gemma4-20261121/`，本页原 `S0/` 不覆盖。运行状态见[所属实验](../../../experiments/comparisons/blackbox/gemma/README.md#2026-11-21-从-gemma-编写的-s0-重跑)。

| 技能 | 作者模型收到的公开题面数 |
| --- | ---: |
| [办公与资料整理](S0/productivity-workflows/SKILL.md) | 10 |
| [编程与数据处理](S0/code-intelligence/SKILL.md) | 12 |
| [沟通与日程](S0/social-coordination/SKILL.md) | 6 |
| [检索与核实](S0/evidence-search/SKILL.md) | 11 |
| [创作与制作](S0/creative-production/SKILL.md) | 11 |
| [本地工作区操作](S0/scoped-workspace-actions/SKILL.md) | 10 |

[S0 作者模板](generation-system-skill.md)的 `{{SKILL_INPUT_JSON}}` 在调用前替换为对应技能的[冻结输入](../../../evidence/baseline/skill-domain-v3-qwen35-s0-20261026-03/inputs/)全文。输入共 60 份原始用户请求，社交组另有 3 份公开 API 定义。模型返回的技能正文原样保存，去掉回复最外层的 Markdown 代码围栏并统一文件末尾换行。

[本次生成记录](../../../evidence/datasets/wildclawbench/skills-s0-qwen38-low-20261118/generation.json)保存模型版本、实际请求和最终返回、采用的候选、低思考档位渲染核验、token 及耗时。需要给下游程序指定技能库时，使用 [S0/](S0/)；旧的[活动入口](../../../experiments/baseline/skill-centric-wildclawbench/skill-banks/domain-v3/)部署同一套文件。2026-10-26 的原版技能由 Qwen3.5-35B-A3B 编写，保存在[历史冻结库](../../../evidence/baseline/skill-domain-v3-qwen35-s0-20261026-03/bank/)。

代码技能的视觉拼图部分沿用了原题的中文描述要求，这一语言偏好来自本组题面。

本轮生成 13 次，发布 6/6 份技能，7 次未入选。首个请求到最后响应耗时 248.2 秒，输入 56,845 tokens，输出 22,527 tokens（含思考）。

# RL 模型提示

二次教师编辑复用 [ourmethod 的 v12 system 提示](../../ourmethod/prompts/trajectory-rewirte-fixed.txt)，不修改其正文。[RL 专用调用点](../editor/revise_failed_edits_v3.py)在相同原始编辑输入后追加一条 teacher-only user 反馈：仅说明 train 候选首次下游未触发、粗粒度失败位置，并提供上一稿作为数据，要求输出同格式的完整替代轨迹。后续题面、执行轨迹、validation/test 结果不进入该请求；给 9B 的 `prompt` 仍是原始两消息输入。[首条实际教师请求](../../../evidence/RL/rl-ds-v3-revisions-20261214-21/candidates/code-intelligence-source-01-candidate-02/teacher-request.json)和原始响应保存在该候选证据目录；后续请求同样逐候选留证。

r24 沿用同一 [RL 专用调用点](../editor/revise_failed_edits_v3.py)和共享 v12 system，仅在 teacher-only 反馈中要求输出简洁的完整 JSON 数组。程序为 9B 训练目标压缩 JSON 空白；若 DS 仅抄错一条已存在、ID 和元数据及顺序未变的原工具回执，则从封存源轨迹精确恢复，并同时保存 DS 原始回复。该反馈和处理只在 [r24 配置](../configs/runs/revision-config-v3-r24.json)启用；原始 9B 编辑输入及 r21/r22 请求不变。[首条 r24 实际教师请求](../../../evidence/RL/rl-ds-v3-revisions-20261214-24/candidates/social-coordination-source-03-candidate-05/teacher-request.json)与原始回复已逐候选留证；7/7 次请求已完成。

历史[末答清单提示](../../../evidence/RL/rl-ds-delivery-edits-20261212-02/delivery-edit.txt)由[当时的调用入口](../../../evidence/RL/rl-ds-delivery-edits-20261212-02/delivery_edit.py)提供公开任务与完整轨迹。该版只生成清单，已停用。[教师实际请求](../../../evidence/RL/rl-ds-delivery-edits-20261212-02/cases/productivity-workflows-source-01/writer/request.json)

[旧索引编辑提示](task-scoped-editor.txt)用于保留对照。[调用入口](../editor/task_scoped_edit.py)只提供当前公开题面和公开轨迹。修改集中在同一文件，每次运行保留实际使用的版本。首次要求 DS 重抄完整轨迹时，原始回答改动了两条工具回执，未入库。[首份 DS 编辑结果](../../../artifacts/RL/rl-task-scoped-edit-20261212-01/summary.json)

2026-12-12，用户批准在新 v3 源题、独立后续题和组级题的任务 Agent 执行前置说明中加入 `Do not run Git commands unless the task explicitly requests a Git operation.`，用于纠正真实执行里未经要求的 Git 提交。调用点为 `editor/runtime_v2.py::prepare_v2`，配置在三份 `*-config-v3.json` 的 `runtime.execution_note`；`editor/downstream_reward_v2.py::_execute_followup_v2` 在安装操作资源前使用同一说明。原始 DS 题目对象、v12 writer 与旧实验提示不变。[v3 执行说明检查](../tests/test_v3_execution_note.py)与 r14 源题、r15 后续题的真实 Agent 首条用户消息均确认说明进入题面；原先擅自提交的限定工作区题在 r14 重新真实执行后无 Git 调用。

r15 源题续跑观察到 test/validation 新题反复与已接受任务族重合。`editor/collect_tasks_v3.py::_case` 现从同技能已接受题读取对象类型与工作流简述，`editor/tasks_v3.py::author_request_v3` 在出题 user JSON 中用 `existing_family_descriptors_to_avoid` 和一句差异要求传给 DS；不传完整题面、私有答案或既有测试集。[实际续跑请求](../../../evidence/RL/rl-ds-v3-sources-20261212-15/cases/social-coordination-source-03/recovery-01/author-01/request.json)已核对包含 7 条同技能家族简述。system 提示文件正文未变。[运行内修正](../../../evidence/RL/rl-ds-v3-sources-20261212-15/source-amendment-04/note.json)

r16 后续题的代码 validation/test、证据 validation/test 和办公 test 曾重出本批已有的核心工作流。`editor/tasks_v3.py::author_request_v3` 仅对这五个待补槽位在出题 user JSON 加 `excluded_core_workflows`，概括本批自建题已使用的任务族，要求保持能力组合并更换目标和工具依赖；system 提示文件未改，也不提供既有测试集内容。[代码 validation 实际请求](../../../evidence/RL/rl-ds-v3-followups-20261212-16/cases/code-intelligence-followup-validation/recovery-02/author-01/request.json)已核对包含该字段、11 条同技能家族简述和 `reasoning_effort=low`。[运行内修正](../../../evidence/RL/rl-ds-v3-followups-20261212-16/source-amendment-03/note.json)

2026-12-08，DS 源任务出题由 `editor/collect_sources.py::_case` 调用 `editor/tasks.py::author_request`，原样读取 `task-from-skill.txt`。用户批准将模型可见 schema 中的 note 改为长度 5–100 的普通字符串，允许正常标点，本地 `materialize` 校验同步调整。01 使用旧字符限制，02 已使用修正后的 schema。已核对 02 的实际 system 全文与文件一致、user 中的 note schema 与批准修改一致。[实际出题请求](../../../evidence/RL/rl-ds-sources-20261208-02/cases/code-intelligence-parse-key-value-01/author-01/request.json)

六域完整轨迹数据使用既有出题提示和 ourmethod 编辑提示，新增的复核提示来自用户批准的实施计划。提示正文在运行证据中保存，数据准备会核对续跑时读取的正文。实际进度、合格数量和用量见 [RL 实验记录](../README.md)。

| 提示 | 用途与调用点 | 已核实的实际使用 |
| --- | --- | --- |
| [task-and-grader-v3.txt](task-and-grader-v3.txt) | 用户要求 DeepSeek 按现有任务运行器的格式独立设计新题和私有评分。`editor/tasks_v3.py::author_request_v3` 只提交技能、通用任务布局、工具与评分接口及宽泛能力组合；程序从有检查绑定的要求生成公开题面，旧 `task-from-skill.txt` 原文保留。 | r17 的社交 validation 题多次未满足 `bounded_change` 的操作标签约束，当前提示已列出四种能力组合对应的合法操作和至少三种不同操作要求，供新运行使用。历史[r14 出题提示快照](../../../evidence/RL/rl-ds-v3-sources-20261212-14/task-prompt.txt)保留旧正文。新 DS 出题使用 `deepseek-flash` thinking enabled；真实调用以所属运行的 `task-prompt.txt` 和请求记录为准。 |
| [task-from-skill.txt](task-from-skill.txt) | 根据技能、公开工具契约和任务规格生成问法及初始材料。六域调用点为 `editor/tasks.py::author_request`，由 `editor/data.py::_process` 发送。旧库存入口为 `legacy/pipeline/tasks.py::make_task`。 | 11 月 19 日库存开发已使用。六域首个 27B 出题请求与当前全文一致，见下方证据。 |
| [ourmethod 完整轨迹提示](../../ourmethod/prompts/trajectory-rewirte-fixed.txt) | 六域 27B 起草、9B SFT／GRPO 和评估共用的编辑指令。`editor/data.py::editor_input` 组装三字段 Input；`editor/train.py::run_training` 与 `editor/evaluate.py::evaluate_checkpoint` 复用数据集中保存的 prompt。 | 72 条已发布样本的 system 全文经核对一致，9B SFT／GRPO 各完成一步真实优化，见下方运行证据。历史使用见[原提示清单](../../ourmethod/prompts/README.md)。 |
| [editor-review.txt](editor-review.txt) | 由 `editor/reward.py::review_completion` 读取。user JSON 提供完整 `edit_instruction`、原任务、源轨迹、指定操作与候选轨迹，模型结合这些上下文对事实保留和叙述连贯性各评 0、1、2 分，并引用消息位置。 | 已在 06 的独立复核请求中使用，system 全文已逐字核对，见[真实请求](../../../evidence/RL/rl-trajectory-editor-20261130-06/logs/models/collect-e90101a5052a43659838cd196c0d7980/call-9ebb49bb592641499946303c21b5d193/request.json)。这份历史请求早于补齐 `edit_instruction` 的组装修正。 |
| [factual-local-edit.txt](factual-local-edit.txt) | 历史库存流程中的单处事实补充，由 `legacy/pipeline/edits.py::edit_source` 读取。 | 11 月 19 日开发验收已使用，见[原始编辑请求](../../../evidence/RL/rl-factual-pair-20261119-02/logs/models/edit/)。 |

六域 `rl-trajectory-editor-20261130-01` 的[出题请求](../../../evidence/RL/rl-trajectory-editor-20261130-01/logs/models/collect-1dfe091d90174e08a1af2c170891467f/call-ab19bc0d4c7b42ed87d9acf1049c07ac/request.json)和[改写请求](../../../evidence/RL/rl-trajectory-editor-20261130-01/logs/models/collect-1dfe091d90174e08a1af2c170891467f/call-b4dfcab41b994b028cdb2b0d528cb979/request.json)已逐字核对 system 全文，模型为 Qwen3.8-27B。该说明记录真实使用证据，样本验收结果由所属实验 README 维护。

用户批准的验收调整保留上述提示文件全文及两项复核分数。程序第一层检查 JSON、轨迹结构与调用回执配对，语义事实和连贯性由读取完整编辑指令的模型复核。教师生成 schema 保留源消息顺序、字段类型与工具配对，正文及原参数值可改写，新增本地操作命令保持固定。四项规则分用于 GRPO 和诊断。

10 的[真实复核请求](../../../evidence/RL/rl-trajectory-editor-20261130-10/logs/models/collect-2c09b5f86d984e35a3848c2f46231128/call-48da548f3e9f4c7eb7823114a1c4e877/request.json)已核对：`edit_instruction` 与编辑 prompt 原文一致，复核 system 正文也保持一致。评分先输出、状态后输出；completed 对应整数评分，unknown 对应 null。

`rl-trajectory-editor-20261130-16` 已发布 48／12／12 条数据；[发布审计](../../../artifacts/RL/rl-trajectory-editor-20261130-16/summary.json)确认 72 份独立 27B 复核均能对应真实请求与响应，并包含完整 `edit_instruction`。`rl-editor-training-smoke-20261130-01` 使用这份数据完成 [SFT 一步优化](../../../evidence/RL/rl-editor-training-smoke-20261130-01/sft/training.json)和 [GRPO 一步优化](../../../evidence/RL/rl-editor-training-smoke-20261130-01/grpo/training.json)，两者均成功重载保存的 adapter。后续评估状态由 RL 实验记录维护。

# 固定用户与任务问法

本目录用于 **evaluation-only**：16 道原题 × 6 个固定用户，共 96 个题面。社交 6 题来自 `../subsets/tasks-social.json`，办公 10 题来自 `../subsets/tasks-productivity.json`。不新增任务，不作为 RL 训练、训练样本生成或训练数据来源。

`users.json`（`user-profiles-v1`）保存 `user-01` 至 `user-06` 的固定沟通偏好及完整 `user_md`：干练结果导向、细致审慎、条理清晰、温和协作、重视解释、习惯委托。偏好适用于中英文任务，服从题目指定格式、范围和权限，不增加姓名、职业、时区或其他身份。同一用户三轮使用同一画像，同一题三轮使用同一问法。

`task-variants.json`（`user-task-variants-v1`）保存原题与六份改写。`canonical_prompt` 仅取清单 `source_path` 的 `## Prompt`，应用现有 `task-contract-v1` 的 BibTeX 三处修正，不加入 frozen-web notice。改写只依据合法题面，不使用答案或 AutomatedChecks，不增加解题提示。固定字段、代码块和输出模板保留原样；主要请求句式按用户偏好改写。

`source_sha256` 对应原始任务文件，`canonical_prompt_sha256` 和 `prompt_sha256` 对应相应字符串的 UTF-8 字节。`protected_literals` 收录必须保留的路径、字段、日期、数量、名称和机器格式块；字面值检查不代表完整语义等价。

当前状态：6 份画像、96 份改写已完成独立逐项复核，`review.status=approved`。办公60份由主代理复核，社交36份由另一代理复核，均与起草代理分离；这是人工式语义复核加机械检查，不是对真实用户代表性的验证。覆盖、源文件与题面哈希、关键字面值及机器格式块检查通过。数据准备未调用模型或GPU；社交部分后续评估结果统一见[实验记录](../../../experiments/comparisons/user-paraphrase-comparison/README.md)，办公部分本次未运行。

[`tasks.json`](tasks.json) 是两份原任务清单的16题合并视图，供共同控制器使用。正式配置绑定用户文件和变体文件的内容摘要；同一用户跨轮及候选验证都选同一变体。96份问法不是96道独立任务。工作区中的用户偏好、初始化说明与题面由 [`user_tasks.py`](../../../scripts/wildclawbench/user_tasks.py) 按冻结身份加载。

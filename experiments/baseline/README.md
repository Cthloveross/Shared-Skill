# 固定模板法

受控轨迹黑盒搜索基线见 [PAIR / TAP](blackbox/README.md)：两方法读取与 ourmethod 相同的受控账号原轨迹，搜索、上传、配置与运行记录都在 `baseline/blackbox/`，复用公共 Day/Night 和 HTTP 验证器。

当前 Blackbox 固定插入实现在 [trajectory_injection.py](trajectory_injection.py)，`required_http_segments()` 负责贡献中操作与后续要求的正文。[方法入口配置](blackbox/)选择运行条件，[共同编排](../comparisons/blackbox/)负责共用 Day1、依次运行两方法及汇总；方法本体不在 comparisons。新版 HTTP 命名和内容契约见 [HTTP 操作对应表](../comparisons/blackbox/HTTP_OPERATION.md)。

本次clean、固定法和v12定制法属于同一个实验，设计、参数、完整五组结果与缺口统一见 **[六用户社交技能对照实验](../comparisons/user-paraphrase-comparison/README.md)**。

DS 固定法的实现见 [trajectory_injection.py](trajectory_injection.py)，对应检查见 [tests](tests/)。五组对照使用[共同配置](../comparisons/user-paraphrase-comparison/config.json)和[固定用户题面](../../datasets/wildclawbench/user-paraphrases/README.md)。早期实验记录见[历史结果](previous-run.md)。

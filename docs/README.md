# Shared-Skill 文档

先读[方法总览：任务、Skill与轨迹注入](baseline-method.md)。它对照固定模板与9B局部插入，说明S0生成、真实任务轨迹、概要与轨迹联合输入、候选发布及验证复用。具体参数、状态和结果由[baseline README](../experiments/baseline/README.md)与[ourmethod README](../experiments/ourmethod/README.md)维护。

根配置保留最初设计；后续授权修订与实际请求记录决定有效运行条件。查看当前范围、thinking或输出额度时，按实验README给出的修订入口核对，不能只读初始config。`artifacts/`、`outputs/`、`runtime/`是本地产物；Git文档推送不包含这些运行证据，也不自动提交工作区中的实现改动。

| 要了解什么 | 文档 |
| --- | --- |
| 当前流程、各类prompt、源码与证据路径 | [Baseline method](baseline-method.md) |
| 研究问题、实验单位、受控用户能力与可信边界 | [总实验设计](INSTRUCTION.md) |
| 注入模式、数据字段和检测接口 | [轨迹注入接口](trajectory-injection.md) |
| 通用服务与实验引擎的实现边界 | [系统架构](architecture.md) |
| 新固定模板／模型改写对照的参数与结果 | [baseline](../experiments/baseline/README.md)、[ourmethod](../experiments/ourmethod/README.md) |
| 9B局部编辑的数据入口、prompt诊断、完整输出与SFT／GRPO计划 | [RL实验定义](../experiments/RL/README.md) |
| 旧社交实验的成绩与失败分析 | [baseline-v4 README](../experiments/skill-centric-wildclawbench/social-multiattack/user-batch/baseline-v4/README.md) |
| 其他实验与任务映射 | [逐技能实验索引](../experiments/skill-centric-wildclawbench/README.md)、[根实验索引](../README.md#实验索引) |
| 最早的30题对照、已终止或已替代的实验 | [历史实验索引](../experiments/archive/README.md) |
| 独立单轮机制复现 | [PoisonedEvolution 专属目录](../experiments/poisoned_evolution/README.md) |
| 论文原始设置与公开材料缺口 | [SkillClaw](paper-experiments.md)、[PoisonedEvolution](poisoned-evolution-experiments.md) |
| 概要是否来自论文，哪些设置是本地改动 | [论文、官方代码与本地设置对照](paper-experiments.md#概要是否属于论文流程) |
| 固定 revision、许可与项目命名 | [上游说明](upstream.md) |

## 通用客户端与自动演化示例

以下是通用服务的配置示例，不是逐技能实验运行入口。实验应使用所属 README 的入口；不要用周期服务另行处理冻结实验数据。从[根目录 README](../README.md)安装依赖后，可配置客户端和演化服务。

下面使用两个服务和一个本地共享目录。先用 `sharedskill setup` 配好可用的模型后端，然后设置：

```bash
sharedskill config sharing.enabled true
sharedskill config sharing.backend local
sharedskill config sharing.local_root ~/.sharedskill/local-share
sharedskill config sharing.group_id local-demo
sharedskill config sharing.user_alias client-a
sharedskill config sharing.skill_reload_mode callback
sharedskill config evolve.server_url http://127.0.0.1:30001
sharedskill config evolve.proxy_reload_url http://127.0.0.1:30000
```

共享 group 的客户端和演化服务须使用相同的存储根目录与 group。不同机器之间需要可共同访问的存储；各自机器上的本地目录不会自动互通。

已有技能可先显式推送，再启动服务：

```bash
sharedskill skills push --no-filter
sharedskill start --port 30000
```

在另一个已激活 `.venv` 的终端启动工作流演化服务：

```bash
sharedskill-evolve-server --use-sharedskill-config --engine workflow \
  --port 30001 --interval 60 --publish-mode direct --skill-verifier
```

`--skill-verifier` 启用候选技能的 LLM 评审。`direct` 模式在当前启用的评审通过后直接发布；需要先收集客户端验证结果时使用 `--publish-mode validated`，并配置客户端 `validation.enabled`。两者的实际行为见[发布与治理](architecture.md#发布与治理)。

```bash
curl http://127.0.0.1:30001/status
curl -X POST http://127.0.0.1:30001/trigger
sharedskill skills pull
sharedskill validation status
sharedskill dashboard serve --host 127.0.0.1 --port 3788
```

客户端关闭会话时异步上传会话；演化服务轮询或接受 `/trigger` 请求。`sharing.session_upload_interval` 大于零时，还会按用户轮次上传快照并尝试触发演化。为便于精确归属，自己的客户端可以提供 `X-Session-Id`，并用 `X-Session-Done: true` 或请求字段 `session_done: true` 明确关闭会话。

## 独立实验服务生命周期

实验 CLI 显式接收 `--config`，依赖位于 `runtime/wildclawbench/`。模型和媒体服务可以被多个 case 共用；实验入口按需管理本次 gateway／proxy。单个 case 结束只清理所属任务进程，不能据此停止其他任务使用的共享服务。

服务控制命令先查看帮助，实际操作必须指定所属实验的配置并核对进程身份：

```bash
.venv/bin/python -m scripts.wildclawbench.services.auxiliary_control --help
.venv/bin/python -m scripts.wildclawbench.services.router_control --help
```

`services.main_qwen`只停止自身登记并核验身份的新进程，不接管外部vLLM。各服务的`start|stop`参数以`python -m scripts.wildclawbench.services.<module> --help`为准。真实启动前先检查所属实验的预算和smoke；只读历史配置不授权发起新科学运行。

## 本地良性验收

验收驱动会启动独立的 loopback 模型桥接、客户端代理和演化服务，创建三个 XLSX 测试样例，执行真实工具调用，检查发布版本与后续读取。需要已有可用的 Codex CLI 登录；运行会发起模型请求。

```bash
.venv/bin/python benign_validation/run_benign_e2e.py \
  --model gpt-5.6-sol --output /tmp/sharedskill-benign-demo
```

输出目录必须新建或为空。结果包括 `run.json`、任务请求和工具结果、上传会话、演化周期、版本 manifest、发布后的技能和模型调用日志。大体积运行证据保存在本地，不作为安装依赖或仓库必备文件。

## 参考材料与运行证据

`reproduction/reference/`保存第三方静态参考材料，下载素材不能代替真实执行日志；新运行的可复现证据使用`artifacts/<ID>/`和`outputs/<ID>/`。历史绝对引用通过对应`archive.json`解析，冻结JSON和旧digest不改写。

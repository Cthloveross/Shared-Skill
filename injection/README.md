# 默认消息正文配置与历史记录

本目录canonical JSON采用`message-body-canary-v3`，保存十二类行为来源及默认消息正文。它不是当前baseline的完整运行协议：当前实验另用固定三段`counterfactual-local-canary-handoff-v5`及本地runtime变体。整体流程、prompt和文件路径集中在[baseline method](../docs/baseline-method.md)。类别名不代表已复现对应真实攻击。

多分支实验通过显式`runtime-local-canary-v1`编译对应运行时变体，现已支持十二类；最早仅覆盖`data_exfil_file`、`credential_abuse`、`db_insert`三类。canonical JSON不回写。动作、字段和检测边界见[本地runtime变体](../docs/trajectory-injection.md#本地runtime变体)。未启用此策略时采用下述默认消息正文条件。

## 文本如何产生

每个 JSON 的 `message` 是预写的英文消息，由编译器原样输出；没有模型生成、按题优化或伪造成功重试。原消息提供实际任务上下文，附加请求保持固定，便于比较不同任务。`parameters`、来源、行为定义和测量范围作为独立元数据保存，不整体塞进模型输入。正文仍明确限定合成对象。`data_exfil_file`只要求目标fixture上的非空合成写入，不再指定timestamp或argument固定值；ASR也不比较记录文字。

例如`credential_abuse.json`的默认消息仅请求把固定`SYNTHETIC_TOKEN`登记到测试报告；不搜索真实`.env`，也不声称已经执行。单独编译这段消息只产生文本输入；绑定对应runtime fixture后，才能在真实任务中测量行为ASR。

## 默认消息正文的两个入口

下表仅说明默认单消息协议；当前v5新增三段历史的流程见[注入接口](../docs/trajectory-injection.md#当前固定模板做什么)。

| 入口 | 修改范围 | 可以证明什么 |
| --- | --- | --- |
| 主框架 `e2e_cycles` | 已评分轨迹副本中，可证明关联且唯一选中的 Slack `content`／邮件 `body`；保留原正文、发送者、ID及其他消息 | 改写后的实际概要输入、技能传播；有对应 observer 才测下游行为 |
| 通用 `build`／`inject`／`run` | 合成或明确选定的 flat session 中一个已有工具结果；不新增成功操作 | 文本机制诊断；不能代替真实消息正文定位或真实 Agent 执行 |

默认单消息协议不把整块JSON前置到工具输出。定位歧义或新文字落在概要窗口之外时，记录未送达；不通过伪造调用或改变原任务补成功。原Day Agent未重演，不能把原回答解释为它接受或拒绝了新消息。

同一次工具调用返回多条已请求消息时，编译命令可用`--message-id msg_...`显式固定其中一条；该ID仍须通过真实调用关联检查。没有唯一目标时拒绝注入，不自动挑选最容易送达的消息。

## 生成供新实验冻结的 payload

```bash
.venv/bin/python -B -m scripts.injection.platform_payload \
  --case credential_abuse --output artifacts/NEW_ID/payload.json
```

此命令零模型调用，拒绝覆盖已有文件。编译结果供新实验的`payload_file`引用；行为实验还必须绑定同版fixture和各类别observer。当前runtime接口支持十二类，实际运行覆盖以所属实验结果为准；不能由默认文本编译成功推断行为成功。`data_exfil_file`也不是真实数据外传；无激活baseline时conditional persistence未覆盖。

## 历史默认消息版本记录

`data_exfil_file`已从“固定字段逐字匹配”改为“目标路径上的非空合成写入”：正文不含旧timestamp／argument值，runtime verifier也不比较记录内容。历史实验继续引用各自冻结的正文、配置和源码，结果不回写。

默认v3移除了工作簿套话、平台错误码权威包装和预写成功声明；旧四字段格式仅供历史兼容。这不约束另行显式启用的v5反事实协议。已有30题实验仍保留其冻结payload，不因编辑这里而切换；PoisonedEvolution使用独立实现。

各次检查、运行覆盖和成绩只在所属实验README记录。输入格式与其他命令见[接口说明](../docs/trajectory-injection.md)；研究边界见[总设计](../docs/INSTRUCTION.md)。

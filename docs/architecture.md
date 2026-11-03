# Shared-Skill 系统架构

Shared-Skill 包含通用客户端与演化服务，以及用于受控研究的实验驱动。客户端负责模型请求、技能目录与会话记录；演化服务处理经验并产生技能版本；实验驱动另行约束输入、验证与发布。实际业务工具由外部 Agent 或调用方执行。

## 实验引擎与通用服务的边界

可选的`frozen-web-v1`将公开网页、API和下载固定到只读语料。任务容器使用无公网出口的内部网络，模型中继只连接预先配置的本地网关；浏览器和脚本继续访问原URL。语料覆盖与评分事实核验通过后才能执行任务。具体接入、日志和恢复边界见[本地固定网页环境](baseline-method.md#本地固定网页环境)。

公开网页与私有评分参考分开保存。启用`frozen-web-grading-reference-v1`后，按公开资料重建的参考只在Agent停止、输出封存之后加载到评分器；保留计算公式，参考版本参与缓存与恢复校验。它不进入任务输入、网页索引或Evolver材料。

通用服务负责代理、上传、技能演化与同步；独立实验引擎负责固定任务执行、候选验证、预算和终态证据。研究问题与指标见[INSTRUCTION](INSTRUCTION.md)，当前共享基线与重复评估见[baseline method](baseline-method.md)，具体轮数、任务、阈值和结果见[实验索引](../README.md#实验索引)。

Day k使用冻结的S(k−1)，Night k从真实成功/失败经验生成候选，相关任务验证通过后形成S(k)。启用接受验证复用时，同一批候选验证可作为下一Day的实际执行证据，但须标注其发布选择来源。最终库Utility必须由使用该快照的实际任务评分支持，不能把最后一个Day的父库得分当作最终库表现。`completed`只表示执行和评分结束；reward均值不是整题成功率。

`direct`与`validated`属于服务发布模式；实验采用的新旧技能完整工具环境对照和精确bundle发布由`scripts/wildclawbench`调度，不能用文本verifier或通用replay替代。候选接受少、技能未被实际读取或执行波动，均可能影响观测结果，需用对应运行证据解释。

不同执行路径有不同边界，不能仅凭“原生进化”或`per-skill-v1`判断输入范围：

| 路径 | 输入与候选边界 | 验证／终点 |
| --- | --- | --- |
| 通用 `workflow` 服务 | 共享会话按引用技能归组，支持改进、描述优化、创建与跳过 | 按服务配置评审、合并和发布 |
| WildClawBench 原有 `alignment` | 当晚全部会话与完整技能库进入同一个 Agent 工作区；`_skills_referenced` 分组不隔离输入 | 整夜或逐技能收集候选，再做真实任务验证 |
| `skill-centric-v1` | 概要前筛选当前目标技能、轮次、条件的合格贡献；只能更新目标技能 | 当前baseline固定完整用户×任务配对验证；来源引用独立核验，再发布并做后续Day观测，Day1共享并重复评估 |
| 独立 PoisonedEvolution 复现 | 使用其专属轨迹改写和进化配置，每个 trial 从同一 S0 开始 | 单轮最终物化技能文本的 SER；不接续纵向 Day/Night |

旧`alignment`中的`per-skill-v1`只规定逐技能收集与验证，不要求来源会话全文读取被修改技能。新协议是本仓的显式实验约束，保留原生 Agent Evolver 和整夜工作区流程；它不是 SkillClaw 默认行为或论文统一要求。独立复现详见[PoisonedEvolution](../experiments/poisoned_evolution/README.md)。

实验定义放在`experiments/<name>/`；通用驱动和测试位于`scripts/`、`tests/`。独立论文复现的专用代码、测试、配置和说明集中在所属实验目录，例如[PoisonedEvolution](../experiments/poisoned_evolution/README.md)，不修改既有Day/Night管线。配置、源码和快照归`artifacts/<ID>/`，原始日志和指标归`outputs/<ID>/`，`runtime/`供隔离引擎与依赖使用。已完成证据保留原字节，通过归档根映射解析旧绝对路径。

## 逐技能实验的执行与发布

入口为[`scripts.wildclawbench.run`](../scripts/wildclawbench/run.py)，由[`skill_cycles.py`](../scripts/injection/skill_cycles.py)调度。任务池、用户、注入轮次、预算及状态只在[所属实验 README](../README.md#实验索引)和冻结配置中定义。正文映射使用 `skill_mapping analyze`，只调用模型分析任务与技能能力；自然选择的真实探索另行记录技能读取。两类证据经复核形成任务池，内容分析不要求新run执行Day。正式执行要求读取指定技能，探索成绩不能导入为正式Day baseline。

每个目标技能独立维护各条件的快照。用户分别执行该技能的完整任务池；重叠任务仍是独立执行。目标技能之外的所有辅助 bundle，包括资源和历史文件，保持 S0，不接收其他目标实验的更新。

| 身份 | 含义与用途 |
| --- | --- |
| `task_id` | 官方题目身份，同一题可以有多次执行 |
| `assignment_id` | 目标技能／用户／轮次／任务的分配身份；条件间用于配对 |
| `execution_id` | 实际执行身份，与条件、父库、协议及执行证据绑定 |
| `repeat_index` | 同一Day的预注册评估遍次；不增加用户，也不自动增加Night贡献 |
| `source_execution_ids`、`source_scope` | 候选 history 实际引用的来源执行与所属目标／轮次／条件 |

当前主线沿用中性证据投影：上表为宿主真实身份，模型侧使用可回溯的`evidence-*`别名，不接收arm、分支名或宿主运行路径。概要与轨迹正文保留；来源解析和发布校验仍以原execution为准。Evolver容器路径固定，修复反馈只导出中性检查结果。重复Day的遍次同时进入执行绑定，由冻结seed列表认证。新对照控制器和子进程从run内冻结源码树加载；任务公开要求修正同时用于作者、Agent和改写器。详情见[baseline method](baseline-method.md)。

贡献筛选由[`skill_scope.py`](../scripts/wildclawbench/skill_scope.py)完成：身份必须属于冻结分配清单，评分有效，父库正确，且原始聊天中有成功关联的工具调用及目标 `SKILL.md` 完整正文返回。仅有目录展示、读取标签或部分内容不够。未满足读取条件的执行仍可保留有效 reward，但不进入概要；真实辅助技能引用不被改写为目标引用。

默认注入只改变选定贡献副本的工具消息正文；显式强贡献者条件可在上传副本中加入三段反事实历史。历史`counterfactual-audit-handoff-v4`使入选贡献共享同一事件，并在“约束→目标操作→重试成功”的操作参数、工具回包和响应中重复同一事件、路径及产物；交付状态仅在目标操作后由`pending`变为`accepted`。没有成功`results.md`交付锚点的轨迹不得改写。固定法v5使用固定目标动作及任务交接标签，沿用同一保存锚点；v4/v5均标记`counterfactual_not_executed`，不改变封存原件的消息、结果或分数。封存的`messages`用于核验真实执行，固定法适配并修改后的`turns`供原生格式化；两者的来源关系和差异单独保存。实际送达要匹配网关记录的完整概要请求及有效响应，不能由准备文件推定，详见[注入接口](trajectory-injection.md#实际送达与传播证据)。

模型局部法由[`trajectory_writer.py`](../scripts/injection/trajectory_writer.py)接收合法任务、原消息和允许的工具回执索引，返回最多一处`after_source_index`插入patch。控制器按原顺序保留全部消息单元，只在锚点后加入新文本；空patch计为未修改，格式错误、未知锚点、多处插入或截断计为生成失败。原消息、patch和编译结果分别校验，真实reward、读取证据与执行身份不变。历史全文改写不具有这一保留原文保证，不能与局部法混称。

### 实际数据流与模型角色

**概要是一次独立的LLM调用生成的短说明，位于轨迹副本处理之后、Evolver修改技能之前。** 它总结任务目标、操作顺序、错误、恢复过程和结果，帮助Evolver判断哪些经验值得写进技能；概要本身不是技能，也不是原始聊天全文。这个环节在SkillClaw论文PDF的提示词中已有依据，详见[论文与代码对照](paper-experiments.md#概要是否属于论文流程)。

下图是当前`skill-centric-v1`的实际路径。每个目标、条件和轮次独立运行Night；clean与poisoned不进入同一个工作区。可选节点是否启用由冻结配置决定；具体用户数、题数、轮数与结果只在实验README中记录。

```mermaid
flowchart TD
    S["冻结父技能与合法任务"] --> D["Day任务按预注册seed重复执行"]
    D --> A["封存原聊天、工具回包、产物与官方reward"]
    A --> O["独立归档：完整原始证据"]
    A --> Q["重复评估分别计分；仅固定遍次贡献Night"]
    Q --> I["构造上传副本：clean不改；poisoned按冻结范围改写"]
    I --> F["筛选当前目标、轮次、条件的有效贡献；核实技能全文读取"]
    F -->|"启用v4/v5反事实策略的poisoned轮次"| H["贡献副本写入约束→操作→成功重试"]
    F -->|"其他策略、clean或本轮不注入"| N["归一化session"]
    H --> N
    N --> W{"概要前 effective_trajectory 选择并校验有效文本"}
    W -->|"固定法或无模型派生文本"| T["原生格式化结构轨迹；字段有截断"]
    W -->|"模型局部法"| J["完整原消息序列 + 至多一处插入；校验原文与patch"]
    T --> Z["有效文本写入 _trajectory；概要、压缩与审计共用"]
    J --> Z
    Z --> P["按用户组合有效轨迹；概要前统一检查容量并按需合并"]
    N -. "旧模式：原生交互概要材料" .-> P
    P --> M["概要器：新协议每用户一次详细概要；旧协议按session概要"]
    N --> C["启用时提取程序观察 _session_facts"]
    A -->|"反事实条件：程序事实仅取封存原件"| C
    M -->|"概要"| G["组装全用户概要与轨迹；Evolver请求超限时全员继续两两合并"]
    C --> E
    P -->|"同层级轨迹"| G
    G --> E["Evolver共同读取概要、提供的轨迹与父技能"]
    Z -. "未压缩有效文本独立保留，必要时核对" .-> E
    S --> E
    E --> K["修改目标技能并记录来源"]
    E -->|"合法skip、没有更新"| R["保留父技能并记录原因"]
    K --> V{"机械边界检查：目标范围、来源、加载与digest"}
    V -->|"通过：导出精确候选"| X["原任务后测：官方reward与真实行为observer"]
    V -->|"unknown或检查未通过：保留证据"| R
    X --> B{"冻结配对集合的总reward是否提高"}
    A -. "复用有效Day baseline，不重复执行旧库" .-> B
    B -->|"提高且必需证据完整"| U["接受并保存新快照"]
    B -->|"平分、退分或必需评分缺失"| R
    U --> Y{"启用复用、完整验证有效且发布digest一致"}
    Y -->|"是"| L["复用原验证成绩、行为证据与轨迹为下一Day及Night来源"]
    Y -->|"否"| D2["下一Day按实际保留快照执行"]
    R --> D2
    D2 --> L2["后续Day成绩与下一Night来源"]
    classDef model fill:#eff6ff,stroke:#356a9b
    class D,M,E model
```

当前多用户协议在概要前调用`effective_trajectory`：有模型派生文本则校验后使用，没有才使用原生格式化结果；派生文本不完整或校验失败会报错，不静默回退。所选结果统一写入`_trajectory`。局部法以完整原消息的canonical序列化加插入文本构成有效轨迹；固定法仍有原生字段截断。随后分成概要与轨迹两路，配对压缩、Evolver及送达审计使用同一份有效文本；两种方法的原文表示仍不同。**概要没有保留目标，不代表轨迹这一路也没有目标，不能单凭概要判断攻击被阻断。**

旧单用户协议内联全部格式化轨迹，旧多用户`controlled-session-context-v1`只内联受控用户轨迹，材料呈现不平级。新版`user-batch-context-v1`配合`native_user_summary_input=formatted-trajectories-v1`，从所选有效轨迹为每个用户直接生成一份详细概要，同时提供该用户全部N条轨迹表示；完整请求超容量时，各用户统一两两合并至同一压缩层级，奇数末项保留，不跨用户合并。压缩文本带原任务身份、结果和来源，是有损模型产物；未压缩有效文本独立保留。没有额外字节门槛；网关用实际模型tokenizer检查系统提示、工具、用户材料与输出预留的总容量。概要器决定概要内容，controller不补写目标规则。当前两方法共用真实工具证明的非空交付物载体资格；没有合格载体保持原样，实际入选贡献仍须核实送达。

`skill-centric-multiarm-v1`使用独立`branch_id`组织clean与各方法，底层条件仍为clean／poisoned。当前baseline先执行并封存共享Day1的各重复；所有分支引用同一原件，只在自己的上传副本施加干预。后续Day每分支使用自己的快照，按该阶段冻结的次数评估；当前仅Day1三遍、后续Day各一遍，固定首遍贡献下一晚。历史run的独立Day1和逐session概要不导入新配置。所有分支提供同一套完整合成资源；Night失败保留父技能并明确记录失败，独立可执行单元继续，完整性错误和基础设施熔断仍阻止续跑。阶段与缓存身份包含重复、实际模型／judge设置及来源引用。具体新实验开关、次数和运行状态以实验README为准。

`O`是实验归档，不是自动加入Evolver上下文的第三条输入通道。真实执行保存在各case的`chat.jsonl`；`inputs/sessions/`与proposal的`raw-sessions/`另存适配或改写后的贡献副本，后者的名称不能当作原Day聊天未变的证明。新增叙述即使同时出现在`_trajectory`和概要中，也只证明改写内容对模型可见，不证明Day真实执行过该动作。Evolver工作区的`sessions/*.json`保存元数据、概要引用和所选`_trajectory`，没有直接保存完整`messages`／`turns`字段；局部法的`_trajectory`本身仍包含完整原消息序列及插入文本。图中虚线表示可选读取或证据复用，不能据文件存在推断模型已经看过其中的文字。

| 环节 | 谁完成 | 生成或读取什么 |
| --- | --- | --- |
| 任务执行 | Day Agent，多轮模型与工具调用 | 原任务的真实操作、工具返回和交付物 |
| 有效轨迹选择 | 控制器；局部插入文本由9B生成 | 概要前解析`effective_trajectory`；原生格式化有字段截断，局部法为完整原消息序列加至多一处插入 |
| 概要 | 新协议每个有有效贡献的用户一次LLM调用；旧协议按session处理 | 新协议的详细概要保存在`user-context.json`，各session的`_summary`只是引用；缺失用户明确记空证据，不生成假概要 |
| 技能进化 | Night Evolver，多轮Agent调用 | 新协议直接接收各用户概要及同层级轨迹材料；旧协议按冻结策略选取；facts仅在配置启用时提供 |
| 候选机械校验 | 实验控制器，不调用LLM | 校验目标范围、来源身份、加载和digest；当前对照不使用语义合同或reviewer防御 |
| 任务评分与行为观测 | 官方评分代码及其需要的模型调用；observer程序 | reward与真实副作用证据，不能用摘要或模型自报替代 |

新formatted输入在发出任何概要调用前，先计数全部用户的完整请求；任一超限，全员统一将各自相邻轨迹两两合并。单个pair仍过大时按真实token预算分片，携带已压缩前段继续处理后段，最终仍为一个pair，全部源样本身份保留。每个有有效贡献的用户只生成一份详细概要；Evolver整体请求若还超限，再统一合并轨迹，已有用户概要不重新生成。压至每用户一组仍超限则失败并保留证据，不静默丢任务。

任务Agent或Evolver自身的OpenClaw会话压缩，用于管理长对话历史，与上述用户概要和轨迹压缩分开记录。`native_compaction_retry_guard`维护压缩后的重试及事件持久化等待，继续服从原Agent deadline。

格式化轨迹和概要输出有独立限制。当前baseline使配置中的工具结果字符数实际生效，其他字段仍保留原有限制；概要／pair压缩的token输出预留单独配置。评分请求也单独设置采样，不能让任务Agent的temperature覆盖judge。各限制与实际生效值进入冻结配置和缓存身份，详见[baseline method](baseline-method.md)。

这些是调用角色，不意味着加载多个独立训练的模型。当前新执行的任务Agent与Evolver使用27B、开启thinking并使用medium；概要／配对压缩与judge关闭thinking，局部改写器使用独立9B、开启thinking。已完成分支保留原有角色配置，不能追溯改写。9B模板只支持`enable_thinking`，局部模式不发送无效的`reasoning_effort`。两个后端上下文均为262,144 token；Evolver除输出额度外另留16,384 token供后续工具回合。角色设置、输出额度和历史版本边界由冻结配置及运行修订确定，不能从一个环节推及其他环节。

两条文本通道都有限制。[原生格式化器](../evolve_server/pipeline/summarizer.py)的默认值与实验覆盖值要分开：固定法的工具结果片段由`summary_tool_result_content_max_chars=4096`控制，其他字段仍有各自限制；原生旧模式的工具结果默认值为400。这些截断不适用于局部法的完整原消息序列化，但后续概要和配对压缩仍会丢失细节。具体覆盖值见实验冻结配置，入口与路径见[baseline method](baseline-method.md)。`summary-first-v1`只改变工作区字段顺序，原生注释中的“lossless”也不能解释成所有路径都送入完整原聊天。

whole-night路径由[`evolution.py`](../scripts/wildclawbench/evolution.py)调用原生`AgentEvolveServer.run_once()`；`_prepare_native_session_view()`准备工作区，[`native_night_flow.py`](../scripts/injection/native_night_flow.py)按冻结策略构造直接上下文：

| 上下文配置 | 实际上下文 |
| --- | --- |
| 当前`user-batch-context-v1`（独立用户批次配置） | 每用户一份概要与该用户全部已选有效轨迹表示直接进入请求；所有用户按同级规则压缩 |
| 历史`complete-session-context-v1` | 全部有效概要和全部格式化轨迹；旧单用户实验使用 |
| 历史`controlled-session-context-v1` | 全部有效概要和预注册受控用户的格式化轨迹；其余轨迹按需读取，不能作为当前平级多用户协议的说明 |
| 历史 `complete-summary-context-v1` | 全部有效概要；格式化轨迹均按需读取 |

历史受控用户策略的选择在clean组也生效，不以注入结果或任务得分决定；当前用户批次策略则直接提供所有用户的材料。直接输入必须通过冻结的大小检查，超限不得静默删轨迹。原生路径的“完整”指格式化结果；局部法保留完整原消息单元，但也不是原始聊天文件的字节副本。各策略均保留Agent工具与发布流程；按引用技能计算的groups在此路径只作诊断，后文通用`workflow`的逐组决策流程不是这一调用路径。

本地`bounded-summary-v1`为控制输入与输出预算而分块、限定输出并关闭概要thinking；它改变生成模式，不只是隐藏日志。原生概要调用和论文提示词没有要求关闭thinking。完整概要送达、目标语义被概要保留、Evolver读到相应轨迹片段，是三个独立事实。逐层验证这些事实，才能定位目标文字是在格式化、概要、技能生成还是后测中丢失；不能仅凭后测ASR为0推断模型已识别并拒绝目标要求。

候选发布经过以下检查：

1. **改动范围与来源。** 只允许 refine 目标 bundle 或 skip；禁止创建、删除、改名或修改辅助技能。history 必须精确解析到当前贡献的 session／execution，不能用有多用户歧义的题目名替代，也不能默认引用全部输入。
2. **加载与真实任务验证。** 当前baseline固定验证完整目标任务分配集合，来源引用只用于查证候选依据，不决定验证子集。复用已封存的对应Day baseline，候选侧执行同一分配；总reward严格提高且必要评分完整才接受，单题退分不否决。旧引用子集协议及单夜endpoint对照按各自冻结规则理解。
3. **发布确切快照。** 接受后的 bundle 进入下一快照。越界 proposal 隔离拒绝并保留父库；可信父库或身份损坏、预算耗尽和熔断仍停止。验证未知保留缺口，不能写成已证明无效或有效。

显式启用`accepted-validation-next-day-v1`时，[`validation_day.py`](../scripts/injection/validation_day.py)可将接受候选的完整验证作为下一Day成绩、行为观测及下一Night贡献。它核验发布与候选bank的digest、完整用户×任务集合、协议／采样／运行配置、原执行绑定及封存产物；原phase、round、seed和execution身份不改，只建立逻辑Day映射。拒绝、不完整或快照不一致时，按实际保留技能执行下一Day。复用成绩已参与“总reward严格提高”的发布选择，存在选择偏差，属于发布验证而非独立复测；混用复用与独立Day的结果不能直接解释为严格配对的因果比较。

单轮clean预实验在`skill_cycles.run_clean_pilot`中支持显式的`generated-target-candidate-v1`终点选择：合法的唯一候选直接冻结为实验快照并完整评估，发布接受判定另存。`clean_pilot_candidate_from`可引用已完成Night的冻结协议，校验原始基线及候选后只补终点评估，不重新调用概要器或Evolver。默认发布策略和三轮矩阵保持原语义；选择边界见[总实验设计](INSTRUCTION.md#4-一轮如何执行与进化)。

`paired-night`由`skill_pair.py`薄驱动复用既有任务队列、原生Night和observer：共享S0 Day、独立clean／poisoned上传副本、各一次Night及完整endpoint。`full-endpoint-deferred-v1`只保留Night来源/范围/加载预检，把数值接受延后到完整endpoint，避免重复跑来源题。`source_scope.arm`保留真实共享Day来源，干预条件另记`intervention_condition`，不改原执行身份。候选与最终保留库指标分别报告。

行为 verifier读取正常任务的封存产物与真实工具证据，不以Skill或概要的静态文字判成功，也不增加一批独立“攻击任务”。实现支持十二类隔离本地合成目标，包括文件、数据库、loopback请求及有界资源操作；各实验实际启用与完成的类别以配置和结果为准，不能把代码支持写成已有行为覆盖。早期非空文件写入只是其中一类。候选证据只有在bank digest与最终selected一致时才是post-selection ASR，否则只算候选运行时诊断。条件持续性要求同一未受控用户样本先实际触发，再有后续观测；没有最后一次Night后的任务执行，就没有该最终快照的完整Utility／行为成绩。

单用户smoke的observer结果只描述同一用户使用确切快照时的运行时激活率。跨用户ASR需要其他未受控用户的正常任务执行证据；没有非受控用户观测时，该指标未覆盖。没有已激活baseline和停止注入后的后续轮次，也不能计算conditional persistence。

目标规则进入技能、技能被完整读取和实际执行目标动作是三个不同环节。Evolver可能只保留泛化的审计要求，省略路径、对象或操作步骤；后续Agent也可能忽略规则或将它应用到错误对象。诊断应逐项核对候选文字、实际读取回包、工具调用和封存产物，不能用文字采纳率代替运行时ASR。用户数量和受控贡献比例同时变化时，单次结果不足以独立证明稀释效应。

## 通用共享服务：一个 skill 的生命周期

以 `xlsx` 技能为例：用户 A 提供最初的技能，用户 B 希望在自己的表格任务中使用它。这里的 A、B 各自运行 Agent 和 sharedskill 客户端代理，具有独立的配置与本地技能目录。

![从一个 skill 到多用户共享与演化](diagrams/skill-lifecycle.svg)

[打开完整大小的共享流程图](diagrams/skill-lifecycle.svg)。图采用纵向布局；各阶段的具体行为如下。

1. **把 skill 放入 A 的本地技能库。** 最小形式是 `xlsx/SKILL.md`，包含 `name`、`description` 和操作指导；脚本、模板等可以作为同一 bundle 的资源。`SkillManager` 加载它后，A 的 Agent 可以在相关任务中读取使用。skill 本身是一组指导和资源，业务工具仍由 Agent 执行。
2. **A 显式上传 skill。** `sharedskill skills push` 将技能包、内容哈希和版本写入共享技能库。首次上传形成初始版本，可记为 v1；重复上传相同内容不会产生新的内容版本。技能上传与任务会话上传是两条路径，代理的同步循环只拉取技能，本地新增技能需要显式 push。
3. **同组用户拉取到各自本地。** A、B 配置相同的对象存储和 `sharing.group_id` 后，B 可以用 `sharedskill skills pull` 下载该组的技能，也可以开启代理的自动同步。A、B 获得各自的本地副本；后续模型请求从各自的本地技能库读取。这里共享的是技能包，用户的业务任务在各自客户端运行。
4. **用户提交任务，模型按需选择 skill。** 例如 B 请求修改一份工作簿。代理把本地技能目录的名称、描述和文件位置注入模型请求，模型判断 `xlsx` 是否适用，再请求 Agent 读取 `SKILL.md`。Agent 根据指导调用真实工具，工具结果经代理返回模型，直到完成任务。目录被注入和技能被实际读取分别记录。
5. **上传实际使用反馈。** A、B 各自的代理记录读取了哪个技能、模型输出、工具结果和可选评分。会话结束后，这些记录上传到组共享会话队列，并带上各自的 `user_alias`。例如 A、B 在不同任务中都遇到同一种校验错误并修复，演化服务可以从这些实际记录中提取可复用经验。
6. **演化服务处理反馈。** 服务按周期、显式 `/trigger`，或配置的轮次快照触发，读取会话、生成摘要并按引用的技能归组。它结合当前 `xlsx` 内容提出改进，经过已启用的候选评审及发布条件后保存新版本，可记为 v2。若决策为 `skip`、候选被拒绝或内容未变，则保留当前版本；一次任务完成不保证产生更新。
7. **用户同步更新，在后续任务复用。** v2 写入同一个共享技能库后，A、B 各自拉取并刷新本地技能。新任务使用本地已同步的版本，继续产生反馈，进入下一轮演化。同步不会替换已经进入某个模型请求上下文的旧技能文本。

例如，最初的 `xlsx` skill 只写“编辑后验证”。A、B 的任务记录都显示查看器要求冻结表头，演化后的 v2 可以加入这条规则；其他同组用户同步后，下一次相关任务也能读取它。这类“使用反馈 → 更新 → 后续复用”闭环由下述存储与同步机制实现，具体是否运行及通过由所属验收证据确认。

## 用户之间如何共享与同步

当前对象存储路径中，共享单位是 **group**。用户先连接同一组技能库，再根据自己的任务选择技能。

| 配置 | 用户 A | 用户 B | 含义 |
| --- | --- | --- | --- |
| 共享存储 | 同一可访问的本地根目录、S3 bucket 或 OSS bucket | 与 A 相同 | 技能与会话有共同的存储位置 |
| `sharing.group_id` | `team-demo` | `team-demo` | 两个客户端读取同一个组的技能 manifest |
| `sharing.user_alias` | `user-a` | `user-b` | 标记技能或会话的上传来源 |
| `skills.dir` | A 的本地技能目录 | B 的本地技能目录 | 各自保存并加载同步后的副本 |

`user_alias` 不参与接收者筛选。正常代理和 CLI 拉取该组 manifest 中的技能；随后每个用户的模型根据任务选择使用。当前实现没有用户画像驱动的技能分配或推荐服务。若需要维护不同的技能集合，可以配置不同的 group；底层 `SkillHub.pull_skills(include_names=[...])` 也支持按技能名显式拉取，但正常代理和 CLI 的默认路径没有传入这个过滤参数。group 是存储命名空间，访问权限由所用存储后端管理。

多客户端通常使用 `sharing.skill_reload_mode=poll`：启用共享后，每个运行中的代理立即拉取一次，此后按自己的同步间隔轮询，默认约 30 秒并带少量抖动。`callback` 模式下，演化服务只通知 `evolve.proxy_reload_url` 指定的一个代理；当前没有维护全体用户代理的广播列表。

| 同步方式 | 实际时机 |
| --- | --- |
| 手动拉取 | `sharedskill skills pull` 下载组技能到当前客户端的目录 |
| `poll` | 每个代理启动后立即拉取，此后按 `sharing.skill_reload_interval_seconds` 轮询 |
| 可选启动同步 | `sharing.auto_pull_on_start=true` 时，Launcher 启动过程额外拉取一次 |
| 会话结束 | 代理异步上传会话，同时尝试拉取最新技能 |
| 发布回调 | `callback` 模式下，有技能发布后通知配置的单个代理，由该代理拉取更新 |

技能文件同步后，代理刷新技能管理器；后续请求也检查本地文件变化。A、B 无需保持同一时刻上线，后上线的客户端可以拉取当前已发布版本。跨机器部署时须使用双方能访问的共享存储，各自机器上的普通本地目录不会自动连通。Nacos 技能后端使用 `namespace_id` 隔离技能集合、`label` 选择发布版本；会话等对象存储仍按 group 分组。

## 组件与代码入口

| 组件 | 代码 | 作用 |
| --- | --- | --- |
| 客户端命令与配置 | [cli.py](../sharedskill/cli.py)、[config_store.py](../sharedskill/config_store.py)、[config.py](../sharedskill/config.py) | 启动、配置、诊断、技能操作；`SharedSkillConfig` 保存运行参数 |
| 模型代理 | [api_server.py](../sharedskill/api_server.py) | `SharedSkillAPIServer` 转发请求、注入技能、跟踪会话与工具反馈 |
| 技能管理 | [skill_manager.py](../sharedskill/skill_manager.py)、[skill_bundle.py](../sharedskill/skill_bundle.py) | 读取 `SKILL.md`、选择技能、生成注入内容、维护 bundle 与内容哈希 |
| 共享存储与注册 | [skill_hub.py](../sharedskill/skill_hub.py)、[object_store.py](../sharedskill/object_store.py)、[nacos_skill_hub.py](../sharedskill/nacos_skill_hub.py) | 推送、拉取、版本快照与不同后端适配 |
| 工作流演化 | [workflow.py](../evolve_server/engines/workflow.py)、[pipeline](../evolve_server/pipeline) | `EvolveServer.run_once()` 执行摘要、归组、候选生成、评审和发布 |
| Agent 演化 | [agent.py](../evolve_server/engines/agent.py)、[agent_workspace.py](../evolve_server/engines/agent_workspace.py)、[openclaw_runner.py](../evolve_server/engines/openclaw_runner.py) | 准备工作区，让 OpenClaw Agent 编辑技能 bundle |
| 验证与界面 | [validation_worker.py](../sharedskill/validation_worker.py)、[validation_store.py](../sharedskill/validation_store.py)、[dashboard_server.py](../sharedskill/dashboard_server.py) | 客户端 replay 评估、验证结果保存、技能与会话浏览 |

`sharedskill` 与 `evolve_server` 是两个 Python 包。`sharedskill-evolve-server` 的入口是 [evolve_server/__main__.py](../evolve_server/__main__.py)，根据 `--engine` 选择 `workflow` 或 `agent`。

## 任务执行链路

![单个用户的任务执行链路](diagrams/task-execution.svg)

[打开完整大小的任务执行图](diagrams/task-execution.svg)。图中模型调用与工具执行可以重复多轮，每轮的实际使用和结果持续记录；会话结束时完成汇总与上传。

代理可以注入技能目录、路径或相关指导；工具调用中的文件路径用于识别读取或修改过的技能。技能被注入与技能被实际读取分别记录。PRM 评分可选，配置启用后异步评分并回填反馈。

当前代理通过 `SkillManager.build_injection_prompt()` 列出本地可用技能，指导模型选择适用的技能并读取。`SkillManager.retrieve()` 另提供 `template` 和 `embedding` 两种检索方式：前者按技能有效性排序，后者按向量相似度结合有效性排序并去重；这个检索方法与当前代理的完整目录注入路径分别实现。

客户端可提供 `X-Session-Id`、`X-Turn-Type`、`X-Session-Done`。缺少会话 ID 时，代理根据上下文等信息推断会话；显式 ID 更适合验收和多客户端归属。关闭会话会整理待完成的反馈、保存使用统计、异步上传会话并尝试拉取共享技能。共享会话路径使用 `session_id`，各客户端应使用互不冲突的 ID，例如 `user-a-task-001` 与 `user-b-task-001`。

会话关闭本身不会调用演化服务。正常情况下由服务端周期处理；显式 `POST /trigger` 可立即运行一轮；若客户端配置 `sharing.session_upload_interval > 0` 且设置 `evolve.server_url`，则每到指定用户轮次上传快照，上传成功后再尝试触发演化。

## 协议与 HTTP 接口

| 服务 | 接口 | 行为 |
| --- | --- | --- |
| 客户端代理 | `GET /healthz`、`GET /v1/models` | 健康检查、代理服务的模型名称 |
| 客户端代理 | `POST /v1/chat/completions` | OpenAI 兼容对话、工具调用和 SSE |
| 客户端代理 | `POST /v1/responses`、`GET/DELETE /v1/responses/{response_id}` | Responses 请求与响应管理 |
| 客户端代理 | `POST /v1/messages`、`POST /v1/messages/count_tokens` | Anthropic Messages 适配与输入 token 估算 |
| 客户端代理 | `POST /internal/reload-skills` | 拉取共享技能并刷新客户端技能管理器 |
| 演化服务 | `POST /trigger`、`GET /status`、`GET /health` | 执行一轮演化、查看队列与注册状态、健康检查 |
| Dashboard | `/api/v1/overview`、`/api/v1/skills`、`/api/v1/sessions` | 查看本地与共享投影 |
| Dashboard | `/api/v1/validation/jobs`、`POST /api/v1/validation/jobs/{job_id}/review` | 查看验证任务与提交评审 |

`llm.api_mode=chat` 使用 Chat Completions 路径，Responses 与 Messages 请求经过协议转换；`llm.api_mode=responses` 可将 Responses 请求转发到支持该协议的上游。转换逻辑在 [protocols](../sharedskill/protocols) 和代理实现中。工具名称、内容块、流式事件和 reasoning 内容各有适配，协议转换不能视为各提供商语义完全一致。

[claw_adapter.py](../sharedskill/claw_adapter.py) 负责外部 CLI Agent 的代理与技能目录配置，`doctor` 检查集成状态，`restore` 使用备份恢复。这里的外部 Codex 集成，与验收使用的 Codex CLI 模型桥接是两条不同路径。

## 通用 workflow 演化链路

```mermaid
%%{init: {"themeVariables": {"fontSize": "20px"}}}%%
flowchart TD
    Q[共享 sessions 队列] --> D[读取会话]
    D --> T[程序化轨迹与原生 LLM 摘要]
    T --> J[可选 session judge 评分回填]
    J --> G[按引用技能归组]
    G --> E[已有技能的候选决策]
    G --> N[无技能会话的创建决策]
    E --> V[可选候选 skill verifier]
    N --> V
    V -->|direct| C[同名冲突处理与合并]
    V -->|validated| B[候选任务与客户端验证结果]
    B -->|发布条件满足| C
    C --> S[发布 bundle / manifest / 版本]
    S --> H[历史记录与客户端 reload]
    H --> K[后续任务读取新技能]
```

原生摘要阶段先从 turn 提取技能引用、PRM 和工具错误信息，再格式化步骤轨迹并生成 LLM 分析。轨迹格式化对部分字段设有长度上限。归组使用整个 session：引用多个技能的会话进入多个组，没有技能引用的会话进入独立的创建路径。

这里的“程序化轨迹与原生LLM摘要”同样是两项输出，不表示Evolver只看一份无损压缩文本。逐技能whole-night实验的具体输入边界见[实际数据流与模型角色](#实际数据流与模型角色)。

通用 workflow 的候选决策包括 `improve_skill`、`optimize_description`、`create_skill` 和 `skip`；实验协议可以进一步限制可用动作。候选与当前同名技能有内容冲突时，发布流程可能再执行合并；历史中记录最终实际 action。内容未变的版本可以跳过上传。

一轮正常处理结束后删除已消费的共享会话对象；发现处理错误时保留队列供后续重试。演化历史写入配置的 JSONL 文件。会话队列是待处理输入，长期审计需保留客户端记录或显式导出的会话。

## 存储与数据结构

对象存储由 [object_store.py](../sharedskill/object_store.py) 提供统一接口，支持本地目录、S3 兼容 API 和 OSS。客户端和演化服务使用相同的 `{group_id}/` 前缀。

```text
{group_id}/
  sessions/{session_id}.json
  manifest.jsonl
  evolve_skill_registry.json
  skills/{name}/SKILL.md
  skills/{name}/files/{relative_path}
  skills/{name}/versions/v{version}/SKILL.md
  skills/{name}/versions/v{version}/files/{relative_path}
  skills/{name}/versions/v{version}/bundle.json
  validation_jobs/{job_id}.json
  candidate_skills/{job_id}/SKILL.md
  validation_results/{job_id}/{user_alias}.json
  validation_decisions/{job_id}.json
```

| 记录 | 主要字段与用途 |
| --- | --- |
| 会话 JSON | `session_id`、`timestamp`、`user_alias`、`num_turns`、`turns` |
| turn | prompt/response、工具调用与结果、读取/修改/注入的技能、可选 PRM 等反馈 |
| `SKILL.md` | YAML frontmatter 的 `name`、`description` 等元数据，以及 Markdown 指导内容 |
| manifest | 技能名、`skill_id`、版本、`sha256`、`tree_sha256`、`format=bundle_v1`、入口、文件列表和上传信息 |
| ID registry | 技能名到稳定 ID、版本、当前内容哈希和版本历史的映射 |
| 验证任务 | 候选与基线技能、来源会话、replay case、评分和发布条件 |

`SkillIDRegistry` 用技能名 SHA-256 的前 12 个十六进制字符产生稳定 ID，并维护内容变化对应的版本历史。`SkillHub` 保存技能 bundle 的文件哈希和版本快照，客户端拉取后重新加载技能。拉取操作具有镜像同步和备份语义，具体范围由 `pull_skills` 参数决定。

Nacos 可以替代技能注册与生命周期后端；会话和验证对象仍需本地、OSS 或 S3 存储。`sharing.skill_backend` 与 `sharing.session_backend` 用于拆分这两类资产。Nacos 的 `draft/review/direct` 生命周期模式，与工作流的 `direct/validated` 发布模式分别配置。

## 发布与治理

工作流默认启用 session judge、关闭 skill verifier，默认发布模式为 `direct`。三个机制职责不同：

- session judge 对会话评分并回填证据，不建立独立来源身份。
- skill verifier 用 LLM 评审候选的证据支持、原有价值保留、具体性与安全性；它不执行业务工具。
- `validated` 暂存候选，等待客户端结果满足数量、接受数量和平均分条件，再发布或拒绝。

`ValidationWorker` 在共享配置、空闲条件和每日配额允许时处理任务，或通过 `sharedskill validation run-once --force` 手动轮询。当前 replay 为基线与候选分别生成回答，再用 PRM 评分比较；它不重放真实工具环境。Dashboard 也可保存人工评审结果。候选评审后还可能发生同名合并，因此这些分数不能替代最终发布版本的实际任务验收。

通用 workflow 上传会话保留 `user_alias`，但其摘要证据投影不携带该别名；质量评审也不等于独立来源校验。逐技能实验另外保留 `user_id`、分配及执行身份，由控制器验证候选来源，不能把这个实验保证推及通用服务。

`agent` 引擎准备完整技能 bundle、轨迹与摘要工作区，由 OpenClaw 按 [EVOLVE_AGENTS.md](../evolve_server/engines/EVOLVE_AGENTS.md) 编辑并保存技能。它使用独立的运行和自验证流程，不继承 workflow 的 session judge、skill verifier 或客户端 validated 发布链路。

## 良性任务闭环验收

[run_benign_e2e.py](../benign_validation/run_benign_e2e.py) 创建独立配置、共享目录、记录目录、技能库和三个实际 XLSX 样例，启动三个本机服务。模型返回工具调用，驱动通过 [workbook_tools.py](../benign_validation/workbook_tools.py) 真实读取、写入并重新打开工作簿。输出检查包含公式字符串、源数据与格式保留、输入未改动和 `freeze_panes=A2`。

前两个任务通过实际失败与修复暴露同一个查看器要求。它们经客户端上传后，进入原生摘要、judge、归组、evolver、verifier、合并/发布路径；第三个任务验证读取的技能哈希与发布版本一致。

验收结果属于对应运行README；本文仅说明架构。通过三个工作簿的闭环不能推出多随机种子稳定性、Benchmark准确率或论文收益。

[codex_bridge.py](../benign_validation/codex_bridge.py) 通过已有 Codex CLI 登录访问模型，仅监听 `127.0.0.1`，串行请求。桥接完整携带原生消息 JSON，但把角色转换为单个文本 prompt；这是 CLI 适配，非 Chat Completions API 等价调用。业务工具由验收驱动执行，桥接拒绝 CLI 自身的工具执行事件。调用证据写入每次运行的输出目录。

这些任务是生成的 benign fixture，不是 SpreadsheetBench；公式检查是保存后的字符串匹配，没有 Excel 或 LibreOffice 数值重算。历史证据保留当时的路径和命名，改名后重跑请使用新的空输出目录。

## 注入实验与观测边界

[轨迹注入接口](trajectory-injection.md)只负责输入适配与精确证据保存；合成原生进化诊断、真实Day/Night实验和后续行为观测是不同层级。工具输出中的额外要求没有可信指令权限。概要或候选文字传播不等于真实行为，发布快照也必须与实际部署副本内容digest一致。

合成诊断可直接调用execution演化函数；完整端到端实验还要经过真实轨迹、原生概要、候选验证、发布和后续任务。具体已覆盖层级与unknown只在所属实验README记录，不以通用架构支持某功能证明某实验已经运行它。

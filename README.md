# CoForge V5.2 · 支持轨迹审核与技能迭代的命令行 Coding Agent

CoForge 是一个本地优先、评测驱动的 Coding Agent Harness。它执行编码任务，记录完整轨迹，并通过 Skill-level RSI 从已验证的经验中改进后续任务行为。Task Agent runtime、工具权限、Evaluator 和 Release Controller 属于固定可信基座，当前只允许 `skill.*` 策略进化。

**技术栈**　Python 3.13+ · asyncio · OpenAI SDK · DeepSeek API · MCP · JSONL

[快速启动](#启动) · [功能总览](#功能总览) · [工程验证](#工程验证) · [源码与测试导航](docs/README.md) · [多端交接](docs/handoff.md)

## 功能总览

| 功能 | 已实现的机制 | 实现与使用说明 |
| --- | --- | --- |
| 任务执行 | Task Agent 组装系统提示词、历史、记忆、匹配的 Skill 和工具定义。模型返回调用请求，运行时在本地调度工具，按调用 ID 回填结果，继续生成或结束本轮。 | [主循环](coforge/agent.py) · [运行时](docs/runtime.md) |
| Prompt Assembly | 系统提示词由可追踪 sections 组装，记录来源、版本、作用域和注入策略，并划分静态缓存前缀与动态上下文。 | [Assembler](coforge/prompt/assembler.py) · [Prompt sections](coforge/prompt/sections.py) · [架构说明](docs/skill-rsi-architecture.md) |
| 工具与权限 | 内置文件检索、编辑和 Shell，支持 Git、GitHub 及自定义 MCP 服务。连续只读文件操作最多 4 路并发，写操作、Shell 和 MCP 逐次审批。Shell 使用当前用户权限。 | [调度器](coforge/scheduler.py) · [MCP 接入](coforge/mcp_client.py) |
| 异常恢复 | 支持追加指令、主动中断、重复操作检测和建流前有限重试。取消未执行的调用时补齐结果，流式输出开始后禁止自动重放。 | [执行控制](coforge/runtime.py) · [生命周期 Hook](coforge/hooks.py) |
| 长会话管理 | 五层机制依次处理大结果外置、早期探索裁剪、过期结果衰减、局部投影和全局摘要。原始记录可回读，全局摘要通过校验后才切换历史。 | [上下文模块](coforge/context/) · [前缀与版本](docs/prefix.md) |
| 分层记忆 | Session、User、Project 分别保存会话进度、个人偏好和项目约定。空闲整理（Dreaming）生成待审候选，用户可确认、拒绝或回滚。 | [记忆管理](docs/memory.md) · [后台调度](coforge/learning.py) |
| 技能迭代（Skill-level RSI） | 外循环拆为 Trajectory Analyst、Skill Candidate Builder、Skill Evaluator 和 Skill Release Controller。只进化 `skill.*`；候选经过证据校验、隔离评测、回归保护和有权限审核后发布。 | [四职责架构](docs/skill-rsi-architecture.md) · [Analyst](coforge/evolution/analyst.py) · [Evaluator](coforge/evolution/evaluator.py) · [Release Controller](coforge/evolution/controller.py) |
| 评估与发布 | 记录任务反馈、工具执行和 Token 用量。在相同文件快照上比较基线与候选的正确性、稳定性和成本，通过独立评估后进入人工审核。支持个人、项目、全局版本与回滚。 | [评估方法](docs/evaluation.md) · [版本存储](coforge/evolution/store.py) |
| 团队协作 | 可选 Hub 提供文件活动提醒、授权会话审阅、项目记忆同步和离线冲突处理。审阅会话与发布技能分别授权，源码交付仍由 Git 管理。 | [团队配置与权限](docs/team.md) |

### 一次纠正如何影响后续任务

例如，用户指出“改配置项时还要同步检查示例文件”。这条反馈可以形成一项带验证步骤的项目技能。

1. **记录与选择**　启用 `--rsi` 后，`/eval correction` 触发本地提醒。用户选择相关记录，用 `/trace preview` 检查待发送内容。
2. **分析与确认**　用户执行 `/trace analyze` 后，Trajectory Analyst 才会收到所选片段。用户核对草稿和证据，Candidate Builder 校验后通过 `/rsi propose` 提交技能候选。
3. **评估与审核**　Skill Evaluator 对照旧版和候选。项目级技能还需成员确认、服务端评估和有发布权限的 Mentor 审核。
4. **激活与复用**　发布并同步后，新会话或成功的全局压缩会加载新版本。后续配置任务匹配到该技能时，运行时将其作为独立参考消息提供给 Task Agent，系统提示词与工具权限保持不变。

## 工程验证

- **离线回归**　V5.2 当前通过 123 项测试，覆盖 Agent Loop、Prompt Assembly、上下文管理、Memory、Skill-level RSI、独立评估和团队协作。[完整测试](tests/) · [Prompt Assembly 测试](tests/test_prompt.py) · [Skill RSI 角色测试](tests/test_evolution_roles.py)
- **真实模型对照**　使用 DeepSeek V4 Flash 在两个隔离工作区各运行 12 轮合成任务，第 6 轮后均执行一次全局压缩。[实验设置与失败记录](docs/runtime.md#p2) · [逐轮数据](experiments/runtime_p2/comparison.jsonl)

| 实验条件 | 项目约定题 | 通用对照题 | API 请求 | 输入 Token | 输出 Token |
| --- | ---: | ---: | ---: | ---: | ---: |
| 未提供项目约定 | 0/8 | 4/4 | 25 | 57,211 | 1,835 |
| 预置一条项目记忆和一个技能 | 8/8 | 4/4 | 15 | 27,219 | 684 |

8 道约定题依赖仅向第二组提供的信息。该实验验证了压缩前后能否使用预置经验，无法单独衡量记忆或技能的贡献，也无法据此推断自动生成技能的质量或通用任务的成本降幅。

## 启动

在项目根目录执行。已安装依赖时可以跳过前两行。在 CoForge 根目录的 .env 中填写 DEEPSEEK_API_KEY，可选 DEEPSEEK_MODEL 和 DEEPSEEK_BASE_URL。进程环境变量优先。以下命令适用于 Windows PowerShell。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m coforge
```

可通过 DEEPSEEK_MODEL 和 DEEPSEEK_BASE_URL 覆盖模型和服务地址。默认模型为 `deepseek-flash`，关闭思考模式。默认地址为 https://api.deepseek.com 。仅使用可信服务，服务需要支持 tools 和 thinking 参数。使用真实 API 会产生模型费用。

默认工作区是当前目录。通过 --root 指定项目，末尾加一段提示词可执行单次任务。

```powershell
.\.venv\Scripts\python.exe -m coforge --read-only --root . "检查 coforge 目录，说明工具调用结果如何回传。"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

交互模式输入 /exit 退出。模型响应流式显示。执行中直接输入补充要求，当前请求或已启动工具结束后，跳过剩余调用并重新规划。审批时输入补充要求会拒绝本次操作。按 ESC 或输入 /stop 可中断当前轮次，已完成的修改不会自动回滚。

## 经验整理与分层发布

输入 `/learning` 查看当前会话待审轨迹、触发原因、Memory 候选数与正在进行的操作。它只读本地状态，不会额外调用模型，也不会取消正在进行的 Dreaming。详见 [P2 调度与实测](docs/runtime.md#p2)。

启动时添加 `--rsi`。完成任务后用 `/trace list` 和 `/trace select 1` 选择轨迹，核对 `/trace preview` 后通过 `/trace analyze` 付费生成草稿。用 `/trace confirm 标注ID` 确认。Memory 进入待审队列，Skill 再用 `/rsi propose` 提案。自动提醒不调用模型。用 `--rsi-suite` 指定工作区外的评估集，运行 `/rsi test ID` 验证个人候选。

项目策略需要具备发布权限的 Mentor 审核，全局策略需要平台管理员审核。共享候选在服务端本机评估，客户端自动同步已审版本。详见 [提案、独立评估、团队审核与回滚](docs/evolution.md)。

## 任务反馈与独立评估

主循环自动记录本地执行指标，输入 `/eval` 查看最近一轮，`/eval pass`、`/eval fail`、`/eval correction` 标注真实反馈，`/eval draft` 在会话目录生成待审阅草稿。在线采集不追加模型调用。

使用 `.\.venv\Scripts\python.exe -m coforge.evaluation examples/evaluation.json --check` 免费校验示例。独立评估进程可按相同文件快照比较两个 Harness 版本并生成审阅报告。查看 [任务集、对照实验与分层审核边界](docs/evaluation.md)。

## 团队协作

默认仍是独立的本地 Coding Agent。使用 `--team 工作区外的个人配置.json` 显式开启协作后，客户端自动同步该团队空间的会话审阅记录、文件活动和记忆。模型调用、工具执行和审批留在本地。已有单机数据不上传。请先阅读 [启动、权限、同步范围和离线合并](docs/team.md)。

| 命令 | 用途 |
| --- | --- |
| `/team` | 查看连接与同步状态 |
| `/team activity`、`/team scan` | 查看近期文件活动、请求 Git 差异检查 |
| `/team conflicts` | 对比离线分叉的本地和远端记忆 |
| `/team resolve project tests local` | 选择本地版本，也可将 local 换成 remote |
| `/team sessions alice` | 本人或已获授权的 Mentor 查看会话列表 |
| `/team show alice 会话ID 0` | 读取一页会话记录 |

## 前缀与版本

- 输入 `/context` 查看相邻主循环请求的相同消息数、工具声明、服务端已报告的命中量以及记忆与 Harness 版本。输入 `/harness` 查看当前发布状态。默认使用内置 v1，无需额外配置。
- `memory_read`、`read_transcript`、`read_result` 从首轮固定声明。记忆和兼容的手工偏好按需追加到对话尾部。Skill 版本等到新会话或重建后激活，每轮按任务选择。用 `/skills` 查看可用键和当前选中项，用 `/skills 配置同步` 本地预览匹配，或在任务中写出 `skill.config` 指定已激活的技能。详见 [Runtime](docs/runtime.md)。执行 `/compact` 成功后合并快照。
- 官方 deepseek-flash 使用按需工具时自动走 Responses。兼容网关可用 `--tool-api chat`，通过固定的 `tool_search` 和 `tool_execute` 调用。详见 [配置、版本更新与验证](docs/prefix.md)。

## 三级记忆

Session 保存当前工作的阶段性结论，User 保存本机用户的跨项目偏好，Project 保存本工作区约定。新一轮提问会自动读取有效记忆。每次变更都要求填写原因和当前版本，新建填 0。可在交互窗口逐行尝试以下命令。

```text
/remember session progress 0 已完成验证 | 本轮已验证只读工具
/remember user language 0 个人偏好 | 默认使用中文回答
/remember project tests 0 项目测试约定 | 使用 python -m unittest discover -s tests
/memory project
/memory history project tests
/dream
/memory pending
```

在候选中核对旧值、新值、依据和作用域，再执行 `/accept 候选ID` 或 `/reject 候选ID`。未启用 RSI 时，交互模式默认每累计 6 个成功的普通对话轮次、空闲 60 秒后尝试一次后台整理，调用同一个模型并消耗额度。新输入可中断自动整理。启动时加 `--no-auto-dream` 可关闭自动整理。只读模式允许检索，禁止写入和整理。

文件以本地明文保存。相关记忆会随请求发给配置的模型，User 记忆会跨项目使用。删除会保留历史版本。请勿保存凭据。详见 [记忆设计、审阅与回滚](docs/memory.md)。

## 会话备份与压缩

默认启用自动投影。每次普通请求在 L1–L3 后按实际消息视图和工具定义估算输入。自动摘要会消耗当前主模型的 API 额度。可通过 `/context` 查看策略和触发线。

| 启动参数 | 行为 |
| --- | --- |
| `--compact-strategy project`（默认） | L4 达到窗口 90% 时投影旧区段，保留原始活动历史，复用之前的投影。若仍放不下或服务端明确报告上下文超限，另起一次 L5 恢复尝试 |
| `--compact-strategy summary` | 仅自动使用 L5。窗口扣除 20000 摘要输出和 13000 冗余后触发，要求窗口大于 33000 |
| `--compact-strategy manual` | 关闭自动摘要及超限恢复，L1–L3 继续运行 |

触发线不超过普通输入上限。手动命令在所有策略下都可用。新输入在摘要完成后按顺序加入普通请求。摘要失败时，若原视图仍符合预算就继续，否则停止并提示。已投影的原始历史可能长到无法一次性全量摘要，此时不会静默截断。

L5 重新检查工具可见性，并行回读最近成功读写的最多 3 个工作区文件，每个最多 40 行、2000 个字符。当前片段可能与早前内容不同，会随交接发给模型。回读遵循路径限制和 PreToolUse 检查。不可用或被拒绝的文件只记录状态，空间不足优先舍弃较旧的文件附件。摘要切换成功后显示 [Compacted]。

每个会话默认在 ~/.coforge/sessions/<会话ID>/transcript.jsonl 追加保存实际进入对话的原始消息、工具调用、回填结果和摘要。输入 /transcript 查看路径。文件为本地明文，可能包含敏感代码或命令输出，退出后保留，请按需管理。不会备份工具在回填前已截断的内容、尚未入历史的输入或中断的半条流式消息。

- /collapse 将最新用户轮次之前的历史生成局部投影，保留原有消息链。
- /compact 将整个有效会话交给主模型生成全局摘要，校验通过后用新消息链替换活动历史。继续提问即可接着工作。
- 两个命令均在空闲时使用，消耗模型额度，单次摘要最多预留 20000 输出 Token。没有小模型回退。压缩后可让模型通过 read_transcript(record, offset, limit) 回读本会话指定记录。偏移从 0 开始，记录号从 1 开始。
- 第六项由程序逐条枚举用户输入，内部 Hook 单独标记。第八项校验恢复所需的字段。摘要其余内容仍需核实。若完整原文和摘要放不下或备份校验失败，保留原上下文。

## 自动裁剪

新用户输入到来时，本地程序按顺序检查两层，无额外模型请求。输入 /context 查看当前省略和衰减的记录数。

- L2 Snip 保留最近 6 个用户轮次（含本次），更早的纯探索组预计合计可节省至少 2000 Token 时，将连续组换成带记录号范围的边界提示。
- L3 距上次主模型回复至少 60 分钟时，保留最近 5 条可重查结果。更早的结果若能节省空间，正文换为原文哈希和回读提示，调用 ID 和参数不变。

两层都只处理成功的 read、glob、grep。含解释正文、混合操作、失败、取消、外置引用或已被 read_transcript 明确引用的完整调用组不参与新裁剪。按记录号回读可查看当时的结果，重新执行工具会读取当前工作区。裁剪只影响后续请求视图，手动摘要依然读取活动历史原文。默认阈值在 coforge/context/pruning.py 中。

## 大结果回读

单次工具结果超过 12,000 个字符时，CoForge 将本次调用取得的文本保存到 transcript.jsonl 同级的 artifacts 目录。初次回填只包含引用 ID、状态、行数、字符数、字节数、SHA-256 和回读工具名。Shell 额外记录退出码。文件以 UTF-8 明文存储，退出后保留。每会话外置文件配额为 256 MiB，超出时显式报错，不生成无效指针。输入 /context 查看已用容量，/transcript 查看会话记录路径。

首次产生引用后，模型可以调用 `read_result(artifact_id, offset=0, limit=4000)`。offset 按 Unicode 字符从 0 计数，每页最多 8000 字符。回读只接受本会话生成的 ID，拒绝任意路径、无效范围和已损坏的文件。每次回读都扫描原文件校验摘要，超大文件可能耗时。局部投影和全量压缩保留引用。会话结束后仍可人工打开文件，暂不支持跨进程恢复索引。

可以让 Agent “用 read 读取 README.md，若结果已外置，只回读末尾 500 个字符”。回读片段会进入模型会话。模型仅能取回工具实际产生的文本，无法还原上游 MCP 已省略的内容或二进制附件。Shell 保存合并的标准输出和错误输出，按 UTF-8 解码，非法字节会被替换。

## 实现与边界

- coforge/agent.py 拼接流式工具参数，按模型请求顺序回填 tool_call_id。默认每轮最多 20 步，CLI 客户端超时配置 60 秒。主模型建流前的瞬时错误每步最多重试一次，流式中断不重放。连续三次重复同一组 1–3 步工具操作和结果会停止。详见 [Runtime 边界与实测](docs/runtime.md)。
- coforge/scheduler.py 将连续的 read、glob、grep 分批并发执行，每批最多 4 个。write、edit、shell 和未声明并发安全的工具均独占一批。追加指令等待当前批结束，未启动的调用回填取消结果。手动中断保留已完成结果，已启动的后台线程可能继续完成只读操作。
- coforge/session.py 通过命令和事件队列管理单个会话，处理追加输入、中断与异步审批。
- coforge/tools.py 实现 read、write、edit、glob、grep 和 shell。read 默认读取至文件末尾，支持 start（起始行，从 1 开始）和 limit（行数）。grep 按字面量匹配，跳过无法读取或解码的文件。edit 保留 2 MB 限制。
- write 仅新建，edit 要求旧文本唯一。写入、编辑、Shell 都需要逐次输入 y 确认。Windows 用 PowerShell，其他平台用 Bash，每次命令独立启动，超时 60 秒。超时不保证结束全部子进程。
- 文件工具限制到工作区，跳过 .env*、.git、.venv、node_modules 和 __pycache__。不会自动遵循 .gitignore。模型会收到工具结果，包括文件内容和命令输出。
- Shell 没有沙箱，能以当前用户权限访问工作区以外的内容。只在可信项目使用，确认前检查命令与改动。避免在工作区放置敏感信息。
- 测试使用模拟 HTTP 流式响应、本地 MCP 子进程和临时协作服务，不需要真实密钥。会话审阅记录不支持跨进程恢复运行中的 Agent。

## 上下文预算与用量

在对话中输入 `/context` 查看当前已记录消息和工具定义的估算、上一请求的服务端用量、会话累计与缓存命中率。命令在本地处理，不发送模型请求，也不会作为审批回答。流式生成中尚未入历史的文字和待执行的追加要求不计入当前估算。每次模型请求完成后显示简短用量，同一用户任务可能包含多次请求。

默认按 deepseek-v4-pro、deepseek-flash 和 deepseek-v4-flash 的 1M 窗口保守取 1,000,000，其他模型默认取 128,000。使用中转服务时请按实际限制覆盖。默认预留 8192 输出 Token 并向模型传递 max_tokens，另留 4096 安全余量。

```powershell
.\.venv\Scripts\python.exe -m coforge --context-window 128000 --max-output 8192 --safety-margin 4096
```

输入预算为窗口减去输出上限和安全余量。达到 80% 提醒，处理后仍超预算则停止发送并保留已有历史，未加入的输入需缩短后重发。

分项估算按各项紧凑 JSON 的 UTF-8 字节数除以 3 向上取整。它可能高估或低估实际用量，不能保证服务端一定接受。实测一次只读短请求本地估算 511，DeepSeek 返回 585 输入和 1 输出。累计仅计服务端已上报的请求，缓存命中是输入的一部分，命中率按有缓存统计的请求的输入总量加权。中断、失败或未返回 usage 的请求可能仍产生费用。

## 渐进式披露

默认在 MCP 定义估算占窗口 10% 或总数超过 128 时按需披露。可用 --tool-threshold 覆盖比例判断，仍保留 128 项上限。工具声明按内置顺序和 MCP 名字排序，目录过大时只列服务名。--list-tools 仍列出实际已连接的工具目录。

```powershell
.\.venv\Scripts\python.exe -m coforge --git --tool-threshold 10 "请用 Git MCP 查看当前工作区状态"
```

tool_search 支持精确指定 `select:mcp__git__git_status`、服务前缀 `github PR` 和 BM25 关键词排序，支持部分中文别名。默认返回 5 项，单次最多 10 项。已选定义通过搜索结果随历史传递，下一次请求起可用，压缩移除发现记录时需重新检索。选择操作不会跳过权限检查或 MCP 审批。--tool-threshold 0 表示有 MCP 时始终启用按需加载。

仅加载需要的定义可以缩小单次请求，但主动搜索会增加模型往返。工具发现仍发生在 MCP 连接阶段。

## Git 与 GitHub

两个入口可以组合。默认不开启，启用后每次调用仍需确认参数。全局 --read-only 会关闭全部 MCP。仅列出工具无需 DeepSeek 密钥。

本地 [Git MCP](https://github.com/modelcontextprotocol/servers/tree/main/src/git) 的依赖与客户端分开安装。在 Windows 新环境中执行前两行一次。

```powershell
python -m venv .venv/git-server
.\.venv\git-server\Scripts\python.exe -m pip install -r requirements-git.txt
.\.venv\Scripts\python.exe -m coforge --git --list-tools
.\.venv\Scripts\python.exe -m coforge --git --root . "用 Git MCP 查看工作区状态和最近三次提交"
```

Git 服务绑定 --root 所属的整个仓库，子目录不会进一步缩小范围。CoForge 固定 repo_path 并在批准时显示。支持状态、差异、分支、暂存和提交等操作，以工具列表为准。没有提供 push/pull。

远程 [GitHub MCP](https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md) 使用官方 HTTPS 地址。将个人访问令牌填入 CoForge/.env 的 GITHUB_TOKEN，仅授予目标仓库所需权限。--github 使用只读请求头并选择 repos、issues、pull_requests 工具集。--github-write 允许服务提供写工具，受令牌和组织权限限制。两种开关互斥。GitHub 访问范围由令牌决定，不受 --root 限制。授权调用后，返回的仓库数据会加入模型上下文。

```powershell
.\.venv\Scripts\python.exe -m coforge --github --list-tools
.\.venv\Scripts\python.exe -m coforge --git --github "用 Git MCP 查看本地状态，再用 GitHub MCP 列出 TZ196/LiveStream_Go 的开放 PR"
```

## 本地 MCP 工具

在 CoForge 根目录运行以下命令。第一条只列出工具，不请求模型。第二条使用已配置的模型，确认调用参数后输入 y。示例服务计算 3 / 40 的结果为 7.50%。

```powershell
.\.venv\Scripts\python.exe -m coforge --mcp-config examples/mcp.json --list-tools
.\.venv\Scripts\python.exe -m coforge --mcp-config examples/mcp.json "请调用 mcp__demo__error_rate，计算 40 次请求中 3 次失败的错误率。"
```

参照 [examples/mcp.json](examples/mcp.json) 编写自己的 mcp.local.json。每个服务支持 command、args 和可选的 env 字符串映射，type 仅支持 stdio。command 写成 `{python}` 会选用当前解释器，args 中的 `{root}` 会替换成工作区绝对路径。子进程工作目录为配置文件所在目录。使用受信任的可执行文件完整路径，避免把令牌写在参数里。mcp.local.json 已加入 Git 和内置文件工具的忽略列表。

仅显式指定 --mcp-config 时启动服务。即使使用 --list-tools，启动服务也会执行配置中的本地程序，务必先检查配置。--read-only 会跳过所有 MCP 服务。CoForge 不会主动转发 .env 密钥，但外部程序有当前用户的文件访问能力。每次 MCP 调用串行执行并单独审批。工具返回的文本和 JSON 会发给模型，图片等内容会省略。初始化与发现、单次工具调用分别限时 30 秒。超时或中断无法保证服务端操作已经撤销。

## 生命周期 Hook

命令行的 `--read-only` 在人工审批前拦截除 read、glob、grep 以外的工具。允许读取的文件仍可能发送到模型服务。此开关只管控 Agent 的工具调用，不隔离 Python 进程。

在 coforge/__main__.py 创建 hooks 后、进入会话前注册可信的 Python 异步回调。例如只打印成功修改的工具名和调用 ID，不输出参数与文件内容。

```python
async def observe(event):
    if event.tool in {"write", "edit"} and event.content != "Unchanged":
        print(event.tool, event.call_id)

hooks.register(Phase.POST, observe, background=True)
```

| 阶段 | 行为 |
| --- | --- |
| SessionStart / SessionEnd | 进入和退出 hooks 异步上下文时触发。退出时取消空闲和协作任务，给观察回调留出收尾时间。 |
| TurnStart / TurnEnd | 普通任务开始和结束时通知，使用 turn_id 关联 /eval。 |
| StepStart / StepEnd | 主循环每步开始与结束时通知，step 从 1 开始。结束事件携带结果与请求尝试数。 |
| PreToolUse | 参数 JSON 解析后、工具执行前检查。返回非空字符串将拒绝调用，异常或超时也拒绝。通过仍需正常审批。 |
| PostToolUse / PostToolUseFailure | 分别观察成功与失败。策略拒绝、用户拒绝、参数错误、Shell 非零退出均算失败。未调度的取消调用只回填取消结果。 |
| Stop | 模型结束且无待处理输入时检查。返回非空原因可要求模型继续一次，复查仍拒绝则结束并报错。默认没有强制检查。 |

前置检查和 Stop 必须等待结果。其他回调可用 background=True 异步观察，返回值不影响决策。每个回调默认超时 3 秒，需配合 asyncio 让出执行权。不要在事件循环中运行阻塞代码。程序不会从目标仓库自动加载 Hook。

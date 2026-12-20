# V5.0 Evaluation

Skill RSI 的评估职责见 [Skill-level RSI 架构](skill-rsi-architecture.md)。Evaluator 只接收冻结的候选键和评测套件，不能接受 Meta Agent 的自评、修改 grader 或直接发布候选。

## 在线采集

普通任务开始时分配 id。结束时新增 reason 与 steps 数组，旧记录缺少这些字段时按未知处理。每项记录步骤号、主模型请求尝试数、耗时与结果，并按需记录调用数、恢复操作、重试原因或重复周期。步骤数与用量中的请求数可能不同，后者还会计入摘要调用。详见 [Runtime](runtime.md)。

每次主循环执行普通提问，生成一个 turn。中途追加的用户输入属于同一轮，/memory、/dream、/compact、/eval 等管理操作单独执行。每轮结束在本会话 transcript.jsonl 旁追加 evaluation.jsonl。写入失败保留内存中的最后一轮，/eval 显示告警。团队归档只同步原有审阅数据，不上传此文件。

| 命令 | 行为 |
| --- | --- |
| /eval | 查看当前会话轮数、日志位置与最后一轮指标 |
| /eval pass | 明确标记最近一轮满足要求 |
| /eval fail | 明确标记未满足要求，并生成反馈事件 |
| /eval correction | 标记用户纠错事件 |
| /eval draft | 将本轮用户原文导出为会话目录下的本地开发集草稿 |

completed 仅表示主循环结束。error 与 interrupted 分别记录异常结束和用户中断。反馈事件通过 turn ID 关联，保留历史记录。每 10 轮触发 batch，同一工具在最近 10 轮累计至少两次失败会在再次失败时触发 repeated_tool_failure。执行异常、权限拦截与用户负反馈也生成触发标记。这些是待分析线索，不能单凭拦截或失败推断 Harness 有缺陷。仅启用 V5.1 的 --rsi-auto 时触发后台提案。

日志含伪名化的用户、项目标识、会话、原始记录号区间、开始结束版本、工具计数、耗时与请求用量。重复调用以本轮工具名和参数字符串相同为准。日志不保存提问、工具参数、输出或哈希签名。工具名和指标仍可能泄露业务信息，请限制文件访问。耗时包含审批等待。reported 小于 requests 代表用量不完整。

## 构建任务集

复制 [示例](../examples/evaluation.json) 的结构。发布时将真实留出集放在只有评估进程能读的独立目录。示例公开，仅用于检查接线。套件是 JSON 数组，各项有唯一 id、split、origin、prompt、files、checks。

- development 用于诊断和改进，regression 用于防退化，holdout 用于检验泛化。相同提问和初始文件不能重复出现。语义近似问题仍需人工去重。
- origin 为 manual 或 trace，holdout 仅接受 manual。同一候选按留出题目和初始文件指纹登记评估尝试，取消或异常也占用一次。重试需换独立留出集。该检查不能识别语义近似题或跨候选试探。草稿只含按顺序拼接的用户原文和空断言，不会自动拷贝工作区。凭据检测有局限，必须人工脱敏并补齐当时的最小文件快照、验收条件。把审阅后的对象放入数组，空断言会被拒绝。
- files 是相对路径到 UTF-8 文件正文的映射。checks 支持 file_equals、file_contains、python_syntax、absent、answer_contains。文件检查需要 path，文本比较需要 value。语法检查只解析 AST，不执行生成代码。评估器不会把断言交给 Agent。每个用例只使用自己的初始文件，不复原整段会话的时间线。

## 运行比较

在 CoForge 根目录执行。第一条免费校验用例。第二条会调用所配置的模型，示例默认运行 3 个任务 × 2 个版本 × 2 次，每轮主循环最多 12 次请求。

```powershell
.\.venv\Scripts\python.exe -m coforge.evaluation examples/evaluation.json --check
.\.venv\Scripts\python.exe -m coforge.evaluation examples/evaluation.json --candidate examples/harness.json --output report.json
```

可指定 --baseline 已批准发布文件，默认内置 v1。--candidate 是完整的候选发布链。两个文件在比较前冻结，策略相同会拒绝比较。--repeats、--steps、--timeout 分别限制每个版本重复次数、主循环步数和单次试验秒数。--scope 可填 user、project、global。--judge 仅为开发集和回归集里存在失败或重复调用的回答额外请求一次同级模型，独立上下文只看提问和最终回答，不影响结论，额外用量不计入主循环成本。

每次试验创建新的临时工作区、记忆与会话，关闭 Shell、MCP、团队同步、Dreaming 和自动压缩。仅在临时工作区允许文件修改。没有系统级沙箱，不能用来执行不可信代码。模型和服务端前缀缓存仍可能波动，因此交替安排两版顺序，记录原始用量与缓存统计。当前比较的是已加载的策略快照，不覆盖生产会话热切换成本。

## 读取报告

- reject 表示候选触发权限拦截、某任务通过次数下降或不稳定任务数增加。不稳定指同一版本同一任务在多次运行中有成功也有失败。
- inconclusive 表示服务异常、覆盖或重复次数不足、未证明收益等情况。服务异常中止剩余试验。缺失用量不会按零成本处理。
- review 表示可进行人工复核。默认要求三个集合都有任务，至少重复两次，正确性和稳定性优先。两版全部通过且有完整用量时，总输入输出 Token 至少减少 5% 才认作效率收益。5% 是起始参数，不是统计显著性结论。退出码 0 用于校验成功或 review，2 用于 reject 和 inconclusive。

报告保留非留出任务的逐次指标、套件和版本指纹、分组通过次数，留出任务仅提供聚合结果。应限制反复试探留出集并定期换题。模型请求仍会把该任务提问和工具读取的文件发给配置的模型服务。

## 给未来外循环的边界

外循环可按 triggers 选取线索，依据 session 与 first/last 从已经授权的本地记录归因。evidence(paths, ids, scope) 只接受宿主选取的授权日志，从实际记录去重统计，不接受模型填写的样本数。初步覆盖条件为 User 单人、Project 同项目至少两人、Global 至少两人且至少两个项目。日志没有签名，计数只用于筛选。服务端仍需独立认证和授权。

比较报告中的 requested_scope 只表示提案范围，scope_evidence 默认未核实，publishable 恒为 false。项目发布需具备项目发布权限的 Mentor 审核，全局需平台管理员审核。独立评估没有发布权。后续审核与同步见 [V5.1 分层发布](evolution.md)。

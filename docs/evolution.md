# V5.2 基于轨迹的 Skill RSI

完整职责、接口和权限边界见 [Skill-level RSI 架构](skill-rsi-architecture.md)。当前 RSI 只进化 `skill.*`，Task Agent runtime、Evaluator、评测集和发布控制器属于固定可信基座。

## 四个职责怎样配合

Task Agent 使用固定的编码助手提示词，通过工具调用循环与用户交互。外循环分为 Trajectory Analyst、Skill Candidate Builder、Skill Evaluator 和 Skill Release Controller。Analyst 只审查宿主选择的轨迹并提出假设；Builder 负责纯校验和草稿构造；Evaluator 在冻结的 baseline/candidate 上独立重放；Release Controller 只执行有权限的审核、发布和回滚。

启用 RSI 后，每完成一轮普通任务，Ledger 更新本地统计。每累计 10 轮、当前轮执行错误、权限拦截，或本轮失败的工具在最近 10 轮累计失败至少 2 次，都会提示检查轨迹。中断时不弹出提醒。/eval fail 和 /eval correction 会立即提示。一次任务内的多次模型请求不分别计轮。只有 /trace analyze 才调用 Meta Agent，一次分析一轮的选定片段。/dream 是单独的 Memory 整理请求。

通过 /learning 查看最近十轮内的待处理提醒。相同轮次的触发原因合并，/eval pass 仅撤回人工负反馈。一次分析没有候选、Memory 成功转入待审或 Skill 成功提案时移除对应提醒。失败或取消不视为处理完成。详见 [调度规则](runtime.md#p2)。

## 先在个人会话试用

在 CoForge 根目录启动。模型配置沿用 .env。以下示例把 tests 作为工作区，评估集放在工作区外。示例题公开，真实评估请另备保密的评估集。

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m coforge --root .\tests --rsi --rsi-suite .\examples\evaluation.json
```

1. 完成任务后可以用 `/eval correction` 或 `/eval fail` 标记整轮。批量、执行异常、反复失败和权限拦截也会触发本地提醒。提醒不发送轨迹。用 `/trace list` 查看最近十轮及记录范围。
2. 用 `/trace show 1` 查看第一轮。用 `/trace select 1` 选择该轮，或 `/trace select 1 2-9` 限定记录号。修订时追加已有键，例如 `/trace select 1 2-9 skill.verify`。记录号按本地实际输出替换。
3. 用 `/trace preview` 核对片段、整轮反馈与所选 Skill。确认可以发送后输入 `/trace analyze`。这一步会调用模型，返回标注和候选草稿，或无候选。输入 `/trace cancel` 可清除当前选择。命令不会撤销已经写入的确认记录或提案。
4. 检查问题记录 records、用户依据 basis、实际行为、期望、不确定性、旧值与候选内容。需要修正时用 `/trace edit 标注ID 观察 | 期望 | 不确定性`，其他字段可重新手工标注。用 `/trace confirm 标注ID` 确认。整轮反馈、工具输出和模型推断均不能单独作为用户依据。
5. Memory 进入 `/memory pending`，通过 `/accept ID` 或 `/reject ID` 处理。Skill 使用 `/rsi propose` 将确认后的内容写入个人候选或共享草稿。单次明确纠正可以支持可复用步骤。一次性的工具请求无需沉淀，请拒绝错误归因。
6. 用 `/rsi list user` 审阅。通过 `/rsi test ID` 付费比较冻结的旧版和候选。仅 review 可用 `/rsi approve user ID` 发布，也可用 `/rsi reject user ID 理由` 拒绝。用 `/harness` 查看激活状态。示例 `/rsi rollback user 1 2` 将 v1 的有效 Skill 发布为 v3。
7. `--rsi-auto` 兼容旧启动方式，和 `--rsi` 一样只在本地提醒。若同时指定 `--rsi-auto-test --rsi-auto --rsi-suite 文件`，确认后执行 `/rsi propose` 会额外付费评测个人候选。可以用 /stop 中断。评估不会自行发布。

## 容量与合并

预览里的 capacity 只包含各层已发布 Skill 的序列化字符用量和上限。普通分析不会把整个 Skill 库交给模型。新场景优先独立，已知流程有错误时随时可以指定原键修订。同层其他键的适用条件、步骤、验证和限制四个数组完全一致时，改标题也不能重复新增。此检查不识别所有近义改写。

新增后恰好 6000 字符仍允许提案。只有将超过这个上限时才进入容量合并流程。单条内容仍需满足 1000 字符限制。宿主在同层按标题、条件、步骤的英文词和相邻汉字重合度推荐最多三个已有键，旧文本按正文匹配。这里没有额外的模型调用。

1. 场景相关时用 `/trace merge skill.verify` 指定已有键，不合适就用 `/trace cancel`。
2. 再次 `/trace preview`，检查新增建议、目标原文和轨迹。确认后用 `/trace analyze` 让 Meta Agent 判断是否合并。若不兼容，应返回无候选。
3. 合并只允许修订同层原键，不能删除或自动发布。复查是否保留原有能力与限制，再按正常确认、提案、独立评估和人工审核流程处理。一次只修订一个已有 Skill，不批量合并多个已发布版本。

## 手工标注

预览后可跳过模型，输入单行 JSON。以下示例假设记录 2 是用户明确说明，记录 3 是相关行为。Memory 的 patch 只含 scope、key、text、reason。

```text
/trace manual {"kind":"skill","records":[3],"basis":[2],"observed":"遗漏样例","expected":"检查配置样例","uncertainty":"只在本仓库观察到","patch":{"scope":"project","key":"skill.config","cause":"遗漏检查","reason":"减少配置不一致","value":{"title":"配置同步","when":["配置变更"],"steps":["核对样例"],"verification":["比较配置项"],"limitations":["不读取真实密钥"]}}}
```

## 隐私、存储与兼容

每次选择同一轮内最多 32 条连续记录。单个内容或参数最多展示前 600 字符，完整选择的紧凑 JSON 限 12000 字符，另检查模型预算。疑似凭据、邮箱和部分个人路径会被屏蔽，规则可能漏报。发现敏感信息请取消或重新选取。外置结果只标记省略，不读取 artifact。工具调度与结果返回顺序在每组模型调用内计数，缺失顺序不推断。调用与结果未配对时拒绝分析。

本地会话 annotations 目录保存确认的标注、记录号及片段指纹。原文仍在 transcript。选择和未确认草稿只保留在当前会话。个人版本保存在原 evolution 目录的 user.json，共享草稿在 drafts，已同步快照在 shared.json。共享只发送审核过的候选字段、范围、基线和草稿 ID。Hub 无法独立证明本地引用的事实，仍须审核适用性。

新候选只允许 skill.*，结构化内容编码为有长度限制的 JSON 文本，删除使用 null。旧文本 Skill 继续可读。个人、项目、全局每层最多 6000 字符，同名键 Global 优先，其次 Project、User。从激活快照中按任务选择 Skill，匹配项通过独立 skill_reference_only 参考消息加载，不改变系统提示词、工具权限或运行参数。发布、同步与激活分开。新会话或 L5 成功后整体切换，L4 和失败的重建保留当前快照。不会保证服务端缓存命中。可用 /skills 查看，选择和预算见 [Runtime](runtime.md)。评测同样走按需选择，评估套件需要包含能实际触发该 Skill 的任务。

原始版本链保留。旧 prompt、memory、runtime 策略停用，回滚仅恢复目标版本的 Skill。旧候选需重新标注并评估，仍可查阅和拒绝。旧客户端不具备过滤逻辑，团队应一并升级客户端与 Hub。普通 Memory 和显式手工 Harness 配置独立管理。

## 项目与全局审核

沿用 [团队配置](team.md)。服务端本机管理员可以执行以下命令。publisher 与查看 mentee 会话的授权独立，项目审核必须同时是提案人的 Mentor 和该项目发布人。平台管理员拥有整台 Hub 的 Global 发布权，限可信管理员账号。撤销分别用 unpublisher、unplatform_admin。

```powershell
& $py -m coforge.team.admin --acl $acl --project demo publisher mentor
& $py -m coforge.team.admin --acl $acl --project demo platform_admin admin
```

1. 客户端启动时附带 `--team 个人配置文件 --rsi`。输入 `/rsi sync` 同步项目与全局已审版本。团队后台也会定期同步。
2. `/rsi drafts` 查看本地共享草稿，授权范围由人工核实。确认脱敏后使用 `/rsi submit 草稿ID`。只发送候选、草稿 ID、作用域和基线，不发送原始日志。项目候选对项目成员可见，全局候选对该 Hub 各项目成员可见，包括原因及提案账号。后续操作使用返回的服务端 ID。
3. `/rsi list project` 查看最近 50 条记录。另一位成员确认同类需求后用 `/rsi endorse project 服务端ID`。提出者计一次，重复确认不累加。项目至少需要两个当前成员，全局至少两个不同账号名且覆盖两个项目。这是实名适用性确认，不是独立执行轨迹证明。账号由本机管理员管理。
4. 可信服务端操作员在 Hub 主机使用相同数据目录与独立评估集执行下方命令。服务端独立读取候选，对照、核实版本指纹后写回结果。客户端不能上传评估分数。

```powershell
& $py -m coforge.evolution --data "$hub\data" --project demo --scope project --suite "$hub\private-suite.json" 服务端ID
```

5. 审核人核对变更、风险、评测结果和影响范围后输入 `/rsi approve project 服务端ID`，或 `/rsi reject project 服务端ID 理由`。禁止自审。全局流程将范围替换为 global。项目发布人可以用 `/rsi rollback project 目标版本 当前版本` 回滚，全局回滚要求平台管理员。

候选只能基于当前作用域的最新版本。检查和发布持有同一文件锁，评测期间不持锁。基线过期须重新提案，不能强推。每次发布通过原子替换保存审核结论和新版本。多人使用时要区分已发布和已激活的版本。

## 评估边界

沿用 [V5.0 评估规则](evaluation.md)。每次比较冻结单个作用域的策略快照，不验证所有用户层组合或长会话热切换。评估工作区禁止 Shell 与 MCP。可用可选的 memories 对象给用例提供测试用项目记忆，例如 `{"runner":"use pytest"}`。不要拿无记忆样本证明检索优化，或用串行任务证明并发收益。正确性、稳定性和成本的结论只适用于被测样本。模型输出存在随机性，review 仍需要人工复核。


# V5.1 Meta Agent 与分层 Harness RSI

## 先在个人会话试用

在 CoForge 根目录启动。模型配置沿用 .env。以下示例把 tests 作为工作区，评估集放在工作区外。示例题公开，真实评估请另备保密的评估集。

```powershell
$py = ".\.venv\Scripts\python.exe"
& $py -m coforge --root .\tests --rsi --rsi-suite .\examples\evaluation.json
```

1. 正常完成一个编码任务。若结果有问题，输入 `/eval correction` 或 `/eval fail`。
2. 输入 `/rsi propose`。外循环使用同一模型的独立请求，可能返回 no_change、个人候选或共享草稿。没有执行工具权限。
3. 输入 `/rsi list user` 查看个人候选，包括 cause、reason、old、patch、风险、基线、证据和评估历史。用实际 ID 替换下列 ID。
4. 输入 `/rsi test ID`，对照当前个人层与候选层。该命令会多次调用模型并占用当前会话，可用 /stop 中断。默认 3 道示例题共 12 个试验，每个试验最多 12 次主循环请求。默认不会自动评估。
5. 只有 review 候选可以执行 `/rsi approve user ID`。也可输入 `/rsi reject user ID 不适用于其他仓库`。failed 保留失败历史，inconclusive 允许更换评估集重试。所有发布都需人工决定。
6. 输入 `/harness` 查看生效层版本。假设当前个人层为 v2，输入 `/rsi rollback user 1 2` 会把 v1 内容发布为 v3。修改和删除在新会话或成功的 /compact 后生效。回滚是受权恢复已发布的快照，不再跑试验。

`--rsi` 启用手动提案与已审版本。指定 `--rsi-suite` 或 `--rsi-auto` 也会启用。默认不运行外循环。启用 --rsi-auto 后，V5.0 批量、反复失败、执行错误、拦截或显式负反馈可触发一次后台推理。触发重叠时跳过，退出时取消未完成推理，适用于常驻交互会话。/rsi 显示上次后台结果。只读会话不生成或发布候选。

只有同时指定 --rsi-auto、--rsi-suite 和 --rsi-auto-test 才会在后台自动评估新生成的个人候选，会额外消耗整套重放的模型额度。共享候选仍停留在本地草稿。评估通过后仍需用户明确批准。

## 隐私与记忆

外循环从本会话最近 10 轮中提取指标、用户反馈、每轮最后 3 条用户消息各前 400 字、已发布层和历史经验。检测到疑似凭据的用户消息会整条替换。检测不能保证清除所有敏感信息。启用自动提案前须确认允许发送这些内容给配置的模型。没有给外循环完整工具输出、测试答案或隐含的跨员工会话读取权。

单机记录位于 ~/.coforge/evolution/用户摘要，团队模式在各团队配置的本地数据目录下独立保存。个人策略在同一存储域内跨会话复用。user.json 保存提案、评估摘要、拒绝理由和版本链，reports 保存独立报告，drafts 保存共享草稿，shared.json 缓存批准的共享版本。记录为本地明文。外循环参考最近 8 条个人提案及上次查看的每个共享范围最近 4 条经验。它们不会自动注入内循环。

## 可变内容

| 键 | 生效方式 |
| --- | --- |
| prompt.名称 | 可审核的编码偏好 |
| skill.名称 | 带适用条件的文本步骤，随策略注入，不能执行脚本 |
| memory.名称 | 以 memory_reference_only 附件传递的版本化背景信息，不覆盖 Dreaming 和原有记忆库 |
| runtime.parallel_reads | Python 限定连续只读工具的并发上限 1–8 |
| runtime.memory_tokens | Python 限定记忆检索预算 256–4000，仍受窗口约束 |

每个提案改一项，value 为 null 表示删除。核心权限、审批、源码和评分标准没有写入口。三层共享同一键时 Global 优先，其次 Project，最后 User。新键按兼容增量追加，替换和删除等待 L5 或重启。同步只更新缓存，主循环在下一轮读取。已加载的旧版在离线时仍然可用。权限回收依赖服务端逐次鉴权，不应把紧急权限策略放进提示词。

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


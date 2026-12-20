# CoForge 开发参考

当前开发版本为 **V5.2**。CoForge 是本地优先的命令行 Coding Agent。一个用户在自己的工作区完成编码，协作服务提供状态提醒、记忆同步、审阅与策略分发。多端接手先读[工作区交接](handoff.md)，查看实验结果读[首轮真实 RSI 对照](rsi01.md)。

原始设计见[基于轨迹的 Memory 沉淀与 Skill RSI](skill-rsi-design.md)。当前操作与兼容边界见 [Skill RSI](evolution.md)，四职责接口与权限见 [Skill-level RSI 架构](skill-rsi-architecture.md)，轨迹入口见 [选择与审核](../coforge/trajectory/review.py)。

[Runtime 执行边界与 DeepSeek 实测](runtime.md) 涵盖 Turn、Step、重复检测、重试、后台任务、Skill 按需选择和 [P2 调度与长会话对照](runtime.md#p2)。

## 按问题查找

| 需要了解 | 入口 | 实现及验证 |
|---|---|---|
| 安装、模型、Git 与 GitHub MCP、审批 | [启动指南](../README.md) | [CLI](../coforge/__main__.py)、[MCP](../coforge/mcp_client.py)、[Git 测试](../tests/test_git_mcp.py) |
| 对话、工具批次、手动中断与追加输入 | [执行主循环](../coforge/agent.py) | [会话](../coforge/session.py)、[调度](../coforge/scheduler.py)、[Hook](../coforge/hooks.py)、[测试](../tests/test_agent.py) |
| 历史过长、大结果回读、交接 | [五层上下文设计沿革](context-engineering.md) | [裁剪](../coforge/context/pruning.py)、[摘要](../coforge/context/summary.py)、[测试](../tests/test_summary.py) |
| 模型到底收到哪些记忆和工具 | [前缀与版本](prefix.md) | [工具计划](../coforge/context/manager.py)、[Responses 转换](../coforge/context/responses.py)、[测试](../tests/test_prefix.py) |
| 记忆怎么写、如何撤销、Dreaming 做什么 | [记忆](memory.md) | [版本存储](../coforge/memory/store.py)、[Dreaming](../coforge/memory/dream.py)、[测试](../tests/test_memory.py) |
| 同事改动、离线冲突、Mentor 可见范围 | [团队协作](team.md) | [客户端](../coforge/team/client.py)、[Hub](../coforge/team/server.py)、[测试](../tests/test_team.py) |
| 如何判定任务成功或退化 | [V5.0 Evaluation](evaluation.md) | [采集](../coforge/evaluation/collector.py)、[评估器](../coforge/evaluation/benchmark.py)、[测试](../tests/test_evaluation.py) |
| 谁能提出、评估、发布和回滚策略 | [V5.2 Skill RSI](evolution.md) | [Skill-level RSI 架构](skill-rsi-architecture.md)、[Analyst](../coforge/evolution/analyst.py)、[Evaluator](../coforge/evolution/evaluator.py)、[发布控制](../coforge/evolution/controller.py)、[测试](../tests/test_evolution.py) |

## 一条任务怎样经过系统

1. **输入与执行。** CLI 创建 Workspace、SDK 客户端和 Agent。交互模式下 Session 维护命令队列和事件队列。Agent.run 区分管理命令和普通任务。普通任务创建一次评估记录，进入 Agent._run。一次用户任务可能请求模型多次。
2. **组装请求。** 先加载已审策略与有效记忆，再用 Agent.view 生成当前消息视图。工具计划独立构造。预算比较同时计入消息和工具。原始 transcript、当前活动历史、发给模型的视图是三份用途不同的数据。
3. **执行工具。** 流式参数拼接完成后再调度。连续只读工具最多并行 4 个。修改类工具串行审批。追加输入使尚未启动的调用收到取消结果，保留已完成结果和调用 ID 的配对。
4. **上下文恢复。** L1 为过长结果保留磁盘指针，L2 处理早期探索组，L3 衰减可重新查询的结果。L4 生成读时投影，L5 成功后才替换活动历史。两者共享主模型摘要约定。用户原文从 transcript 按记录号枚举，Current Work 记录进度、阻塞与恢复点。摘要失败要保留可用旧状态。
5. **评估与反馈。** Ledger 记录本轮执行结果、用量、工具统计及版本。completed 只能证明循环正常结束。任务是否正确还要看用户反馈或独立断言。可选外循环以最近的任务证据生成候选，独立比较后进入审核。
6. **版本激活。** 所有 Skill 变更等到新会话或成功的 L5。协作端拉取已发布快照，下一轮再检查生效条件。同步、发布和激活有各自的时间点。

## 容易混淆的边界

| 概念 | 当前含义 |
|---|---|
| Session、User、Project | 普通记忆的作用域。Dreaming 生成候选，用户决定是否写入。没有独立 Task 记忆层。 |
| User、Project、Global | RSI 策略的三个发布层。同名键由 Global 优先，其次 Project，再到 User。仅加载已审 Skill，普通记忆独立管理。 |
| Target Agent、Meta Agent、Evaluator | 内循环执行任务，外循环生成假设，评估器独立验收。Meta Agent 没有工具权限，不能批准自身输出。 |
| 本地相同前缀、服务端缓存命中 | 前者比较相邻请求，后者取模型服务的实际用量。cache_epoch 仅标识本地重建。 |
| 项目协作、源码同步 | Hub 提醒同文件或同目录的并行修改，负责部分数据同步。源码、分支、未提交改动仍需通过团队选用的代码交付方式传递。 |

环境使用 Python 3.13+、OpenAI SDK 和 DeepSeek API。默认模型与本机覆盖值可能不同。核心状态使用文件存储，工具检索采用词法匹配，无向量数据库。当前产品入口为 CLI，未实现多人共同写同一会话、自动代码合并或模型权重训练。

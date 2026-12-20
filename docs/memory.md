# CoForge V3.0 记忆设计

## 何时沉淀

| 范围 | 适合保存 | 读取边界 | 默认位置 |
| --- | --- | --- | --- |
| session | 已确认的阶段结论、当前阻塞和恢复位置 | 当前会话 | ~/.coforge/sessions/<会话ID>/memory/ |
| user | 明确表达的语言、解释风格等长期偏好 | 同一存储根下的本机用户 | ~/.coforge/memory/users/<用户名摘要>/ |
| project | 可复用的项目约定、构建方法、确认过的架构决定 | 同一存储根下的工作区 | ~/.coforge/memory/projects/<工作区路径摘要>/ |

一次性探索、推测、未经证实的模型判断、可以低成本重新查询的输出留在 transcript。上表适用于单机模式。项目路径由 --root 解析为绝对路径并按平台规范化，移动目录或新建工作树会得到新的项目标识。开启 V4.0 [团队模式](team.md)后使用独立的存储根、项目身份和同步规则。每次修订带有 id、parent，分叉解决时 source 为 merge，evidence 保存双方修订 ID。

## 手动维护

```text
/memory help
/memory
/memory user
/remember project test 0 初次确认 | python -m unittest
/remember project test 1 限定测试目录 | python -m unittest discover -s tests
/memory history project test
/rollback project test 2 1 恢复原入口
/forget project test 3 已迁移
/memory history project test
```

新建时基准版本填 0。例中回滚产生版本 3，删除产生版本 4，恢复已删除条目可用 `/rollback project test 4 2 恢复目录约定`。删除后默认查询和后续自动注入不再包含该条，原先的 transcript、工具结果、摘要和历史版本仍会保留。管理命令直接交给本地程序处理，不参与普通对话。

## Dreaming

未启用 RSI 的交互会话累计完成 6 轮普通对话、空闲 60 秒且没有待审记忆时，Session 根据统一调度器的资格检查启动一次整理。/learning 可查看状态。自动整理被新输入中断时不会推进游标。可使用 --no-auto-dream 关闭，或在空闲时输入 /dream 主动触发。只读会话不整理。自动触发只适用于交互式 Session。

1. 校验本会话 transcript，按记录号读取上次成功整理后的用户消息和普通助手答复。跳过工具、Hook、摘要、疑似凭据及超过 8000 字符的单条消息。每批最多 24000 个正文字符，剩余部分可再次 /dream。仅凭据模式匹配无法保证过滤全部敏感数据。
2. 取最近 50 条现有记忆及删除版本作为对照。使用主模型生成最多 5 条新增或修订建议，不提供工具。模型用量计入 /context。记录号必须指向本批次的真实用户消息，程序无法判断原文是否充分支持模型结论。
3. 用 /memory pending 查看作用域、旧值、基准版本、拟写入正文、原因及引用的用户原文。对每一条执行 /accept 候选ID 或 /reject 候选ID。待审建议不会进入模型的常规记忆视图。候选和本轮整理游标只存在于当前进程，退出前请完成审核。
4. 接受时再次验证 transcript 和基准版本。若发生冲突，查看最新历史，拒绝旧候选，并基于最新版本手动合并。拒绝和过期候选不会改动现有记忆。没有积压候选才能开始下一批整理。

## 请求与恢复

每次普通提问从文件刷新有效条目。首轮建立快照，后续只在当前轮前追加新命中项与已披露条目的变化。相同范围和键以最新版本为准。按查询词匹配程度排序，同分优先较新版本。单次选取的估算预算为普通可用输入的 1/12，最多 2400 Token。视图包含范围、键名、版本和正文，按历史参考数据处理。主模型可通过只读工具 memory_read(scope, query, offset) 在当轮快照中做子串检索，每页 5 条。记忆没有授权效力，工具仍接受 Hook 检查。

注入视图不修改活动 history。L4 保留增量，L5 成功后重新生成快照。删除已披露条目、读取失败或增量超过可用输入 1/6（最多 4800 估算 Token）时提前重建，历史中的旧附件随之移除。主动调用 memory_read 的结果和其他工具结果一样会写入 transcript。无数据库、Embedding 或向量服务依赖。

## 审计与冲突

每个键对应一个目录，每一版用独立的 JSON 文件保存。先写同目录临时文件并同步，再以独占方式发布目标版本。Windows 使用不覆盖已有文件的 rename，其他系统使用硬链接。并发提交同一版本只有一个成功。需要本地文件系统支持相应原子操作。文件没有数字签名，能直接修改本地文件的用户仍可能更改记录。

| 字段 | 含义 |
| --- | --- |
| scope / key / version / base | 范围、键名、新版本、基准版本 |
| text / reason | 完整新正文和变更理由，删除时正文为空值 |
| creator / created_at | 首次创建人和 UTC 时间 |
| actor / updated_at | 本次操作人和 UTC 时间 |
| session / project | 写入时的会话 ID 和工作区标识 |
| source / evidence / model | 来源、依据与使用的模型 |

manual 由用户输入理由，dreaming 关联原会话 transcript 的记录号，rollback 引用目标版本。rsi 是为后续受信任评测代码保留的来源，调用 MemoryStore.commit 时必须提供评测依据。启用 RSI 后关闭空闲自动整理，仍可显式运行 /dream。通过 /trace confirm 形成的 Memory 候选复用 dreaming 审核，evidence 保存标注 ID，完整记录号仅留在本地会话 annotations 下。详见 [轨迹审核](evolution.md)。模型不能通过候选 JSON 指定作者、时间或伪造来源。

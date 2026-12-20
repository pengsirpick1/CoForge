# V4.1 前缀复用与 Harness 版本管理

## 快速验证

从 CoForge 目录启动，默认内置 v1。要试用可更新的策略，先在工作区外创建一个空的、由自己维护的发布文件。以下命令仅在文件不存在时创建它。

```powershell
$releases = Join-Path $HOME 'coforge-releases.json'
if (-not (Test-Path -LiteralPath $releases)) {
    Set-Content -LiteralPath $releases -Value '[]' -Encoding utf8
}
.\.venv\Scripts\python.exe -m coforge --harness $releases
```

1. 提问一次，输入 `/context` 和 `/harness`。本地对比只计算相邻主循环请求中从开头起连续相同的完整消息。工具声明发生变化时单独提示。服务端缓存统计来自用量回包，累计数还包括摘要等共用计数器的请求。未上报显示未知。
2. 若发布文件为空，将审阅过的 [示例](../examples/harness.json) 内容写入该文件。在会话空闲时输入 `/harness reload`。此时基线是 v1，生效版本是 v2。下一轮收到新增的系统策略，以前的消息保持原位。
3. 再提问一次，查看 `/context`。执行 `/compact` 会消耗一次摘要推理。成功后基线也是 v2，增量清零。重新启动时指定同一发布文件会直接使用最新版。
4. 回滚时保留已有记录，在数组中追加下面的完整快照，输入 `/harness reload`。由于删除了策略，v3 会等待下一次成功的 L5 或新会话。

```json
{
  "version": 3,
  "parent": 2,
  "source": "rollback",
  "reason": "撤销测试入口偏好",
  "policies": {}
}
```

## 发布契约

以下系统消息权限和尾部追加机制适用于可信手工偏好。V5.2 中 RSI 只加载 rsi.skill.*，按当前输入选择，作为独立的 assistant 参考消息插入历史视图，首次命中时位于当轮输入之前。同一组合保留原位置，切换时移除旧附件并重新计算前缀。版本新增与替换都等到新会话或成功的 L5。旧 RSI 参数和其他策略不生效。详见 [Skill 版本管理](evolution.md)。

发布文件保存已批准的编码偏好。每个版本包含完整的 policies 对象，键为稳定策略 ID，值为偏好文本。每个版本必须连续递增，来源可为 manual、rollback 或 rsi。原因、来源和版本号留在本地，模型只接收策略。正在运行的进程会拒绝改写已读的版本链。版本指纹用于追踪，不提供签名认证，重启后以指定文件为准。文件有系统提示词权限，必须置于可信位置，不能让项目、模型或未审批的候选生成器写入。路径检查无法代替操作系统隔离。

只增加新 ID 的兼容版本可在空闲时手动激活。修改已有 ID、删除策略或存在待合并版本时，整份发布进入等待状态。操作者负责检查不同 ID 之间是否存在语义冲突。L4 保留当前生效版本和增量。L5 先完成摘要、文件恢复、预算及消息组验证、写入交接记录，再切换版本。失败时继续使用旧版。该机制不修改程序代码、工具权限、审批或评估规则。V4.1 没有自动生成或批准 RSI 候选。

用户消息的本地 transcript 记录附带 runtime，包括发布指纹、基础版本、生效版本、记忆修订、工具指纹和 cache_epoch。记忆修订与 epoch 是会话内计数。epoch 标记本地已知的重建或裁剪，与厂商缓存过期无关。记忆附件独立于原始 transcript，删除附件不会抹去既有对话、工具结果或摘要里的文字。

## 工具披露

小目录直接使用 Chat Completions。默认在 MCP 函数定义估算达到窗口的 10% 或工具总数超过 128 时切换按需模式。`--tool-threshold 0` 可在有 MCP 时强制按需。目录和模型在启动时确定。连接集合、权限、Schema 或模型改变时可能需要重建前缀。搜索只改变已发现集合，固定顶层工具及其描述。

| 选项 | 按需模式行为 |
| --- | --- |
| `--tool-api auto` | 官方 api.deepseek.com 的 deepseek-flash 使用 Responses，其他模型或网关使用 Chat 代理 |
| `--tool-api responses` | 显式指定支持原生工具搜索的网关。deepseek-v4-pro 不支持 |
| `--tool-api chat` | 固定 tool_search 与 tool_execute，后者只允许已发现 MCP 名称。执行前校验参数并按真实工具名运行 Hook 和审批 |

Responses 将完整定义放在 tool_search_output。两条路径均要求下一次请求才能调用刚发现的工具。搜索结果随可见历史保留，L4 仅恢复保留区段的发现记录，L5 后重新搜索。不会在请求失败后自动重放到另一种协议。摘要和 Dreaming 仍走 Chat Completions。

[DeepSeek 工具协议](https://api-docs.deepseek.com/guides/tool_calls/) · [Responses 流式接口](https://api-docs.deepseek.com/guides/responses_api/) · [缓存说明](https://api-docs.deepseek.com/guides/kv_cache/)


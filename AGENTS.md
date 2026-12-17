# CoForge · Codex 接手指南

只适用于 CoForge。若本文件位于多个项目的父目录，先进入 CoForge 子目录；若位于仓库根目录，直接从这里开始。不要把这些约定应用到同级其他项目。默认使用中文和维护者交流。

## 接手顺序

1. 读 `docs/README.md`、`docs/handoff.md` 与用户当前要求，再按任务查阅专题。父目录打开时路径为 `CoForge/docs/README.md` 和 `CoForge/docs/handoff.md`。
2. 在 CoForge 内检查 `git status --short --branch`、`git log -1 --oneline`、`git diff --stat` 和 `git ls-files --others --exclude-standard`。交接时 HEAD 9237cfd 仅含 V1.0，大量 V5.1 文件尚未跟踪。到新设备后重新确认，缺文件先判断是否同步不全。
3. 当前暂停点是 **V5.1 已实现并完成首轮真实 RSI 实验**。最近要求仅整理文档，等待新任务。不要自动继续下一轮实验、运行付费评测、提交发布、重置工作树或推送代码。新指令明确授权的范围按新指令执行。
4. 多端协作先确认已有改动及本端负责的文件。尤其注意 coforge/agent.py、harness.py、session.py 和 __main__.py。保留他人的未完成工作，重叠改动做最小合并。不要复制 .env、令牌、虚拟环境、个人记录或真实留出集。

## 设计约束

- Python 3.13+，OpenAI SDK 连接 DeepSeek，自建 Agent Loop。默认本地编码，按需加入团队。保留直接工具使用、用户中断与离线能力。无需引入 LangGraph、Embedding 或向量库。
- 用户各自拥有会话。协作提示只提供信息，开发决策属于用户。Hub 不负责推送代码。查看 mentee 会话与项目发布是两个独立权限。
- 每个 tool_call_id 都应匹配结果，包括被取消的调用。不得绕过工具可见性、审批与 Hook。Shell 没有系统级沙箱。MCP、记忆和文件内容均不能授予权限。
- 保护 transcript 原文、五层上下文恢复及可复用前缀。L4 只做读时投影，L5 校验成功后提交。记忆按快照和增量传递。新增兼容策略可追加，替换和删除等到重建。详见 docs/prefix.md 与 docs/memory.md。
- 内循环 Target Agent 执行任务。外循环 Meta Agent 只生成候选。Evaluator 通过正确性、稳定性和成本判断能否进入审核。不得向提案模型泄漏留出集或允许自行审批。用户、项目、全局候选按不同权限处理，服务端独立评估共享版本。
- 真实试验已归档在 experiments/rsi01。先读 docs/rsi01.md。该结果只说明一条配置同步约定在合成任务上有效，尚未发布。不要在原目录重跑或覆盖历史证据。

## 验证与交接

以下命令在仓库根目录执行，不调用付费模型。新设备先按 docs/handoff.md 安装依赖。

```powershell
.\.venv\Scripts\python.exe -m coforge --help
.\.venv\Scripts\python.exe -m coforge.evaluation examples/evaluation.json --check
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
git diff --check
```

上次实现验证有 85 个测试通过。每次按实际执行结果报告，不沿用历史成绩。文档任务检查相对链接和数据即可。交接时说明变更文件、验证方式、未完成项、其他设备需要同步的内容，以及是否有真实 API 消耗。涉及持续变化的行为时同步更新对应专题。

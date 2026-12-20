# 多端开发交接

当前 V5.2 的开发分支为 `codex/skill-rsi`。同步后先核对 [Runtime](runtime.md)、[Skill RSI](evolution.md) 和下方离线检查。团队使用时请同步更新客户端与 Hub，旧版非 Skill 策略只保留历史。

## 历史工作区快照（V5.1）

交接时本机路径为 `C:\learning\graph engineering\CoForge`。Git 根目录是 CoForge，父目录包含其他独立项目。交接时分支 main，HEAD 为 `9237cfd`（V1.0），没有配置 Git 远端。V5.1 主要存在于已修改和未跟踪文件中。**仅拿到该提交，或只复制 git diff 的输出，都会缺少后续实现。** 这是当时的观察，换机后请以实际检查为准。

在 CoForge 根目录执行以下只读检查。

```powershell
git rev-parse --show-toplevel
git status --short --branch
git log -1 --oneline
git remote
git diff --stat
git diff --cached --stat
git ls-files --others --exclude-standard
```

| 交接时的文件组 | 需要保留的内容 |
|---|---|
| 已跟踪且已改动 | .gitignore、README.md、requirements.txt、coforge 下的 __main__.py、agent.py、config.py、tools.py 以及 tests/test_agent.py |
| 新增运行模块 | coforge/context、memory、team、evaluation、evolution 整个子目录，以及 harness.py、hooks.py、mcp_client.py、scheduler.py、session.py |
| 新增验证与配置 | tests 下其余测试模块、examples 下的模拟服务和 JSON 示例、requirements-git.txt |
| 文档与证据 | AGENTS.md、docs 全部专题、experiments/rsi01 下的脚本、原始结果、候选和汇总 |
| 仓库之外 | 父目录 agent.md 是工作区入口。只传仓库时可用根目录 AGENTS.md。父目录的其他工程和早期请求预览不属于运行依赖。 |

建议先在源端核对新增文件和脱敏情况，再由有权限的维护者将完整快照放入受控的私有版本库。没有远端时，可通过授权的内部渠道传递审阅过的文件快照。不要把整个父目录或本机运行目录打包。当前交接没有创建提交、远端或推送。

## 新端恢复

1. 确认至少有 `coforge/evolution/meta.py`、`coforge/evaluation/benchmark.py`、`tests/test_evolution.py` 和 `experiments/rsi01/runs.jsonl`。若缺失，先同步对应的工作区文件，不要根据 V1.0 猜测重写。
2. 用 Python 3.13+ 在新端重建虚拟环境。安装基础依赖，本地 Git MCP 另装 requirements-git.txt。不要复制 .venv。
3. 测试与数据校验不需要真实模型密钥。需要真实推理时在本机单独配置 DEEPSEEK_API_KEY、可选 DEEPSEEK_MODEL 和 DEEPSEEK_BASE_URL。协作令牌单独签发，个人配置中的 workspace 必须绑定新端绝对路径。
4. 先跑离线检查，再启动带密钥的对话。历史验证基线为 V5.1 的 85 个测试通过；请记录新端实际结果和跳过项。发现差异先检查 Python、依赖、操作系统、文件快照及 Git MCP 是否可用。

```powershell
python -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install -r requirements.txt
& $py -m venv .venv/git-server
& .\.venv\git-server\Scripts\python.exe -m pip install -r requirements-git.txt
& $py -m coforge --help
& $py -m coforge.evaluation examples/evaluation.json --check
& $py -m unittest discover -s tests -v
```

## 两端同时改代码

- 开始时核对同一基线，约定每端负责的目录、接口与测试。独立分支便于审查。涉及 agent.py、harness.py、session.py 或 __main__.py 时，先明确谁负责最终接线。
- 建议一端负责内循环与上下文，另一端负责评估、外循环或实验。跨端契约包括消息角色与工具 ID、事件类型、评估 JSON 字段、候选 patch 和版本链。更改契约时连同兼容性测试和文档一起交付。
- 合并前检查另一端的最新修改，逐项处理冲突。不要用整目录覆盖、强制推送或清理未跟踪文件解决冲突。Hub 的文件活动提醒不加锁，也不会传输源码。
- 单机 Project Memory 的项目标识依赖工作区路径。换机或换工作树会改变标识。个人会话、审批记录、评估日志和本地进化记录不会仅因 Git 同步而出现。团队启用范围参见[协作说明](team.md)。
- 不提交 .env、令牌、个人 MCP 配置、Hub ACL、真实会话、私人评估集、用户记忆或 ~/.coforge。已公开的 rsi01 使用合成文件，后续真实项目实验需另行审查数据。

## V5.1 实验归档说明

已完成 V5.1 及[首轮项目记忆实验](rsi01.md)。没有批准或发布该实验候选。V5.2 已补充预置经验跨压缩的合成任务对照。多代 RSI、跨仓库泛化与真实项目的长期收益仍待验证。这些是可选研究方向，待用户指定后再做。

下一次交接可按下表记录。

| 字段 | 填写内容 |
|---|---|
| 基线与来源 | 日期、设备、分支、提交号、尚未提交的文件 |
| 本端修改 | 文件、接口、行为变化及原因 |
| 另一端注意事项 | 重叠文件、待合并版本、是否需要迁移配置 |
| 已验证 | 测试命令、结果、运行环境及是否调用真实 API |
| 恢复点 | 最后完成的动作、失败证据、待决问题与下一步 |

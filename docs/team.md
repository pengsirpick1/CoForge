# V4.0 本地优先的团队协作

每位开发者在自己的工作区运行独立的 Agent、会话、模型客户端和工具审批。协作服务只接收显式加入团队的客户端数据。文件活动用来预警，代码合并仍交给 Git。没有任务抢占、共享对话写入或协作服务器上的模型推理。

V5.1 增加可选的 [项目与全局策略审核](evolution.md)。独立评估由可信操作员在服务端主机显式运行。

## 在本机试用

在 CoForge 项目根目录打开 PowerShell。下例假设已配置 DeepSeek。使用测试工作区和独立账号，不要在未获授权的项目上启用协作。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$py = ".\.venv\Scripts\python.exe"
$hub = "$HOME\.coforge\demo-hub"
$acl = "$hub\acl.json"
$alice = "$HOME\coforge-alice"
$mentor = "$HOME\coforge-mentor"
New-Item -ItemType Directory -Force -Path $alice,$mentor
& $py -m coforge.team.admin --acl $acl --project demo add alice --workspace $alice --output "$hub\alice.json"
& $py -m coforge.team.admin --acl $acl --project demo add mentor --workspace $mentor --output "$hub\mentor.json"
& $py -m coforge.team.admin --acl $acl --project demo grant mentor --mentee alice
& $py -m coforge.team.server --acl $acl --data "$hub\data"
```

保留服务端终端。在两个新的 PowerShell 窗口分别从 CoForge 目录启动下列客户端。两台机器部署时使用同一个项目 ID，并将 --workspace 设置为各自客户端的实际仓库根目录。

```powershell
.\.venv\Scripts\python.exe -m coforge --root "$HOME\coforge-alice" --team "$HOME\.coforge\demo-hub\alice.json"
```

```powershell
.\.venv\Scripts\python.exe -m coforge --root "$HOME\coforge-mentor" --team "$HOME\.coforge\demo-hub\mentor.json"
```

1. 分别让两个 Agent 创建 demo.py 并批准写入。约两秒内应出现同文件提醒。两个文件依然可以独立修改。
2. Alice 输入 `/remember project tests 0 测试约定 | 使用 unittest`。等待同步后在另一侧执行 `/memory project`。用 `/team` 检查状态。
3. Mentor 输入 `/team sessions alice`，再将会话 ID 填入 `/team show alice 会话ID 0`。每页 20 条，偏移从 0 起算。Alice 尝试反向读取应收到 HTTP 403。
4. 暂停服务端，各自在相同基准版本上修改同一条项目记忆。重启原服务，先提交者成为服务端当前版本。另一方执行 `/team conflicts` 对照差异，使用 `/team resolve project tests local` 或 `/team resolve project tests remote` 明确选择。若需融合内容，可以先按 /memory history 显示的本地版本手动修订，再等待冲突刷新并选择 local。

## 管理账号和授权

服务端管理员在可信机器上串行执行管理命令，保管好 ACL 和数据目录，禁止放在开发者工作区中。add 为成员生成独立随机令牌，只将 SHA-256 摘要写入 ACL。输出的个人 JSON 包含明文令牌，请通过安全渠道单独交给本人，限制文件访问。成员不需要 ACL 文件。个人配置中的工作区路径只是客户端防误传检查，服务端根据凭据决定授权。以下命令在设置过 $py、$acl 的管理终端执行。

```powershell
& $py -m coforge.team.admin --acl $acl --project demo revoke mentor --mentee alice
& $py -m coforge.team.admin --acl $acl --project demo remove alice
```

每次请求都重新校验 ACL。授权按项目、直接带教关系生效，不递归继承。remove 会同时撤销该账号的带教关联，但保留历史数据。不要把旧账号 ID 重新分配给另一个人。撤权无法收回已下载的内容。

| 数据 | 项目同事 | 被授权的直属 Mentor | 本人 |
| --- | --- | --- | --- |
| 近期文件相对路径、用户、会话标识、活动时间 | 可见 | 可见 | 可见 |
| Project Memory | 共享读写 | 共享读写 | 共享读写 |
| 会话审阅记录 | 不可见 | 只读 | 只读 |
| User Memory 和 Session Memory 原始记录 | 不可见 | 不可见 | 可见 |
| 原始工具输出、外置文件、审批权限 | 无远端访问 | 无远端访问 | 本机保留 |

团队模式下，User 记忆只在同一服务、项目和本人账号的设备之间同步。Session 记忆备份绑定原会话，通过本人 /team show 查看，不注入别的会话。单机数据和团队数据分开存放，团队目录为 ~/.coforge/teams/<服务与项目成员标识摘要>/。只读模式不执行 User/Project 记忆交换，开启 --team 仍会上传会话审阅记录。

## 实际上传与通知

- write 和 edit 的成功 Hook 仅报告发生变化的路径。Shell、MCP 完成后会安排 Git 差异检查，包含未跟踪且未被 Git 忽略的文件。启动时已有修改作为基线。可用 /team scan 请求复查。无 Git 仓库时，内置编辑 Hook 仍工作。没有常驻 IDE 文件监听器。共享同一物理工作树时，Git 兜底不能准确判断外部修改归属。
- 同文件为直接提醒，同一非根目录为可能相关提醒。同一用户的不同会话也会收到提示。同一活动窗口内去重。活动在服务端内存保留 5 分钟，服务端重启后清空。路径匹配无法识别所有跨模块语义冲突，未接管代码写入、分支、合并或推送。
- 审阅备份默认包含用户和助手文本（单条最多 8000 字符）、工具名、调用 ID、结果状态、write/edit 提议的路径与代码片段（每字段最多 4000 字符）。提议不代表执行成功。跳过原始工具输出、Shell 参数、系统提示、压缩摘要正文和 MCP 参数。会话备份和文件活动是两个独立通道，用户输入不会触发服务端模型推理。
- 凭据模式匹配只能过滤部分敏感内容。会话文本仍可能间接包含私人记忆、代码和业务数据。客户端与服务端文件均为明文，启用前确认团队的数据处理规则。默认单机模式不会连接协作服务。

## 同步和部署边界

网络请求运行在后台任务中，正常每两秒轮询一次，单次请求超时 5 秒，异常后退避到最多 30 秒。退出最多额外等待约 1.5 秒。会话按记录游标分批上传，离线重启后继续补传。记忆由本地版本文件驱动，使用独立修订 ID 和父 ID 校验，包含删除和回滚。服务端在进程内串行校验并原子替换文件。相同修订重试不产生新版本，分叉不会静默覆盖，人工选择会产生记录双方 ID 的 merge 版本。已经启动的模型请求不会被远端更新打断，下一轮普通提问刷新记忆。

本版适合本机演示和小团队验证。服务端只监听 127.0.0.1:8765，单进程运行，不可用多个进程共享同一数据目录。跨机器部署需自行配置受信任的 HTTPS 反向代理，并在 add 时指定 --url https://实际服务地址。非回环 HTTP 地址会被客户端拒绝。单次请求体上限 2 MB。尚无企业 SSO、服务端审计防篡改、集群一致性、自动备份保留策略和端到端加密。

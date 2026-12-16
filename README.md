# CoForge V1.0

Python 3.13+ 本地命令行 Coding Agent。使用 AsyncOpenAI 调用 DeepSeek Chat Completions，默认使用 deepseek-flash，关闭思考模式。

## 启动

在项目根目录执行。已安装依赖时可以跳过前两行。以下命令适用于 Windows PowerShell。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:DEEPSEEK_API_KEY = [System.Net.NetworkCredential]::new("", (Read-Host "DeepSeek API Key" -AsSecureString)).Password
.\.venv\Scripts\python.exe -m coforge
```

可通过 DEEPSEEK_MODEL 和 DEEPSEEK_BASE_URL 覆盖模型和服务地址。默认地址为 https://api.deepseek.com 。仅使用可信服务，服务需要支持 tools 和 thinking 参数。使用真实 API 会产生模型费用。

默认工作区是当前目录。通过 --root 指定项目，末尾加一段提示词可执行单次任务。

```powershell
.\.venv\Scripts\python.exe -m coforge --root . "只读检查 coforge 目录，说明工具调用结果如何回传。"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

交互模式输入 /exit 退出。历史仅保留在当前进程中。结束后可用 Remove-Item Env:DEEPSEEK_API_KEY 清除当前终端的密钥变量。

## 实现与边界

- coforge/agent.py 逐轮请求模型，按返回顺序串行执行同批工具，逐个回填 tool_call_id。每轮对话最多 20 次模型请求，单次请求超时配置 60 秒，SDK 最多重试一次。事件以完整消息为单位。
- coforge/tools.py 实现 read、write、edit、glob、grep 和 shell。read 每次最多 200 行，支持 start。grep 按字面量匹配。读写以 UTF-8 为主，读取和编辑限制 2 MB，结果最多 12000 字符。搜索最多 100 条。
- write 仅新建，edit 要求旧文本唯一。写入、编辑、Shell 都需要逐次输入 y 确认。Windows 用 PowerShell，其他平台用 Bash，每次命令独立启动，超时 60 秒。超时不保证结束全部子进程。
- 文件工具限制到工作区，跳过 .env*、.git、.venv、node_modules 和 __pycache__。不会自动遵循 .gitignore。模型会收到工具结果，包括文件内容和命令输出。
- Shell 没有沙箱，能以当前用户权限访问工作区以外的内容。只在可信项目使用，确认前检查命令与改动。避免在工作区放置敏感信息。
- 测试使用 HTTP 模拟响应，不需要真实密钥。V1.0 未包含并发调度、运行中追加指令、持久化会话及团队同步。

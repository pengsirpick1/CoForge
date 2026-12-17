"""Session-scoped stdio and GitHub Streamable HTTP MCP connections."""
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys

from .tools import ToolFailure

GITHUB_URL = "https://api.githubcopilot.com/mcp/"
GIT_PYTHON = Path(__file__).resolve().parents[1] / ".venv/git-server" / (
    "Scripts/python.exe" if os.name == "nt" else "bin/python"
)


def alias(server, tool):
    name = f"mcp__{server}__{tool}"
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
        return name
    prefix = re.sub(r"[^a-zA-Z0-9_-]", "_", name)[:51]
    return prefix + "_" + sha256(name.encode()).hexdigest()[:12]


class MCPClient:
    def __init__(self, timeout=30):
        self.timeout = timeout
        self.schemas = []
        self.routes = {}
        self.bound_args = {}
        self.stack = AsyncExitStack()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        self.routes.clear()
        self.bound_args.clear()
        self.schemas.clear()
        await self.stack.aclose()

    async def connect(self, config: Path, root: Path):
        data = json.loads(config.read_text(encoding="utf-8-sig"))
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(servers, dict) or not servers:
            raise ValueError("Expected a nonempty mcpServers object")
        for name, spec in servers.items():
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or not isinstance(spec, dict):
                raise ValueError("Invalid MCP server name or configuration")
            if set(spec) - {"command", "args", "env", "type"} or spec.get("type", "stdio") != "stdio":
                raise ValueError(f"{name}: expected stdio command, args and optional env")
            command, args, env = spec.get("command"), spec.get("args", []), spec.get("env", {})
            if not isinstance(command, str) or not command.strip():
                raise ValueError(f"{name}: command is required")
            if not isinstance(args, list) or not all(isinstance(v, str) for v in args):
                raise ValueError(f"{name}: args must be strings")
            if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
                raise ValueError(f"{name}: env must map names to strings")
            if command == "{python}":
                command = sys.executable
            args = [arg.replace("{root}", str(root)) for arg in args]
            try:
                await self._open(name, command, args, env, config.resolve().parent)
            except Exception as exc:
                raise ValueError(f"{name}: MCP startup failed ({type(exc).__name__})") from None

    async def connect_git(self, root: Path):
        if not GIT_PYTHON.is_file():
            raise ValueError("请按 README 安装 .venv/git-server 独立环境")
        try:
            start = len(self.schemas)
            await self._open("git", str(GIT_PYTHON),
                             ["-I", "-m", "mcp_server_git", "--repository", str(root.resolve())],
                             {}, GIT_PYTHON.parent)
            for schema in self.schemas[start:]:
                fn = schema["function"]
                params = fn["parameters"]
                if "repo_path" in params.get("properties", {}):
                    self.bound_args[fn["name"]] = {"repo_path": str(root.resolve())}
                    del params["properties"]["repo_path"]
                    params["required"] = [k for k in params.get("required", []) if k != "repo_path"]
        except Exception as exc:
            raise ValueError(f"Git MCP 启动失败，请检查工作区是否属于 Git 仓库 ({type(exc).__name__})") from None

    async def connect_github(self, token, *, write=False, transport=None):
        import httpx
        from mcp.client.streamable_http import streamable_http_client

        if not token or not token.strip():
            raise ValueError("请在 CoForge/.env 或环境变量中设置 GITHUB_TOKEN")
        headers = {"Authorization": f"Bearer {token.strip()}",
                   "X-MCP-Toolsets": "repos,issues,pull_requests"}
        if not write:
            headers["X-MCP-Readonly"] = "true"
        try:
            client = await self.stack.enter_async_context(httpx.AsyncClient(
                headers=headers, timeout=self.timeout, follow_redirects=False, transport=transport))
            reader, writer, _ = await self.stack.enter_async_context(
                streamable_http_client(GITHUB_URL, http_client=client))
            await self._discover("github", (reader, writer))
        except Exception as exc:
            raise ValueError(f"GitHub MCP 连接失败，请检查令牌、组织授权和网络 ({type(exc).__name__})") from None

    async def _open(self, name, command, args, env, cwd):
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(command=command, args=args, cwd=cwd, env=env)
        # Enter and close SDK contexts in the same task, in reverse order.
        streams = await self.stack.enter_async_context(stdio_client(params))
        await self._discover(name, streams)

    async def _discover(self, name, streams):
        from mcp import ClientSession
        from mcp.types import PaginatedRequestParams

        session = await self.stack.enter_async_context(ClientSession(*streams))
        async with asyncio.timeout(self.timeout):
            await session.initialize()
            cursor = None
            while True:
                page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor))
                for tool in page.tools:
                    key = alias(name, tool.name)
                    if key in self.routes:
                        raise ValueError("Duplicate MCP tool alias")
                    self.routes[key] = (session, name, tool.name)
                    self.schemas.append({"type": "function", "function": {
                        "name": key, "description": tool.description or tool.name,
                        "parameters": tool.inputSchema,
                    }})
                cursor = page.nextCursor
                if not cursor:
                    break

    async def call(self, key, args, confirm):
        session, server, tool = self.routes[key]
        args = {**args, **self.bound_args.get(key, {})}
        preview = json.dumps(args, ensure_ascii=False, indent=2)
        if not await confirm(f"MCP {server} / {tool}\n{preview}"):
            return ToolFailure("Denied by user")
        try:
            async with asyncio.timeout(self.timeout):
                result = await session.call_tool(tool, arguments=args)
        except Exception as exc:
            return ToolFailure(f"MCP {type(exc).__name__}. Check server state before retrying.")
        parts = [block.text for block in result.content if block.type == "text"]
        if result.structuredContent is not None:
            structured = json.dumps(result.structuredContent, ensure_ascii=False)
            if structured not in parts:
                parts.append(structured)
        if len(result.content) > sum(b.type == "text" for b in result.content):
            parts.append("[non-text content omitted]")
        output = "\n".join(parts) or "(empty)"
        return ToolFailure("MCP error: " + output) if result.isError else output

import argparse
import asyncio
from contextlib import AsyncExitStack, aclosing
import json
import sys
from pathlib import Path

import httpx
from openai import AsyncOpenAI, OpenAIError
from prompt_toolkit import PromptSession
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console
from rich.text import Text

from .agent import Agent
from .config import settings
from .context.manager import DEFAULT_THRESHOLD
from .context.budget import Budget
from .context.compaction import threshold
from .hooks import Hooks, Phase, read_only
from .mcp_client import MCPClient
from .session import Session
from .tools import Workspace
from .team.client import Team, TeamConfig

console = Console()


def display(value):
    return "".join(c if c.isprintable() or c in "\n\t" else ascii(c)[1:-1] for c in value)


def approve(preview):
    print(display(preview))
    return input("允许执行？[y/N] ").strip().lower() == "y"


def render(kind, value):
    if kind == "delta":
        print(display(value), end="", flush=True)
        return
    if kind == "result":
        value = value[:500] + ("…" if len(value) > 500 else "")
    labels = {"team": "协作", "compacted": "[Compacted]", "usage": "Token", "context": "上下文", "warning": "提醒",
              "continuation": "继续处理", "started": "正在处理", "finished": "本轮结束", "interrupted": "已中断",
              "steering": "已收到补充要求", "cancelled": "已取消工具数",
              "approval": "请审核操作", "tool": "调用", "result": "结果", "error": "错误"}
    line = Text("\n" + labels[kind] + " ", style="red" if kind == "error" else "cyan")
    line.append(display(value), style="default")
    if kind == "approval":
        line.append("\n允许执行？输入 y 确认，回车拒绝。", style="yellow")
    console.print(line)


async def interactive(agent):
    session = Session(agent)
    keys = KeyBindings()

    @keys.add("escape")
    def interrupt(event):
        session.commands.put_nowait("/stop")

    prompt = PromptSession(key_bindings=keys)

    async def output():
        while True:
            render(*await session.events.get())

    with patch_stdout(raw=True):
        service = asyncio.create_task(session.serve())
        printer = asyncio.create_task(output())
        try:
            while True:
                try:
                    line = await prompt.prompt_async("你 > ")
                except KeyboardInterrupt:
                    line = "/stop"
                if line.strip() == "/exit":
                    break
                session.commands.put_nowait(line)
        finally:
            session.commands.put_nowait("/exit")
            await service
            printer.cancel()
            await asyncio.gather(printer, return_exceptions=True)


async def main():
    parser = argparse.ArgumentParser(description="CoForge 本地编程助手")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="工作目录")
    parser.add_argument("--read-only", action="store_true", help="只允许 read、glob 和 grep")
    parser.add_argument("--mcp-config", type=Path, help="显式启动可信 JSON 配置中的 stdio 服务")
    parser.add_argument("--list-tools", action="store_true", help="列出工具并退出，无需模型密钥")
    parser.add_argument("--tool-threshold", type=int, default=DEFAULT_THRESHOLD,
                        help="指定工具总数阈值，默认按 MCP 定义估算占窗口 10%% 或总数超过 128")
    parser.add_argument("--tool-api", choices=("auto", "chat", "responses"), default="auto",
                        help="按需披露协议，默认仅官方 deepseek-flash 自动用 Responses")
    parser.add_argument("--rsi", action="store_true", help="启用已审策略和 /rsi 命令")
    parser.add_argument("--rsi-auto", action="store_true", help="本地检测并提示分析，发送前需预览确认")
    parser.add_argument("--rsi-auto-test", action="store_true", help="额外付费重放确认后提出的个人候选，需同时启用 --rsi-auto 与 --rsi-suite")
    parser.add_argument("--rsi-suite", type=Path, help="个人候选的可信评估集，放在工作区外")
    parser.add_argument("--harness", type=Path, help="工作区外的可信 Harness 发布记录 JSON")
    parser.add_argument("--git", action="store_true", help="连接当前仓库的本地 Git MCP")
    parser.add_argument("--team", type=Path, help="显式启用团队同步，指定工作区外的个人配置 JSON")
    parser.add_argument("--context-window", type=int, help="覆盖模型窗口大小（Token）")
    parser.add_argument("--no-auto-dream", action="store_true", help="关闭交互会话空闲时的自动记忆整理")
    parser.add_argument("--compact-strategy", choices=("project", "summary", "manual"),
                        default="project", help="自动投影（默认）、自动全量摘要或仅手动压缩")
    parser.add_argument("--max-output", type=int, default=8192, help="预留并限制单次输出（默认 8192）")
    parser.add_argument("--safety-margin", type=int, default=4096, help="额外预留 Token（默认 4096）")
    github = parser.add_mutually_exclusive_group()
    github.add_argument("--github", action="store_true", help="连接官方 GitHub MCP（只读）")
    github.add_argument("--github-write", action="store_true", help="允许 GitHub MCP 提供写工具，仍需逐次审批")
    parser.add_argument("prompt", nargs="?", help="单次任务，省略则进入对话")
    args = parser.parse_args()
    if args.tool_threshold is not None and args.tool_threshold < 0:
        parser.error("--tool-threshold 不能为负数")
    config = settings()
    key = config.get("DEEPSEEK_API_KEY")
    if not key and not args.list_tools:
        parser.error("请在 CoForge/.env 中设置 DEEPSEEK_API_KEY")
    if not args.root.is_dir():
        parser.error("工作目录不存在")
    if args.rsi_auto_test and not (args.rsi_auto and args.rsi_suite):
        parser.error("--rsi-auto-test 需要 --rsi-auto 和 --rsi-suite")
    if args.rsi_suite and (not args.rsi_suite.is_file() or args.rsi_suite.resolve().is_relative_to(args.root.resolve())):
        parser.error("--rsi-suite 需要工作区外的可信评估文件")
    if args.team:
        try:
            if args.team.resolve().is_relative_to(args.root.resolve()):
                parser.error("请把团队令牌配置放在项目工作区之外")
            args.team = TeamConfig(json.loads(args.team.read_text(encoding="utf-8-sig")), args.root)
        except (ValueError, KeyError, TypeError, OSError):
            parser.error("请检查团队配置的地址、项目、用户、令牌和工作区绑定")
    model = config.get("DEEPSEEK_MODEL", "deepseek-flash")
    if args.tool_api == "responses" and model == "deepseek-v4-pro":
        parser.error("该模型不支持原生搜索，请使用 --tool-api chat")
    try:
        args.budget = Budget.for_model(model, args.context_window, args.max_output, args.safety_margin)
        threshold(args.budget, args.compact_strategy)
    except ValueError as exc:
        parser.error(str(exc))
    async with MCPClient() as mcp:
        if not args.read_only:
            try:
                if args.git:
                    await mcp.connect_git(args.root)
                if args.github or args.github_write:
                    await mcp.connect_github(config.get("GITHUB_TOKEN"), write=args.github_write)
                if args.mcp_config:
                    await mcp.connect(args.mcp_config, args.root.resolve())
            except (ValueError, OSError) as exc:
                parser.error(f"MCP 配置或连接失败: {exc}")
        workspace = Workspace(args.root, approve, mcp=mcp, read_only=args.read_only)
        if args.list_tools:
            for schema in workspace.schemas:
                print(schema["function"]["name"])
            return
        await run_cli(args, config, key, model, workspace)


async def run_cli(args, config, key, model, workspace):
    hooks = Hooks()
    if args.read_only:
        hooks.register(Phase.PRE, read_only)
    mode = "只读" if args.read_only else "修改需确认"
    async with AsyncOpenAI(api_key=key, base_url=config.get(
        "DEEPSEEK_BASE_URL", "https://api.deepseek.com"
    ), timeout=60, max_retries=1) as client, hooks, AsyncExitStack() as stack:
        agent = Agent(client, model, workspace, hooks=hooks, tool_threshold=args.tool_threshold,
                      harness_path=args.harness, tool_api=args.tool_api,
                      rsi=args.rsi, rsi_suite=args.rsi_suite, rsi_auto=args.rsi_auto, rsi_auto_test=args.rsi_auto_test,
                      budget=args.budget, strategy=args.compact_strategy, auto_dream=not args.no_auto_dream,
                      **(args.team.agent_options() if args.team else {}))
        plan = agent._plan()
        exposure = "Responses 搜索" if plan.native else "Chat 代理" if plan.deferred else "全量"
        print(f"CoForge v5.1 | {model} | {workspace.root} | {mode} | MCP {len(workspace.mcp.routes)} "
              f"{exposure} | /eval 评估 | /harness 版本 | /memory 记忆 | /dream 整理 | /context 用量 | /compact 交接 | /stop 中断 | /exit 退出")
        if agent.evolution:
            stack.push_async_callback(agent.evolution.close)
            mode = "轨迹提醒及个人自动评估" if args.rsi_auto_test else "轨迹提醒" if args.rsi_auto else "轨迹审核"
            print("/rsi 进化 · " + mode + " · /trace list")
            print(agent.harness.report())
        if args.team:
            render("team", f"{args.team.project} · {args.team.user} · 自动同步已开启，使用 /team 查看")
            agent.team = await stack.enter_async_context(Team(args.team, agent, lambda s: render("team", s)))
        if args.prompt is None and sys.stdin.isatty() and sys.stdout.isatty():
            await interactive(agent)
            return
        prompts = [args.prompt] if args.prompt is not None else sys.stdin
        for prompt in prompts:
            if prompt.strip() == "/exit":
                break
            if not prompt.strip():
                continue
            if prompt.strip() == "/context":
                render("context", agent.context_report())
                continue
            request = prompt if args.prompt is not None else prompt.removesuffix("\n")
            async with aclosing(agent.run(request)) as events:
                async for event in events:
                    render(*event)
                    if event.kind == "error":
                        raise SystemExit(1)
            print()


def network_error(group):
    # The MCP SDK can surface transport failures from its background task on exit.
    errors, other = group.split((httpx.HTTPError, TimeoutError))
    if not errors or other:
        raise group
    error = errors
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    if isinstance(error, httpx.HTTPStatusError):
        return f"MCP HTTP {error.response.status_code}，请检查令牌与访问权限。"
    return f"MCP 连接失败 ({type(error).__name__})，请检查网络与代理。"


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, EOFError):
        print("\n会话结束。")
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from None
    except ExceptionGroup as group:
        raise SystemExit(network_error(group)) from None
    except OpenAIError as exc:
        raise SystemExit(f"模型请求失败 {type(exc).__name__} HTTP {getattr(exc, 'status_code', '-')}")

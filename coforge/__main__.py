import argparse
import asyncio
from pathlib import Path

from openai import AsyncOpenAI, OpenAIError

from .agent import Agent
from .config import settings
from .tools import Workspace


def display(value: str) -> str:
    return "".join(c if c.isprintable() or c in "\n\t" else ascii(c)[1:-1] for c in value)


def approve(preview: str) -> bool:
    print(display(preview))
    return input("允许执行？[y/N] ").strip().lower() == "y"


async def main():
    parser = argparse.ArgumentParser(description="CoForge 本地编程助手")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="工作目录")
    parser.add_argument("prompt", nargs="?", help="单次任务，省略则进入对话")
    args = parser.parse_args()
    config = settings()
    key = config.get("DEEPSEEK_API_KEY")
    if not key:
        parser.error("请设置 DEEPSEEK_API_KEY 环境变量")
    if not args.root.is_dir():
        parser.error("工作目录不存在")
    model = config.get("DEEPSEEK_MODEL") or "deepseek-flash"
    workspace = Workspace(args.root, approve)
    print(f"CoForge | {model} | {workspace.root} | /exit 退出")
    async with AsyncOpenAI(api_key=key, base_url=config.get(
        "DEEPSEEK_BASE_URL", "https://api.deepseek.com"
    ), timeout=60, max_retries=1) as client:
        agent = Agent(client, model, workspace)
        while True:
            prompt = args.prompt if args.prompt is not None else input("\n你 > ")
            if prompt.strip() == "/exit":
                return
            if prompt.strip():
                async for kind, value in agent.run(prompt):
                    if kind == "result":
                        value = value[:500] + ("…" if len(value) > 500 else "")
                    print(display(f"[{kind}] {value}"))
                    if kind == "error" and args.prompt is not None:
                        raise SystemExit(1)
            if args.prompt is not None:
                return


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, EOFError):
        print("\n会话结束。")
    except OpenAIError as exc:
        raise SystemExit(f"模型请求失败，检查密钥、地址、模型和网络。{type(exc).__name__} "
                         f"HTTP {getattr(exc, 'status_code', '-')}")

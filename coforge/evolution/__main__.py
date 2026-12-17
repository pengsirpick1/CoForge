"""Run only on the trusted collaboration host."""
import argparse
import asyncio
from pathlib import Path

from openai import AsyncOpenAI

from .assessment import assess
from .hub import shared
from ..config import settings


async def main():
    parser = argparse.ArgumentParser(description="独立评估共享候选，不执行发布")
    parser.add_argument("--data", type=Path, default=Path.home()/".coforge"/"hub")
    parser.add_argument("--project", required=True)
    parser.add_argument("--scope", choices=("project", "global"), required=True)
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("id")
    args = parser.parse_args()
    cfg = settings()
    store = shared(args.data, args.scope, args.project)
    async with AsyncOpenAI(api_key=cfg["DEEPSEEK_API_KEY"], timeout=60, max_retries=0,
                           base_url=cfg.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")) as client:
        item = await assess(client, cfg.get("DEEPSEEK_MODEL", "deepseek-flash"), store, args.id, args.suite)
        print(item["status"], item["evaluations"][-1]["summary"])


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyError, ValueError, OSError) as exc:
        raise SystemExit(f"检查服务端配置、候选和评估集：{exc}") from None


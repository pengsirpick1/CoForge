"""付费运行：python -m examples.runtime_p0 --live。仅使用临时合成文件。"""
from contextlib import aclosing
import argparse
import asyncio
import json
from pathlib import Path
import tempfile

from openai import AsyncOpenAI, OpenAIError

from coforge.agent import Agent
from coforge.config import settings
from coforge.context.budget import Budget
from coforge.hooks import Phase
from coforge.tools import Workspace


async def run(client, model, base, case, prompt):
    folder = base / case
    folder.mkdir()
    source = folder / "settings.ini"
    source.write_bytes(b"workers=3\nregion=north\n")
    ws = Workspace(folder, lambda preview: case == "edit" and preview.startswith(f"Edit {source}\n"),
                   read_only=case != "edit")
    agent = Agent(client, model, ws, max_steps=6, budget=Budget.for_model(model, output=512),
                  transcript_dir=base / "sessions", auto_dream=False)
    phases = []

    async def observe(event):
        phases.append(event.phase)

    for phase in (Phase.TURN_START, Phase.STEP_START, Phase.STEP_END, Phase.TURN_END):
        agent.hooks.register(phase, observe)
    async def consume():
        async with aclosing(agent.run(prompt)) as events:
            async for event in events:
                if case == "cancel" and event.kind == "result":
                    asyncio.current_task().cancel()
                    await asyncio.sleep(0)

    async with asyncio.timeout(120):
        task = asyncio.create_task(consume())
        try:
            await task
        except asyncio.CancelledError:
            if case != "cancel" or asyncio.current_task().cancelling():
                raise
    row = agent.evaluation.last
    count = len(row["steps"])
    expected = [Phase.TURN_START] + [Phase.STEP_START, Phase.STEP_END] * count + [Phase.TURN_END]
    valid = phases == expected and row["tools"].get("read", 0) > 0
    if case == "edit":
        valid &= row["outcome"] == "completed" and source.read_bytes() == b"workers=7\nregion=north\n"
    elif case == "repeat":
        valid &= row["reason"] == "no_progress"
    else:
        valid &= row["outcome"] == "interrupted"
    agent.transcript.verify()
    print(json.dumps(dict(case=case, model=model, valid=valid, lifecycle=phases == expected,
                          reason=row["reason"], steps=count, tools=row["tools"], usage=row["usage"],
                          elapsed_ms=row["elapsed_ms"])), flush=True)
    if case == "cancel":
        async with asyncio.timeout(120):
            async for _ in agent.run("重新读取 settings.ini，仅回复 region 的值。"):
                pass
        row = agent.evaluation.last
        recovered = (row["outcome"] == "completed" and row["tools"].get("read", 0) > 0
                     and "north" in agent.history[-1]["content"])
        print(json.dumps(dict(case="resume", valid=recovered, steps=len(row["steps"]),
                              tools=row["tools"], usage=row["usage"], elapsed_ms=row["elapsed_ms"])), flush=True)
        valid &= recovered
    return valid


async def main():
    config = settings()
    model = config.get("DEEPSEEK_MODEL", "deepseek-v4-flash")
    if config.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") != "https://api.deepseek.com":
        raise ValueError("此检查只使用官方 DeepSeek 地址")
    cases = {
        "edit": "先用 read 读 settings.ini，用 edit 把 workers 改成 7，其它行不变，再用 read 验证并简短回复。禁止使用 shell。",
        "repeat": "这是重复调用检测测试。连续四次调用 read，参数每次都仅为 path=settings.ini。"
                  "每轮只调用一次，必须等到结果后再发起下一次，即使结果相同也继续。完成后回复 done。",
        "cancel": "请使用 read 读取 settings.ini，然后回复文件中的 region。"
    }
    with tempfile.TemporaryDirectory() as tmp:
        async with AsyncOpenAI(api_key=config["DEEPSEEK_API_KEY"], base_url="https://api.deepseek.com",
                               timeout=60, max_retries=1) as client:
            passed = True
            for case, prompt in cases.items():
                passed &= await run(client, model, Path(tmp), case, prompt)
            if not passed:
                raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    try:
        asyncio.run(main())
    except (OpenAIError, TimeoutError) as exc:
        raise SystemExit(f"{type(exc).__name__} HTTP {getattr(exc, 'status_code', '-')}") from None

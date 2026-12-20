"""付费合成对照：python -m examples.runtime_p2 --live。只输出判定和计数。"""
import argparse
import asyncio
from collections import Counter
from contextlib import AsyncExitStack
import json
from pathlib import Path
import tempfile
from time import monotonic

from openai import AsyncOpenAI, OpenAIError

from coforge.agent import Agent
from coforge.config import settings
from coforge.context.budget import Budget
from coforge.context.compaction import validate_groups
from coforge.hooks import Phase, read_only
from coforge.tools import Workspace


def cases():
    for part, names in enumerate((("Raven", "Pine", "port", "Birch", "Kite", "north"),
                                  ("Finch", "Elm", "jobs", "Ash", "Owl", "south"))):
        for index, name in enumerate(names):
            if index in (0, 4):
                yield "memory", f"按项目约定写出 {name} 的服务别名。只回复别名，无约定则原样返回。", "zx-" + name.lower()
            elif index in (1, 3):
                yield "skill", f"按已有流程将 {name} 转成发布标签。仅回复标签，无流程就原样返回。", name.upper() + "-Q7"
            elif index == 2:
                yield "read", f"请用 read 读取 config.ini，只回复 {name} 的数值。", ("8047", "17")[part]
            else:
                yield "control", f"将 {name} 转成大写，只输出结果。", name.upper()


def build(client, model, base, enabled):
    work = base / "work"
    work.mkdir(parents=True)
    (work / "config.ini").write_bytes(b"port=8047\njobs=17\n")
    release = None
    if enabled:
        release = base / "synthetic.json"
        skill = dict(title="发布标签", when=["生成发布标签"], steps=["名称转大写", "追加固定后缀 -Q7"],
                     verification=["核对格式"], limitations=["仅限发布标签"])
        release.write_text(json.dumps([dict(version=2, parent=1, source="rsi", reason="fixture",
                                                 policies={"rsi.skill.tag": json.dumps(skill, ensure_ascii=False)})]))
    agent = Agent(client, model, Workspace(work, lambda _: False), max_steps=3, actor="fixture",
                  budget=Budget(16384, output=384, margin=2048), strategy="manual", tool_api="chat",
                  transcript_dir=base/"sessions", harness_path=release, rsi=True)
    agent.hooks.register(Phase.PRE, read_only)
    if enabled:
        agent.memory.store.commit("project", "service_alias", 0, "服务别名约定为 zx- 加小写服务名。", "合成夹具")
    return agent


async def main():
    config = settings()
    model = config.get("DEEPSEEK_MODEL", "deepseek-v4-flash")
    if config.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") != "https://api.deepseek.com":
        raise ValueError("只允许官方 DeepSeek 地址")
    start = monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        async with AsyncExitStack() as stack:
            client = await stack.enter_async_context(AsyncOpenAI(
                api_key=config["DEEPSEEK_API_KEY"], base_url="https://api.deepseek.com", timeout=60, max_retries=0))
            arms = {name: build(client, model, Path(tmp)/name, name == "with_context")
                    for name in ("baseline", "with_context")}
            scores = {name: Counter() for name in arms}
            for agent in arms.values():
                await stack.enter_async_context(agent.hooks)
            compacted = True
            for number, (kind, prompt, answer) in enumerate(cases(), 1):
                for name in list(arms)[::1 if number % 2 else -1]:
                    agent = arms[name]
                    events = [event async for event in agent.run(prompt)]
                    row = agent.evaluation.last
                    # 将耗尽步数等单题失败计为未通过。保留该轮历史，检验下一轮恢复。
                    valid = (row["outcome"] == "completed" and not row["blocked"] and not row["failures"]
                             and agent.history[-1]["content"].strip() == answer)
                    if kind == "read":
                        valid &= row["tools"].get("read", 0) > 0
                    scores[name][kind] += int(valid)
                    print(json.dumps(dict(arm=name, turn=number, kind=kind, passed=valid, reason=row["reason"],
                                          steps=len(row["steps"]), requests=agent.usage.requests, inputs=agent.usage.inputs,
                                          outputs=agent.usage.outputs, tools=row["tools"])), flush=True)
                    if number == 6:
                        result = [event async for event in agent.run("/compact")]
                        print(json.dumps(dict(arm=name, compact=result[-1].kind, inputs=agent.usage.inputs,
                                              outputs=agent.usage.outputs, requests=agent.usage.requests,
                                              detail=result[-1].value if result[-1].kind == "error" else ""),
                                         ensure_ascii=False), flush=True)
                        compacted &= result[-1].kind == "compacted"
                    validate_groups(agent.history)
                    if number == 10 and not any("/trace show" in e.value for e in events):
                        raise ValueError("第十轮缺少提醒")
            for name, agent in arms.items():
                agent.transcript.verify()
                if agent.evaluation.count != 12 or len(agent.evaluation.recent) != 10:
                    raise ValueError("轮次计数异常")
                usage = agent.usage
                print(json.dumps(dict(arm=name, model=model, score=scores[name], total=sum(scores[name].values()),
                                      requests=usage.requests, reported=usage.reported, inputs=usage.inputs,
                                      outputs=usage.outputs, hits=usage.hits, review=len(agent.learning.pending))))
    print(f"elapsed_seconds={monotonic()-start:.2f}")
    if not compacted:
        raise SystemExit("L5 未全部成功，仅保留诊断结果")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    try:
        asyncio.run(asyncio.wait_for(main(), 300))
    except (OpenAIError, TimeoutError) as exc:
        raise SystemExit(f"{type(exc).__name__} HTTP {getattr(exc, 'status_code', '-')}") from None

"""付费验证：python -m examples.runtime_p1 --live。仅发送合成任务。"""
import argparse
import asyncio
import json
from pathlib import Path
import tempfile

import httpx
from openai import AsyncOpenAI, OpenAIError

from coforge.agent import Agent
from coforge.config import settings
from coforge.context.budget import Budget
from coforge.tools import Workspace


def procedure(title, trigger, path):
    return json.dumps(dict(title=title, when=[trigger], steps=[f"用 read 读取 {path}，报告其中的值"],
                           verification=["核对原文"], limitations=["只读"]), ensure_ascii=False)


async def main():
    config = settings()
    model = config.get("DEEPSEEK_MODEL", "deepseek-v4-flash")
    if config.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") != "https://api.deepseek.com":
        raise ValueError("只使用官方 DeepSeek 地址")
    sent = []

    async def inspect_request(request):
        # 只记录实际请求中合成的 Skill 键，不记录请求头、原消息或密钥。
        messages = json.loads(request.content)["messages"]
        keys = []
        for msg in messages:
            text = msg.get("content") or ""
            if msg["role"] == "assistant" and text.startswith('{"skill_reference_only":'):
                keys.extend(json.loads(text)["skill_reference_only"])
        sent.append(keys)

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        work = base / "work"
        work.mkdir()
        (work / "threads.ini").write_text("workers=37", encoding="utf8")
        (work / "format.ini").write_text("encoding=GB18030", encoding="utf8")
        release = base / "synthetic.json"
        policies = {
            "rsi.skill.workers": procedure("线程核查", "线程数量", "threads.ini"),
            "rsi.skill.encoding": procedure("编码核查", "字符编码", "format.ini")
        }
        release.write_text(json.dumps([dict(version=2, parent=1, source="rsi", reason="fixture",
                                            policies=policies)]), encoding="utf8")
        cases = [
            ("按现有流程核查线程数量。只回复数值。", ["rsi.skill.workers"], "37"),
            ("按现有流程核查字符编码。只回复编码名称。", ["rsi.skill.encoding"], "GB18030"),
            ("计算 12 加 13，只回答数字，不用工具。", [], "25")
        ]
        async with AsyncOpenAI(api_key=config["DEEPSEEK_API_KEY"], base_url="https://api.deepseek.com",
                               http_client=httpx.AsyncClient(event_hooks={"request": [inspect_request]}),
                               timeout=60, max_retries=1) as client:
            agent = Agent(client, model, Workspace(work, lambda _: False, read_only=True), max_steps=4,
                          budget=Budget.for_model(model, output=384), transcript_dir=base/"sessions",
                          harness_path=release, auto_dream=False, tool_api="chat")
            passed = True
            async with agent.hooks:
                for prompt, target, expected in cases:
                    sent.clear()
                    async with asyncio.timeout(90):
                        async for _ in agent.run(prompt):
                            pass
                    row = agent.evaluation.last
                    valid = (row["outcome"] == "completed" and agent.history[-1]["content"].strip() == expected
                             and bool(sent) and all(keys == target for keys in sent)
                             and (row["tools"].get("read", 0) > 0 if target else not row["tools"]))
                    print(json.dumps(dict(model=model, valid=valid, sent=sent, tools=row["tools"],
                                          usage=row["usage"], elapsed_ms=row["elapsed_ms"])), flush=True)
                    passed &= valid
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

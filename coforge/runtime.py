"""单轮任务的执行边界。观察回调不决定重试或中止。"""
import asyncio
from collections import deque
import json

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError

from .context import responses
from .harness import digest
from .tools import ToolFailure


class Progress:
    def __init__(self):
        # 保留至多三个周期，每个周期最多三个工具步骤。仅保存摘要。
        self.history = deque(maxlen=9)

    def repeated(self, calls, results, artifacts):
        group = []
        for call in calls:
            fn = call["function"]
            args = fn["arguments"]
            try:
                args = json.loads(args)
            except ValueError:
                pass
            output = results[call["id"]]
            # 大结果每次落盘会分配新 ID，使用实际内容摘要比较。
            if output.startswith('{"artifact_id":'):
                try:
                    ref = json.loads(output)
                    if ref.get("artifact_id") in artifacts:
                        ref.pop("artifact_id")
                        output = ref
                except (ValueError, TypeError):
                    pass
            group.append((fn["name"], args, isinstance(results[call["id"]], ToolFailure), output))
        self.history.append(digest(group))
        recent = list(self.history)
        for period in (1, 2, 3):
            if len(recent) >= 3 * period and recent[-3*period:] == recent[-period:] * 3:
                return period
        return 0


def failure_reason(exc):
    if isinstance(exc, (TimeoutError, APITimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, (APIConnectionError, httpx.TransportError)):
        return "connection"
    if isinstance(exc, APIStatusError):
        return f"http_{exc.status_code}"
    return "error"


def retry_delay(exc):
    if isinstance(exc, APIConnectionError):
        return 0.5
    if exc.status_code not in (408, 429) and not 500 <= exc.status_code < 600:
        return None
    headers = exc.response.headers
    if headers.get("x-should-retry") == "false":
        return None
    # 不抢在服务端要求的退避期之前重试。长等待或无法解析时交还用户。
    try:
        delay = (float(headers["retry-after-ms"]) / 1000 if "retry-after-ms" in headers
                 else float(headers.get("retry-after", "0.5")))
    except ValueError:
        return None
    return max(0.5, delay) if 0 <= delay <= 5 else None


async def open_stream(agent, messages, plan, breakdown):
    # 调用方显式关闭重试时保持关闭。禁用 SDK 内层重试，确保每次尝试可计数。
    attempts = 2 if agent.client.max_retries else 1
    client = agent.client.with_options(max_retries=0)
    step = agent.evaluation.active.steps[-1]
    for attempt in range(attempts):
        agent.usage.begin(breakdown)
        step["attempts"] += 1
        try:
            if plan.native:
                return await responses.create(client, agent.model, messages, plan.schemas,
                                              agent.context.catalog, agent.usage.budget.output)
            return await client.chat.completions.create(
                model=agent.model, messages=messages, tools=plan.schemas, stream=True,
                stream_options={"include_usage": True}, max_tokens=agent.usage.budget.output,
                extra_body={"thinking": {"type": "disabled"}})
        except (APIConnectionError, APIStatusError) as exc:
            delay = retry_delay(exc)
            if attempt + 1 >= attempts or delay is None:
                raise
            step["retry_reason"] = failure_reason(exc)
            await asyncio.sleep(delay)

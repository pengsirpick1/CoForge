"""Automatic compaction policy and bounded, read-only handoff attachments."""
import asyncio
import hashlib
import json

from ..hooks import HookEvent, Phase

SUMMARY_OUTPUT = 20_000
SUMMARY_EXTRA = 13_000


def threshold(budget, strategy):
    if strategy == "manual":
        return None
    if strategy == "project":
        target = (budget.window * 9 + 9) // 10
    elif strategy == "summary":
        target = budget.window - SUMMARY_OUTPUT - SUMMARY_EXTRA
        if target <= 0:
            raise ValueError("自动全量摘要要求窗口大于 33000 Token，可改用 project 或 manual")
    else:
        raise ValueError("未知压缩策略")
    return min(target, budget.available)


def overflow(error):
    return (error.code in ("context_length_exceeded", "context_window_exceeded")
            or "maximum context length" in str(error).lower())


def validate_groups(messages):
    expected = []
    for msg in messages:
        if msg["role"] == "tool":
            if not expected or expected.pop() != msg.get("tool_call_id"):
                raise ValueError("工具结果与调用不匹配")
        elif expected:
            raise ValueError("工具调用缺少结果")
        elif msg.get("tool_calls"):
            expected = [c["id"] for c in reversed(msg["tool_calls"])]
    if expected:
        raise ValueError("工具组尚未完成")


class Recovery:
    def __init__(self):
        self.files = {}
        self.protected = {}

    def remember(self, call, result, record):
        fn = call["function"]
        name = fn["name"]
        if name in {"task", "subagent", "task_status", "task_output"}:
            self.protected[record] = {"call": call, "result": result}
        if name not in {"read", "write", "edit"}:
            return
        try:
            args = json.loads(fn["arguments"])
        except (TypeError, ValueError):
            return
        if not isinstance(args, dict) or not isinstance(args.get("path"), str):
            return
        path = args["path"]
        self.files.pop(path, None)
        self.files[path] = (record, args.get("start", 1), args.get("limit"))
        if len(self.files) > 3:
            del self.files[next(iter(self.files))]

    async def restore(self, workspace, hooks):
        async def snapshot(path, record, start, limit):
            args = {"path": path, "start": start, "limit": min(limit or 40, 40)}
            info = {"path": path, "last_record": record, "start": start}
            fields = dict(tool="read", call_id=f"restore-{record}",
                          arguments=json.dumps(args, ensure_ascii=False))
            if await hooks.emit(HookEvent(Phase.PRE, **fields)):
                return {**info, "status": "blocked"}
            try:
                file = workspace.path(path)
                text = await asyncio.to_thread(workspace.load, file)
                lines = text.splitlines(keepends=True)
                excerpt = "".join(lines[start-1:start-1+args["limit"]])[:2000]
            except (OSError, ValueError, RuntimeError, OverflowError):
                await hooks.emit(HookEvent(Phase.FAILURE, **fields, content="unavailable"))
                return {**info, "status": "unavailable"}
            await hooks.emit(HookEvent(Phase.POST, **fields, content=excerpt))
            return {**info, "sha256": hashlib.sha256(text.encode()).hexdigest(),
                    "current_excerpt": excerpt}

        return await asyncio.gather(*(snapshot(path, *state)
                                      for path, state in reversed(self.files.items())))

"""Trusted, in-process lifecycle callbacks. Never load code from a target workspace."""
import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

from .tools import READ_ONLY


class Phase(StrEnum):
    START = "SessionStart"
    PRE = "PreToolUse"
    POST = "PostToolUse"
    FAILURE = "PostToolUseFailure"
    STOP = "Stop"
    END = "SessionEnd"


@dataclass(frozen=True)
class HookEvent:
    phase: Phase
    tool: str = ""
    call_id: str = ""
    arguments: str = ""
    content: str = ""
    stop_active: bool = False


Handler = Callable[[HookEvent], Awaitable[str | None]]


class Hooks:
    def __init__(self, timeout=3.0):
        self.timeout = timeout
        self.handlers = defaultdict(list)
        self.tasks = set()

    def register(self, phase: Phase, handler: Handler, *, background=False):
        if background and phase in (Phase.PRE, Phase.STOP):
            raise ValueError("Decision hooks must run in the foreground")
        self.handlers[phase].append((handler, background))

    async def _invoke(self, handler, event):
        try:
            async with asyncio.timeout(self.timeout):
                reason = await handler(event)
                if reason is not None and not isinstance(reason, str):
                    raise TypeError("Expected a string or None")
                return reason.strip() if reason else None
        except Exception as exc:
            # Do not log tool payloads or plugin exception messages.
            message = f"{event.phase} hook failed ({type(exc).__name__})"
            logging.warning("%s", message)
            if event.phase == Phase.PRE:
                return message
            if event.phase == Phase.STOP:
                raise ValueError(message) from None

    async def emit(self, event: HookEvent):
        for handler, background in self.handlers[event.phase]:
            if background:
                task = asyncio.create_task(self._invoke(handler, event))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
            else:
                reason = await self._invoke(handler, event)
                if reason and event.phase in (Phase.PRE, Phase.STOP):
                    return reason

    async def __aenter__(self):
        await self.emit(HookEvent(Phase.START))
        return self

    async def __aexit__(self, *exc):
        await self.emit(HookEvent(Phase.END))
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


async def read_only(event: HookEvent):
    if event.tool not in READ_ONLY and event.tool not in {"read_transcript", "read_result", "memory_read"}:
        return "Read-only session. Only read, glob and grep are permitted."

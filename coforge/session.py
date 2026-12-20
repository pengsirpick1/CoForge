import asyncio

from openai import OpenAIError

from .agent import Agent, Event
from .memory import COMMANDS

IDLE_SECONDS = 60


class Session:
    """One writer per conversation. Commands stay responsive during a turn."""

    def __init__(self, agent: Agent):
        self.agent = agent
        self.commands = asyncio.Queue()
        self.events = asyncio.Queue()
        self.turn = None
        self.jobs = agent.hooks.jobs
        self.idle_token = None
        self.dreaming = False
        self.approval = None
        self.agent.workspace.approve = self.confirm

    async def wait_idle(self, token):
        await asyncio.sleep(IDLE_SECONDS)
        # 定时器只通知命令队列。会话历史仍由唯一的前台任务写入。
        self.commands.put_nowait(token)

    def arm_idle(self):
        if self.agent.learning.can_dream and self.commands.empty():
            self.idle_token = object()
            self.jobs.start("idle", self.wait_idle, self.idle_token)

    async def confirm(self, preview):
        if self.agent.pending:
            return False
        self.approval = asyncio.get_running_loop().create_future()
        self.events.put_nowait(Event("approval", preview))
        try:
            return await self.approval and not self.agent.pending
        finally:
            self.approval = None

    async def _run(self, prompt):
        self.events.put_nowait(Event("started"))
        try:
            async for event in self.agent.run(prompt):
                self.events.put_nowait(event)
            if (prompt.strip() in ("/compact", "/collapse", "/dream") or
                    prompt.split()[:1] == ["/team"]) and self.agent.pending:
                followup = self.agent.pending.pop()
                async for event in self.agent.run(followup):
                    self.events.put_nowait(event)
        except (OpenAIError, OSError, ValueError) as exc:
            self.events.put_nowait(Event("error", f"{type(exc).__name__} HTTP {getattr(exc, 'status_code', '-')}"))
        except asyncio.CancelledError:
            self.agent.pending.clear()
            self.events.put_nowait(Event("interrupted"))
        finally:
            self.dreaming = False
            self.events.put_nowait(Event("finished"))
            if prompt.strip() != "/dream" and not asyncio.current_task().cancelling():
                self.arm_idle()

    async def stop(self):
        if self.turn and not self.turn.done():
            self.turn.cancel()
            await asyncio.gather(self.turn, return_exceptions=True)

    async def serve(self):
        try:
            while True:
                text = await self.commands.get()
                if not isinstance(text, str):
                    if (text is self.idle_token and self.commands.empty() and self.agent.learning.can_dream
                            and not (self.turn and not self.turn.done())):
                        self.idle_token = None
                        self.dreaming = True
                        self.turn = asyncio.create_task(self._run("/dream"))
                        await asyncio.sleep(0)
                    continue
                command = text.strip()
                if command == "/learning":
                    self.events.put_nowait(Event("context", self.agent.learning.report()))
                    continue
                self.idle_token = None
                await self.jobs.cancel("idle")
                if command == "/exit":
                    return
                if self.dreaming:
                    await self.stop()
                if command == "/stop":
                    await self.stop()
                    continue
                if command == "/transcript":
                    self.events.put_nowait(Event("context", str(self.agent.transcript.path)))
                    continue
                if command == "/context":
                    self.events.put_nowait(Event("context", self.agent.context_report()))
                    continue
                if (command and command.split()[0] in COMMANDS | {"/skills", "/trace", "/rsi", "/eval", "/harness", "/compact", "/collapse", "/team"}
                        and self.turn and not self.turn.done()):
                    self.events.put_nowait(Event("error", "请等本轮结束后再执行管理命令。"))
                    continue
                if (self.turn and not self.turn.done() and getattr(self, "managing_rsi", False)):
                    self.events.put_nowait(Event("error", "RSI 操作进行中，可用 /stop 中断"))
                    continue
                if self.approval and not self.approval.done():
                    self.approval.set_result(command.lower() == "y")
                    if command.lower() in ("", "y", "n"):
                        continue
                if not command:
                    continue
                if self.turn and not self.turn.done():
                    self.agent.pending.append(text)
                    self.events.put_nowait(Event("steering"))
                else:
                    self.managing_rsi = command.split()[:1] in (["/trace"], ["/rsi"])
                    self.turn = asyncio.create_task(self._run(text))
                    await asyncio.sleep(0)
        finally:
            await self.stop()
            await self.jobs.cancel("idle")
            if self.agent.evolution:
                await self.agent.evolution.close()

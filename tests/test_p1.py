import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

from coforge.agent import Agent
from coforge.hooks import Hooks, HookEvent, Phase
from coforge.session import Session
from coforge.tools import Workspace
from coforge.context.skill_selection import select


def skill(title, trigger, marker):
    return json.dumps(dict(title=title, when=[trigger], steps=[marker],
                           verification=["check"], limitations=["local"]), ensure_ascii=False)


class P1Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.requests = []

        def reply(request):
            self.requests.append(json.loads(request.content))
            frame = dict(id="mock", created=1, model="mock", object="chat.completion.chunk",
                         choices=[dict(index=0, delta=dict(content="done"), finish_reason="stop")])
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")

        client = AsyncOpenAI(api_key="fake", base_url="https://mock.invalid",
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(reply)))
        self.addAsyncCleanup(client.close)
        self.a = Agent(client, "mock", Workspace(root, lambda _: False), transcript_dir=root/"logs")
        self.a.harness.stage({
            "user": dict(version=2, policies={"skill.config": "low priority"}),
            "global": dict(version=3, policies={
                "skill.config": skill("配置同步", "环境变量", "CONFIG_MARK"),
                "skill.db": skill("Database", "migration", "DATABASE_MARK"),
                "runtime.parallel_reads": 2})}, 1)

    async def ask(self, prompt):
        events = [event async for event in self.a.run(prompt)]
        self.assertNotEqual(events[-1].kind, "error")
        return events[-1].value

    async def test_select_and_switch_without_stale_context(self):
        before = self.a.view()
        preview = json.loads(await self.ask("/skills 配置"))
        self.assertEqual(preview["matched"], ["skill.config"])
        self.assertEqual(self.a.view(), before)
        self.assertFalse(self.requests)
        self.assertEqual(self.a.evaluation.count, 0)
        await self.ask("更新环境变量")
        first = self.requests[-1]["messages"]
        self.assertIn("CONFIG_MARK", str(first))
        self.assertNotIn("DATABASE_MARK", str(first))
        self.assertNotIn("low priority", str(first))
        self.assertNotIn("CONFIG_MARK", first[0]["content"])
        await self.ask("检查配置")
        self.assertEqual(self.requests[-1]["messages"][:len(first)], first)
        await self.ask("run migration")
        latest = self.requests[-1]["messages"]
        self.assertIn("DATABASE_MARK", str(latest))
        self.assertNotIn("CONFIG_MARK", str(latest))
        self.assertEqual(latest[0], first[0])
        await self.ask("write poetry")
        self.assertNotIn("skill_reference_only", str(self.requests[-1]["messages"][1:]))
        self.assertEqual(self.a.harness.selected, {})
        self.assertNotIn("DATABASE_MARK", self.a.transcript.path.read_text(encoding="utf8"))
        self.a.transcript.verify()

    def test_shared_title_word_is_not_enough(self):
        catalog = {"rsi.skill.workers": skill("线程核查", "线程数量", "first"),
                   "rsi.skill.encoding": skill("编码核查", "字符编码", "second")}
        for term, key in (("线程数量", "workers"), ("字符编码", "encoding")):
            self.assertEqual(list(select(catalog, f"按现有流程核查{term}", 24000)), ["rsi.skill." + key])
        self.assertFalse(select(catalog, "按现有流程核查库存", 24000))

    def test_exact_key_budget_and_no_matching_on_step_body(self):
        catalog = self.a.harness.catalog()
        self.assertEqual(select(catalog, "MARK", 24000), {})
        self.assertEqual(select(catalog, "指定skill.unknown 配置", 24000), {})
        self.assertEqual(list(select(catalog, "指定skill.db 配置", 24000)), ["rsi.skill.db"])
        self.assertEqual(select(catalog, "migration", 120), {})
        legacy = {f"rsi.skill.key{i}":"legacy text" for i in reversed(range(5))}
        self.assertEqual(list(select(legacy, "legacy", 24000)),
                         ["rsi.skill.key0", "rsi.skill.key1", "rsi.skill.key2"])

    async def test_idle_after_completed_turn_only_and_shutdown(self):
        session = Session(self.a)
        with patch("coforge.learning.DREAM_TURNS", 1):
            service = asyncio.create_task(session.serve())
            try:
                for prompt in ("/skills", "更新配置", "/memory"):
                    session.commands.put_nowait(prompt)
                    while (await asyncio.wait_for(session.events.get(), 3)).kind != "finished":
                        pass
                    if prompt == "/skills":
                        self.assertEqual(self.a.learning.completed, 0)
                self.assertEqual(self.a.learning.completed, 1)
                self.assertEqual(len(session.jobs.running["idle"]), 1)
                # 过期计时通知不允许进入 Dreaming。
                session.commands.put_nowait(object())
                session.commands.put_nowait("/context")
                self.assertEqual((await asyncio.wait_for(session.events.get(), 2)).kind, "context")
                self.assertFalse(session.dreaming)
                self.assertEqual(len(self.requests), 1)
            finally:
                session.commands.put_nowait("/exit")
                await service
        self.assertFalse(session.jobs.running["idle"])
        self.assertEqual(self.a.hooks.handlers[Phase.TURN_END], [(self.a.learning.on_turn_end, False)])

    async def test_observer_saturation_does_not_skip_decision_or_block_close(self):
        hooks = Hooks(timeout=0.05)
        blocked = asyncio.Event()

        async def observer(event):
            await blocked.wait()

        async def deny(event):
            return "denied"

        hooks.register(Phase.POST, observer, background=True)
        hooks.register(Phase.PRE, deny)
        async with hooks:
            for _ in range(hooks.jobs.LIMITS["observer"]):
                await hooks.emit(HookEvent(Phase.POST))
            with self.assertLogs(level="WARNING"):
                await hooks.emit(HookEvent(Phase.POST))
            self.assertEqual(hooks.jobs.skipped, 1)
            self.assertEqual(await hooks.emit(HookEvent(Phase.PRE)), "denied")
            blocked.set()
        self.assertFalse(any(hooks.jobs.running.values()))

    async def test_team_worker_cancel_and_cleanup(self):
        hooks = Hooks()
        started, stopped = asyncio.Event(), asyncio.Event()

        async def worker():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async with hooks:
            hooks.jobs.start("team", worker)
            await started.wait()
        self.assertTrue(stopped.is_set())
        self.assertFalse(any(hooks.jobs.running.values()))

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

from coforge.agent import Agent
from coforge.context.summary import PROGRESS, SECTIONS
from coforge.hooks import Phase, HookEvent
from coforge.session import Session
from coforge.tools import Workspace


class LearningTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.client = AsyncOpenAI(api_key="fake", base_url="https://mock.invalid",
                                  http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.reply)))
        self.addAsyncCleanup(self.client.close)
        self.summaries = 0
        (self.root/"work").mkdir()
        self.agent = self.build()

    def build(self, **options):
        return Agent(self.client, "mock", Workspace(self.root/"work", lambda _: False), rsi=True,
                     transcript_dir=self.root / "logs", strategy="manual", **options)

    def reply(self, request):
        body = json.loads(request.content)
        if not body["stream"]:
            self.summaries += 1
            template = json.loads(body["messages"][0]["content"].splitlines()[-2])
            self.assertEqual(list(template), list(SECTIONS))
            self.assertEqual(list(template["Current Work"]), list(PROGRESS))
            summary = dict.fromkeys(SECTIONS, "checked")
            summary["Current Work"] = dict.fromkeys(PROGRESS, "verified in fixture")
            return httpx.Response(200, json={"choices": [{"finish_reason":"stop", "message":{
                "role":"assistant", "content":json.dumps(summary)}}]})
        frame = dict(id="mock", created=1, model="mock", object="chat.completion.chunk",
                     choices=[dict(index=0, delta=dict(content="ok"), finish_reason="stop")])
        return httpx.Response(200, headers={"content-type":"text/event-stream"},
                              content="data: "+json.dumps(frame)+"\n\ndata: [DONE]\n\n")

    async def command(self, prompt, error=False):
        events = [e async for e in self.agent.run(prompt)]
        self.assertEqual(events[-1].kind == "error", error, events)
        return events[-1].value

    async def test_coalesce_feedback_and_expire(self):
        for i in range(10):
            await self.command("private evidence")
        await self.command("/eval fail")
        await self.command("/eval correction")
        status = await self.command("/learning")
        self.assertNotIn("private evidence", status)
        self.assertEqual(json.loads(status)["review"], [dict(number=10, reasons=["batch", "user_correction"])])
        await self.command("/eval pass")
        self.assertEqual(json.loads(await self.command("/learning"))["review"][0]["reasons"], ["batch"])
        self.assertFalse(self.agent.learning.can_dream)
        self.assertEqual(self.summaries, 0)
        event = HookEvent(Phase.TURN_END, turn_id=self.agent.evaluation.last["id"], outcome="completed")
        await self.agent.hooks.emit(event)
        self.assertEqual(self.agent.learning.completed, 10)
        await self.command("another")
        await self.command("/eval fail")
        await self.command("/eval pass")
        self.assertEqual(len(self.agent.learning.pending), 1)

    async def test_cancel_keeps_signal_and_releases_slot(self):
        await self.command("fix")
        await self.command("/eval correction")
        await self.command("/trace select 1")
        await self.command("/trace preview")
        started = asyncio.Event()

        async def wait(*args):
            started.set()
            await asyncio.Event().wait()

        with patch("coforge.trajectory.review.analyze", side_effect=wait):
            task = asyncio.create_task(self.command("/trace analyze"))
            await asyncio.wait_for(started.wait(), 2)
            self.assertEqual(json.loads(await self.command("/learning"))["running"], "/trace")
            await self.command("/dream", True)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIsNone(self.agent.learning.running)
        self.assertEqual(len(self.agent.learning.pending), 1)
        await self.command('/trace manual {"kind":"none"}')
        self.assertFalse(self.agent.learning.pending)

    async def test_memory_handoff_not_published(self):
        await self.command("we use pytest")
        await self.command("/eval correction")
        await self.command("/trace select 1")
        await self.command("/trace preview")
        data = dict(kind="memory", records=[2], basis=[2], observed="pytest", expected="pytest",
                    uncertainty="local", patch=dict(scope="project", key="tests", text="pytest", reason="user"))
        draft = json.loads(await self.command("/trace manual " + json.dumps(data)))
        self.assertEqual(len(self.agent.learning.pending), 1)
        pending = json.loads(await self.command("/trace confirm " + draft["id"]))
        status = json.loads(await self.command("/learning"))
        self.assertFalse(status["review"])
        self.assertEqual(status["memory_pending"], 1)
        self.assertFalse(self.agent.memory.store.history("project", "tests"))
        await self.command("/reject " + next(iter(pending)))
        self.assertEqual(json.loads(await self.command("/learning"))["trace_state"], "idle")

    async def test_rsi_session_never_starts_idle_dream(self):
        session = Session(self.agent)
        service = asyncio.create_task(session.serve())
        try:
            with patch("coforge.session.IDLE_SECONDS", 0):
                for i in range(8):
                    session.commands.put_nowait("next")
                    while (await asyncio.wait_for(session.events.get(), 2)).kind != "finished":
                        pass
                self.assertFalse(session.jobs.running["idle"])
                self.assertEqual(self.summaries, 0)
        finally:
            session.commands.put_nowait("/exit")
            await service

    async def test_long_history_with_repeated_l5_and_feedback(self):
        total = int(os.environ.get("COFORGE_TEST_TURNS", "200"))
        self.assertGreaterEqual(total, 20)
        self.assertEqual(total % 20, 0)
        agent = self.agent
        for n in range(1, total+1):
            await self.command(f"sample {n}")
            await self.command("/eval correction")
            if n % 20 == 0:
                await self.command("/compact")
                self.assertEqual(len(agent.history), 2)
                agent.transcript.verify()
            self.assertLessEqual(len(agent.learning.pending), 10)
            self.assertFalse(any(agent.hooks.jobs.running.values()))
        self.assertEqual(self.summaries, total//20)
        self.assertEqual(agent.learning.completed, total)
        self.assertEqual(agent.evaluation.count, total)
        self.assertEqual([item["number"] for item in agent.learning.pending.values()], list(range(total-9, total+1)))
        original = agent.transcript.users(len(agent.transcript.offsets))
        self.assertEqual([u["text"] for u in original], [f"sample {n}" for n in range(1, total+1)])
        self.assertEqual(json.loads(agent.history[1]["content"])["handoff"]["All user messages"], original)
        await self.command(f"/trace show {total-10}", True)
        await self.command(f"/trace show {total-9}")

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from openai import AsyncOpenAI, OpenAIError

from coforge.agent import Agent
from coforge.hooks import Phase
from coforge.tools import Workspace
from coforge.context.compaction import validate_groups


def response(*paths):
    calls = [dict(index=i, type="function", id=f"id{i}",
                  function=dict(name="read", arguments=json.dumps(dict(path=path))))
             for i, path in enumerate(paths)]
    choice = dict(index=0, delta={"tool_calls": calls} if paths else {"content": "done"},
                  finish_reason="tool_calls" if paths else "stop")
    frame = dict(id="mock", model="mock", object="chat.completion.chunk", created=1, choices=[choice])
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.requests = []
        self.events = []

    def agent(self, frames, **kwargs):
        def send(request):
            self.requests.append(json.loads(request.content))
            item = frames.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        async def observe(event):
            self.events.append(event)

        client = AsyncOpenAI(api_key="fake", base_url="https://example.invalid", max_retries=5,
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(send)))
        self.addAsyncCleanup(client.close)
        agent = Agent(client, "mock", Workspace(self.root, lambda _: False),
                      transcript_dir=self.root/"logs", **kwargs)
        for phase in Phase:
            agent.hooks.register(phase, observe)
        return agent

    async def run_turn(self, agent):
        return [event async for event in agent.run("private prompt")]

    def check_finished(self, agent, reason):
        row = agent.evaluation.last
        self.assertIsNone(agent.evaluation.active)
        self.assertEqual(row["reason"], reason)
        self.assertEqual(self.events[-1].phase, Phase.TURN_END)
        self.assertEqual(self.events[-1].reason, reason)
        self.assertTrue(all(e.turn_id == row["id"] for e in self.events))
        for phase in (Phase.STEP_START, Phase.STEP_END):
            self.assertEqual([e.step for e in self.events if e.phase == phase],
                             list(range(1, len(row["steps"])+1)))
        self.assertNotIn("private prompt", json.dumps(row))
        validate_groups(agent.history)

    async def test_alternating_identical_failures_and_pairing(self):
        agent = self.agent([response(path) for path in ("x", "y")*3])
        events = await self.run_turn(agent)
        self.assertEqual(events[-1].kind, "error")
        self.check_finished(agent, "no_progress")
        self.assertEqual(agent.evaluation.last["steps"][-1]["period"], 2)
        self.assertEqual(len(self.requests), 6)
        self.assertEqual(sum(m["role"] == "tool" for m in agent.history), 6)

    async def test_distinct_results_do_not_stop(self):
        agent = self.agent([response("x") for _ in range(4)] + [response()])
        agent.workspace.execute = AsyncMock(side_effect=["1", "2", "3", "4"])
        await self.run_turn(agent)
        self.check_finished(agent, "completed")

    async def test_large_results_with_new_artifact_ids(self):
        agent = self.agent([response("x") for _ in range(3)])
        (self.root / "x").write_text("a"*16000)
        await self.run_turn(agent)
        self.check_finished(agent, "no_progress")
        self.assertEqual(len(agent.transcript.artifacts.entries), 3)

    async def test_step_limit(self):
        agent = self.agent([response("x")], max_steps=1)
        await self.run_turn(agent)
        self.check_finished(agent, "step_limit")

    async def test_retry_after_tool_does_not_repeat_execution(self):
        agent = self.agent([response("x"), httpx.Response(503), response()])
        agent.workspace.execute = AsyncMock(return_value="test")
        with patch("coforge.runtime.asyncio.sleep", new_callable=AsyncMock):
            await self.run_turn(agent)
        self.check_finished(agent, "completed")
        self.assertEqual(self.requests[1], self.requests[2])
        agent.workspace.execute.assert_awaited_once()
        row = agent.evaluation.last
        self.assertEqual(row["steps"][1]["retry_reason"], "http_503")
        self.assertEqual(row["usage"]["requests"], 3)
        self.assertEqual([s["attempts"] for s in row["steps"]], [1, 2])

    async def test_timeout_budget(self):
        agent = self.agent([httpx.ReadTimeout("offline"), httpx.ReadTimeout("offline")])
        with self.assertRaises(OpenAIError):
            await self.run_turn(agent)
        self.assertEqual(len(self.requests), 2)
        self.check_finished(agent, "timeout")

    async def test_permanent_and_long_backoff_no_retry(self):
        for status in (401, 429):
            self.events.clear()
            agent = self.agent([httpx.Response(status, headers={"Retry-After":"120"} if status == 429 else {})])
            with self.assertRaises(OpenAIError):
                await self.run_turn(agent)
            self.check_finished(agent, f"http_{status}")
            self.assertEqual(agent.evaluation.last["steps"][0]["attempts"], 1)

    async def test_cancel_backoff(self):
        agent = self.agent([httpx.Response(429)])
        started = asyncio.Event()

        async def wait(_):
            started.set()
            await asyncio.Event().wait()

        with patch("coforge.runtime.asyncio.sleep", side_effect=wait):
            task = asyncio.create_task(self.run_turn(agent))
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.check_finished(agent, "interrupted")
        self.assertEqual(len(self.requests), 1)

    async def test_stream_error_does_not_replay(self):
        class Interrupted(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"id":"1","choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
                raise httpx.ReadError("disconnected")

        agent = self.agent([httpx.Response(200, headers={"content-type": "text/event-stream"},
                                          stream=Interrupted())])
        with self.assertRaises(OpenAIError):
            await self.run_turn(agent)
        self.check_finished(agent, "connection")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(agent.history[-1]["role"], "user")

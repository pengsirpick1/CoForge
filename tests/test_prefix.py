import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import httpx
from openai import AsyncOpenAI

from coforge.agent import Agent
from coforge.context.manager import ContextManager
from coforge.context.summary import SECTIONS, PROGRESS
from coforge.harness import Harness
from coforge.hooks import Phase
from coforge.scheduler import execute_batch
from coforge.tools import Workspace


KEY = "mcp__example__ping"
TOOL = {"type": "function", "function": {"name": KEY, "description": "Ping a service",
        "parameters": {"type": "object", "properties": {"target": {"type": "string"}},
                       "required": ["target"]}}}


def release(version, **policies):
    return dict(version=version, parent=version-1, source="manual", reason="test", policies=policies)


class PrefixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.path = base / "approved.json"
        self.path.write_text("[]")
        root = base / "work"
        root.mkdir()
        self.ws = Workspace(root, lambda _: True)
        self.requests = []
        self.frames = []
        self.client = AsyncOpenAI(api_key="fake", base_url="https://api.deepseek.com",
                                  http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.respond)))
        self.addAsyncCleanup(self.client.close)
        self.a = Agent(self.client, "deepseek-flash", self.ws, transcript_dir=base / "logs",
                       harness_path=self.path, tool_threshold=0)

    def respond(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        if not body["stream"]:
            summary = dict.fromkeys(SECTIONS, "valid")
            summary["Current Work"] = dict.fromkeys(PROGRESS, "progress")
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps(summary)}}], "usage": None})
        if request.url.path.endswith("/responses"):
            output = self.frames.pop(0)
            events = [] if output else [{"type": "response.output_text.delta", "delta": "ok"}]
            events.append({"type": "response.completed", "response": {"status": "completed",
                           "output": output, "usage": {"input_tokens": 100, "output_tokens": 5,
                           "input_tokens_details": {"cached_tokens": 80}}}})
            data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        else:
            data = "data: " + json.dumps({"choices": [{"index": 0, "finish_reason": "stop",
                                          "delta": {"content": "ok"}}]}) + "\n\ndata: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=data)

    async def turn(self, text):
        events = [e async for e in self.a.run(text)]
        self.assertNotIn("error", [e.kind for e in events], events)
        return events

    async def test_empty_then_updates_and_forget(self):
        await self.turn("first")
        store = self.a.memory.store
        for version, value in enumerate(["old-value", "new-value"]):
            store.commit("project", "runner", version, value, "reason")
            await self.turn("next")
            old, new = self.requests[-2:]
            self.assertEqual(old["tools"], new["tools"])
            self.assertEqual(old["messages"], new["messages"][:len(old["messages"])])
            self.assertIn(value, new["messages"][-2]["content"])
        await self.turn("again")
        self.assertEqual(str(self.a.view()).count("new-value"), 1)
        self.assertEqual(self.a.harness.epoch, 1)
        await self.turn("/forget project runner 2 gone")
        await self.turn("check")
        self.assertNotIn("old-value", str(self.requests[-1]))
        self.assertNotIn("new-value", str(self.requests[-1]))
        self.assertEqual(self.a.harness.epoch, 2)

    async def test_releases_l4_l5_and_rollback(self):
        await self.turn("first")
        rows = [release(2, verify="verify-now")]
        self.path.write_text(json.dumps(rows))
        await self.turn("/harness reload")
        await self.turn("second")
        a, b = self.requests[:2]
        self.assertEqual(a["messages"], b["messages"][:len(a["messages"])])
        self.assertEqual(b["messages"][-2]["role"], "system")
        self.assertIn("verify-now", b["messages"][-2]["content"])
        self.assertEqual(self.a.harness.active.version, 2)
        self.assertEqual(self.a.harness.base.version, 1)
        rows.append(release(3, verify="verify-later"))
        self.path.write_text(json.dumps(rows))
        await self.turn("/harness reload")
        await self.turn("/collapse")
        self.assertEqual(self.a.harness.pending.version, 3)
        self.assertEqual(str(self.a.view()).count("verify-now"), 1)
        self.assertNotIn("verify-later", str(self.a.view()))
        self.assertNotIn("verify-now", str(self.requests[-1]))
        await self.turn("/compact")
        self.assertEqual(self.a.harness.base.version, 3)
        self.assertFalse(self.a.harness.deltas)
        self.assertIn("verify-later", self.a.view()[0]["content"])
        self.assertNotIn("verify-now", str(self.a.view()))
        rows.append(dict(release(4), source="rollback"))
        self.path.write_text(json.dumps(rows))
        await self.turn("/harness reload")
        await self.turn("more")
        await self.turn("/compact")
        self.assertEqual(self.a.harness.base.version, 4)
        self.assertNotIn("verify-later", str(self.a.view()))
        self.assertEqual(Harness(self.path, self.ws.root).active, self.a.harness.active)

    async def test_bad_chain_and_failed_handoff_keep_state(self):
        self.path.write_text(json.dumps([release(2, rule="trusted")]))
        await self.turn("/harness reload")
        self.path.write_text(json.dumps([release(2, rule="tampered")]))
        with self.assertRaises(ValueError):
            self.a.harness.reload(1)
        with self.assertRaises(ValueError):
            Harness(self.ws.root / "unsafe.json", self.ws.root)
        await self.turn("question")
        self.path.write_text(json.dumps([release(2, rule="trusted"), release(3)]))
        await self.turn("/harness reload")
        before = self.a.view()
        self.a.transcript.path.write_bytes(b"")
        with self.assertRaises(ValueError):
            await self.a.compact()
        self.assertEqual(self.a.view(), before)
        self.assertEqual(self.a.harness.pending.version, 3)
        self.assertEqual(self.a.harness.epoch, 1)

    async def test_native_search_sdk_roundtrip(self):
        self.ws.mcp = SimpleNamespace(schemas=[TOOL], routes={KEY: True}, call=AsyncMock(return_value="pong"))
        self.frames = [
            [dict(type="tool_search_call", call_id="discover", execution="client", arguments={"query": KEY})],
            [dict(type="function_call", call_id="invoke", name=KEY, arguments='{"target":"local"}')], []]
        await self.turn("ping")
        a, b, c = self.requests
        self.assertEqual(a["tools"], b["tools"])
        self.assertEqual(b["tools"], c["tools"])
        self.assertEqual(a["tools"][-1]["type"], "tool_search")
        self.assertNotIn("target", str(a["tools"]))
        self.assertEqual(b["input"][:len(a["input"])], a["input"])
        self.assertEqual(c["input"][:len(b["input"])], b["input"])
        self.assertEqual(b["input"][-1]["type"], "tool_search_output")
        self.assertEqual(b["input"][-1]["tools"][0]["name"], KEY)
        self.assertEqual(c["input"][-1]["output"], "pong")
        self.assertEqual(self.a.usage.hits, 240)
        self.ws.mcp.call.assert_awaited_once()

    def test_budget_and_schema_revocation(self):
        context = ContextManager(window=2000)
        self.assertFalse(context.build([TOOL]).deferred)
        tool = json.loads(json.dumps(TOOL))
        tool["function"]["description"] = "Big. " + "x"*1200
        self.assertTrue(context.build([tool]).deferred)
        context.search(KEY)
        self.assertIn(KEY, context.build([tool]).visible)
        tool["function"]["parameters"]["required"] = []
        self.assertNotIn(KEY, context.build([tool]).visible)


    async def test_memory_reorder_update_and_compact(self):
        store = self.a.memory.store
        store.commit("project", "main", 0, "old-runner", "test")
        store.commit("project", "other", 0, "second", "test")
        await self.turn("main")
        await self.turn("other")
        first, second = self.requests
        self.assertEqual(first["messages"], second["messages"][:len(first["messages"])])
        self.assertFalse(self.a.memory.deltas)
        store.commit("project", "main", 1, "new-runner", "migrate")
        await self.turn("next")
        self.assertEqual(len(self.a.memory.deltas), 1)
        self.assertIn("工具声明一致", self.a.context_report())
        await self.turn("/compact")
        self.assertNotIn("old-runner", str(self.a.view()))
        self.assertEqual(str(self.a.view()).count("new-runner"), 1)
        self.assertFalse(self.a.memory.deltas)
        self.assertNotIn("new-runner", str(self.requests[-1]))

    async def test_proxy_visibility_and_hooks(self):
        self.ws.mcp = SimpleNamespace(schemas=[TOOL], routes={KEY: True}, call=AsyncMock(return_value="pong"))
        self.a.context.native = False
        first = self.a._plan()
        self.a.context.search(KEY)
        second = self.a._plan()
        self.assertEqual(first.schemas, second.schemas)
        async def attempt(plan, name, args):
            results = {}
            call = {"id": "1", "function": {"name": "tool_execute", "arguments": json.dumps(
                {"name": name, "arguments": args})}}
            await execute_batch(self.ws, [call], results, self.a.hooks, [], visible=plan.visible,
                                search=self.a.context.search, transcript=self.a.transcript)
            return results["1"]
        self.assertIn("not exposed", await attempt(first, KEY, {"target": "a"}))
        self.assertIn("schema", await attempt(second, KEY, {"target": 12}))
        self.assertIn("Error", await attempt(second, "shell", {"command": "invalid"}))
        async def deny(event):
            if event.tool == KEY:
                return "blocked target"
        self.a.hooks.register(Phase.PRE, deny)
        self.assertIn("blocked target", await attempt(second, KEY, {"target": "a"}))
        self.ws.mcp.call.assert_not_awaited()

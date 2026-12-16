import json
import os
from pathlib import Path
import tempfile
import unittest

import httpx
from openai import AsyncOpenAI

from coforge.agent import Agent
from coforge.tools import Workspace


def call(id, name, **args):
    return {"id": id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


class TestAgent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = Workspace(self.root, lambda _: True)
        self.requests = []

    def agent(self, batches, limit=20):
        def respond(request):
            self.requests.append(json.loads(request.content))
            batch = batches.pop(0)
            msg = {"role": "assistant", "content": None if batch else "done"}
            if batch:
                msg["tool_calls"] = batch
            return httpx.Response(200, json={
                "id": "resp", "created": 1, "model": "mock", "object": "chat.completion",
                "choices": [{"index": 0, "message": msg,
                             "finish_reason": "tool_calls" if batch else "stop"}],
            })

        client = AsyncOpenAI(api_key="fake", base_url="https://example.invalid",
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        self.addAsyncCleanup(client.close)
        return Agent(client, "mock", self.ws, limit)

    async def test_sdk_roundtrip(self):
        agent = self.agent([
            [call("a", "write", path="src/demo.py", content="x = 1\n")],
            [call("b", "glob", pattern="src/**/*.py"), call("c", "grep", text="x ="),
             call("d", "read", path="src/demo.py")],
            [call("e", "edit", path="src/demo.py", old="x = 1", new="x = 2"),
             call("f", "shell", command="Get-Content src/demo.py" if os.name == "nt"
                  else "cat src/demo.py")], [], []])
        events = [e async for e in agent.run("demo")]
        self.assertEqual(events[-1], ("assistant", "done"))
        req = self.requests[-1]
        self.assertEqual(len(req["tools"]), 6)
        results = {m["tool_call_id"]: m["content"] for m in req["messages"] if m["role"] == "tool"}
        self.assertEqual(list(results), list("abcdef"))
        self.assertEqual(results["b"], "src/demo.py")
        self.assertIn("x = 1", results["c"])
        self.assertIn("x = 1", results["d"])
        self.assertIn("x = 2", results["f"])
        self.assertEqual((self.root / "src/demo.py").read_text(), "x = 2\n")
        _ = [e async for e in agent.run("again")]
        self.assertEqual(self.requests[-1]["messages"][-2]["content"], "done")

    async def test_errors_and_limit(self):
        bad = call("1", "read")
        bad["function"]["arguments"] = "{"
        agent = self.agent([[bad, call("2", "read", path="../outside"), call("3", "unknown")]], 1)
        events = [e async for e in agent.run("test")]
        self.assertEqual(events[-1][0], "error")
        self.assertEqual(sum(k == "result" and v.startswith("Error") for k, v in events), 3)
        self.assertEqual(len(self.requests), 1)

    async def test_protection(self):
        self.ws.approve = lambda _: False
        self.assertIn("Denied", await self.ws.execute("write", {"path": "a", "content": "a"}))
        self.assertFalse((self.root / "a").exists())
        self.assertIn("Denied", await self.ws.execute("shell", {"command": "echo test"}))
        (self.root / "a").write_text("aa")
        for path in (".env", ".git/config", "../a", str(self.root / "a")):
            with self.assertRaises(ValueError):
                self.ws.read(path)
        with self.assertRaises(ValueError):
            self.ws.edit("a", "a", "b")
        with self.assertRaises(ValueError):
            self.ws.write("a", "b")
        self.assertIn("Denied", self.ws.edit("a", "aa", "b"))
        self.assertEqual((self.root / "a").read_text(), "aa")

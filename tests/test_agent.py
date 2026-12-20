import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

from coforge.agent import Agent, HookFeedback
from coforge.context.budget import Budget, Breakdown
from coforge.hooks import Hooks, Phase, read_only
from coforge.mcp_client import MCPClient, alias
from coforge.scheduler import batches
from coforge.session import Session
from coforge.tools import ToolFailure, Workspace


def call(id, tool, **args):
    return {"id": id, "type": "function",
            "function": {"name": tool, "arguments": json.dumps(args)}}


class TestAgent(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = Workspace(self.root, lambda _: True)
        self.requests = []

    def agent(self, batches, limit=20, usage_frames=None):
        def respond(request):
            self.requests.append(json.loads(request.content))
            batch = batches.pop(0)
            self.assertTrue(self.requests[-1]["stream"])
            deltas = [] if batch else [{"content": "do"}, {"content": "ne"}]
            for index, item in enumerate(batch):
                fn = item["function"]
                args = fn["arguments"]
                deltas.append({"tool_calls": [{"index": index, **item,
                    "function": {**fn, "arguments": args[:1]}}]})
                deltas.append({"tool_calls": [{"index": index,
                    "function": {"arguments": args[1:]}}]})
            frames = []
            usage, separate = usage_frames.pop(0) if usage_frames else (None, False)
            for delta in deltas + [{}]:
                reason = None if delta else ("tool_calls" if batch else "stop")
                data = {"id": "resp", "created": 1, "model": "mock", "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
                if reason and usage and not separate:
                    data["usage"] = usage
                frames.append("data: " + json.dumps(data) + "\n\n")
            if separate:
                frames.append("data: " + json.dumps({**data, "choices": [], "usage": usage}) + "\n\n")
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="".join(frames) + "data: [DONE]\n\n")

        client = AsyncOpenAI(api_key="fake", base_url="https://example.invalid",
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        self.addAsyncCleanup(client.close)
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        return Agent(client, "mock", self.ws, limit, transcript_dir=Path(logs.name))

    def group(self, agent, names, output, content=""):
        calls = [call(str(len(agent.history)) + str(i), name, path="demo.py")
                 for i, name in enumerate(names)]
        agent._append({"role": "assistant", "content": content, "tool_calls": calls})
        for c in calls:
            agent._result(c, output)

    async def test_snip_only_complete_old_exploration(self):
        a = self.agent([[], []])
        a._append({"role": "user", "content": "original"})
        self.group(a, ["read", "glob"], "old" * 1200)
        self.group(a, ["grep"], "obsolete")
        self.group(a, ["read", "edit"], "mixed")
        self.group(a, ["read"], ToolFailure("denied"))
        self.group(a, ["read"], "evidence", "decision")
        self.group(a, ["subagent", "task_status"], "protected")
        self.group(a, ["read"], a.transcript.artifacts.capture(["z" * 13000]))
        a._append({"role": "user", "content": HookFeedback("internal")}, "hook")
        for i in range(4):
            a._append({"role": "assistant", "content": "done"})
            a._append({"role": "user", "content": str(i)})
        self.group(a, ["read"], "recent" * 1200)
        before = list(a.history)
        _ = [e async for e in a.run("six")]
        self.assertFalse(a.pruning.snipped)
        _ = [e async for e in a.run("seven")]
        req = self.requests[-1]
        self.assertEqual(req["messages"], a.view()[:-1])
        self.assertEqual(a.history[:len(before)], before)
        self.assertEqual(set(a.pruning.snipped), set(range(3, 8)))
        body = json.dumps(req["messages"])
        self.assertEqual(body.count("[Snip:"), 1)
        self.assertIn("records 3-7", body)
        self.assertNotIn("oldold", body)
        for fragment in ("mixed", "denied", "evidence", "protected", "artifact_id", "recent"):
            self.assertIn(fragment, body)
        self.assertIn("oldold", a.transcript.read(4))
        self.assertIn("read_transcript", [t["function"]["name"] for t in req["tools"]])
        self.assertIn("L2 省略 5", a.context_report())

    async def test_idle_decay_snapshot_and_recall(self):
        a = self.agent([[], [], [call("recall", "read_transcript", record=4)], []])
        a._append({"role": "user", "content": "inspect"})
        self.group(a, ["read"] * 6, "snapshot" * 300)
        a._append({"role": "assistant", "content": "done"})
        with patch("coforge.agent.monotonic", return_value=a.last_reply + 3599):
            _ = [e async for e in a.run("early")]
        self.assertFalse(a.pruning.decayed)
        (self.root / "demo.py").write_text("changed")
        with patch("coforge.agent.monotonic", return_value=a.last_reply + 3600):
            a.context_report()
            self.assertFalse(a.pruning.decayed)
            _ = [e async for e in a.run("late")]
        self.assertEqual(set(a.pruning.decayed), {4})
        messages = self.requests[-1]["messages"]
        self.assertEqual(messages[2], a.history[2])
        self.assertEqual(messages[3]["tool_call_id"], a.history[3]["tool_call_id"])
        self.assertIn("SHA-256", messages[3]["content"])
        self.assertIn("read_transcript(record=4)", messages[3]["content"])
        self.assertEqual(messages[4:9], a.history[4:9])
        _ = [e async for e in a.run("recover")]
        self.assertEqual(self.requests[-1]["messages"][3], messages[3])
        self.assertIn("snapshot", self.requests[-1]["messages"][-1]["content"])
        self.assertNotIn("changed", self.requests[-1]["messages"][-1]["content"])

    async def test_snip_backup_failure_is_atomic(self):
        a = self.agent([])
        for i in range(6):
            a._append({"role": "user", "content": str(i)})
            self.group(a, ["grep"], "x" * 8000)
        before = list(a.history)
        a.transcript.path.write_bytes(b"")
        events = [e async for e in a.run("continue")]
        self.assertIn("校验失败", events[0].value)
        self.assertEqual(a.view(), before)
        self.assertFalse(self.requests)

    async def test_memory_sdk_roundtrip_and_reload(self):
        agent = self.agent([[call("remembered", "memory_read", scope="project", query="test")], [], []])
        agent.memory.store.commit("project", "test", 0, "use unittest", "project rule")
        _ = [e async for e in agent.run("run tests")]
        req = self.requests[0]
        self.assertIn("memory_reference_only", req["messages"][1]["content"])
        self.assertIn("memory_read", [t["function"]["name"] for t in req["tools"]])
        self.assertIn("use unittest", self.requests[1]["messages"][-1]["content"])
        agent.memory.store.commit("project", "test", 1, "use pytest", "migration")
        _ = [e async for e in agent.run("check tests")]
        latest = self.requests[-1]["messages"]
        self.assertEqual(latest[:len(req["messages"])], req["messages"])
        self.assertIn("use pytest", latest[-2]["content"])
        self.assertNotIn("use unittest", latest[-2]["content"])

    async def test_sdk_roundtrip(self):
        agent = self.agent([
            [call("a", "write", path="src/demo.py", content="x = 1\n")],
            [call("b", "glob", pattern="src/**/*.py"), call("c", "grep", text="x ="),
             call("d", "read", path="src/demo.py")],
            [call("e", "edit", path="src/demo.py", old="x = 1", new="x = 2"),
             call("f", "shell", command="Get-Content src/demo.py" if os.name == "nt"
                  else "cat src/demo.py")], [], []])
        events = [e async for e in agent.run("demo")]
        self.assertEqual(events[-3:-1], [("delta", "do"), ("delta", "ne")])
        self.assertEqual(events[-1].kind, "usage")
        self.assertIn("未知", events[-1].value)
        req = self.requests[-1]
        self.assertEqual(len(req["tools"]), 9)
        self.assertEqual(req["tools"], self.requests[0]["tools"])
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

    async def test_stream_usage_and_context_command(self):
        first = {"prompt_tokens": 200, "completion_tokens": 20, "total_tokens": 220,
                 "prompt_cache_hit_tokens": 80, "prompt_tokens_details": {"cached_tokens": 80}}
        second = {"prompt_tokens": 300, "completion_tokens": 5, "total_tokens": 305,
                  "prompt_tokens_details": {"cached_tokens": 120}}
        agent = self.agent([[call("a", "glob", pattern="*.py")], []],
                           usage_frames=[(first, False), (second, True)])
        events = [e async for e in agent.run("sensitive_input")]
        self.assertEqual(sum(e.kind == "usage" for e in events), 2)
        self.assertEqual((agent.usage.inputs, agent.usage.outputs, agent.usage.hits), (500, 25, 200))
        self.assertEqual(self.requests[0]["stream_options"], {"include_usage": True})
        self.assertEqual(self.requests[1]["max_tokens"], agent.usage.budget.output)
        session = Session(agent)
        session.commands.put_nowait("/context")
        session.commands.put_nowait("/exit")
        await session.serve()
        report = session.events.get_nowait()
        self.assertEqual(report.kind, "context")
        self.assertIn("40.0%", report.value)
        self.assertIn("525", report.value)
        self.assertIn("工具调用", report.value)
        self.assertIn("工具结果", report.value)
        self.assertNotIn("sensitive_input", report.value)
        self.assertEqual(len(self.requests), 2)

    async def test_budget_limit_can_recover(self):
        agent = self.agent([[]])
        history = agent.history.copy()
        required = Breakdown.measure(history + [{"role": "user", "content": "ok"}],
                                     agent._plan().schemas).total
        agent.usage.budget = Budget(required + 120, 100, 20)
        events = [e async for e in agent.run("超出" * 100)]
        self.assertEqual(events[-1].kind, "error")
        self.assertEqual(agent.history, history)
        self.assertFalse(self.requests)
        events = [e async for e in agent.run("ok")]
        self.assertEqual(events[0].kind, "warning")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(agent.usage.reported, 0)
        self.assertEqual(agent.usage.requests, 1)
        with self.assertRaises(ValueError):
            Budget(120, 100, 20)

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
            await self.ws.edit("a", "a", "b")
        with self.assertRaises(ValueError):
            await self.ws.write("a", "b")
        self.assertIn("Denied", await self.ws.edit("a", "aa", "b"))
        self.assertEqual((self.root / "a").read_text(), "aa")

    async def run_control(self, command):
        agent = self.agent([[call("1", "glob", pattern="*.py"),
                             call("2", "write", path="a", content="abc"),
                             call("3", "write", path="b", content="xyz")], []])
        session = Session(agent)
        service = asyncio.create_task(session.serve())
        async def until(kind):
            while (await asyncio.wait_for(session.events.get(), 5)).kind != kind:
                pass
        try:
            await session.commands.put("write")
            await until("approval")
            await session.commands.put(command)
            if command == "/stop":
                await until("interrupted")
                await until("finished")
                await session.commands.put("resume")
            await until("finished")
            history = self.requests[-1]["messages"]
            self.assertEqual(history[-1]["content"], "resume" if command == "/stop" else command)
            self.assertEqual([m["tool_call_id"] for m in history[-4:-1]], ["1","2","3"])
            self.assertIn("Cancelled", history[-2]["content"])
            self.assertEqual(list(self.root.iterdir()), [])
        finally:
            await session.commands.put("/exit")
            await service

    async def test_steer(self):
        await self.run_control("only read")

    async def test_artifact_recall_and_transcript_link(self):
        (self.root / "large.txt").write_text("a"*14000 + "tail-marker")
        second = []
        agent = self.agent([[call("a", "read", path="large.txt")], second, []])
        agent.workspace.read_only = True
        async for event in agent.run("inspect"):
            if event.kind == "result" and not second:
                self.assertNotIn("tail-marker", event.value)
                key = json.loads(event.value)["artifact_id"]
                second.append(call("b", "read_result", artifact_id=key, offset=14003))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.requests[0]["tools"], self.requests[1]["tools"])
        self.assertIn("read_result", [t["function"]["name"] for t in self.requests[1]["tools"]])
        self.assertIn("tail-marker", self.requests[2]["messages"][-1]["content"])
        self.assertEqual(len(agent.transcript.artifacts.entries), 1)
        record = agent.transcript.read(agent.artifact_records[key])
        self.assertIn(key, record)
        self.assertNotIn("tail-marker", record)

    async def test_transcript_tool_retrieves_original_record(self):
        agent = self.agent([[call("recall", "read_transcript", record=2)], []])
        agent._append({"role": "user", "content": "original transcript evidence"})
        agent.compacted = True
        agent.workspace.read_only = True
        _ = [e async for e in agent.run("recover")]
        tool = self.requests[-1]["messages"][-1]
        self.assertEqual(tool["tool_call_id"], "recall")
        self.assertIn("original transcript evidence", tool["content"])

    async def test_tool_search_next_request(self):
        config = Path(__file__).resolve().parents[1] / "examples" / "mcp.json"
        key = "mcp__demo__error_rate"
        approvals = []
        self.ws.approve = lambda preview: approvals.append(preview) or True
        async with MCPClient() as mcp:
            await mcp.connect(config, self.root)
            self.ws.mcp = mcp
            agent = self.agent([[call("find", "tool_search", query="demo error rate"),
                                 call("early", key, failed=2, total=4)],
                                [call("ok", "tool_execute", name=key, arguments={"failed": 1, "total": 4})], []])
            agent.context.threshold = 6
            _ = [e async for e in agent.run("check rate")]
            names = [[t["function"]["name"] for t in req["tools"]] for req in self.requests]
            self.assertIn("tool_search", names[0])
            self.assertNotIn(key, names[0])
            self.assertIn("tool_execute", names[1])
            self.assertIn(key, self.requests[1]["messages"][-2]["content"])
            for req in self.requests[1:]:
                self.assertEqual(req["tools"], self.requests[0]["tools"])
            self.assertIn("not exposed", self.requests[1]["messages"][-1]["content"])
            self.assertIn("25.00%", self.requests[2]["messages"][-1]["content"])
            self.assertEqual(len(approvals), 1)

    async def test_mcp_stdio_roundtrip(self):
        config = Path(__file__).resolve().parents[1] / "examples" / "mcp.json"
        key = "mcp__demo__error_rate"
        decisions = iter([False, True, True])
        self.ws.approve = lambda _: next(decisions)
        seen = []

        async def observe(event):
            seen.append((event.phase, event.call_id))

        async with MCPClient() as mcp:
            await mcp.connect(config, self.root)
            self.ws.mcp = mcp
            agent = self.agent([[call("deny", key, failed=1, total=2),
                                 call("invalid", key, failed=1, total=0),
                                 call("ok", key, failed=3, total=40)], []])
            for phase in (Phase.FAILURE, Phase.POST):
                agent.hooks.register(phase, observe)
            _ = [e async for e in agent.run("compute rates")]
            schema = self.requests[0]["tools"][-1]["function"]
            self.assertEqual(schema["name"], key)
            self.assertEqual(set(schema["parameters"]["required"]), {"failed", "total"})
            results = self.requests[-1]["messages"][-3:]
            self.assertEqual([m["tool_call_id"] for m in results], ["deny", "invalid", "ok"])
            self.assertIn("Denied", results[0]["content"])
            self.assertIn("MCP error", results[1]["content"])
            self.assertIn("7.50%", results[2]["content"])
            self.assertEqual(seen, [(Phase.FAILURE, "deny"), (Phase.FAILURE, "invalid"),
                                    (Phase.POST, "ok")])
        self.assertFalse(mcp.routes)
        self.assertEqual(len(self.ws.schemas), 6)

    async def test_mcp_timeout_and_naming(self):
        class Stalled:
            async def call_tool(self, name, arguments):
                await asyncio.Event().wait()

        async with MCPClient(timeout=0.02) as mcp:
            key = alias("demo", "a.b" * 40)
            self.assertRegex(key, r"^[a-zA-Z0-9_-]{1,64}$")
            self.assertNotEqual(key, alias("demo", "a.b" * 39))
            mcp.routes[key] = (Stalled(), "demo", "test")
            self.ws.mcp = mcp
            result = await self.ws.execute(key, {})
            self.assertIn("TimeoutError", result)
            self.assertEqual(len(list(batches([call("a", "read"), call("b", key),
                                                call("c", "grep")]))), 3)

    async def test_read_only_and_lifecycle(self):
        self.ws.approve = lambda _: self.fail("Approval should not run")
        agent = self.agent([[call("g", "glob", pattern="*"),
                             call("w", "write", path="a", content="abc"),
                             call("e", "edit", path="a", old="a", new="b"),
                             call("s", "shell", command="echo test")], []])
        seen = []
        async def record(event):
            seen.append((event.phase, event.call_id))

        for phase in Phase:
            agent.hooks.register(phase, record)
        agent.hooks.register(Phase.PRE, read_only)
        async with agent.hooks:
            _ = [e async for e in agent.run("check")]
        self.assertEqual(seen, [(Phase.START, ""), (Phase.TURN_START, ""),
                                (Phase.STEP_START, ""), (Phase.PRE, "g"), (Phase.POST, "g"),
                                (Phase.PRE, "w"), (Phase.FAILURE, "w"),
                                (Phase.PRE, "e"), (Phase.FAILURE, "e"),
                                (Phase.PRE, "s"), (Phase.FAILURE, "s"),
                                (Phase.STEP_END, ""), (Phase.STEP_START, ""),
                                (Phase.STOP, ""), (Phase.STEP_END, ""), (Phase.TURN_END, ""), (Phase.END, "")])
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertIn("Blocked", self.requests[-1]["messages"][-1]["content"])

    async def test_stop_continuation_is_bounded(self):
        agent = self.agent([[], []])
        flags = []
        async def check(event):
            flags.append(event.stop_active)
            return "verify results"

        agent.hooks.register(Phase.STOP, check)
        events = [e async for e in agent.run("test")]
        self.assertEqual(flags, [False, True])
        self.assertEqual(events[-1].kind, "error")
        self.assertEqual(self.requests[-1]["messages"][-1]["content"], "[Stop hook] verify results")

    async def test_background_does_not_block_and_drains(self):
        agent = self.agent([[call("g", "glob", pattern="*")], []])
        started, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def observe(event):
            started.set()
            await release.wait()
            completed.set()

        with self.assertRaises(ValueError):
            agent.hooks.register(Phase.PRE, observe, background=True)
        agent.hooks.register(Phase.POST, observe, background=True)
        async with agent.hooks:
            events = [e async for e in agent.run("check")]
            await asyncio.wait_for(started.wait(), 1)
            self.assertEqual(events[-2], ("delta", "ne"))
            self.assertFalse(completed.is_set())
            release.set()
        self.assertTrue(completed.is_set())

    async def test_policy_timeout_blocks_execution(self):
        agent = self.agent([[call("w", "write", path="a", content="abc")], []])
        agent.hooks = Hooks(timeout=0.02)
        async def stalled(event):
            await asyncio.Event().wait()

        agent.hooks.register(Phase.PRE, stalled)
        with self.assertLogs(level="WARNING"):
            _ = [e async for e in agent.run("check")]
        self.assertIn("TimeoutError", self.requests[-1]["messages"][-1]["content"])
        self.assertFalse((self.root / "a").exists())

    async def test_failure_hooks(self):
        agent = self.agent([[call("a", "read", path="absent"),
                             call("b", "shell", command="exit 7"),
                             call("c", "write", path="a", content="abc")], []])
        failed = []
        self.ws.approve = lambda preview: preview.startswith("Shell")
        async def record(event):
            failed.append(event.content)
        agent.hooks.register(Phase.FAILURE, record)
        _ = [e async for e in agent.run("check")]
        self.assertEqual(len(failed), 3)
        self.assertIn("exit=7", failed[1])
        self.assertIn("Denied", failed[2])

    async def test_interrupt_and_resume(self):
        await self.run_control("/stop")

    def test_batch_boundaries(self):
        names = ["read", "glob", "grep", "read", "read", "edit", "write",
                 "read", "shell", "grep", "unknown", "read"]
        calls = [call(str(i), name) for i, name in enumerate(names)]
        groups = [[c["function"]["name"] for c in batch] for batch in batches(calls)]
        self.assertEqual(groups, [["read", "glob", "grep", "read"], ["read"],
                                  ["edit"], ["write"], ["read"], ["shell"],
                                  ["grep"], ["unknown"], ["read"]])

    async def test_parallel_reads_finish_out_of_order_before_edit(self):
        agent = self.agent([[call("a", "read"), call("b", "grep"),
                             call("c", "edit"), call("d", "read")], []])
        started, release = asyncio.Event(), asyncio.Event()
        order = []

        async def execute(name, args, **kwargs):
            if name == "read" and not started.is_set():
                started.set()
                await release.wait()
            if name == "grep":
                await started.wait()
                order.append(name)
                release.set()
                raise OSError("unavailable")
            order.append(name)
            return name

        self.ws.execute = execute
        async with asyncio.timeout(5):
            events = [e async for e in agent.run("demo")]
        self.assertEqual(order, ["grep", "read", "edit", "read"])
        results = self.requests[-1]["messages"][-4:]
        self.assertEqual([m["tool_call_id"] for m in results], list("abcd"))
        self.assertEqual([m["content"] for m in results], ["read", "Error: unavailable", "edit", "read"])
        self.assertEqual([e.value for e in events if e.kind == "result"], [m["content"] for m in results])
        from coforge.trajectory.reader import fragment, validate_selection
        data = fragment(agent, 1)
        validate_selection(data)
        timings = [e["execution"] for e in data["events"] if e["role"] == "tool"]
        self.assertEqual([t["completion"] for t in timings], [2, 1, 3, 4])
        self.assertEqual([t["dispatch"] for t in timings], [1, 2, 3, 4])
        with self.assertRaises(ValueError):
            validate_selection(fragment(agent, 1, "2-3"))

    async def test_controls_during_parallel_reads(self):
        for interrupt in (False, True):
            with self.subTest(interrupt=interrupt):
                agent = self.agent([[call("1", "read"), call("2", "glob"), call("3", "edit")], []])
                ready, release = asyncio.Event(), asyncio.Event()
                async def execute(name, args, **kwargs):
                    if name == "read":
                        ready.set()
                        return "completed"
                    if name == "glob":
                        await release.wait()
                        return "finished batch"
                    self.fail("unexpected edit")

                async def consume():
                    return [event async for event in agent.run("test")]

                self.ws.execute = execute
                async with asyncio.timeout(5):
                    task = asyncio.create_task(consume())
                    await ready.wait()
                    if interrupt:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        agent.pending.append("no edits")
                        release.set()
                        await task
                        self.assertEqual(self.requests[-1]["messages"][-1]["content"], "no edits")
                results = [m["content"] for m in agent.history if m["role"] == "tool"]
                self.assertEqual(len(results), 3)
                self.assertEqual(results[0], "completed")
                self.assertIn("Cancelled" if interrupt else "finished batch", results[1])
                self.assertIn("Cancelled", results[2])

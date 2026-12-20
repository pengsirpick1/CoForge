import asyncio
import json
from pathlib import Path
import tempfile
import unittest

import httpx
from openai import AsyncOpenAI

from coforge.agent import Agent, HookFeedback
from coforge.context.budget import Budget, Breakdown
from coforge.context.compaction import threshold
from coforge.hooks import Phase
from coforge.context.summary import CONTINUE, PROGRESS, SECTIONS
from coforge.tools import Workspace


class SummaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.requests = []
        self.overflows = 0
        self.output = {key: "已核对" for key in SECTIONS}
        self.output["All user messages"] = "forged"
        self.output["Current Work"] = {key: "tests/example.py:32" for key in PROGRESS}

        def respond(request):
            self.requests.append(json.loads(request.content))
            if self.requests[-1]["stream"]:
                if self.overflows:
                    self.overflows -= 1
                    return httpx.Response(400, json={"error": {"code": "context_length_exceeded",
                                                              "message": "too long"}})
                chunk = {"id": "main", "model": "same-model", "created": 1,
                         "object": "chat.completion.chunk", "choices": [
                             {"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      content="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")
            return httpx.Response(200, json={
                "id": "summary", "model": "same-model", "created": 1, "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(self.output)}}],
                "usage": {"prompt_tokens": 3000, "completion_tokens": 900, "total_tokens": 3900}})

        client = AsyncOpenAI(api_key="fake", base_url="https://example.invalid",
                             http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        self.addAsyncCleanup(client.close)
        self.agent = Agent(client, "same-model", Workspace(root, lambda _: False),
                           transcript_dir=root / "logs")

    def seed(self):
        self.first = "  [Stop hook] 请保留\n\n    x = 2  "
        self.agent._append({"role": "user", "content": self.first})
        self.agent._append({"role": "assistant", "content": "old evidence"})
        self.agent._append({"role": "user", "content": HookFeedback("internal")}, "hook")
        self.agent._append({"role": "assistant", "content": "completed"})
        self.agent._append({"role": "user", "content": self.first})
        self.agent._append({"role": "assistant", "content": "working"})

    def test_thresholds(self):
        for window, project, summary in [(1_000_000, 900_000, 967_000), (128_000, 115_200, 95_000)]:
            budget = Budget(window)
            self.assertEqual(threshold(budget, "project"), project)
            self.assertEqual(threshold(budget, "summary"), summary)
            self.assertIsNone(threshold(budget, "manual"))
        with self.assertRaises(ValueError):
            threshold(Budget(32_000), "summary")
        self.assertEqual(threshold(Budget(32_000), "project"), 19_712)

    async def test_auto_project_incremental_and_global_original(self):
        a = self.agent
        a.usage.budget = Budget(50_000, 1500, 500)
        a._append({"role": "user", "content": "start"})
        a._append({"role": "assistant", "content": "earliest" + "x"*134000})
        before = list(a.history)
        events = [e async for e in a.run("next")]
        self.assertEqual([r["stream"] for r in self.requests], [False, True])
        self.assertEqual(events[0].kind, "compacted")
        self.assertEqual(a.history[:3], before)
        self.assertIsNotNone(a.projection)
        self.assertNotIn("earliest", str(a.view()))
        a._append({"role": "assistant", "content": "later" + "y"*133000})
        _ = [e async for e in a.run("last")]
        self.assertEqual(len(self.requests), 4)
        self.assertNotIn("earliest", str(self.requests[2]))
        self.assertIn("later", str(self.requests[2]))
        summaries = [json.loads(m["content"])["handoff"] for m in a.view()[1:3]]
        self.assertEqual([u["text"] for s in summaries for u in s["All user messages"]],
                         ["start", "next"])
        a.usage.budget = Budget(128000)
        await a.compact()
        self.assertIn("earliest", str(self.requests[-1]))
        self.assertIn("later", str(self.requests[-1]))
        self.assertIsNone(a.projection)

    async def test_auto_global_recovery_and_steering(self):
        a = self.agent
        a.strategy = "summary"
        a.usage.budget = Budget(50000)
        a._append({"role": "user", "content": "original"})
        a._append({"role": "assistant", "content": "x"*51000})
        for name, path in [("read", "one.py"), ("read", "two.py"), ("task_status", "t")]:
            call = {"id": path, "function": {"name": name, "arguments": json.dumps({"path": path})}}
            a._append({"role": "assistant", "content": "", "tool_calls": [call]})
            a._result(call, "prior " + path)
            (a.workspace.root / path).write_text("current " + path)
        ctx = a.context
        ctx.loaded["mcp__revoked"] = None
        ready = asyncio.Event()
        async def pre(event):
            if "one.py" in event.arguments:
                a.pending.append("steering")
                ready.set()
                return "denied"
            await asyncio.wait_for(ready.wait(), 1)
        a.hooks.register(Phase.PRE, pre)
        events = [e async for e in a.run("next")]
        self.assertEqual(events[0].kind, "compacted")
        self.assertEqual([r["stream"] for r in self.requests], [False, True])
        self.assertEqual(self.requests[0]["max_tokens"], 20000)
        self.assertIsNot(a.context, ctx)
        self.assertFalse(a.context.loaded)
        self.assertFalse(a.pending)
        self.assertEqual([m["content"] for m in a.history if m["role"] == "user"], ["next", "steering"])
        summary = json.loads(a.history[1]["content"])
        self.assertEqual(summary["recent_files"][0]["current_excerpt"], "current two.py")
        self.assertEqual(summary["recent_files"][1]["status"], "blocked")
        self.assertIn("prior t", str(summary["protected_results"]))
        self.assertNotIn("current one.py", str(self.requests[-1]))
        self.assertEqual(self.requests[-1]["messages"], a.history[:-1])

    async def test_invalid_auto_summary_keeps_usable_view(self):
        a = self.agent
        a.strategy = "summary"
        a.usage.budget = Budget(50000)
        self.seed()
        a._append({"role": "assistant", "content": "x"*51000})
        before = list(a.history)
        del self.output["Current Work"]["resume_at"]
        events = [e async for e in a.run("continue")]
        self.assertEqual(events[0].kind, "warning")
        self.assertEqual(self.requests[-1]["messages"][:-1], before)
        self.assertFalse(a.compacted)

    async def test_cancel_during_restore_keeps_projection_and_cache(self):
        a = self.agent
        self.seed()
        await a.compact("local")
        call = {"id": "read", "function": {"name": "read", "arguments": '{"path":"one.py"}'}}
        a._append({"role": "assistant", "content": "", "tool_calls": [call]})
        a._result(call, "original")
        started = asyncio.Event()
        async def wait_for_cancel(event):
            started.set()
            await asyncio.Event().wait()
        a.hooks.register(Phase.PRE, wait_for_cancel)
        a.harness.stage({"user": dict(version=2, policies={"skill.x":"pending-skill"})}, len(a.history))
        before = a.view()
        cache = a.context
        size = len(a.transcript.offsets)
        task = asyncio.create_task(a.compact())
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(a.view(), before)
        self.assertIs(a.context, cache)
        self.assertNotIn("pending-skill", str(a.view()))
        self.assertIsNotNone(a.harness.waiting)
        self.assertEqual(len(a.transcript.offsets), size)
        a.transcript.verify()

    async def test_manual_mode_and_oversized_input(self):
        a = self.agent
        a.usage.budget = Budget(50000)
        self.seed()
        before = list(a.history)
        events = [e async for e in a.run("x"*160000)]
        self.assertEqual(events[-1].kind, "error")
        self.assertFalse(self.requests)
        self.assertEqual(a.history, before)
        a.strategy = "manual"
        overhead = Breakdown.measure(a.view() + [{"role": "user", "content": ""}],
                                     a._plan().schemas).total
        _ = [e async for e in a.run("x" * (3 * (a.usage.budget.available - overhead)))]
        self.assertEqual([r["stream"] for r in self.requests], [True])

    async def test_provider_overflow_bounded(self):
        a = self.agent
        self.seed()
        a._append({"role": "assistant", "content": "x"*8000})
        self.overflows = 2
        events = [e async for e in a.run("recover")]
        self.assertEqual([r["stream"] for r in self.requests], [True, False, True])
        self.assertEqual(events[-1].kind, "error")
        self.assertEqual(sum(e.kind == "compacted" for e in events), 1)
        self.assertEqual(json.loads(a.history[1]["content"])["handoff"]["All user messages"][-1]["text"],
                         "recover")

    async def test_local_global_and_repeated_compaction(self):
        self.seed()
        a = self.agent
        a.harness.choose("skill.x", a.usage.budget.available, len(a.history))
        a.harness.stage({"user": dict(version=2, policies={"skill.x":"approved-skill"})}, len(a.history))
        before = json.dumps(a.history)
        await a.compact("local")
        self.assertNotIn("approved-skill", str(a.view()))
        self.assertEqual(json.dumps(a.history), before)
        self.assertEqual(a.view()[-2:], a.history[-2:])
        self.assertNotIn("old evidence", json.dumps(a.view()))
        self.assertIn(CONTINUE, a.view()[0]["content"])
        await a.compact()
        self.assertEqual(len(a.history), 2)
        self.assertIn("approved-skill", a.view()[-1]["content"])
        self.assertNotIn("approved-skill", a.history[0]["content"])
        self.assertIn("old evidence", self.requests[1]["messages"][1]["content"])
        self.assertIn("read_transcript", a._plan().visible)
        self.assertIn("old evidence", a.transcript.read(3))
        self.assertIn(CONTINUE, a.history[0]["content"])
        a._append({"role": "user", "content": "继续"})
        a._append({"role": "assistant", "content": "doing"})
        await a.compact()
        handoff = json.loads(a.history[1]["content"])["handoff"]
        self.assertEqual(list(handoff), list(SECTIONS))
        users = handoff["All user messages"]
        self.assertEqual([u["text"] for u in users], [self.first, self.first, "继续"])
        self.assertEqual([u["number"] for u in users], [1, 2, 3])
        self.assertEqual(a.usage.outputs, 2700)
        for req in self.requests:
            self.assertEqual(req["model"], a.model)
            self.assertNotIn("tools", req)
            self.assertEqual(req["max_tokens"], 20000)
        with self.assertRaises(ValueError):
            a.transcript.read(0)

    async def test_invalid_progress_or_corrupt_archive_never_commits(self):
        self.seed()
        before = list(self.agent.history)
        del self.output["Current Work"]["resume_at"]
        failed = [e async for e in self.agent.run("/compact")]
        self.assertEqual(failed[0].kind, "error")
        self.assertEqual(self.agent.view(), before)
        self.agent.transcript.path.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "校验失败"):
            await self.agent.compact()
        self.assertEqual(self.agent.history, before)
        self.assertEqual(len(self.requests), 1)

    async def test_cancel_keeps_history(self):
        self.seed()
        before = list(self.agent.history)
        started = asyncio.Event()
        async def stall(**kwargs):
            started.set()
            await asyncio.Event().wait()
        self.agent.client.chat.completions.create = stall
        task = asyncio.create_task(self.agent.compact())
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.agent.view(), before)
        self.agent.transcript.verify()

    async def test_summaries_still_receive_pruned_evidence(self):
        a = self.agent
        a._append({"role": "user", "content": "start"})
        call = {"id": "g", "function": {"name": "grep", "arguments": "{}"}}
        a._append({"role": "assistant", "content": "", "tool_calls": [call]})
        a._result(call, "evidence" * 1000)
        for i in range(5):
            a._append({"role": "user", "content": str(i)})
            a._append({"role": "assistant", "content": "done"})
        incoming = {"role": "user", "content": "continue"}
        a.pruning = a._prune([incoming])
        a._append(incoming)
        self.assertIn("[Snip:", a.view()[2]["content"])
        for mode in ("local", "global"):
            await a.compact(mode)
            self.assertFalse(a.pruning.snipped)
            self.assertIn("evidence", self.requests[-1]["messages"][1]["content"])
            self.assertIn("evidence", a.transcript.read(4))

    async def test_artifact_survives_both_modes(self):
        a = self.agent
        a._append({"role": "user", "content": "check logs"})
        ref = a.transcript.artifacts.capture(["z"*13000 + "original-tail"])
        key = json.loads(ref)["artifact_id"]
        call = {"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
        a._append({"role": "assistant", "content": "", "tool_calls": [call]})
        a._result(call, ref)
        a._append({"role": "user", "content": "continue"})
        for mode in ("local", "global"):
            await a.compact(mode)
            self.assertIn(key, a.view()[1]["content"])
            self.assertIn("read_result", a._plan().visible)
            self.assertIn("original-tail", a.transcript.artifacts.read(key, 13000))

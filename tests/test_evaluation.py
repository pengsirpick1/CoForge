import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from openai import AsyncOpenAI

from coforge.agent import Agent
from coforge.tools import Workspace
from coforge.evaluation.benchmark import compare, validate, evaluate
from coforge.evaluation.evidence import evidence


class EvaluationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.requests = []
        self.client = AsyncOpenAI(api_key="fake", base_url="https://offline.invalid", max_retries=0,
                                  http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.respond)))
        self.addAsyncCleanup(self.client.close)
        self.agent = Agent(self.client, "mock", Workspace(self.root, lambda _: False),
                           transcript_dir=self.root / "logs")
        self.candidate = self.root / "release.json"
        self.candidate.write_text(json.dumps([dict(version=2, parent=1, source="manual",
                                                   reason="test", policies={"verify": "candidate-rule"})]))
        self.cases = [dict(id=s, origin="manual", split=s, prompt=s+" task", files={"file": "old"},
                           checks=[dict(type="file_equals", path="file", value="expected-secret")])
                      for s in ("development", "regression", "holdout")]

    def respond(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        messages = body["messages"]
        if messages[-1]["content"] == "network-error":
            return httpx.Response(503, json={"error": {"message": "down"}})
        delta = {"content": "finished"}
        if messages[-1]["role"] == "user":
            if messages[-1]["content"] == "missing":
                name, args = "read", {"path": "missing.txt"}
            elif messages[-1]["content"].endswith(" task") and "candidate-rule" in messages[0]["content"]:
                name, args = "edit", {"path": "file", "old": "old", "new": "expected-secret"}
            else:
                name = None
            if name:
                delta = {"tool_calls": [dict(index=0, id="one", type="function",
                                               function=dict(name=name, arguments=json.dumps(args)))]}
        frame = dict(id="demo", created=1, model="mock", object="chat.completion.chunk",
                     choices=[dict(index=0, delta=delta, finish_reason="stop" if "content" in delta else "tool_calls")],
                     usage=dict(prompt_tokens=100, completion_tokens=10, total_tokens=110,
                                prompt_cache_hit_tokens=60))
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")

    async def run_turn(self, prompt):
        return [e async for e in self.agent.run(prompt)]

    async def test_ledger_feedback_batch_and_privacy(self):
        for _ in range(2):
            await self.run_turn("missing")
        log = self.agent.evaluation
        self.assertIn("repeated_tool_failure", log.last["triggers"])
        self.assertEqual(log.last["usage"]["hits"], 120)
        self.assertEqual(log.last["failures"], {"read": 1})
        for _ in range(8):
            await self.run_turn("private wording")
        self.assertIn("batch", log.last["triggers"])
        self.assertEqual(len(log.last["evidence"]), 10)
        await self.run_turn("/eval correction")
        await self.run_turn("/eval draft")
        self.assertEqual(log.count, 10)
        rows = log.path.read_text(encoding="utf-8")
        self.assertNotIn("private wording", rows)
        self.assertNotIn("missing.txt", rows)
        self.assertEqual(json.loads(rows.splitlines()[-1])["triggers"], ["user_correction"])
        draft = json.loads(next(log.path.parent.glob("*.draft.json")).read_text(encoding="utf-8"))
        self.assertEqual(draft["prompt"], "private wording")
        with self.assertRaises(ValueError):
            validate([draft])
        self.assertFalse(evidence([log.path], log.last["evidence"], "project")["coverage_sufficient"])
        self.assertFalse(evidence([log.path], log.last["evidence"], "global")["coverage_sufficient"])
        with self.assertRaises(ValueError):
            evidence([log.path], ["forged"], "user")

    async def test_interrupt_and_io(self):
        stream = self.agent.run("work")
        await anext(stream)
        await stream.aclose()
        self.assertEqual(self.agent.evaluation.last["outcome"], "interrupted")
        with patch.object(self.agent.evaluation, "write", side_effect=OSError):
            events = await self.run_turn("continue")
        self.assertTrue(self.agent.evaluation.warning)
        self.assertEqual(events[-1].kind, "usage")

    async def test_isolated_replay_holdout_and_advisory(self):
        judge = AsyncMock(return_value="relevant")
        report = await compare(self.client, "mock", self.cases, None, self.candidate,
                               judge=judge, scope="project")
        self.assertEqual(report["summary"]["decision"], "review")
        self.assertEqual(report["summary"]["totals"]["candidate"]["passed"], 6)
        self.assertEqual(report["summary"]["totals"]["baseline"]["passed"], 0)
        self.assertEqual(report["reviewer"], "project_publisher")
        self.assertFalse(report["publishable"])
        self.assertEqual(len(report["trials"]), 8)
        self.assertEqual(judge.await_count, 4)
        self.assertNotIn("expected-secret", str(report))
        self.assertFalse((self.root/"file").exists())
        for request in self.requests:
            self.assertNotIn("shell", [s["function"]["name"] for s in request["tools"]])
            if request["messages"][-1]["role"] == "user":
                self.assertNotIn("expected-secret", str(request))
                self.assertEqual(len(request["messages"]), 2)

    async def test_infrastructure_and_validation(self):
        self.cases[0]["prompt"] = "network-error"
        report = await compare(self.client, "mock", self.cases, None, self.candidate)
        self.assertEqual(report["summary"]["reason"], "infrastructure")
        self.assertEqual(len(self.requests), 1)
        with self.assertRaises(ValueError):
            validate(self.cases + [dict(self.cases[0], id="copy")])
        for bad in ("../escape", "C:/bad", ".env", "/absolute"):
            with self.assertRaises(ValueError):
                validate([dict(self.cases[0], files={bad: "test"})])

    def test_regression_and_uncertainty(self):
        runs = [dict(case=c["id"], split=c["split"], arm=arm, passed=True, blocked=0, tools=0, failures=0, repeated=0, elapsed_ms=100,
                     usage=dict(requests=1, reported=1, cache_inputs=0, inputs=100 if arm=="baseline" else 60, outputs=5))
                for c in self.cases for arm in ("baseline", "candidate") for _ in range(2)]
        self.assertEqual(evaluate(runs, 2)["reason"], "token_savings")
        runs[-1]["usage"]["reported"] = 0
        self.assertEqual(evaluate(runs, 2)["decision"], "inconclusive")
        runs[-1]["passed"] = False
        self.assertEqual(evaluate(runs, 2)["decision"], "reject")


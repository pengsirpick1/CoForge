import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import httpx
from openai import AsyncOpenAI

from coforge.agent import Agent
from coforge.tools import Workspace
from coforge.harness import Harness
from coforge.evolution.assessment import assess
from coforge.evolution.hub import shared
from coforge.evolution.store import check
from coforge.team.server import create_app


def patch(scope="user", value="candidate marker"):
    return dict(scope=scope, key="prompt.verify", value=value, cause="missed tests", reason="verify output")


class EvolutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.suite = self.root / "private.json"
        self.suite.write_text(json.dumps([dict(id=s, split=s, prompt=s+" test", files={}, origin="manual",
            checks=[dict(type="answer_contains", value="qualified")])
            for s in ("development", "regression", "holdout")]))
        self.candidate = patch()
        self.meta = []
        self.client = AsyncOpenAI(api_key="fake", base_url="https://mock.invalid",
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.reply)))
        self.addAsyncCleanup(self.client.close)
        work = self.root / "work"
        work.mkdir()
        self.ws = Workspace(work, lambda _: False)
        self.a = self.agent()

    def agent(self):
        return Agent(self.client, "mock", self.ws, transcript_dir=self.root / "sessions",
                     rsi_suite=self.suite)

    def reply(self, request):
        body = json.loads(request.content)
        if not body["stream"]:
            self.meta.append(body)
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": json.dumps({"patch": self.candidate})}}]})
        content = "qualified" if "candidate marker" in body["messages"][0]["content"] else "incomplete"
        frame = dict(id="demo", created=1, model="mock", object="chat.completion.chunk",
                     choices=[dict(index=0, delta=dict(content=content), finish_reason="stop")])
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")

    async def command(self, text, error=False):
        events = [e async for e in self.a.run(text)]
        self.assertEqual(events[-1].kind == "error", error, events)
        return events[-1].value

    async def test_personal_end_to_end(self):
        await self.command("fix tests")
        before = self.a.view()
        key = json.loads(await self.command("/rsi propose"))["id"]
        self.assertNotIn("tools", self.meta[0])
        self.assertEqual(before, self.a.view())
        await self.command("/rsi approve user " + key, True)
        self.assertEqual(json.loads(await self.command("/rsi test " + key))["status"], "review")
        await self.command("/rsi approve user " + key)
        self.assertEqual(self.a.view()[:-1], before)
        self.assertIn("candidate marker", self.a.view()[-1]["content"])
        self.assertIn("candidate marker", self.agent().history[0]["content"])
        await self.command("/rsi approve user " + key, True)
        await self.command("/rsi rollback user 1 1", True)
        await self.command("/rsi rollback user 1 2")
        self.assertEqual(self.a.harness.waiting["user"]["version"], 3)
        self.assertNotIn("candidate marker", self.agent().history[0]["content"])
        self.assertEqual(self.a.evaluation.count, 1)

    async def test_auto_feedback_and_negative_memory(self):
        self.a.evolution.auto = True
        await self.command("password=neverexpose")
        await self.command("/eval correction")
        await self.a.evolution.task
        self.assertNotIn("neverexpose", str(self.meta))
        self.assertIn("correction", str(self.meta))
        key = next(iter(self.a.evolution.personal.read()["items"]))
        await self.command("/rsi reject user " + key + " too broad")
        self.candidate = None
        await self.command("/rsi propose")
        self.assertIn("too broad", str(self.meta[-1]))
        self.assertEqual(self.a.evolution.personal.head()["version"], 1)
        self.assertEqual(len(self.a.evolution.personal.read()["items"]), 1)

    async def test_failed_experiment_and_drafts(self):
        await self.command("request")
        self.candidate = patch(value="no gain")
        key = json.loads(await self.command("/rsi propose"))["id"]
        item = json.loads(await self.command("/rsi test " + key))
        self.assertEqual(item["status"], "inconclusive")
        await self.command("/rsi approve user " + key, True)
        self.candidate = patch("project")
        self.assertEqual(json.loads(await self.command("/rsi propose"))["status"], "local_draft")
        self.assertNotIn("candidate marker", str(self.a.view()))
        self.candidate = dict(patch(), approved=True)
        await self.command("/rsi propose", True)

    def test_runtime_and_layers(self):
        for k, v in [("runtime.shell", 1), ("runtime.parallel_reads", True),
                     ("runtime.memory_tokens", 55000), ("code.patch", "bad")]:
            with self.assertRaises(ValueError):
                check(k, v)
        h = Harness(None, self.root)
        h.stage({k: dict(version=2, policies={"runtime.parallel_reads": v}) for k,v in
                 [("global", 2), ("project", 4), ("user", 6)]}, 1)
        self.assertEqual(h.runtime("parallel_reads", 4, 1, 8), 2)
        self.assertEqual(h.system("core"), "core")

    async def test_server_enforces_scope_independent_review_and_stale_base(self):
        acl = self.root/"acl"
        def profile(name, **options):
            return dict(sha256=hashlib.sha256((name*40).encode()).hexdigest(), **options)
        members = {"alice":profile("alice"), "bob":profile("bob"), "mentor":profile("mentor",mentees=["alice"])}
        groups = {"p":members, "q":{"tom":profile("tom",platform_admin=True)}}
        acl.write_text(json.dumps(groups))
        data = self.root/"hub"
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(data, acl)),base_url="http://hub")
        self.addAsyncCleanup(client.aclose)
        async def post(user, op, status=200, scope="project", **body):
            project = "q" if user=="tom" else "p"
            result = await client.post(f"/v1/{project}/{user}/rsi", json=dict(scope=scope,op=op,**body),
                                       headers={"Authorization":"Bearer "+user*40})
            self.assertEqual(result.status_code, status, result.text)
            return result.json()
        for scope in ("project", "global"):
            item = await post("alice","submit",scope=scope,base=1,patch=patch(scope),status_fake="review")
            key = item["id"]
            await post("alice","approve",403,scope,id=key)
            await post("mentor","approve",403,scope,id=key)
            members["mentor"]["publisher"]=True
            acl.write_text(json.dumps(groups))
            reviewer = "mentor" if scope=="project" else "tom"
            await post(reviewer,"approve",400,scope,id=key)
            journal = shared(data,scope,"p")
            await assess(self.client,"mock",journal,key,self.suite)
            await post(reviewer,"approve",400,scope,id=key)
            await post("bob","endorse",scope=scope,id=key)
            if scope=="global":
                await post(reviewer,"approve",400,scope,id=key)
                await post("tom","endorse",scope=scope,id=key)
            await post(reviewer,"approve",scope=scope,id=key)
            await post("alice","submit",400,scope,base=1,patch=patch(scope))
            self.assertEqual((await post("bob","heads"))[scope]["version"],2)
            await post("bob","rollback",403,scope,id="1",base=2)
            await post(reviewer,"rollback",scope=scope,id="1",base=2)
            self.assertEqual(journal.head(),dict(version=3,policies={}))


    async def test_auto_nonblocking_and_scope_cache_boundary(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch as mock_patch

        gate = asyncio.Event()
        started = asyncio.Event()

        async def wait_for_model(_):
            started.set()
            await gate.wait()
            return {"status": "no_change"}

        self.a.evolution.auto = True
        with mock_patch("coforge.evolution.runtime.propose", side_effect=wait_for_model) as meta:
            await self.command("start")
            await self.command("/eval fail")
            await asyncio.wait_for(started.wait(), 1)
            await self.command("continue coding")
            self.assertEqual(self.a.evaluation.count, 2)
            self.assertEqual(meta.await_count, 1)
            gate.set()
            await self.a.evolution.task
        head = {"global":dict(version=1, policies={}),
                "project":dict(version=2, policies={"skill.test":"released marker"})}
        self.a.team = SimpleNamespace(post=AsyncMock(return_value=head),
                                       config=SimpleNamespace(project="p", endpoint="https://hub/v1/p/x"))
        before = self.a.view()
        await self.a.evolution.sync()
        self.assertEqual(before, self.a.view())
        await self.command("another turn")
        self.assertEqual(self.a.view()[:len(before)], before)
        self.assertIn("released marker", str(self.a.view()))
        self.assertIn("released marker", self.agent().history[0]["content"])
        head["project"]["version"] = 1
        with self.assertRaises(ValueError):
            await self.a.evolution.sync()

    async def test_submission_excludes_private_evidence(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        await self.command("sensitive details from my task")
        self.candidate = patch("project")
        draft = json.loads(await self.command("/rsi propose"))
        self.a.team = SimpleNamespace(post=AsyncMock(return_value={"id":"remote"}))
        await self.command("/rsi submit " + draft["id"])
        arguments = self.a.team.post.await_args.args[1]
        self.assertNotIn("evidence", arguments)
        self.assertNotIn("sensitive details", str(arguments))
        await self.command("/rsi submit " + draft["id"], True)
        self.assertEqual(self.a.team.post.await_count, 1)


    def test_reference_never_becomes_system_instruction(self):
        h = self.a.harness
        h.stage({"user": dict(version=2, policies={"memory.api": "test reference"})}, 2)
        self.assertNotIn("test reference", h.system("core", rebuild=True))
        self.assertEqual(h.deltas[-1][1]["role"], "assistant")
        self.assertIn("memory_reference_only", h.deltas[-1][1]["content"])
        h.consolidate()
        self.assertIn("test reference", h.references()[0]["content"])
        self.assertFalse(h.deltas)

    async def test_explicit_auto_test_cannot_publish(self):
        self.a.evolution.auto = True
        self.a.evolution.auto_test = True
        await self.command("fix")
        await self.command("/eval fail")
        await self.a.evolution.task
        state = self.a.evolution.personal.read()
        self.assertEqual(next(iter(state["items"].values()))["status"], "review")
        self.assertEqual(len(state["versions"]), 1)
        self.assertEqual(self.a.evaluation.count, 1)

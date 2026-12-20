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
    return dict(scope=scope, key="skill.verify", cause="missed tests", reason="verify output",
                uncertainty="limited tasks", value=dict(title=value, when=["fix"], steps=["run tests"],
                                                       verification=["pass"], limitations=["local"]))


def annotation(candidate):
    if candidate is None:
        return {"kind": "none"}
    return dict(kind="skill", records=[3], basis=[2], observed="missed", expected="verify",
                uncertainty=candidate["uncertainty"], patch={k:v for k,v in candidate.items() if k != "uncertainty"})


class EvolutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.suite = self.root / "private.json"
        self.suite.write_text(json.dumps([dict(id=s, split=s, prompt=s+" fix test", files={}, origin="manual",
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
                "role": "assistant", "content": json.dumps(annotation(self.candidate))}}]})
        content = "qualified" if "candidate marker" in str(body["messages"][1:]) else "incomplete"
        frame = dict(id="demo", created=1, model="mock", object="chat.completion.chunk",
                     choices=[dict(index=0, delta=dict(content=content), finish_reason="stop")])
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content="data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n")

    async def command(self, text, error=False):
        events = [e async for e in self.a.run(text)]
        self.assertEqual(events[-1].kind == "error", error, events)
        return events[-1].value

    async def annotate(self):
        await self.command("/trace select 1")
        await self.command("/trace preview")
        draft = json.loads(await self.command("/trace analyze"))
        await self.command("/trace confirm " + draft["id"])

    async def test_personal_end_to_end(self):
        await self.command("fix tests")
        before = self.a.view()
        await self.command("/eval correction")
        await self.annotate()
        status = json.loads(await self.command("/learning"))
        self.assertEqual(status["trace_state"], "skill_confirmed")
        self.assertEqual(len(status["review"]), 1)
        key = json.loads(await self.command("/rsi propose"))["id"]
        self.assertFalse(json.loads(await self.command("/learning"))["review"])
        self.assertNotIn("tools", self.meta[0])
        self.assertEqual(before, self.a.view())
        await self.command("/rsi approve user " + key, True)
        self.assertEqual(json.loads(await self.command("/rsi test " + key))["status"], "review")
        await self.command("/rsi approve user " + key)
        self.assertEqual(self.a.view(), before)
        fresh = self.agent()
        self.assertEqual(fresh.history[0], before[0])
        self.assertNotIn("candidate marker", str(fresh.view()))
        _ = [e async for e in fresh.run("fix tests")]
        self.assertIn("candidate marker", str(fresh.view()[1:]))
        await self.command("/rsi approve user " + key, True)
        await self.command("/rsi rollback user 1 1", True)
        await self.command("/rsi rollback user 1 2")
        self.assertEqual(self.a.harness.waiting["user"]["version"], 3)
        self.assertNotIn("candidate marker", str(self.agent().view()))
        self.assertEqual(self.a.evaluation.count, 1)

    async def test_auto_feedback_and_negative_memory(self):
        await self.command("password=neverexpose")
        await self.command("/eval correction")
        self.assertFalse(self.meta)
        await self.command("/trace select 1", True)
        self.assertNotIn("neverexpose", await self.command("/trace show 1"))
        await self.command("/rsi propose", True)
        self.assertFalse(self.meta)

    async def test_failed_experiment_and_drafts(self):
        await self.command("request")
        self.candidate = patch(value="no gain")
        await self.annotate()
        key = json.loads(await self.command("/rsi propose"))["id"]
        item = json.loads(await self.command("/rsi test " + key))
        self.assertEqual(item["status"], "inconclusive")
        await self.command("/rsi approve user " + key, True)
        self.candidate = patch("project")
        await self.annotate()
        self.assertEqual(json.loads(await self.command("/rsi propose"))["status"], "local_draft")
        self.assertNotIn("candidate marker", str(self.a.view()))
        self.candidate = dict(patch(), approved=True)
        await self.command("/trace select 1")
        await self.command("/trace preview")
        await self.command("/trace analyze", True)

    def test_runtime_and_layers(self):
        for k, v in [("runtime.shell", 1), ("runtime.parallel_reads", True),
                     ("runtime.memory_tokens", 55000), ("code.patch", "bad")]:
            with self.assertRaises(ValueError):
                check(k, v)
        h = Harness(None, self.root)
        h.stage({k: dict(version=2, policies={"runtime.parallel_reads": v}) for k,v in
                 [("global", 2), ("project", 4), ("user", 6)]}, 1)
        self.assertEqual(h.runtime("parallel_reads", 4, 1, 8), 4)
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
            item = await post("alice","submit",scope=scope,base=1,patch=patch(scope),draft="abc",status_fake="review")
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
        from unittest.mock import AsyncMock

        await self.command("start")
        self.assertIn("/trace", await self.command("/eval fail"))
        await self.command("continue coding")
        self.assertEqual(self.a.evaluation.count, 2)
        self.assertFalse(self.meta)
        head = {"global":dict(version=1, policies={}),
                "project":dict(version=2, policies={"skill.test":"released marker"})}
        self.a.team = SimpleNamespace(post=AsyncMock(return_value=head),
                                       config=SimpleNamespace(project="p", endpoint="https://hub/v1/p/x"))
        before = self.a.view()
        await self.a.evolution.sync()
        self.assertEqual(before, self.a.view())
        await self.command("another turn")
        self.assertEqual(self.a.view()[:len(before)], before)
        self.assertNotIn("released marker", str(self.a.view()))
        fresh = self.agent()
        _ = [e async for e in fresh.run("test")]
        self.assertIn("released marker", str(fresh.view()))
        head["project"]["version"] = 1
        with self.assertRaises(ValueError):
            await self.a.evolution.sync()

    async def test_submission_excludes_private_evidence(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        await self.command("sensitive details from my task")
        self.candidate = patch("project")
        await self.annotate()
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
        self.assertFalse(h.deltas)
        h.consolidate()
        self.assertFalse(h.references())
        self.assertIn("已停用", h.report())

    async def test_explicit_auto_test_cannot_publish(self):
        self.a.evolution.auto_test = True
        await self.command("fix")
        await self.command("/eval fail")
        self.assertFalse(self.meta)
        await self.annotate()
        await self.command("/rsi propose")
        state = self.a.evolution.personal.read()
        self.assertEqual(next(iter(state["items"].values()))["status"], "review")
        self.assertEqual(len(state["versions"]), 1)
        self.assertEqual(self.a.evaluation.count, 1)
    async def test_manual_memory_confirmation_conflict_and_private_reference(self):
        await self.command("we use pytest")
        await self.command("/trace select 1")
        await self.command("/trace preview")
        memory = dict(kind="memory", records=[2], basis=[2], observed="pytest", expected="pytest",
                      uncertainty="local", patch=dict(scope="project", key="tests", text="pytest", reason="confirmed"))
        cmd = "/trace manual " + json.dumps(memory)
        draft = json.loads(await self.command(cmd))
        self.assertFalse(self.a.memory.dream.proposals)
        pending = json.loads(await self.command("/trace confirm " + draft["id"]))
        key = next(iter(pending))
        self.a.memory.store.commit("project", "tests", 0, "unittest", "updated")
        await self.command("/accept " + key, True)
        await self.command("/reject " + key)
        await self.command("/trace preview")
        draft = json.loads(await self.command(cmd))
        pending = json.loads(await self.command("/trace confirm " + draft["id"]))
        await self.command("/accept " + next(iter(pending)))
        row = self.a.memory.store.history("project", "tests")[-1]
        self.assertEqual(row["evidence"], [draft["id"]])
        self.assertEqual(row["text"], "pytest")
        self.assertFalse(self.meta)

    async def test_review_invalid_refs_preview_and_no_candidate(self):
        await self.command("fix")
        await self.command("unselected")
        await self.command("/trace select 1")
        await self.command("/trace analyze", True)
        self.assertFalse(self.meta)
        await self.command("/trace preview")
        for bad in [dict(basis=[]), dict(basis=[3]), dict(records=[4]), dict(confirmed=True),
                    dict(records=[True]), dict(expected="password=secret123")]:
            await self.command("/trace manual " + json.dumps(dict(annotation(patch()), **bad)), True)
        self.candidate = None
        await self.command("/trace analyze")
        self.assertNotIn("unselected", str(self.meta))
        self.assertNotIn("holdout", str(self.meta))
        await self.command("/rsi propose", True)
        self.candidate = patch()
        draft = json.loads(await self.command("/trace analyze"))
        await self.command("/trace edit " + draft["id"] + " missed | check | limited")
        await self.command("/trace confirm " + draft["id"])
        with self.a.transcript.path.open("a") as f:
            f.write("changed")
        await self.command("/rsi propose", True)

    async def test_legacy_rollback_and_new_patch_restrictions(self):
        from coforge.team.server import save
        journal = self.a.evolution.personal
        legacy = {"memory.x":"ref", "prompt.x":"old", "runtime.parallel_reads":2, "skill.verify":"legacy"}
        versions = [dict(version=1, policies={}), dict(version=2, policies=legacy), dict(version=3, policies={})]
        item = dict(status="review", base=3, patch=dict(patch(), key="prompt.x"), evidence=[1])
        save(journal.path, dict(versions=versions, items={"old":item}))
        await self.command("/rsi approve user old", True)
        for key in ("prompt.x", "runtime.parallel_reads", "memory.x"):
            with self.assertRaises(ValueError):
                journal.propose(dict(patch(), key=key), 3, "u", [1])
        journal.decide("rollback", "2", "u", expected=3)
        self.assertEqual(journal.read()["versions"][:3], versions)
        self.assertEqual(journal.head()["policies"], {"skill.verify":"legacy"})
        await self.command("fix tests")
        await self.command("/trace select 1 skill.verify")
        self.assertIn("legacy", await self.command("/trace preview"))
        draft = json.loads(await self.command("/trace analyze"))
        self.assertEqual(draft["old"], "legacy")
        await self.command("/trace confirm " + draft["id"])
        proposal = json.loads(await self.command("/rsi propose"))
        self.assertEqual(proposal["base"], 4)
        self.assertEqual(proposal["evidence"][0]["annotation"], draft["id"])

    async def test_saved_evidence_rechecked_before_evaluation(self):
        await self.command("fix tests")
        await self.annotate()
        item = json.loads(await self.command("/rsi propose"))
        await self.command("unrelated later turn")
        self.a.evolution.trace.verify_saved(item)
        path = self.a.transcript.path
        path.write_bytes(path.read_bytes().replace(b"fix tests", b"new input"))
        await self.command("/rsi test " + item["id"], True)
        self.assertFalse(self.a.evolution.personal.read()["items"][item["id"]]["evaluations"])

    async def test_holdout_isolation_and_attempt_limit(self):
        from coforge.evaluation.benchmark import validate
        cases = json.loads(self.suite.read_text())
        cases[-1]["origin"] = "trace"
        with self.assertRaises(ValueError):
            validate(cases)
        self.candidate = patch(value="no gain")
        await self.command("fix tests")
        await self.annotate()
        key = json.loads(await self.command("/rsi propose"))["id"]
        await self.command("/rsi test " + key)
        await self.command("/rsi test " + key, True)
        self.assertEqual(len(self.a.evolution.personal.read()["items"][key]["attempts"]), 1)

    async def test_trigger_and_role_separation(self):
        for i in range(10):
            events = [event async for event in self.a.run("task")]
            self.assertEqual(any("/trace show" in event.value for event in events), i == 9)
        self.assertFalse(self.meta)
        await self.annotate()
        body = self.meta[0]
        self.assertNotIn("tools", body)
        self.assertIn("Meta Agent", body["messages"][0]["content"])
        self.assertNotIn("Meta Agent", self.a.history[0]["content"])
        self.assertEqual(len(body["messages"]), 2)
        self.assertEqual(self.a.evaluation.count, 10)

    def test_same_procedure_and_budget_boundary(self):
        from coforge.evolution.store import updated, layer_size, SKILL_LIMIT, LayerFull
        existing = updated({}, patch())
        renamed = dict(patch(value="different title"), key="skill.alias")
        with self.assertRaisesRegex(ValueError, "相同流程"):
            updated(existing, renamed)
        renamed["value"]["when"] = ["release"]
        self.assertEqual(len(updated(existing, renamed)), 2)
        policies = {f"skill.fill{i}": "x"*930 for i in range(6)}
        policies["skill.tail"] = "x"
        room = SKILL_LIMIT - layer_size(updated(policies, patch()))
        self.assertGreater(room, 0)
        policies["skill.tail"] += "x"*room
        self.assertEqual(layer_size(updated(policies, patch())), SKILL_LIMIT)
        policies["skill.tail"] += "x"
        with self.assertRaises(LayerFull):
            updated(policies, patch())

    async def test_merge_needs_full_layer_new_preview_and_same_target(self):
        from coforge.team.server import save
        journal = self.a.evolution.personal
        policies = {f"skill.fill{i}": "x"*950 for i in range(6)}
        policies["skill.existing"] = "run tests " + "y"*135
        save(journal.path, dict(versions=[dict(version=1, policies=policies)], items={}))
        await self.command("fix tests")
        await self.command("/trace select 1")
        await self.command("/trace merge skill.existing", True)
        await self.command("/trace preview")
        notice = await self.command("/trace analyze")
        self.assertIn("skill.existing", notice)
        self.assertNotIn("skill.existing", str(self.meta[0]))
        self.assertFalse(journal.read()["items"])
        await self.command("/trace merge skill.existing")
        await self.command("/trace analyze", True)
        self.assertEqual(len(self.meta), 1)
        preview = await self.command("/trace preview")
        self.assertIn("run tests", preview)
        self.assertNotIn("skill.fill", preview)
        for bad in (patch(), dict(patch(), key="skill.existing", value=None),
                    dict(patch("project"), key="skill.existing")):
            await self.command("/trace manual " + json.dumps(annotation(bad)), True)
        self.candidate = dict(patch(), key="skill.existing")
        draft = json.loads(await self.command("/trace analyze"))
        self.assertEqual(draft["old"], policies["skill.existing"])
        await self.command("/trace confirm " + draft["id"])
        item = json.loads(await self.command("/rsi propose"))
        self.assertEqual(item["status"], "proposed")
        self.assertEqual(journal.head()["policies"], policies)

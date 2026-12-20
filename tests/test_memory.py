import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from coforge.agent import Agent
from coforge.context.summary import SECTIONS, PROGRESS
from coforge.session import Session
from coforge.tools import Workspace


class MemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.create = AsyncMock()
        self.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self.create)))
        self.agent = self.new()
        self.store = self.agent.memory.store

    def new(self, actor="alice", repo="a", read_only=False):
        project = self.root / repo
        project.mkdir(exist_ok=True)
        return Agent(self.client, "main", Workspace(project, lambda _: False, read_only=read_only),
                     actor=actor, transcript_dir=self.root / "logs")

    def reply(self, data):
        msg = SimpleNamespace(content=json.dumps(data))
        self.create.return_value = SimpleNamespace(usage=None, choices=[
            SimpleNamespace(finish_reason="stop", message=msg)])

    async def command(self, prompt, *, agent=None, error=False):
        events = [e async for e in (agent or self.agent).run(prompt)]
        self.assertEqual(events[-1].kind, "error" if error else "context", events)
        return events[-1].value

    async def test_scope_and_actor_isolation(self):
        for scope in ("session", "user", "project"):
            await self.command(f"/remember {scope} language 0 用户指定 | {scope} value")
        def scopes(a):
            return {r["scope"] for r in a.memory.store.entries()}
        self.assertEqual(scopes(self.agent), {"session", "user", "project"})
        self.assertEqual(scopes(self.new()), {"user", "project"})
        self.assertEqual(scopes(self.new("bob")), {"project"})
        self.assertEqual(scopes(self.new(repo="b")), {"user"})
        self.assertFalse(scopes(self.new("bob", "b")))
        self.assertFalse(list(self.agent.workspace.root.iterdir()))
        self.assertEqual(len(self.agent.history), 1)
        self.assertEqual(self.create.await_count, 0)

    async def test_provenance_rollback_and_tombstone(self):
        await self.command("/remember project test 0 initial | unittest")
        other = self.new("bob")
        await self.command("/remember project test 1 migration | pytest", agent=other)
        await self.command("/forget project test 2 obsolete")
        self.assertFalse(self.store.entries())
        await self.command("/remember project test 0 stale | duplicate", error=True)
        await self.command("/rollback project test 3 1 restore")
        rows = json.loads(await self.command("/memory history project test"))
        self.assertEqual([r["version"] for r in rows], [1, 2, 3, 4])
        self.assertEqual([r["text"] for r in rows], ["unittest", "pytest", None, "unittest"])
        self.assertEqual(rows[1]["actor"], "bob")
        self.assertEqual(rows[1]["creator"], "alice")
        self.assertEqual(rows[-1]["source"], "rollback")
        self.assertEqual(rows[-1]["evidence"], [1])
        self.assertEqual(rows[-1]["created_at"], rows[0]["created_at"])
        self.assertGreaterEqual(rows[-1]["updated_at"], rows[0]["created_at"])
        row = self.store.commit("project", "test", 4, "python -m unittest", "evaluation",
                                source="rsi", evidence=["eval-42"])
        self.assertEqual(row["source"], "rsi")

    def test_concurrent_commit_has_one_winner(self):
        def write(i):
            try:
                return self.store.commit("project", "ci", 0, str(i), "reason")
            except ValueError:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool:
            winners = [r for r in pool.map(write, range(12)) if r]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.store.history("project", "ci"), winners)

    def seed(self):
        self.agent._append({"role": "user", "content": "偏好中文"})
        self.agent._append({"role": "assistant", "content": "ok"})
        self.agent._append({"role": "user", "content": "api_key=xxxxxx"})
        change = dict(scope="user", key="language", text="中文", base=0,
                      reason="明确偏好", evidence=[2])
        self.reply({"changes": [change]})
        return change

    async def test_dream_review_and_incremental(self):
        self.seed()
        await self.command("/dream")
        request = self.create.await_args.kwargs
        self.assertEqual(request["model"], "main")
        self.assertNotIn("tools", request)
        self.assertNotIn("xxxxxx", str(request))
        self.assertFalse(self.store.entries())
        proposal = next(iter(self.agent.memory.dream.proposals))
        self.assertEqual(json.loads(await self.command("/memory pending"))[proposal]["user_evidence"],
                         {"2": "偏好中文"})
        await self.command("/accept " + proposal)
        row = self.store.entries()[0]
        self.assertEqual((row["source"], row["evidence"], row["model"]), ("dreaming", [2], "main"))
        self.assertEqual(row["session"], self.agent.transcript.path.parent.name)
        await self.command("/dream")
        self.assertEqual(self.create.await_count, 1)
        self.agent._append({"role": "user", "content": "改用英文"})
        self.reply({"changes": [dict(scope="user", key="language", text="英文", base=1,
                                     reason="偏好变更", evidence=[5])]})
        await self.command("/dream")
        proposal = next(iter(self.agent.memory.dream.proposals))
        self.store.commit("user", "language", 1, "中文优先", "修改")
        await self.command("/accept " + proposal, error=True)
        await self.command("/reject " + proposal)
        self.assertEqual(self.store.entries()[0]["text"], "中文优先")

    async def test_reject_invalid_evidence_secrets_and_readonly(self):
        change = self.seed()
        self.reply({"changes": [dict(change, evidence=[3])]})
        await self.command("/dream", error=True)
        self.assertEqual(self.agent.memory.dream.through, 0)
        await self.command("/remember user x 0 temp | password=xxxxxx", error=True)
        await self.command("/remember project ../oops 0 test | abc", error=True)
        other = self.new(read_only=True)
        await self.command("/remember user x 0 temp | abc", agent=other, error=True)
        await self.command("/dream", agent=other, error=True)
        self.assertFalse(self.store.entries())

    async def test_inject_once_across_compaction(self):
        await self.command("/remember user language 0 preference | 中文优先")
        self.assertIn("memory_read", self.agent._plan().visible)
        self.assertIn("中文优先", self.agent.memory.read("user", "language"))
        self.agent._append({"role": "user", "content": "first"})
        self.agent._append({"role": "assistant", "content": "done"})
        self.agent._append({"role": "user", "content": "next"})
        summary = dict.fromkeys(SECTIONS, "valid")
        summary["Current Work"] = dict.fromkeys(PROGRESS, "progress")
        self.reply(summary)
        for mode in ("local", "global"):
            await self.agent.compact(mode)
            self.assertEqual(str(self.agent.view()).count("中文优先"), 1)
            self.assertNotIn("中文优先", str(self.agent.history))
            self.assertNotIn("中文优先", str(self.create.await_args.kwargs))
        await self.command("/forget user language 1 obsolete")
        self.assertNotIn("中文优先", str(self.agent.view()))

    async def test_idle_dream_cancelled_by_user(self):
        self.seed()
        started = asyncio.Event()
        async def wait(**kwargs):
            started.set()
            await asyncio.Event().wait()
        self.create.side_effect = wait
        session = Session(self.agent)
        self.agent.learning.completed = 6
        with patch("coforge.session.IDLE_SECONDS", 0.01):
            service = asyncio.create_task(session.serve())
            try:
                session.commands.put_nowait("/memory")
                await asyncio.wait_for(started.wait(), 3)
                session.commands.put_nowait("/learning")
                while True:
                    message = await asyncio.wait_for(session.events.get(), 2)
                    if message.kind == "context" and "completed_since_dream" in message.value:
                        break
                self.assertEqual(json.loads(message.value)["running"], "dream")
                self.assertTrue(session.dreaming)
                session.commands.put_nowait("/context")
                while True:
                    event = await asyncio.wait_for(session.events.get(), 2)
                    if event.kind == "interrupted":
                        break
                self.assertFalse(session.dreaming)
                self.assertFalse(self.agent.memory.dream.proposals)
                self.assertEqual(self.agent.memory.dream.through, 0)
            finally:
                session.commands.put_nowait("/exit")
                await service

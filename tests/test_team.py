import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import httpx

from coforge.agent import Agent
from coforge.hooks import HookEvent, Phase
from coforge.team.client import Team, TeamConfig, snapshot
from coforge.team.admin import manage
from coforge.team.server import create_app
from coforge.tools import Workspace


class TeamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.acl = self.root / "acl.json"
        self.members = {name: {"sha256": hashlib.sha256((name * 40).encode()).hexdigest()}
                        for name in ("alice", "bob", "mentor")}
        self.members["mentor"]["mentees"] = ["alice"]
        self.save()
        self.now = 100
        self.app = create_app(self.root / "server", self.acl, clock=lambda: self.now)
        self.alice, self.bob, self.mentor = [self.client(name) for name in self.members]

    def save(self):
        self.acl.write_text(json.dumps({"demo": self.members}))

    def client(self, name, device="local", token=None, project="demo"):
        path = self.root / device / name
        path.mkdir(exist_ok=True, parents=True)
        ws = Workspace(path, lambda _: True)
        cfg = TeamConfig(dict(user=name, project=project, workspace=str(path),
                              token=token or name * 40, url="http://localhost"), path,
                         home=self.root / device / "data")
        agent = Agent(None, "mock", ws, **cfg.agent_options())
        messages = []
        client = Team(cfg, agent, messages.append, transport=httpx.ASGITransport(app=self.app))
        self.addAsyncCleanup(client.http.aclose)
        client.alert_log = messages
        agent.team = client
        return client

    async def denied(self, awaitable):
        with self.assertRaises(httpx.HTTPStatusError) as err:
            await awaitable
        self.assertEqual(err.exception.response.status_code, 403)

    async def test_auth_review_redaction_and_revocation(self):
        a = self.alice
        a.agent._append({"role": "user", "content": "fix router"})
        a.agent._append({"role": "assistant", "content": "", "tool_calls": [
            {"id": "call", "function": {"name": "edit", "arguments": json.dumps(
                {"path": "lib/router.py", "old": "abc", "new": "xyz"})}}]})
        a.agent._append({"role": "tool", "tool_call_id": "call", "content": "raw private output"})
        a.agent._append({"role": "user", "content": "password=hiddenvalue"})
        a.replica.store.commit("session", "notes", 0, "personal", "session")
        await a.sync()
        await a.sync()
        self.assertIn(a.session, await self.mentor.command("/team sessions alice"))
        cmd = "/team show alice " + a.session
        view = await self.mentor.command(cmd)
        self.assertIn("fix router", view)
        self.assertIn("xyz", view)
        self.assertNotIn("personal", view)
        self.assertNotIn("hiddenvalue", view)
        self.assertNotIn("raw private", view)
        self.assertIn("personal", await a.command(cmd))
        self.assertEqual(json.loads(view)["total"], 5)
        await self.denied(self.bob.command(cmd))
        await self.denied(self.mentor.command("/team sessions bob"))
        await self.denied(self.client("alice", token="bob"*40).presence())
        await self.denied(self.client("alice", project="other").presence())
        self.members["mentor"]["mentees"] = []
        self.save()
        await self.denied(self.mentor.command(cmd))

    async def test_admin_enrollment_and_removal(self):
        workspace = self.alice.agent.workspace.root
        target = self.root / "intern.json"
        manage(self.acl, "demo", "add", "intern", workspace=workspace, output=target)
        profile = json.loads(target.read_text(encoding="utf-8"))
        self.assertNotIn(profile["token"], self.acl.read_text())
        intern = self.client("intern", token=profile["token"])
        await intern.sync()
        cmd = "/team sessions intern"
        await self.denied(self.mentor.command(cmd))
        manage(self.acl, "demo", "grant", "mentor", mentee="intern")
        self.assertIn(intern.session, await self.mentor.command(cmd))
        manage(self.acl, "demo", "revoke", "mentor", mentee="intern")
        await self.denied(self.mentor.command(cmd))
        manage(self.acl, "demo", "remove", "intern")
        await self.denied(intern.presence())
        with self.assertRaises(ValueError):
            TeamConfig(profile, self.bob.agent.workspace.root)

    async def test_same_user_two_sessions_and_multiple_archive_batches(self):
        a = self.alice
        second = self.client("alice")
        for n in range(45):
            a.agent._append({"role": "user", "content": str(n)})
        for t in (a, second):
            await t.agent.hooks.emit(HookEvent(Phase.POST, tool="write", arguments='{"path":"x.py"}'))
            await t.presence()
        self.assertIn("同文件", second.alert_log[0])
        for _ in range(3):
            await a.sync()
        view = json.loads(await second.command("/team show alice " + a.session + " 40"))
        self.assertEqual(view["total"], 46)
        self.assertEqual(view["records"][-1]["text"], "44")

    async def test_notification_hook_expiry_and_no_lock(self):
        a, b = self.alice, self.bob
        for t in (a, b):
            await t.agent.hooks.emit(HookEvent(Phase.FAILURE, tool="write", arguments='{"path":"failed"}'))
            await t.agent.hooks.emit(HookEvent(Phase.POST, tool="edit", arguments='{"path":"skip"}',
                                              content="Unchanged"))
            await t.agent.hooks.emit(HookEvent(Phase.POST, tool="edit", arguments='{"path":"src/a.py"}',
                                              content="Edited src/a.py"))
            self.assertEqual(list(t.changed), ["src/a.py"])
            await t.presence()
        await a.presence()
        await a.presence()
        self.assertEqual(len(a.alert_log), 1)
        self.assertIn("同文件", b.alert_log[0])
        await b.agent.hooks.emit(HookEvent(Phase.POST, tool="write", arguments='{"path":"src/b.py"}'))
        await b.presence()
        await a.presence()
        self.assertIn("同目录", a.alert_log[-1])
        self.assertNotIn("content", str(a.activity))
        self.now += 301
        await a.presence()
        self.assertEqual(a.activity, [])

    async def test_private_user_and_shared_project(self):
        a, b = self.alice, self.bob
        a.replica.store.commit("user", "lang", 0, "private", "preference")
        a.replica.store.commit("project", "ci", 0, "pytest", "baseline")
        await a.sync()
        await b.sync()
        rows = b.replica.store.entries()
        self.assertEqual([r["text"] for r in rows], ["pytest"])
        self.assertEqual(rows[0]["actor"], "alice")
        other = self.client("alice", device="two")
        await other.sync()
        self.assertEqual(len(other.replica.store.entries()), 2)
        b.replica.store.commit("project", "ci", 1, None, "obsolete")
        await b.sync()
        await a.sync()
        self.assertEqual([r["text"] for r in a.replica.store.entries()], ["private"])

    async def test_offline_fork_and_explicit_merge(self):
        a, b = self.alice, self.bob
        a.replica.store.commit("project", "ci", 0, "test", "base")
        await a.sync()
        await b.sync()
        a.replica.store.commit("project", "ci", 1, "unittest", "alice changes")
        b.replica.store.commit("project", "ci", 1, "pytest", "bob changes")
        await a.sync()
        await b.sync()
        self.assertIn("unittest", await b.command("/team conflicts"))
        self.assertEqual(b.replica.store.entries()[0]["text"], "pytest")
        await b.command("/team resolve project ci local")
        await b.sync()
        await a.sync()
        self.assertFalse(a.replica.conflicts)
        self.assertEqual(a.replica.store.entries()[0]["text"], "pytest")
        self.assertEqual(a.replica.store.entries()[0]["source"], "merge")
        self.assertEqual(len(a.replica.store.history("project", "ci")), 3)

    async def test_simultaneous_memory_writes_and_restart(self):
        for t in (self.alice, self.bob):
            t.replica.store.commit("project", "test", 0, t.config.user, "offline")
        await asyncio.gather(self.alice.sync(), self.bob.sync())
        await asyncio.gather(self.alice.sync(), self.bob.sync())
        loser, = [t for t in (self.alice, self.bob) if t.replica.conflicts]
        restarted = self.client(loser.config.user)
        await restarted.sync()
        self.assertTrue(restarted.replica.conflicts)
        await restarted.command("/team resolve project test remote")
        await restarted.sync()
        self.assertFalse(restarted.replica.conflicts)

    async def test_offline_coding_and_archive_retry(self):
        a = self.alice
        a.agent._append({"role": "user", "content": "offline turn"})
        sid = a.session
        async def offline(*args):
            raise httpx.ConnectError("offline")
        a.post = offline
        async with a:
            events = [e async for e in a.agent.run("/remember project ci 0 initial | unittest")]
            self.assertEqual(events[-1].kind, "context")
            await asyncio.sleep(0)
        restarted = self.client("alice")
        await restarted.sync()
        self.assertIn("offline turn", await self.mentor.command("/team show alice " + sid))
        await self.bob.sync()
        self.assertEqual(self.bob.replica.store.entries()[0]["text"], "unittest")

    def test_git_fallback(self):
        root = self.alice.agent.workspace.root
        def git(*args):
            subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)
        git("init")
        path = root / "app.py"
        path.write_text("initial")
        git("add", "app.py")
        git("-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-m", "init")
        self.assertFalse(snapshot(root))
        path.write_text("edited")
        (root / "new.py").write_text("new")
        (root / ".env").write_text("skipped")
        self.assertEqual(set(snapshot(root)), {"app.py", "new.py"})

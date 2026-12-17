import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from coforge.context.artifacts import ArtifactStore, LIMIT
from coforge.tools import ToolFailure, Workspace


class ArtifactTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        work = self.root / "project"
        work.mkdir()
        self.ws = Workspace(work, lambda _: True)
        self.store = ArtifactStore(self.root)

    def test_threshold_integrity_and_unicode_offsets(self):
        self.assertEqual(self.store.capture(["a" * LIMIT]), "a" * LIMIT)
        self.assertFalse(self.store.entries)
        text = "甲🙂\r\n" * 40000 + "tail"
        raw = self.store.capture([text[:21], text[21:]])
        self.assertNotIn("tail", raw)
        ref = json.loads(raw)
        key = ref["artifact_id"]
        self.assertEqual(ref["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(ref["size_bytes"], len(text.encode()))
        self.assertEqual(ref["total_lines"], 40001)
        for offset in (0, 65533, len(text)-4):
            self.assertEqual(self.store.read(key, offset, 20).split("\n", 1)[1], text[offset:offset+20])
        for args in [(key, -1), (key, len(text)), (key, 0, 8001), ("../secret",)]:
            with self.assertRaises(ValueError):
                self.store.read(*args)
        with self.assertRaises(ValueError):
            ArtifactStore(self.ws.root).read(key)
        self.store.entries[key].path.write_text("corrupt")
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.store.read(key)

    def test_failed_spill_releases_quota(self):
        self.store.quota = LIMIT + 1
        with self.assertRaisesRegex(ValueError, "quota"):
            self.store.capture(["a" * (LIMIT+1), "b"])
        self.assertEqual(self.store.used, 0)
        self.assertFalse(self.store.entries)
        self.assertFalse(list(self.store.directory.iterdir()))

    async def test_parallel_read_grep_glob(self):
        lines = [f"hit {i} " + "x"*550 for i in range(250)] + ["hit final"]
        (self.ws.root / "notes.txt").write_text("\n".join(lines), encoding="utf-8")
        for i in range(110):
            (self.ws.root / f"{i}.md").touch()
        read, grep, glob = await asyncio.gather(*(
            self.ws.execute(name, args, store=self.store) for name, args in [
                ("read", {"path": "notes.txt"}), ("grep", {"text": "hit"}),
                ("glob", {"pattern": "*.md"})]))
        self.assertEqual(len(glob.splitlines()), 110)
        self.assertEqual(len(self.store.entries), 2)
        for result in (read, grep):
            ref = json.loads(result)
            self.assertEqual(ref["total_lines"], 251)
            self.assertIn("hit final", self.store.read(ref["artifact_id"], ref["total_chars"] - 15))
            self.assertIn("x"*550, self.store.read(ref["artifact_id"]))
        self.assertEqual(self.ws.read("notes.txt", start=251, limit=1), "251: hit final")

    async def test_failed_shell_keeps_late_error(self):
        cmd = ("Write-Output ('x' * 70000); Write-Output 'last-error'; exit 7"
               if os.name == "nt" else "printf '%070000d\\nlast-error\\n' 0; exit 7")
        result = await self.ws.execute("shell", {"command": cmd}, store=self.store)
        self.assertIsInstance(result, ToolFailure)
        ref = json.loads(result)
        self.assertEqual((ref["status"], ref["exit_code"]), ("failure", 7))
        self.assertNotIn("last-error", result)
        self.assertIn("last-error", self.store.read(ref["artifact_id"], 69990))

    async def test_large_mcp_failure(self):
        server = AsyncMock()
        server.routes = {"mcp__test__check": object()}
        server.call.return_value = ToolFailure("failure" * 3000)
        self.ws.mcp = server
        result = await self.ws.execute("mcp__test__check", {}, store=self.store)
        self.assertIsInstance(result, ToolFailure)
        ref = json.loads(result)
        self.assertEqual(ref["status"], "failure")
        self.assertEqual(ref["total_chars"], 21000)

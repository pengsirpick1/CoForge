import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import httpx

from coforge.mcp_client import GIT_PYTHON, MCPClient
from coforge.__main__ import network_error
from coforge.tools import Workspace


class GitMCPTests(unittest.IsolatedAsyncioTestCase):
    def test_nested_transport_errors(self):
        failure = ExceptionGroup("transport", [httpx.ConnectError("sensitive details")])
        message = network_error(ExceptionGroup("session", [failure]))
        self.assertIn("ConnectError", message)
        self.assertNotIn("sensitive details", message)
        with self.assertRaises(ExceptionGroup):
            network_error(ExceptionGroup("mixed", [failure, RuntimeError()]))

    @unittest.skipUnless(GIT_PYTHON.is_file(), "Optional Git MCP environment missing")
    async def test_git_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / "coforge_sample.txt").write_text("example")
            async with MCPClient() as client:
                await client.connect_git(root)
                key = "mcp__git__git_status"
                workspace = Workspace(root, lambda _: True, mcp=client)
                result = await workspace.execute(key, {"repo_path": "wrong"})
                self.assertIn("coforge_sample.txt", result)
                self.assertIn("mcp__git__git_log", client.routes)

    async def test_github_requires_token(self):
        async with MCPClient() as client:
            with self.assertRaisesRegex(ValueError, "GITHUB_TOKEN"):
                await client.connect_github(None)

    async def test_github_streamable_http(self):
        for write in (False, True):
            requests = []
            def respond(request):
                requests.append(request)
                if request.method != "POST":
                    return httpx.Response(405)
                msg = json.loads(request.content)
                if "id" not in msg:
                    return httpx.Response(202)
                results = {
                    "initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                   "serverInfo": {"name": "github", "version": "test"}},
                    "tools/list": {"tools": [{"name": "list_issues", "inputSchema": {"type": "object"}}]},
                    "tools/call": {"content": [{"type": "text", "text": "issue list"}]},
                }
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"],
                                                 "result": results[msg["method"]]})

            async with MCPClient(timeout=5) as client:
                await client.connect_github("fake-token", write=write, transport=httpx.MockTransport(respond))
                workspace = Workspace(Path.cwd(), lambda _: True, mcp=client)
                result = await workspace.execute("mcp__github__list_issues", {})
                self.assertEqual(result, "issue list")
            for request in requests:
                self.assertEqual(str(request.url), "https://api.githubcopilot.com/mcp/")
                self.assertEqual(request.headers["authorization"], "Bearer fake-token")
                self.assertEqual(request.headers.get("x-mcp-readonly"), None if write else "true")

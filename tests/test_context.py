import json
import unittest

from coforge.context.manager import ContextManager
from coforge.context.tool_selection import ToolIndex
from coforge.tools import SCHEMAS


def schema(name):
    return {"type": "function", "function": {
        "name": name, "description": "Show information. Details only after discovery.",
        "parameters": {"type": "object", "properties": {"hidden_parameter": {"type": "string"}}},
    }}


class ContextTests(unittest.TestCase):
    def test_exact_prefix_bm25_and_aliases(self):
        index = ToolIndex([
            ("mcp__git__git_status", "Working tree status"),
            ("mcp__github__list_issues", "List repository issues"),
            ("mcp__github__list_pull_requests", "List pull requests"),
        ])
        status, issues, prs = index.entries
        self.assertEqual(index.search(status), [status])
        self.assertEqual(index.search(f"select:{prs},{issues},{prs}"), [prs, issues])
        self.assertNotIn("corpus", index.__dict__)
        self.assertEqual(index.search("mcp__git"), [status])
        self.assertEqual(index.search("git status"), [status])
        self.assertEqual(index.search("github status"), [])
        self.assertEqual(index.search("github PR"), [prs])
        self.assertEqual(index.search("查看拉取请求")[0], prs)
        self.assertEqual(index.search("github 问题")[0], issues)
        self.assertEqual(index.search("missingword"), [])
        with self.assertRaises(ValueError):
            index.search("test", 11)

    def test_threshold_privacy_and_revocation(self):
        ctx = ContextManager(20)
        tools = SCHEMAS + [schema(f"mcp__git__tool{i}") for i in range(14)]
        self.assertCountEqual(ctx.build(tools).schemas, tools)
        target = "mcp__github__list_issues"
        more = tools + [schema(target)]
        first = ctx.build(more)
        self.assertEqual(len(first.schemas), 8)
        self.assertIn("tool_search", first.visible)
        self.assertNotIn(target, first.visible)
        payload = json.dumps(first.schemas)
        self.assertIn(target, payload)
        self.assertNotIn("hidden_parameter", payload)
        self.assertNotIn("Details only", payload)
        result = ctx.search("select:" + target)
        second = ctx.build(more)
        self.assertIn(target, second.visible)
        self.assertNotIn(target, first.visible)
        self.assertIn("hidden_parameter", result)
        self.assertEqual(first.schemas, second.schemas)
        self.assertNotIn(target, ContextManager(20).build(more).visible)
        ctx.build(SCHEMAS)
        self.assertNotIn(target, ctx.build(more).visible)

    def test_additive_and_disabled_search(self):
        ctx = ContextManager(0)
        self.assertEqual(ctx.build(SCHEMAS).schemas, SCHEMAS)
        names = [f"mcp__server__tool{i}" for i in range(12)]
        tools = SCHEMAS + [schema(n) for n in names]
        ctx.build(tools)
        for name in names:
            ctx.search(name)
        self.assertEqual(ctx.build(tools).visible.intersection(names), set(names))

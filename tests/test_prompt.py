import unittest

from coforge.prompt import (PromptAssembler, PromptSection, core_sections, memory_context,
                            project_instructions, skill_context, tool_context)


class PromptAssemblyTests(unittest.TestCase):
    def test_core_sections_have_expected_contract_and_sources(self):
        sections = core_sections()
        names = [name for name, _ in sections]
        self.assertEqual(names, ["identity", "task.workflow", "tool.usage", "verification",
                                 "risk.handling", "failure.recovery"])
        self.assertEqual(len({name for name, _ in sections}), len(sections))
        for name, content in sections:
            self.assertTrue(content.strip(), name)
            if name != "identity":
                self.assertIn("#", content)

    def test_agent_core_sections_are_traceable_and_static(self):
        from coforge.agent import Agent
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import httpx
        from openai import AsyncOpenAI
        from coforge.tools import Workspace

        with TemporaryDirectory() as folder:
            root = Path(folder) / "work"
            root.mkdir()
            client = AsyncOpenAI(api_key="fake", base_url="https://api.deepseek.com",
                                 http_client=httpx.AsyncClient(transport=httpx.MockTransport(
                                     lambda request: httpx.Response(200, json={"choices": []}))))
            try:
                agent = Agent(client, "deepseek-flash", Workspace(root, lambda _: True),
                              transcript_dir=Path(folder) / "logs")
                names = [item["name"] for item in agent.prompt_snapshot.provenance]
                self.assertEqual(names[:6], ["identity", "task.workflow", "tool.usage", "verification",
                                             "risk.handling", "failure.recovery"])
                self.assertTrue(all(item["cacheable"] for item in agent.prompt_snapshot.provenance[:6]))
                sources = [item["source"] for item in agent.prompt_snapshot.provenance[:6]]
                self.assertEqual(sources[1], "coforge.prompt.sections.task.workflow")
                self.assertEqual(agent.prompt_snapshot.cache_boundary, 7)
            finally:
                import asyncio
                asyncio.run(client.close())

    def test_static_prefix_and_dynamic_boundary(self):
        assembler = PromptAssembler(separator="\n")
        first = assembler.assemble([
            PromptSection("identity", "Identity", "core", "1"),
            PromptSection("policy", "Policy", "project", "2"),
            PromptSection("runtime", "Runtime A", "session", "1", cacheable=False),
        ])
        second = assembler.assemble([
            PromptSection("identity", "Identity", "core", "1"),
            PromptSection("policy", "Policy", "project", "2"),
            PromptSection("runtime", "Runtime B", "session", "2", cacheable=False),
        ])
        self.assertEqual(first.text, "Identity\nPolicy\nRuntime A")
        self.assertEqual(second.text, "Identity\nPolicy\nRuntime B")
        self.assertEqual(second.cache_boundary, 2)
        self.assertEqual(first.cache_key, second.cache_key)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertNotEqual(first.dynamic_fingerprint, second.dynamic_fingerprint)

    def test_section_scope_and_injection_are_traced(self):
        snapshot = PromptAssembler().assemble([
            PromptSection("project", project_instructions("Use pytest"), "harness", "3",
                          scope="project", injection="system"),
            PromptSection("memory", memory_context(["a"], 4), "memory", "revision:4",
                          cacheable=False, scope="user/project", injection="conversation"),
            PromptSection("skills", skill_context({"skill.test": "x"}, 2), "skills", "epoch:2",
                          cacheable=False, scope="global", injection="conversation"),
            PromptSection("tools", tool_context(["read"], False), "tools", "schemas:1:False",
                          cacheable=False, scope="session", injection="tools"),
        ])
        rows = {row["name"]: row for row in snapshot.provenance}
        self.assertEqual(rows["project"]["scope"], "project")
        self.assertEqual(rows["memory"]["injection"], "conversation")
        self.assertEqual(rows["skills"]["version"], "epoch:2")
        self.assertEqual(rows["tools"]["injection"], "tools")
        self.assertEqual(snapshot.cache_boundary, 1)

    def test_provenance_is_metadata_only(self):
        snapshot = PromptAssembler().assemble([
            PromptSection("core", "secret-free", "coforge.agent", "1"),
            PromptSection("runtime", "session", "session:abc", "7", cacheable=False),
        ])
        self.assertEqual(snapshot.provenance[0]["source"], "coforge.agent")
        self.assertEqual(snapshot.provenance[1]["version"], "7")
        self.assertNotIn("secret-free", str(snapshot.provenance))
        report = snapshot.report()
        self.assertEqual(report["cache_boundary"], 1)
        self.assertEqual(report["cache_key"], snapshot.cache_key)

    def test_rejects_invalid_order_and_duplicate_names(self):
        assembler = PromptAssembler()
        with self.assertRaises(ValueError):
            assembler.assemble([
                PromptSection("dynamic", "x", "session", cacheable=False),
                PromptSection("late", "y", "core", cacheable=True),
            ])
        with self.assertRaises(ValueError):
            assembler.assemble([
                PromptSection("same", "x", "a"),
                PromptSection("same", "y", "b"),
            ])

    def test_static_version_changes_cache_key(self):
        assembler = PromptAssembler()
        one = assembler.assemble([PromptSection("core", "same", "source", "1")])
        two = assembler.assemble([PromptSection("core", "same", "source", "2")])
        self.assertNotEqual(one.cache_key, two.cache_key)
        self.assertFalse(two.cache_hit)

    def test_dynamic_section_is_present_after_static_prefix(self):
        snapshot = PromptAssembler().assemble([
            PromptSection("core", "Core", "core"),
            PromptSection("environment", "Workspace", "workspace", cacheable=False),
        ])
        self.assertEqual(snapshot.cache_boundary, 1)
        self.assertEqual(snapshot.static_text, "Core")
        self.assertEqual(snapshot.dynamic_text, "Workspace")

"""Offline MCP-level checks: tool registry and schemas over real stdio."""

import asyncio
import os
import sys
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mcpcompat import input_schema

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ToolRegistryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        async def collect():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "renef_mcp"],
                cwd=HERE,
                env=dict(os.environ),
            )
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as session:
                    await asyncio.wait_for(session.initialize(), timeout=30)
                    return {t.name: t for t in (await session.list_tools()).tools}

        cls.tools = asyncio.run(collect())

    def test_tool_count(self):
        self.assertEqual(len(self.tools), 49)

    def test_dead_hook_type_absent(self):
        self.assertNotIn("hook_type", input_schema(self.tools["renef_attach"])["properties"])
        self.assertNotIn("hook_type", input_schema(self.tools["renef_spawn"])["properties"])

    def test_key_parameters_present(self):
        self.assertIn("module", input_schema(self.tools["renef_mem_scan"])["properties"])
        self.assertIn("caller", input_schema(self.tools["renef_hook_native"])["properties"])
        self.assertIn("source", input_schema(self.tools["renef_server_deploy"])["properties"])
        info = input_schema(self.tools["renef_java_method_info"])["properties"]
        self.assertTrue({"class_name", "method", "signature"} <= set(info))

    def test_timeouts_exposed(self):
        for name in ("renef_exec", "renef_load_script", "renef_mem_scan"):
            with self.subTest(tool=name):
                self.assertIn("timeout", input_schema(self.tools[name])["properties"])

    def test_all_tools_have_descriptions(self):
        for name, tool in self.tools.items():
            with self.subTest(tool=name):
                self.assertTrue((tool.description or "").strip())


if __name__ == "__main__":
    unittest.main()

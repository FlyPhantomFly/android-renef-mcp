import os
import re
import unittest
from pathlib import Path

from renef_mcp import scripts, server, techniques


class ScriptLibraryTests(unittest.TestCase):
    def test_all_bundled_scripts_present(self):
        names = scripts.list_scripts()
        self.assertEqual(len(names), 26)
        self.assertIn("flutter_ssl", names)
        self.assertIn("root_bypass", names)
        self.assertIn("java_hook_engine_test", names)

    def test_get_script_content(self):
        src = scripts.get_script_content("flutter_ssl")
        self.assertIn("libflutter.so", src)
        self.assertIn("hook(", src)

    def test_bad_name_raises(self):
        for bad in ("missing", "../server", "libc.so"):
            with self.subTest(bad=bad), self.assertRaises(FileNotFoundError):
                scripts.get_script_content(bad)


class TechniqueDocsTests(unittest.TestCase):
    def test_categories(self):
        cats = techniques.list_categories()
        self.assertIn("ssl_pinning", cats)
        self.assertEqual(len(cats["ssl_pinning"]), 6)

    def test_assembled_guide(self):
        guide = techniques.get_technique("ssl_pinning", "flutter")
        self.assertGreater(len(guide), 5000)
        self.assertIn("Flutter", guide)

    def test_alias(self):
        self.assertEqual(techniques.get_technique("ssl_pinning", "rn"),
                         techniques.get_technique("ssl_pinning", "react_native"))

    def test_guides_say_examples_are_frida(self):
        # F13: agents must not paste Frida JavaScript into renef_exec
        for platform in techniques.list_categories()["ssl_pinning"]:
            with self.subTest(platform=platform):
                guide = techniques.get_technique("ssl_pinning", platform)
                self.assertTrue(guide.startswith(techniques.RENEF_NOTE))
                self.assertNotIn("Frida / Renef", guide)

    def test_bad_platform_raises(self):
        with self.assertRaises(ValueError):
            techniques.get_technique("ssl_pinning", "bogus")


class LuaApiDocTests(unittest.TestCase):
    """F11: the API reference ships with the package and matches the agent."""

    def test_resource_served_without_renef_checkout(self):
        text = server.resource_lua_api()
        for name in ("NativeFunction", "Interceptor.replace", "Memory.alloc",
                     "Java.methodInfo", "Process.enumerateRanges"):
            with self.subTest(name=name):
                self.assertIn(name, text)
        self.assertNotIn("do not use NativeFunction", text.lower())

    def test_covers_every_registered_function(self):
        home = Path(os.environ.get("RENEF_HOME", Path.home() / "github" / "renef"))
        src = home / "src" / "agent"
        if not (src / "lua" / "engine.c").is_file():
            self.skipTest("no Renef source checkout (set RENEF_HOME)")
        doc = server.resource_lua_api()
        names = set()
        for path in list((src / "lua").glob("*.c")) + [src / "hook" / "java.c"]:
            code = path.read_text(errors="replace")
            names.update(re.findall(r'lua_setglobal\(L, "(\w+)"\)', code))
            names.update(re.findall(r'\{"(\w+)",\s*l(?:ua)?_\w+\}', code))
            for fn, field in re.findall(r'lua_pushcfunction\(L, (\w+)\);\s*lua_setfield\(L, -2, "(\w+)"\)', code):
                names.add(field)
        names -= {"__gc", "__index", "__tostring", "new_index"}
        missing = sorted(n for n in names if not re.search(rf"\b{re.escape(n)}\b", doc))
        self.assertEqual(missing, [], "add these to renef_mcp/docs/lua-api.md")


if __name__ == "__main__":
    unittest.main()

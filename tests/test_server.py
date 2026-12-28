import os
import re
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from renef_mcp import server
from renef_mcp.client import RenefError


class FakeMember:
    def __init__(self, name, sym=False, hard=False, dev=False):
        self.name = name
        self._sym, self._hard, self._dev = sym, hard, dev

    def issym(self):
        return self._sym

    def islnk(self):
        return self._hard

    def isdev(self):
        return self._dev


class FakeTar:
    def __init__(self, members):
        self.members = members
        self.extracted = None

    def getmembers(self):
        return self.members

    def extractall(self, dest, **kwargs):
        if "filter" in kwargs:
            raise TypeError("unexpected keyword argument 'filter'")
        self.extracted = dest


class HelperTests(unittest.TestCase):
    def test_to_int_rejects_negative(self):
        for bad in ("-1", "-0x10"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                server._to_int(bad, "addr")

    def test_to_int_accepts_dec_and_hex(self):
        self.assertEqual(server._to_int("0x10", "addr"), 16)
        self.assertEqual(server._to_int("10", "addr"), 10)

    def test_parse_md5sums_binary_mode(self):
        text = ("abc123  /data/local/tmp/renef_server\n"
                "def456 */data/local/tmp/libagent.so\n")
        parsed = server._parse_md5sums(text)
        self.assertEqual(parsed["/data/local/tmp/renef_server"], "abc123")
        self.assertEqual(parsed["/data/local/tmp/libagent.so"], "def456")

    def test_extract_archive_legacy_accepts_safe_members(self):
        with tempfile.TemporaryDirectory() as d:
            tar = FakeTar([FakeMember("renef_server")])
            server._extract_archive_legacy(tar, Path(d))
            self.assertEqual(tar.extracted, Path(d))

    def test_extract_archive_legacy_rejects_traversal_and_links(self):
        with tempfile.TemporaryDirectory() as d:
            for member in (FakeMember("../../etc/passwd"),
                           FakeMember("link", sym=True),
                           FakeMember("device", dev=True)):
                with self.subTest(member=member.name), self.assertRaises(RenefError):
                    server._extract_archive_legacy(FakeTar([member]), Path(d))

    def test_package_version_matches_pyproject(self):
        root = Path(__file__).resolve().parent.parent
        text = (root / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'^version = "([^"]+)"', text, re.M)
        self.assertTrue(m, "pyproject.toml has no version line")
        self.assertEqual(server._package_version(), m.group(1))


class ResolveBinDirTests(unittest.TestCase):
    def test_download_mode_ignores_env_override(self):
        with mock.patch.dict(os.environ, {"RENEF_BIN_DIR": "/some/local/bin"}), \
             mock.patch.object(server, "_download_binaries", return_value=Path("/cache/v1")):
            path, how = server._resolve_bin_dir("download")
        self.assertEqual(path, Path("/cache/v1"))
        self.assertEqual(how, "downloaded pinned CI build")

    def test_build_mode_honours_env(self):
        with mock.patch.dict(os.environ, {"RENEF_BIN_DIR": "/some/local/bin"}):
            path, how = server._resolve_bin_dir("build")
        self.assertEqual(path, Path("/some/local/bin"))
        self.assertEqual(how, "RENEF_BIN_DIR")


class ToolValidationTests(unittest.TestCase):
    def setUp(self):
        self.active = mock.patch.object(server.MANAGER, "is_active", return_value=True)
        self.active.start()

    def tearDown(self):
        self.active.stop()

    def test_mem_scan_rejects_wildcard_without_module(self):
        with self.assertRaises(ValueError) as ctx:
            server.renef_mem_scan("CA FE ?? BE")
        self.assertIn("module", str(ctx.exception))

    def test_mem_scan_accepts_compact_hex(self):
        with mock.patch.object(server.MANAGER, "with_target", return_value="Found 1 match(es):"):
            out = server.renef_mem_scan("7F454C46")
        self.assertIn("match", out)

    def test_mem_write_rejects_embedded_zero_x(self):
        with self.assertRaises(ValueError):
            server.renef_mem_write("0x1000", "dead0xbeef")

    def test_mem_patch_rejects_odd_hex(self):
        with self.assertRaises(ValueError):
            server.renef_mem_patch("0x1000", "abc")

    def test_hook_generate_resolves_symbol_to_offset(self):
        class FakeClient:
            def __init__(self):
                self.seen = None

            def module_exports(self, lib):
                return [{"offset": 0xA9024, "name": "fopen"}]

            def hookgen(self, lib, selector):
                self.seen = (lib, selector)
                return "template"

        fake = FakeClient()
        with mock.patch.object(server.MANAGER, "with_target", side_effect=lambda fn: fn(fake)):
            out = server.renef_hook_generate("libc.so", "fopen")
        self.assertEqual(out, "template")
        self.assertEqual(fake.seen, ("libc.so", "0xa9024"))

    def test_hook_generate_passes_offset_through(self):
        class FakeClient:
            def __init__(self):
                self.seen = None

            def hookgen(self, lib, selector):
                self.seen = (lib, selector)
                return "template"

        fake = FakeClient()
        with mock.patch.object(server.MANAGER, "with_target", side_effect=lambda fn: fn(fake)):
            out = server.renef_hook_generate("libc.so", "0x1234")
        self.assertEqual(out, "template")
        self.assertEqual(fake.seen, ("libc.so", "0x1234"))

    def test_java_method_info_quotes_arguments(self):
        with mock.patch.object(server, "_run_lua", return_value="method: 0x1") as run:
            out = server.renef_java_method_info(
                "java/lang/String", 'tri"m', "()Ljava/lang/String;")
        self.assertIn("method: 0x1", out)
        lua = run.call_args.args[0]
        self.assertIn(
            'Java.methodInfo("java/lang/String", "tri\\"m", "()Ljava/lang/String;")',
            lua)


class ExtensionToolTests(unittest.TestCase):
    """Tools added for the E4-E11 extensions: Lua generation and validation."""

    def setUp(self):
        self.active = mock.patch.object(server.MANAGER, "is_active", return_value=True)
        self.active.start()

    def tearDown(self):
        self.active.stop()

    def _lua(self, call):
        with mock.patch.object(server, "_run_lua", return_value="OK") as run, \
             mock.patch.object(server.MANAGER, "with_target",
                               side_effect=lambda fn: fn(object())):
            call()
        return run.call_args.args[0] if run.call_args else ""

    def test_find_export_quotes_and_passes_pattern(self):
        lua = self._lua(lambda: server.renef_find_export("libc.so", "pthread_*"))
        self.assertIn('Module.findExportByName("libc.so", "pthread_*")', lua)

    def test_disassemble_caps_count_and_uses_absolute_addr(self):
        lua = self._lua(lambda: server.renef_disassemble("0x1000", 99999))
        self.assertIn("Module.disassemble(0x1000, 256)", lua)

    def test_memory_map_filters_by_path(self):
        maps = "0x1-0x2 4K r-xp /system/lib/libc.so\n0x3-0x4 8K rw-p /data/app/x.so"
        with mock.patch.object(server, "_run_lua", return_value=maps):
            out = server.renef_memory_map(filter="libc")
        self.assertIn("libc.so", out)
        self.assertNotIn("x.so", out)

    def test_replace_requires_body(self):
        with self.assertRaises(ValueError):
            server.renef_replace("libc.so", "0x10", "")

    def test_replace_builds_interceptor_call(self):
        lua = self._lua(lambda: server.renef_replace("libtarget.so", "0x2a", "return 1"))
        self.assertIn("Interceptor.replace(\"libtarget.so\", 0x2a, function(args) return 1", lua)

    def test_revert_builds_interceptor_call(self):
        lua = self._lua(lambda: server.renef_revert("libtarget.so", "0x2a"))
        self.assertIn("Interceptor.revert(\"libtarget.so\", 0x2a)", lua)

    def test_hook_native_async_rejects_on_leave(self):
        with self.assertRaises(ValueError):
            server.renef_hook_native("libc.so", "0x1", on_enter="print(1)",
                                     on_leave="return retval", async_hook=True)

    def test_hook_native_async_sets_flag(self):
        with mock.patch.object(server, "_run_lua", return_value="OK") as run:
            server.renef_hook_native("libc.so", "0x1", on_enter="print(1)", async_hook=True)
        self.assertIn("async = true", run.call_args.args[0])

    def test_trace_syscalls_rejects_both_names_and_category(self):
        with self.assertRaises(ValueError):
            server.renef_trace_syscalls(names="openat", category="file")

    def test_trace_syscalls_validates_names(self):
        with self.assertRaises(ValueError):
            server.renef_trace_syscalls(names="open;rm -rf")

    def test_trace_syscalls_installs_watches_and_stops(self):
        class FakeClient:
            def __init__(self):
                self.rpc_calls = []
                self.sent_events = 0

            def rpc(self, expr, timeout=30.0):
                self.rpc_calls.append(expr)
                return '{"__rpc_call":true,"ok":true,"value":2}'

            def events(self, wait_ms=0):
                self.sent_events += 1
                return "[tid:1] openat(...)" if self.sent_events == 1 else ""

        fake = FakeClient()
        with mock.patch.object(server.MANAGER, "with_target",
                               side_effect=lambda fn: fn(fake)):
            out = server.renef_trace_syscalls(names="openat, connect", seconds=0.5)
        self.assertIn('Syscall.trace("openat", "connect")', fake.rpc_calls[0])
        self.assertEqual(fake.rpc_calls[-1], "Syscall.stop()")
        self.assertIn("openat", out)
        self.assertIn("2 syscalls armed", out)

    def test_trace_syscalls_says_when_it_could_not_stop(self):
        for reply in ('{"ok":false,"error":"x"}', server.RenefError("rpc returned nothing")):
            fake = mock.Mock()
            fake.rpc.side_effect = ['{"ok":true,"value":1}', reply]
            fake.events.return_value = ""
            with mock.patch.object(server.MANAGER, "with_target",
                                   side_effect=lambda fn: fn(fake)):
                out = server.renef_trace_syscalls(names="openat", seconds=0.5)
            self.assertIn("could not be stopped", out)

    def test_java_classes_filters_in_agent(self):
        with mock.patch.object(server, "_run_lua",
                               return_value="okhttp3.OkHttpClient\n__COUNT__ 1 1") as run:
            out = server.renef_java_classes(filter="okhttp", limit=50)
        self.assertIn("okhttp3.OkHttpClient", out)
        self.assertIn('"okhttp"', run.call_args.args[0])

    def test_memdump_range_formats_hexdump(self):
        reply = "SEG OK start=0x0 len=4 hex=deadbeef\nMEMDUMP_END"
        with mock.patch.object(server.MANAGER, "call", return_value=reply):
            out = server.renef_memdump(1234, start="0x7000", size=4)
        self.assertIn("de ad be ef", out)
        self.assertIn("0x0000000000007000", out)

    def test_memdump_without_start_lists_maps(self):
        captured = {}

        def fake_call(fn):
            client = mock.Mock()
            client.memdump.return_value = "MEMDUMP_MAPS\n7000-8000 lib\nMEMDUMP_END"
            result = fn(client)
            captured["spec"] = client.memdump.call_args.args
            return result

        with mock.patch.object(server.MANAGER, "call", side_effect=fake_call):
            out = server.renef_memdump(1234)
        self.assertIn("7000-8000", out)
        self.assertEqual(captured["spec"], (1234, "--maps"))

    def test_memdump_rejects_oversize(self):
        with self.assertRaises(ValueError):
            server.renef_memdump(1234, start="0x1000", size=99_999_999)

    def test_rpc_passes_expression_through(self):
        with mock.patch.object(server.MANAGER, "with_target", return_value='{"ok":true}'):
            out = server.renef_rpc("1+1")
        self.assertIn('"ok":true', out)


class ToolAnnotationTests(unittest.TestCase):
    def test_read_only_and_destructive_hints(self):
        tools = server.mcp._tool_manager.list_tools()
        by_name = {t.name: t for t in tools}

        def ann(name, attr):
            a = by_name[name].annotations
            # mcp 1.x: readOnlyHint; mcp 2.x pydantic alias read_only_hint
            d = a.model_dump(by_alias=True) if a else {}
            return d.get(attr)

        self.assertTrue(ann("renef_status", "readOnlyHint"))
        self.assertTrue(ann("renef_disassemble", "readOnlyHint"))
        self.assertTrue(ann("renef_hook_native", "destructiveHint"))
        self.assertTrue(ann("renef_replace", "destructiveHint"))
        self.assertTrue(ann("renef_server_stop", "destructiveHint"))
        # exec has arbitrary side effects: neither hint.
        self.assertFalse(ann("renef_exec", "readOnlyHint"))


class StatusTests(unittest.TestCase):
    def test_status_ping_uses_raw_socket_without_connection(self):
        with mock.patch.object(server.adb, "device_serials", return_value=("serial",)), \
             mock.patch.object(server.adb, "ensure_forward", return_value="ok"), \
             mock.patch.object(server.adb, "ping_server", return_value=True) as raw_ping, \
             mock.patch.object(server.MANAGER, "connected", return_value=False), \
             mock.patch.object(server.MANAGER, "is_active", return_value=False):
            out = server._status_text()
        self.assertIn("pong (reachable)", out)
        raw_ping.assert_called_once()

    def test_status_pings_over_held_connection(self):
        # The server takes one client: a second socket would never be answered.
        with mock.patch.object(server.adb, "device_serials", return_value=("serial",)), \
             mock.patch.object(server.adb, "ensure_forward", return_value="ok"), \
             mock.patch.object(server.adb, "ping_server",
                               side_effect=AssertionError("second connection")), \
             mock.patch.object(server.MANAGER, "connected", return_value=True), \
             mock.patch.object(server.MANAGER, "call", return_value=True), \
             mock.patch.object(server.MANAGER, "is_active", return_value=False):
            out = server._status_text()
        self.assertIn("pong (reachable)", out)


class PointerChainTests(unittest.TestCase):
    def setUp(self):
        active = mock.patch.object(server.MANAGER, "is_active", return_value=True)
        active.start()
        self.addCleanup(active.stop)

    def chain(self, reply, *args, **kwargs):
        with mock.patch.object(server.MANAGER, "exec", return_value=(False, reply)) as ex:
            try:
                return server.renef_pointer_chain(*args, **kwargs)
            finally:
                self.lua = ex.call_args.args[0] if ex.called else ""

    def test_arguments_reach_the_script(self):
        self.chain("END 0x10", "libstdc++.so+0x20", [16, "0x8", "-0x4"], size=9999)
        self.assertIn('= "libstdc++.so", 0x20, {16, 8, -4}, 4096\n', self.lua)
        self.chain("END 0x10", "0xb400007000000000")
        self.assertIn("= nil, 0xb400007000000000, {}, 16\n", self.lua)
        self.assertNotIn("%%", self.lua)

    def test_steps_and_dump(self):
        out = self.chain("0x7000  liba.so+0x10 -> 0x8000\nEND 0x8010\nDATA 41420000",
                         "liba.so+0x10", [0x10])
        self.assertIn("0x7000  liba.so+0x10 -> 0x8000\nend: 0x8010\n0x0000000000008010  41 42", out)

    def test_broken_chain_is_an_error_with_the_steps_so_far(self):
        with self.assertRaisesRegex(server.RenefError, "0x10\n0x7000 -> 0x0"):
            self.chain("0x7000 -> 0x0\nFAIL cannot read a pointer at 0x10", "0x7000", [16, 0])

    def test_bad_arguments_send_nothing(self):
        for args in (("libfoo.so",), ("libfoo.so+x",), ("0x10", ["y"]), ("0x10", [1] * 33)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.chain("", *args)
            self.assertEqual(self.lua, "")


class ReadGuardTests(unittest.TestCase):
    """Memory.read* on an unmapped address kills the target, so each read asks first."""

    def test_every_read_checks_the_address(self):
        with mock.patch.object(server.MANAGER, "is_active", return_value=True):
            for call, guarded in (
                    (lambda: server.renef_mem_read("0x1000", 8),
                     "readable(0x1000, 8) == 8 and Memory.read("),
                    (lambda: server.renef_mem_read_value("0x1000", 8),
                     "readable(0x1000, 8) == 8 and Memory.readU64("),
                    (lambda: server.renef_mem_read_string("0x1000", 8),
                     "n = readable(0x1000, 8); local s = n > 0 and Memory.readString(")):
                with mock.patch.object(server.MANAGER, "exec",
                                       return_value=(False, "__MEMFAIL__ __NIL__")) as ex:
                    with self.assertRaisesRegex(server.RenefError, "unmapped"):
                        call()
                self.assertIn(guarded, ex.call_args.args[0])


class MemValueTests(unittest.TestCase):
    def setUp(self):
        self.active = mock.patch.object(server.MANAGER, "is_active", return_value=True)
        self.active.start()

    def tearDown(self):
        self.active.stop()

    def test_write_verify_compares_whole_value(self):
        # F6: reading back 0x1234 after writing 0x12 is a failure
        with mock.patch.object(server.MANAGER, "exec", return_value=(False, "VERIFY 0x1234")):
            with self.assertRaises(RenefError):
                server.renef_mem_write_value("0x1000", 0x12, 4)

    def test_write_verify_accepts_exact_value(self):
        with mock.patch.object(server.MANAGER, "exec", return_value=(False, "VERIFY 0x12")):
            out = server.renef_mem_write_value("0x1000", 0x12, 4)
        self.assertIn("verified", out)

    def test_write_u64_above_2_63_uses_signed_literal(self):
        # F7: Lua integers are signed 64-bit
        with mock.patch.object(server.MANAGER, "exec",
                               return_value=(False, "VERIFY 0xffffffffffffffff")) as ex:
            out = server.renef_mem_write_value("0x1000", "0xffffffffffffffff", 8)
        self.assertIn("Memory.writeU64(0x1000, -1)", ex.call_args.args[0])
        self.assertIn("verified", out)

    def test_read_u64_negative_is_unsigned(self):
        with mock.patch.object(server, "_run_lua", return_value="-1"):
            out = server.renef_mem_read_value("0x1000", 8)
        self.assertIn(f"= {2**64 - 1} (0xffffffffffffffff)", out)

    def test_read_signed(self):
        with mock.patch.object(server, "_run_lua", return_value="255"):
            out = server.renef_mem_read_value("0x1000", 1, signed=True)
        self.assertIn("= -1 (0xff)", out)


class HookCallbackTests(unittest.TestCase):
    def test_trailing_comment_does_not_swallow_end(self):
        # F17
        table = server._callback_table("print(1) -- note", "return 0 -- x", "libfoo.so")
        self.assertIn("print(1) -- note\nend", table)
        self.assertIn("return 0 -- x\nend", table)
        self.assertIn('caller = "libfoo.so"', table)

    def test_empty_callbacks(self):
        self.assertEqual(server._callback_table("", ""), "{  }")


class ServerLifecycleTests(unittest.TestCase):
    def test_start_repairs_forward_when_already_running(self):
        # F10
        with mock.patch.object(server.adb, "ensure_forward",
                               return_value="adb forward set") as fwd, \
             mock.patch.object(server, "_server_pid", return_value="123"), \
             mock.patch.object(server, "_server_reachable", return_value=True):
            out = server.renef_server_start()
        fwd.assert_called_once()
        self.assertIn("already running", out)
        self.assertIn("adb forward set", out)

    def test_stop_closes_session(self):
        # F2
        pids = iter(["123", ""])
        with mock.patch.object(server, "_server_pid", side_effect=lambda: next(pids)), \
             mock.patch.object(server.adb, "device_adb"), \
             mock.patch.object(server.MANAGER, "disconnect") as disc:
            out = server.renef_server_stop()
        disc.assert_called_once()
        self.assertIn("session closed", out)

    def test_failed_injection_names_hidden_agent_path(self):
        # Seen on a device where SUSFS hides /data/local/tmp from apps: attach
        # is accepted, then the agent never answers.
        with mock.patch.object(server.MANAGER, "attach", return_value=4242), \
             mock.patch.object(server, "_run_lua",
                               side_effect=RenefError("ERROR: Failed to connect to agent")), \
             mock.patch.object(server.MANAGER, "disconnect") as disc:
            with self.assertRaises(RenefError) as ctx:
                server.renef_attach(4242)
        disc.assert_called_once()
        self.assertIn("Failed to connect to agent", str(ctx.exception))
        self.assertIn("/data/local/tmp", str(ctx.exception))

    def test_server_pid_propagates_adb_errors(self):
        # F1: "could not ask" is not "not running"
        with mock.patch.object(server.adb, "device_adb",
                               side_effect=server.adb.AdbError("more than one device")):
            with self.assertRaises(server.adb.AdbError):
                server._server_pid()


def _make_release(cache: Path, content: bytes = b"server") -> str:
    """Write a release tarball into cache; return its sha256."""
    import hashlib
    import io

    cache.mkdir(parents=True, exist_ok=True)
    tarball = cache / "renef-android-arm64.tar.gz"
    with tarfile.open(tarball, "w:gz") as tf:
        for name, data in (("renef_server", content), ("libagent.so", b"agent")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
    (cache / "SHA256SUMS.txt").write_text(f"{digest}  renef-android-arm64.tar.gz\n")
    return digest


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cache = self.home / ".cache" / "android-renef-mcp" / ("v" + server._package_version())
        self.patches = [mock.patch.object(server.Path, "home", return_value=self.home)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_tampered_extracted_binary_is_replaced(self):
        # F8: cached binaries are re-extracted from the verified archive
        _make_release(self.cache)
        (self.cache / "renef_server").write_bytes(b"tampered")
        (self.cache / "libagent.so").write_bytes(b"tampered")
        with mock.patch("urllib.request.urlopen",
                        side_effect=AssertionError("must not download")):
            out = server._download_binaries()
        self.assertEqual((out / "renef_server").read_bytes(), b"server")

    def test_cache_without_archive_is_not_trusted(self):
        self.cache.mkdir(parents=True)
        (self.cache / "renef_server").write_bytes(b"tampered")
        (self.cache / "libagent.so").write_bytes(b"tampered")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
            with self.assertRaises(RenefError):
                server._download_binaries()

    def test_checksum_failure_reports_verification_error(self):
        # F14: the message must not crash on the already-deleted archive
        _make_release(self.cache)
        (self.cache / "SHA256SUMS.txt").write_text("0" * 64 + "  renef-android-arm64.tar.gz\n")

        class Resp:
            def __init__(self, data):
                self.data = data

            def read(self, *a):
                d, self.data = self.data, b""
                return d

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        bad = (self.cache / "renef-android-arm64.tar.gz").read_bytes()
        sums = (self.cache / "SHA256SUMS.txt").read_bytes()
        responses = iter([Resp(bad), Resp(sums)])
        with mock.patch("urllib.request.urlopen", side_effect=lambda *a, **k: next(responses)):
            with self.assertRaises(RenefError) as ctx:
                server._download_binaries()
        self.assertIn("SHA256 verification", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

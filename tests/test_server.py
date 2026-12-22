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

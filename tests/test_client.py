import unittest
from unittest import mock

from renef_mcp import client as client_module
from renef_mcp.client import (ConnectionLost, RenefClient, RenefError, clamp_timeout,
                              validate_package)

from helpers import FakeSocket, FastClock, Responder, done, lua_error


def make_client(responder):
    """Build a client on a scripted socket with a fast clock."""
    c = RenefClient(host="127.0.0.1", port=1907)
    c._sock = FakeSocket(responder)
    patcher = mock.patch.object(client_module.time, "monotonic", FastClock())
    patcher.start()
    return c, patcher


def run(responder, fn):
    c, clock = make_client(responder)
    try:
        return c, fn(c)
    finally:
        clock.stop()


def reply_once(data: bytes):
    """A Responder that yields *data* once, then end-of-input (timeouts)."""
    return Responder(lambda nonce, cmd: data)


def _catch(fn):
    """Run fn and return the exception it raises (for asserting on it)."""
    try:
        fn()
        return None
    except Exception as e:  # noqa: BLE001
        return e


class ValidatePackageTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(validate_package(" com.example.app "), "com.example.app")

    def test_invalid_rejected(self):
        for bad in ("com.foo;id", "bad package", "../../x", "", "com.foo`id`"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_package(bad)


class TimeoutTests(unittest.TestCase):
    def test_clamped(self):
        self.assertEqual(clamp_timeout(0), 1.0)
        self.assertEqual(clamp_timeout(10_000), client_module.MAX_TIMEOUT)
        self.assertEqual(clamp_timeout(500, 120), 120)

    def test_nan_rejected(self):
        with self.assertRaises(ValueError):
            clamp_timeout(float("nan"))

    def test_timeout_passed_to_server(self):
        c, _ = run(Responder(done), lambda c: c.exec("print(1)", total_cap=90))
        self.assertTrue(c._sock.sent[-1].startswith(b"exec --timeout 90 \n"))


class ExecFramingTests(unittest.TestCase):
    def test_success_returns_clean_output_and_no_resync_flag(self):
        c, (is_err, out) = run(Responder(b"hello\n", done), lambda c: c.exec("print('hello')"))
        self.assertFalse(is_err)
        self.assertEqual(out, "hello")
        self.assertFalse(c._needs_resync)

    def test_slow_but_framed_exec_waits_for_marker(self):
        # F3: silence well past the old 6s limit is not a timeout
        r = Responder(b"begin\n", *([None] * 200), done)
        c, (is_err, out) = run(r, lambda c: c.exec("print('begin')", total_cap=30))
        self.assertFalse(is_err)
        self.assertEqual(out, "begin")
        self.assertFalse(c._needs_resync)

    def test_missing_marker_is_explicit_timeout_without_retry(self):
        c, (is_err, out) = run(Responder(b"partial\n"),
                               lambda c: c.exec("print('partial')", total_cap=5))
        self.assertTrue(is_err)
        self.assertIn("timed out", out)
        self.assertIn("not retried", out)
        self.assertIn("partial", out)
        self.assertTrue(c._needs_resync)
        scripts = [s for s in c._sock.sent if b"partial" in s]
        self.assertEqual(len(scripts), 1, "script must not be re-sent")

    def test_stale_marker_is_not_success(self):
        r = Responder(lambda n, cmd: "✓ Lua executed [deadbeef]\n".encode())
        c, (is_err, _) = run(r, lambda c: c.exec("print('x')", total_cap=5))
        self.assertTrue(is_err)
        self.assertTrue(c._needs_resync)

    def test_exec_error_marker_surfaces_error(self):
        c, (is_err, out) = run(Responder(lua_error("script:1: boom"), done),
                               lambda c: c.exec("error('boom')"))
        self.assertTrue(is_err)
        self.assertEqual(out, "error: script:1: boom")

    def test_user_code_is_compiled_with_load(self):
        # F4: a syntax error must not break the wrapper itself
        c, _ = run(Responder(done), lambda c: c.exec("x = = 1"))
        sent = c._sock.sent[-1].decode()
        self.assertIn('load("x = = 1", "=script")', sent)
        self.assertNotIn("\nx = = 1", sent)

    def test_ok_line_in_script_output_is_kept(self):
        # F15: a script line that is exactly OK is output, not the ack
        c, (is_err, out) = run(Responder(b"OK\nnext\n", done), lambda c: c.exec("print('OK')"))
        self.assertFalse(is_err)
        self.assertEqual(out, "OK\nnext")

    def test_error_marker_text_in_output_is_not_an_error(self):
        # F16: only this exec's nonce-bearing error line counts
        c, (is_err, out) = run(Responder("✗ Lua looks scary\n".encode(), done),
                               lambda c: c.exec("print('x')"))
        self.assertFalse(is_err)
        self.assertEqual(out, "✗ Lua looks scary")

    def test_interpret_keeps_text_after_marker_out(self):
        raw = "line1\n✗ Lua error [abcd1234] bad\n✓ Lua executed [abcd1234]\nOK\n"
        is_err, out = RenefClient._interpret_exec(raw, "abcd1234")
        self.assertTrue(is_err)
        self.assertEqual(out, "line1\nerror: bad")

    def test_target_gone_closes_session(self):
        c, (is_err, out) = run(Responder(b"ERROR: Failed to connect to agent\n"),
                               lambda c: c.exec("print(1)", total_cap=30))
        self.assertTrue(is_err)
        self.assertIn("session is closed", out)
        self.assertFalse(c.connected())

    def test_resync_drains_and_clears_flag(self):
        r = Responder(b"stale json\n", done)
        c, clock = make_client(r)
        c._needs_resync = True
        try:
            c._resync_agent()
        finally:
            clock.stop()
        self.assertFalse(c._needs_resync)
        self.assertIn(b"Lua executed", c._sock.sent[-1])

    def test_busy_target_refuses_next_command(self):
        c, clock = make_client(Responder(None))
        c._needs_resync = True
        try:
            with self.assertRaises(RenefError) as ctx:
                c.exec("print('second')")
        finally:
            clock.stop()
        self.assertIn("still busy", str(ctx.exception))
        self.assertFalse(any(b"second" in s for s in c._sock.sent))


class ConnectionLostTests(unittest.TestCase):
    """F2: end of stream is a lost connection, not a timeout."""

    def test_eof_during_exec_raises_and_closes(self):
        c, clock = make_client(Responder(b""))
        c.pid = 4242
        try:
            with self.assertRaises(ConnectionLost):
                c.exec("print(1)")
        finally:
            clock.stop()
        self.assertFalse(c.connected())
        self.assertEqual(c.pid, -1)

    def test_send_failure_raises_and_closes(self):
        c, clock = make_client(Responder(None))
        c.pid = 4242

        def broken(data):
            raise BrokenPipeError(32, "Broken pipe")

        c._sock.sendall = broken
        try:
            with self.assertRaises(ConnectionLost):
                c.exec("print(1)")
        finally:
            clock.stop()
        self.assertFalse(c.connected())


class SpawnTests(unittest.TestCase):
    def test_spawn_sends_pause_flag(self):
        c, pid = run(Responder(b"OK 4242\n"), lambda c: c.spawn("com.example.app"))
        self.assertEqual(pid, 4242)
        self.assertIn(b"spawn com.example.app --pause\n", c._sock.sent)

    def test_spawn_invalid_package_sends_nothing(self):
        c = RenefClient()
        with mock.patch.object(c, "connect"):
            with self.assertRaises(ValueError):
                c.spawn("com.foo;id")
        self.assertFalse(c.connected())

    def test_spawn_hold_adds_hold_flag(self):
        c, pid = run(Responder(b"OK 7\n"),
                     lambda c: c.spawn("com.example.app", hold=True))
        self.assertEqual(pid, 7)
        self.assertIn(b"spawn com.example.app --pause --hold\n", c._sock.sent)


class EventsRpcTests(unittest.TestCase):
    def test_events_returns_buffered_lines_without_marker(self):
        c, out = run(Responder(b"[event] {\"a\":1}\nopen /x\n"),
                     lambda c: c.events(500))
        self.assertIn("[event]", out)
        self.assertIn("open /x", out)
        self.assertIn(b"events 500\n", c._sock.sent)

    def test_events_wait_ms_clamped(self):
        c, out = run(Responder(), lambda c: c.events(999999))
        self.assertIn(b"events 30000\n", c._sock.sent)

    def test_rpc_returns_json_line(self):
        c, out = run(Responder(b'{"__rpc_call":true,"ok":true,"value":42}\n'),
                     lambda c: c.rpc("1+41"))
        self.assertIn('"value":42', out)
        self.assertIn(b"rpc 1+41\n", c._sock.sent)

    def test_rpc_strips_newlines_from_expression(self):
        c, out = run(Responder(b'{"ok":true}\n'),
                     lambda c: c.rpc("a\nb"))
        self.assertIn(b"rpc a b\n", c._sock.sent)

    def test_rpc_empty_expression_rejected(self):
        c = RenefClient()
        with self.assertRaises(ValueError):
            c.rpc("   ")

    def test_rpc_no_reply_sets_resync(self):
        c, exc = run(Responder(), lambda c: _catch(lambda: c.rpc("x", timeout=2)))
        self.assertIsInstance(exc, RenefError)
        self.assertTrue(c._needs_resync)


class MemdumpTests(unittest.TestCase):
    def test_maps_reads_until_end(self):
        reply = b"MEMDUMP_MAPS pid=9 ...\n7000-8000 r-xp lib.so\nMEMDUMP_END\n"
        c, out = run(Responder(reply), lambda c: c.memdump(9, "--maps"))
        self.assertIn("MEMDUMP_END", out)
        self.assertIn("lib.so", out)
        self.assertIn(b"memdump 9 --maps\n", c._sock.sent)

    def test_range_reads_segments(self):
        reply = b"MEMDUMP_MANIFEST pid=9 ...\nSEG OK start=0x0 len=4 hex=deadbeef\nMEMDUMP_END\n"
        c, out = run(reply_once(reply), lambda c: c.memdump(9, "1000-1004"))
        self.assertIn("SEG OK", out)
        self.assertIn(b"memdump 9 1000-1004\n", c._sock.sent)

    def test_bad_pid_rejected(self):
        c = RenefClient()
        with self.assertRaises(ValueError):
            c.memdump(0, "--maps")


class MemscanTests(unittest.TestCase):
    def test_module_scan_uses_lua_memory_search(self):
        c = RenefClient()
        seen = []

        def fake_exec(lua, total_cap=30.0):
            seen.append((lua, total_cap))
            return False, "Found 1 match(es):"

        with mock.patch.object(c, "exec", side_effect=fake_exec):
            out = c.memscan("7F 45 4C 46", module="libc.so", timeout=90)
        self.assertIn("match", out)
        self.assertIn('Memory.search("7f 45 4c 46", "libc.so")', seen[0][0])
        self.assertEqual(seen[0][1], 90)

    def test_full_scan_without_reply_names_our_limit(self):
        # F5: the message reports the client's own limit, not a server cap
        c, clock = make_client(Responder(None))
        try:
            with self.assertRaises(RenefError) as ctx:
                c.memscan("7F454C46", timeout=20)
        finally:
            clock.stop()
        self.assertIn("20s", str(ctx.exception))
        self.assertNotIn("10s", str(ctx.exception))
        self.assertTrue(c._needs_resync)

    def test_agent_no_response(self):
        c, clock = make_client(Responder(b"ERROR: No response from agent\n"))
        try:
            with self.assertRaises(RenefError) as ctx:
                c.memscan("7F454C46")
        finally:
            clock.stop()
        self.assertIn("module", str(ctx.exception))
        self.assertTrue(c._needs_resync)

    def test_partial_json_sets_resync(self):
        r = Responder(b"Error parsing response: unexpected end of JSON input\n")
        c, clock = make_client(r)
        try:
            with self.assertRaises(RenefError):
                c.memscan("7F454C46")
        finally:
            clock.stop()
        self.assertTrue(c._needs_resync)

    def test_complete_result_does_not_set_resync(self):
        body = ("Found 1 match(es):\n" + "-" * 60 + "\n"
                "[1] libc.so (addr: 0x1)\n    Hex:   7f45\n" + "-" * 60 + "\n")
        c, out = run(Responder(body.encode()), lambda c: c.memscan("7F454C46"))
        self.assertIn("Found 1", out)
        self.assertFalse(c._needs_resync)


class PingTests(unittest.TestCase):
    def test_failed_ping_keeps_live_session(self):
        c, clock = make_client(Responder(None))
        c.pid = 777
        c.target_label = "com.example.app"
        try:
            self.assertFalse(c.ping())
        finally:
            clock.stop()
        self.assertEqual(c.pid, 777)
        self.assertTrue(c.connected())


class HooksTests(unittest.TestCase):
    def test_listing_is_one_request(self):
        # F21: 0.4.0 replies are complete; no retry loop
        c, out = run(Responder(b"Active hooks: 1\n  [1] fopen\n"), lambda c: c.hooks())
        self.assertTrue(out.startswith("Active hooks"))
        self.assertEqual(c._sock.sent.count(b"hooks\n"), 1)


class WatchTests(unittest.TestCase):
    def test_collects_output_and_drops_banner(self):
        r = Responder(b"Watching hook output... (waiting)\n[fopen] /a\n")
        c, out = run(r, lambda c: c.watch_collect(1.0))
        self.assertEqual(out, "[fopen] /a")

    def test_ok_hook_line_is_kept(self):
        c, out = run(Responder(b"OK\n"), lambda c: c.watch_collect(1.0))
        self.assertEqual(out, "OK")

    def test_lost_connection_keeps_collected_output(self):
        c, clock = make_client(Responder(b"[fopen] /a\n", b""))
        try:
            with self.assertRaises(ConnectionLost) as ctx:
                c.watch_collect(5.0)
        finally:
            clock.stop()
        self.assertIn("[fopen] /a", str(ctx.exception))


class RawCommandTests(unittest.TestCase):
    def test_rejects_metacharacters(self):
        c = RenefClient()
        for bad in ("libc.so;id", "libc.so x", "a`b", "lib$(id).so"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                c.sections(bad)

    def test_plain_path_token_allowed(self):
        c, out = run(Responder(b"sections\n"), lambda c: c.sections("/system/lib64/libc.so"))
        self.assertIn(b"sec /system/lib64/libc.so\n", c._sock.sent)

    def test_hookgen_composes_valid_command(self):
        c, out = run(Responder(b'hook("libc.so", 0x10, {})\n'),
                     lambda c: c.hookgen("libc.so", "fopen"))
        self.assertIn("hook(", out)
        self.assertIn(b"hookgen libc.so fopen\n", c._sock.sent)


if __name__ == "__main__":
    unittest.main()

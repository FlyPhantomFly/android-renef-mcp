"""Framed requests: exact reply ends, late output, and the fall back to line mode."""

import unittest
from unittest import mock

from renef_mcp import client as client_module
from renef_mcp.client import ConnectionLost, RenefClient, RenefError

from helpers import FakeSocket, FastClock, FramedServer, Responder, lua_done


class FramingTests(unittest.TestCase):
    def setUp(self):
        clock = mock.patch.object(client_module.time, "monotonic", FastClock())
        clock.start()
        self.addCleanup(clock.stop)

    def connect(self, sock) -> RenefClient:
        client = RenefClient(host="192.0.2.1", port=1907)
        with mock.patch.object(client_module.config, "uses_local_forward", return_value=False), \
             mock.patch.object(client_module.socket, "create_connection", return_value=sock):
            client.connect()
        return client

    def test_replies_end_at_their_marker(self):
        for chunk in (1, 7, 65536):  # the marker may arrive in pieces
            with self.subTest(chunk=chunk):
                server = FramedServer(
                    lambda cmd: lua_done(cmd, "é one\n") if cmd.startswith("exec") else b"no hooks\n",
                    chunk)
                c = self.connect(server)
                self.assertTrue(c.framed)
                self.assertEqual(c.exec("print('x')"), (False, "é one"))
                self.assertEqual(c.hooks(), "no hooks")
                self.assertEqual(c._outstanding, [])
                self.assertEqual(c._inbuf, b"")

    def test_older_server_gets_line_mode(self):
        sock = FakeSocket(Responder(b"ERROR: Unknown command. Type 'help'.\n"))
        c = self.connect(sock)
        self.assertFalse(c.framed)
        sock.responder = Responder(b"pong\n")
        self.assertTrue(c.ping())
        self.assertEqual(sock.sent[-1], b"ping\n")

    def test_silent_server_is_reported(self):
        sock = FakeSocket(Responder())
        with self.assertRaisesRegex(RenefError, "one client at a time"):
            self.connect(sock)
        self.assertTrue(sock.closed)

    def test_late_output_never_reaches_the_next_command(self):
        server = FramedServer(lambda cmd: None)
        c = self.connect(server)
        is_error, text = c.exec("slow()", total_cap=2.0)
        self.assertTrue(is_error)
        self.assertIn("timed out", text)
        server.handler = lambda cmd: lua_done(cmd, "new\n")
        server.release(b"late output\n")
        self.assertEqual(c.exec("print('new')"), (False, "new"))

    def test_late_output_is_dropped_without_a_resync_too(self):
        server = FramedServer(lambda cmd: None)
        c = self.connect(server)
        c.exec("slow()", total_cap=2.0)
        server.handler = lambda cmd: b"OK\n"
        server.release(b"late output\n")
        self.assertEqual(c.resume(), "OK")

    def test_nothing_is_sent_while_the_target_is_busy(self):
        server = FramedServer(lambda cmd: None)
        c = self.connect(server)
        c.exec("slow()", total_cap=2.0)
        with self.assertRaisesRegex(RenefError, "still busy"):
            c.exec("write_something()")
        self.assertEqual(len(server.commands), 2)  # the ping and slow(): nothing was queued

    def test_a_dead_target_is_not_called_busy(self):
        server = FramedServer(lambda cmd: None)
        c = self.connect(server)
        with self.assertRaises(RenefError):
            c.rpc("f()", timeout=2.0)
        server.handler = lambda cmd: b"ERROR: Failed to connect to agent\n"
        server.release(b"ERROR: rpc got no completion from target (agent connection closed)\n")
        with self.assertRaisesRegex(ConnectionLost, "is gone"):
            c.events()
        self.assertFalse(c.connected())

    def test_marker_printed_by_a_script_is_output(self):
        fake = "\x1e@done 1\nafter\n"
        c = self.connect(FramedServer(lambda cmd: lua_done(cmd, fake)))
        self.assertEqual(c.exec("x"), (False, fake[:-1]))

    def test_target_gone_closes_session(self):
        c = self.connect(FramedServer(lambda cmd: b"ERROR: Failed to connect to agent\n"))
        c.pid = 5
        is_error, text = c.exec("x")
        self.assertTrue(is_error)
        self.assertIn("agent is gone", text)
        self.assertFalse(c.connected())

    def test_rpc_passes_its_timeout_on(self):
        server = FramedServer(lambda cmd: b'{"ok":true}\n')
        c = self.connect(server)
        self.assertEqual(c.rpc("f()", timeout=45), '{"ok":true}')
        self.assertEqual(server.commands[-1], "rpc --timeout 45 f()")

    def test_rpc_timeout_of_the_server_makes_the_next_command_wait(self):
        c = self.connect(FramedServer(
            lambda cmd: b"ERROR: rpc got no completion from target after 5s without output\n"))
        c.rpc("f()", timeout=5)
        self.assertTrue(c._needs_resync)

    def test_watch_stops_and_counts_what_waits(self):
        class Watch(FramedServer):
            def sendall(self, data):
                super().sendall(data)
                if self.stuck:
                    self.out += b"Watching hook output... (waiting)\n[fopen] /a\n"
        c = self.connect(Watch(lambda cmd: None))
        self.assertEqual(c.watch_collect(1.0), "[fopen] /a")
        self.assertEqual(c.pending_events, 3)
        self.assertEqual(c._outstanding, [])

    def test_reconnect_starts_clean(self):
        c = self.connect(FramedServer(lambda cmd: None))
        c.exec("slow()", total_cap=2.0)
        c.close()
        self.assertEqual((c.framed, c._outstanding, c._needs_resync), (False, [], False))


if __name__ == "__main__":
    unittest.main()

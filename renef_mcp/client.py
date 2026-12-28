"""Pure-Python client for renef_server (text protocol over TCP, one connection).

Protocol notes (learned from renef server sources):
- The device server is single-client: one connection handles all commands.
- Since Renef 0.4.0 the server takes framed requests: "@req <id> <len>\\n" and
  the command, answered by its output and "\\x1e@done <id>[ ev=<n>]\\n".  The
  client asks for this once per connection and uses it when the server knows
  it: a reply then ends exactly at its marker, and output of a command that
  timed out is told apart by its id.  An older server gets line mode, where a
  reply ends when the stream goes quiet; the notes on line mode below are for it.
- Commands are text lines; multi-line payloads (Lua scripts) are fine when sent
  as one write ending in a single trailing "\\n".
- `exec` runs a generated wrapper, not the user's text: the user script is sent
  as a quoted string and compiled with ``load()``, so a syntax error is caught
  and reported like any other Lua error.  The wrapper prints a completion
  marker carrying a per-exec nonce; the agent then adds its own "OK" line.
  Everything before the marker is script output and is returned unchanged.
- ``send()`` writes to the socket directly while ``print()`` is queued, so an
  event line may arrive ahead of earlier prints.  Never discard "early" text.
- `exec --timeout <s>` sets how long the server waits for a silent script.  The
  newline after the flag keeps servers older than 0.4.0 working: they see a Lua
  comment line.
- If the completion marker never arrives, the client returns an explicit
  timeout and does NOT retry the script (retrying is unsafe for non-idempotent
  instrumentation).  The next agent command performs a no-op resync to discard
  any late output, and refuses to run while the target is still busy.
- End of stream or a socket error means the server is gone.  That raises
  ConnectionLost and closes the client, so the session stops being "active".
- `hooks`, `unhook` and `ms` replies are complete when the server writes them
  (Renef 0.4.0 frames its agent requests).  `ms` waits up to 120s of silence.
"""

from __future__ import annotations

import math
import os
import re
import socket
import time
from typing import Optional

from renef_mcp import adb, config
from renef_mcp.lua import normalize_hex_pattern, quote

# Exact markers the server relay greps for (byte sequences, UTF-8):
MARK_OK = "✓ Lua executed"       # early-exit success marker
MARK_ERR_PREFIX = "✗ Lua"        # early-exit error marker

# Lines the agent or server adds after the wrapper has finished.
_ACK_LINES = ("OK", "ERROR: Lua execution failed")

# Replies that mean the wrapper will never print its marker.
_SERVER_FAILURE_RE = re.compile(
    r"^ERROR: (?:No target PID set|Failed to connect to agent|"
    r"Failed to send command to agent|Lua engine not initialized|"
    r"Lua execution failed|exec got no completion from target)"
)

# The upstream server gives up on `ms` after 120s without output.
MAX_TIMEOUT = 600.0
MAX_FULL_SCAN_TIMEOUT = 120.0

# End of the reply to a framed request (upstream src/librenef/include/renef/framing.h).
# ev= is the number of hook output lines waiting on the server.
_DONE_RE = re.compile(rb"\x1e@done (\d+)(?: ev=(\d+))?\n")

_PACKAGE_RE = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+$")


def validate_package(package: str) -> str:
    """Validate an Android package name before it reaches the device shell.

    Upstream builds ``monkey -p <package>`` / ``pidof <package>`` shell strings,
    so a package name with spaces or metacharacters is a command-injection
    vector.  This rejects it on the host, before any server command is sent.
    """
    package = str(package).strip()
    if not _PACKAGE_RE.fullmatch(package):
        raise ValueError(
            f"invalid package name {package!r}; expected a dotted Android package "
            "such as com.example.app"
        )
    return package


class RenefError(RuntimeError):
    pass


class ConnectionLost(RenefError):
    """The TCP connection to renef_server is gone; the session is closed."""


def clamp_timeout(seconds: float, upper: float = MAX_TIMEOUT) -> float:
    """Limit a caller-supplied timeout to 1..upper seconds."""
    value = float(seconds)
    if value != value:  # NaN
        raise ValueError("timeout must be a number of seconds")
    return max(1.0, min(value, upper))


class RenefClient:
    """One TCP connection to renef_server. Thread-confine it (manager lock)."""

    def __init__(self, host: Optional[str] = None, port: Optional[int] = None):
        self.host = host or config.host()
        self.port = port or config.port()
        self._sock: Optional[socket.socket] = None
        self.pid: int = -1
        self.target_label: str = ""
        # Set when a command timed out and late agent output may still arrive.
        self._needs_resync: bool = False
        self._reset_framing()

    def _reset_framing(self) -> None:
        self.framed: bool = False
        self.pending_events: int = 0  # hook output lines waiting on the server
        self._inbuf = bytearray()
        self._outstanding: list[int] = []  # requests whose marker has not arrived
        # A random start, so that a script cannot print the marker of its own request.
        self._last_id: int = int.from_bytes(os.urandom(5), "big") + 1

    # -- connection ----------------------------------------------------------

    def connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        if self._sock is not None:
            return
        if config.uses_local_forward():
            # raises AdbError on hard failures (no device etc.)
            adb.ensure_forward()
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=5)
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as e:
            raise RenefError(
                f"cannot connect to renef_server at {self.host}:{self.port} ({e}). "
                "Is the server running on the device: adb shell \"su -c '/data/local/tmp/renef_server'\"?"
            ) from e
        self._negotiate()

    def _negotiate(self) -> None:
        """Find out whether the server takes framed requests."""
        req_id = self._send_framed("ping")
        # A server without framing answers the request as an unknown command.
        text, self.framed = self._read_framed(req_id, 1.5)
        if not text and not self.framed:
            text, self.framed = self._read_framed(req_id, 3.5)
        if not text and not self.framed:
            self.close()
            raise RenefError(
                f"renef_server at {self.host}:{self.port} accepted the connection but does "
                "not answer. It handles one client at a time, so another one may be "
                "connected; otherwise try renef_server_restart."
            )
        if not self.framed:
            self._reset_framing()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self.pid = -1
        self.target_label = ""
        self._needs_resync = False
        self._reset_framing()

    # -- low-level read ------------------------------------------------------

    def _lost(self, why: str) -> ConnectionLost:
        """Close this client and build the error to raise."""
        self.close()
        return ConnectionLost(
            f"connection to renef_server lost ({why}). The session is closed. "
            "Check renef_status, then attach or spawn again."
        )

    def _recv(self) -> Optional[bytes]:
        """One read. None means nothing arrived; raises ConnectionLost on EOF."""
        assert self._sock is not None
        try:
            data = self._sock.recv(65536)
        except socket.timeout:
            return None
        except OSError as e:
            raise self._lost(str(e)) from e
        if not data:
            raise self._lost("the server closed the connection")
        return data

    def _read_response(
        self,
        quiet_seconds: float = 0.3,
        total_cap: float = 30.0,
        first_line_fast: bool = False,
    ) -> str:
        """Read a reply that has no end marker: until it goes quiet, or the cap."""
        buf = bytearray()
        start = last_activity = time.monotonic()
        while True:
            now = time.monotonic()
            if now - start > total_cap:
                break
            if buf and now - last_activity >= quiet_seconds:
                break
            data = self._recv()
            if data is None:
                continue
            buf += data
            last_activity = time.monotonic()
            if first_line_fast and b"\n" in buf and self._has_first_line_terminator(
                buf.decode(errors="replace")
            ):
                break
        return buf.decode(errors="replace")

    def _read_until_marker(self, nonce: str, total_cap: float,
                           stop_on_failure: bool = True) -> tuple[str, bool]:
        """Read an exec reply. Returns (text, marker_seen).

        After the marker, reading continues to the agent's acknowledgement line
        so that it cannot turn up in front of the next reply.  With
        ``stop_on_failure`` a server-side failure line that ends the reply
        stops the wait: no marker can follow it.
        """
        marker = f"{MARK_OK} [{nonce}]\n".encode()
        buf = bytearray()
        start = last_activity = time.monotonic()
        marker_end = -1
        marker_at = 0.0
        while True:
            now = time.monotonic()
            if marker_end >= 0:
                tail = buf[marker_end:].decode(errors="replace")
                acked = any(ln in _ACK_LINES for ln in tail.splitlines()) and tail.endswith("\n")
                if acked:
                    break
                if now - marker_at >= 2.5:
                    # A late acknowledgement would be read as the next reply.
                    self._needs_resync = True
                    break
            elif now - start > total_cap:
                break
            elif (stop_on_failure and buf and now - last_activity >= 0.5
                  and _SERVER_FAILURE_RE.match(self._last_line(buf))):
                break
            data = self._recv()
            if data is None:
                continue
            search_from = max(0, len(buf) - len(marker))
            buf += data
            last_activity = time.monotonic()
            if marker_end < 0:
                at = buf.find(marker, search_from)
                if at >= 0:
                    marker_end = at + len(marker)
                    marker_at = last_activity
        return buf.decode(errors="replace"), marker_end >= 0

    @staticmethod
    def _last_line(buf: bytearray) -> str:
        return bytes(buf[-4096:]).decode(errors="replace").rstrip("\n").rsplit("\n", 1)[-1]

    @staticmethod
    def _has_first_line_terminator(text: str) -> bool:
        first = text.split("\n", 1)[0].strip()
        if first.startswith("OK") or first.startswith("FAIL") or first.startswith("ERROR"):
            # "OK <pid>" from spawn, bare "OK" from attach, FAIL/ERROR lines
            return first == "OK" or first.startswith(("OK ", "FAIL", "ERROR"))
        return False

    def _send_framed(self, cmd: str) -> int:
        """Send one framed request and return its id."""
        payload = cmd.rstrip("\n").encode(errors="replace") + b"\n"
        self._last_id += 1
        self._send_bytes(b"@req %d %d\n" % (self._last_id, len(payload)) + payload)
        self._outstanding.append(self._last_id)
        return self._last_id

    def _read_framed(self, req_id: int, total_cap: float) -> tuple[str, bool]:
        """Read the reply to *req_id*. Returns (text, complete).

        The server answers in order, so what comes before the marker of an older
        request belongs to that one and is dropped.
        """
        start = time.monotonic()
        pos = 0
        while True:
            m = _DONE_RE.search(self._inbuf, pos)
            if m:
                done_id, waiting = int(m.group(1)), int(m.group(2) or 0)
                if done_id not in self._outstanding:  # printed by a script
                    pos = m.end()
                    continue
                text = bytes(self._inbuf[:m.start()])
                del self._inbuf[:m.end()]
                pos = 0
                self._outstanding = [i for i in self._outstanding if i > done_id]
                if done_id == req_id:
                    self.pending_events = waiting
                    return text.decode(errors="replace"), True
                continue
            # Look at the start of an incomplete marker again, but at nothing before it.
            tail = self._inbuf.rfind(b"\x1e", pos)
            if tail >= 0 and b"\n" not in self._inbuf[tail:]:
                pos = tail
            else:
                pos = len(self._inbuf)
            if time.monotonic() - start > total_cap:
                mine = self._outstanding[0] == req_id
                text = bytes(self._inbuf[:pos]) if mine else b""
                del self._inbuf[:pos]
                return text.decode(errors="replace"), False
            self._inbuf += self._recv() or b""

    def _send(self, cmd: str) -> None:
        self.connect()
        self._send_bytes(cmd.rstrip("\n").encode(errors="replace") + b"\n")

    def _send_bytes(self, payload: bytes) -> None:
        assert self._sock is not None
        try:
            # connect() leaves a 5s timeout and reads use 0.1s; a large script
            # over adb needs longer than either.
            self._sock.settimeout(30.0)
            self._sock.sendall(payload)
            self._sock.settimeout(0.1)
        except OSError as e:
            raise self._lost(str(e)) from e

    def _resync_agent(self, total_cap: float = 15.0) -> None:
        """Consume late/stale agent output with a harmless wrapped no-op exec."""
        if not self.connected():
            self._needs_resync = False
            return
        busy = RenefError(
            "the target is still busy with an earlier command, so this one was "
            "not sent. Try again later, or use renef_disconnect and attach again."
        )
        if self._outstanding:
            # Wait for the earlier request itself: a no-op sent now would only
            # queue behind it and keep the server occupied for longer.
            _, complete = self._read_framed(self._outstanding[-1], total_cap)
            if not complete:
                raise busy
        nonce = os.urandom(4).hex()
        self._needs_resync = False
        text, seen = self._run_exec("", nonce, total_cap, stop_on_failure=False)
        if not seen:
            if self.framed and self._target_gone(text):
                raise self._lost("the target process or its agent is gone")
            self._needs_resync = True
            raise busy

    @staticmethod
    def _target_gone(text: str) -> bool:
        """Whether a server failure means that there is no agent any more."""
        failure = text.strip("\n").rsplit("\n", 1)[-1]
        return bool(_SERVER_FAILURE_RE.match(failure)) and not any(
            why in failure
            for why in ("without output", "still busy", "Lua execution failed"))

    def _run_exec(self, user_lua: str, nonce: str, total_cap: float,
                  stop_on_failure: bool = True) -> tuple[str, bool]:
        """Send one wrapped script. Returns (reply, whether the script completed)."""
        cmd = self._exec_command(user_lua, nonce, total_cap)
        if self.framed:
            text, _ = self._read_framed(self._send_framed(cmd), total_cap)
            return text, f"{MARK_OK} [{nonce}]\n" in text
        self._send(cmd)
        return self._read_until_marker(nonce, total_cap, stop_on_failure)

    def _command(
        self,
        cmd: str,
        quiet_seconds: float = 0.3,
        total_cap: float = 30.0,
        first_line_fast: bool = False,
        resync: bool = False,
    ) -> str:
        self.connect()
        if resync and self._needs_resync:
            self._resync_agent()
        if self.framed:
            text, complete = self._read_framed(self._send_framed(cmd), total_cap)
            if not complete and resync:
                self._needs_resync = True
            return text
        self._send(cmd)
        return self._read_response(
            quiet_seconds=quiet_seconds,
            total_cap=total_cap,
            first_line_fast=first_line_fast,
        )

    # -- server-level commands ----------------------------------------------

    def ping(self) -> bool:
        """Probe the server without touching session state.

        A transient error must not call close(): ping shares the client with
        the live target, and close() would drop pid/target_label and make
        every subsequent tool report "No active target" even though the
        instrumented process is still running.
        """
        try:
            return "pong" in self._command("ping", quiet_seconds=0.2, total_cap=3.0,
                                           first_line_fast=True)
        except (RenefError, OSError):
            return False

    def resume(self) -> str:
        return self._command("resume", quiet_seconds=0.3, total_cap=10.0,
                             first_line_fast=True).strip()

    # -- session commands ----------------------------------------------------

    def attach(self, pid: int) -> int:
        resp = self._command(f"attach {int(pid)}",
                             quiet_seconds=0.4, total_cap=60.0, first_line_fast=True)
        first = resp.strip().splitlines()[0] if resp.strip() else ""
        if not first.startswith("OK"):
            self.close()
            raise RenefError(f"attach({pid}) failed: {first or 'no response from server'}")
        self.pid = int(pid)
        self.target_label = f"pid {pid}"
        self._needs_resync = False
        return int(pid)

    def spawn(self, package: str, hold: bool = False) -> int:
        package = validate_package(package)
        # --pause is the upstream gate: the main thread is ptrace-stopped after
        # the agent is injected.  Without --hold the first exec (or renef_resume)
        # resumes it; with --hold only an explicit resume opens the gate, so
        # several scripts can run against the paused process first.
        cmd = f"spawn {package} --pause" + (" --hold" if hold else "")
        resp = self._command(cmd,
                             quiet_seconds=0.6, total_cap=90.0, first_line_fast=True)
        first = resp.strip().splitlines()[0] if resp.strip() else ""
        pid = 0
        if first.startswith("OK"):
            try:
                pid = int(first.split()[1])
            except (IndexError, ValueError):
                pid = 0
        if pid <= 0:
            self.close()
            raise RenefError(
                f"spawn({package!r}) failed: {first or 'no response from server'}. "
                "Check the package name (renef_list_apps) and that renef_server runs as root."
            )
        self.pid = pid
        self.target_label = package
        self._needs_resync = False
        return pid

    # -- exec / script ---------------------------------------------------------

    @staticmethod
    def wrap_lua(user_lua: str, nonce: str = "") -> str:
        """Build the Lua that compiles and runs *user_lua* and marks its end.

        The script travels as a string literal, so text that does not compile
        cannot break the wrapper, and line numbers in errors match the script.
        The nonce keeps an old marker, or a script that prints one, from being
        taken for this command's completion or failure.
        """
        return (
            f"local f, e = load({quote(user_lua)}, \"=script\"); local ok = false; "
            "if f then ok, e = pcall(f) end; "
            f'if not ok then print("{MARK_ERR_PREFIX} error [{nonce}] " .. tostring(e)) end; '
            f'print("{MARK_OK} [{nonce}]")'
        )

    @classmethod
    def _exec_command(cls, user_lua: str, nonce: str, timeout: float) -> str:
        return f"exec --timeout {math.ceil(timeout)} \n" + cls.wrap_lua(user_lua, nonce)

    def exec(self, user_lua: str, total_cap: float = 30.0) -> tuple[bool, str]:
        """Run Lua in the target. Returns (is_error, text).

        Waits up to ``total_cap`` seconds for this exec's completion marker.  On
        timeout it returns an explicit error and deliberately does NOT re-send
        the script: a blind retry executed non-idempotent hooks twice.  The next
        command resyncs the agent stream so late output cannot poison it.
        """
        self.connect()
        if self._needs_resync:
            self._resync_agent()
        nonce = os.urandom(4).hex()
        raw, seen = self._run_exec(user_lua, nonce, total_cap)
        if seen:
            return self._interpret_exec(raw, nonce)

        text = raw.strip("\n")
        failure = text.rsplit("\n", 1)[-1]
        if _SERVER_FAILURE_RE.match(failure) and "without output" not in failure:
            if "still busy" in failure:
                self._needs_resync = True
                return True, text
            if "Lua execution failed" in failure:
                return True, text
            # No agent behind this session any more (the target died, or the
            # server was restarted underneath it).
            self.close()
            return True, text + (
                "\nThe target process or its agent is gone. The session is closed; "
                "attach or spawn again."
            )
        if _SERVER_FAILURE_RE.match(failure):
            text = text[: -len(failure)].rstrip("\n")  # the server's own timeout notice
        self._needs_resync = True
        detail = (
            f"exec timed out: no completion after {total_cap:g}s. The script may still "
            "be running; it was not retried to avoid duplicate execution. Pass a "
            "larger timeout for slow scripts."
        )
        if text:
            detail += "\npartial output:\n" + text
        return True, detail

    @staticmethod
    def _interpret_exec(raw: str, nonce: str) -> tuple[bool, str]:
        """Split a complete reply into (is_error, script output)."""
        body = raw.split(f"{MARK_OK} [{nonce}]\n", 1)[0]
        err_token = f"{MARK_ERR_PREFIX} error [{nonce}] "
        is_error = err_token in body
        # print() ends every line, so only one newline is ours to remove.
        text = body.replace(err_token, "error: ", 1)
        return is_error, text[:-1] if text.endswith("\n") else text

    def load_script(self, path: str, total_cap: float = 60.0) -> tuple[bool, str]:
        """Read a Lua file on this machine and run it in the target.

        Note: the on-device server's script command is "l <device_path>" and reads
        files from the DEVICE filesystem; we instead read locally and exec the
        contents, which is equivalent and needs no adb push.
        """
        p = os.path.expanduser(path)
        if not os.path.isfile(p):
            raise FileNotFoundError(f"script not found: {p}")
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            script = f.read()
        if len(script) > 900_000:
            raise RenefError("script too large (>900KB)")
        return self.exec(script, total_cap=total_cap)

    # -- memory / hooks --------------------------------------------------------

    def memscan(self, pattern: str, module: str = "", timeout: float = 60.0) -> str:
        """Scan process memory for a hex pattern.

        With ``module`` this uses Lua ``Memory.search`` (wildcards + spaces
        supported).  Without it, the upstream ``ms`` command is used; that path
        only accepts compact hex, and scanning a large process takes a while.
        """
        module = module.strip()
        if module:
            normalized = normalize_hex_pattern(pattern, wildcards=True)
            lua = (
                f"local r = Memory.search({quote(normalized)}, {quote(module)}); "
                "if not r or #r == 0 then print('No matches found.') else "
                "print('Found ' .. #r .. ' match(es):'); "
                "for i, x in ipairs(r) do "
                "print(string.format('[%d] %s + 0x%x (addr: 0x%x)', i, "
                "tostring(x.library), x.offset, x.addr)); "
                "print('    Hex:   ' .. tostring(x.hex)); "
                "print('    ASCII: ' .. tostring(x.ascii)) end end"
            )
            is_err, text = self.exec(lua, total_cap=timeout)
            if is_err:
                raise RenefError(f"module-scoped scan failed: {text}")
            return text

        compact = normalize_hex_pattern(pattern, wildcards=False).replace(" ", "")
        raw = self._command("ms " + compact, quiet_seconds=0.5, total_cap=timeout,
                            resync=True)
        text = raw.strip()
        clean = text.lstrip().lower()
        # The upstream formatter can return partial JSON (which it reports as
        # "Error parsing response") or a JSON error object formatted as
        # "Error: ...". Anything that is not a complete formatted result can
        # leave late bytes queued in the agent socket -> resync next command.
        complete = (text.startswith("No matches found.")
                    or (clean.startswith("found ")
                        and "match(es):" in clean
                        and text.rstrip().endswith(("-" * 60))))
        if not complete:
            self._needs_resync = True
        if not text:
            raise RenefError(
                f"the full-process scan did not finish within {timeout:g}s. It may still "
                "be running; its late output will be discarded. Pass a larger timeout "
                f"(up to {MAX_FULL_SCAN_TIMEOUT:g}), or module='libfoo.so' to scan one "
                "library (supports spaces and ?? wildcards)."
            )
        if "No response from agent" in text:
            raise RenefError(
                "the agent did not answer the scan: the target died, or it was silent "
                "for longer than the server waits (120s). Check that the app is still "
                "running, and use module='libfoo.so' to scan one library."
            )
        if clean.startswith("error") or "error parsing" in clean:
            raise RenefError(f"memscan failed: {text}")
        return text

    def hooks(self) -> str:
        return self._command("hooks", quiet_seconds=0.6, total_cap=15.0,
                             resync=True).strip()

    def unhook(self, hook_id) -> str:
        return self._command(f"unhook {hook_id}", quiet_seconds=0.4, total_cap=15.0,
                             first_line_fast=False, resync=True).strip()

    # -- raw server commands (ELF sections, hook template generator) -----------

    @staticmethod
    def _safe_token(value: str, what: str) -> str:
        """Validate a single CLI token (lib/symbol names) before interpolation."""
        value = str(value).strip()
        if not re.fullmatch(r"[A-Za-z0-9._+/=\-]+", value):
            raise ValueError(
                f"{what} must be a plain name/path token (letters, digits, . _ + / = -), "
                f"got {value!r}"
            )
        return value

    def sections(self, lib: str) -> str:
        """Upstream `sec <lib>` server command: ELF sections of a loaded library."""
        lib = self._safe_token(lib, "lib")
        raw = self._command(f"sec {lib}", quiet_seconds=0.5, total_cap=15.0, resync=True)
        return raw.strip()

    def hookgen(self, lib: str, symbol_or_offset: str = "") -> str:
        """Upstream `hookgen` server command: generate a Lua hook template.

        hookgen(lib, offset) and hookgen(lib, symbol) need a target session;
        hookgen(symbol) searches common system libraries.
        """
        lib = self._safe_token(lib, "lib")
        cmd = f"hookgen {lib}"
        if symbol_or_offset.strip():
            cmd += " " + self._safe_token(symbol_or_offset, "symbol_or_offset")
        raw = self._command(cmd, quiet_seconds=1.0, total_cap=30.0, resync=True)
        return raw.strip()

    # -- events / rpc (upstream 0.4.0 commands) --------------------------------

    def events(self, wait_ms: int = 0) -> str:
        """Upstream `events`: hand over hook/trace output buffered since the last
        command, without entering (blocking) watch mode.  Waits up to wait_ms for
        the first bytes (0 = only what is already queued)."""
        wait_ms = max(0, min(int(wait_ms), 30000))
        raw = self._command(f"events {wait_ms}", quiet_seconds=0.3,
                            total_cap=wait_ms / 1000.0 + 10.0, resync=True)
        return "\n".join(
            ln for ln in raw.splitlines()
            if ln.strip() and not ln.startswith(MARK_OK)
        ).strip("\n")

    def rpc(self, expr: str, timeout: float = 30.0) -> str:
        """Upstream `rpc`: evaluate one Lua expression and get back a single JSON
        line (`{"__rpc_call":true,"ok":...}`), instead of free-form exec output."""
        expr = expr.replace("\n", " ").replace("\r", " ").strip()
        if not expr:
            raise ValueError("rpc expression is empty")
        self.connect()
        # Without the flag the server gives up after 30 silent seconds.
        flag = f"--timeout {math.ceil(timeout)} " if self.framed else ""
        raw = self._command(f"rpc {flag}{expr}", quiet_seconds=0.4,
                            total_cap=timeout, resync=True)
        text = raw.strip()
        if text.startswith("ERROR: rpc got no completion"):
            self._needs_resync = True
        if not text:
            self._needs_resync = True
            raise RenefError(
                f"rpc returned nothing within {timeout:g}s; the expression may still be "
                "running. Use renef_exec for long-running code."
            )
        return text

    def memdump(self, pid: int, spec: str) -> str:
        """Upstream passive `memdump`: read another process over /proc/<pid>/mem,
        without injecting anything.  `spec` is "--maps" or "<start>-<end>" in hex.
        Returns the server's lines up to MEMDUMP_END / MEMDUMP_ERROR."""
        pid = int(pid)
        if pid <= 0:
            raise ValueError("pid must be positive")
        return self._read_until_sentinel(
            f"memdump {pid} {spec}", ("MEMDUMP_END", "MEMDUMP_ERROR"), total_cap=60.0)

    def _read_until_sentinel(self, cmd: str, sentinels: tuple[str, ...],
                             total_cap: float) -> str:
        """Send cmd and read its reply; in line mode that ends at a line that starts
        with one of *sentinels*, or at the cap."""
        if self._needs_resync:
            self._resync_agent()
        self.connect()
        if self.framed:
            text, complete = self._read_framed(self._send_framed(cmd), total_cap)
            if not complete:
                self._needs_resync = True
            return text.strip("\n")
        self._send(cmd)
        buf = bytearray()
        start = time.monotonic()
        done = False
        while not done and time.monotonic() - start <= total_cap:
            data = self._recv()
            if data is None:
                continue
            buf += data
            tail = bytes(buf[-512:]).decode(errors="replace")
            done = any(
                ln.startswith(sentinels)
                for ln in tail.splitlines()[-4:]
            ) and buf.endswith(b"\n")
        if not done:
            self._needs_resync = True
        return buf.decode(errors="replace").strip("\n")

    # -- watch ------------------------------------------------------------------

    def watch_collect(self, seconds: float, on_chunk=None) -> str:
        """Enter watch mode, collect hook output for `seconds`, then leave cleanly."""
        self.connect()
        if self._needs_resync:
            self._resync_agent()
        if self.framed:
            return self._watch_text(self._watch_framed(max(0.5, seconds)))
        self._send("watch")
        collected: list[bytes] = []
        deadline = time.monotonic() + max(0.5, seconds)
        # read stream; hook output arrives while we hold the window open
        while time.monotonic() < deadline:
            try:
                data = self._recv()
            except ConnectionLost as e:
                got = b"".join(collected).decode(errors="replace").strip()
                raise ConnectionLost(
                    str(e) + (f"\noutput before that:\n{got}" if got else "")) from e
            if data is None:
                continue
            collected.append(data)
            if on_chunk:
                on_chunk(data)
        # Any byte makes the server leave watch mode.  Lines that arrive while
        # it does are hook output too.
        self._send("")
        drain_deadline = time.monotonic() + 2.0
        last_activity = time.monotonic()
        while time.monotonic() < drain_deadline and time.monotonic() - last_activity < 0.4:
            data = self._recv()
            if data is not None:
                collected.append(data)
                last_activity = time.monotonic()
        return self._watch_text(b"".join(collected).decode(errors="replace"))

    def _watch_framed(self, seconds: float) -> str:
        req_id = self._send_framed("watch")
        received = self._inbuf  # still holds the output if the connection is lost
        try:
            text, complete = self._read_framed(req_id, seconds)
            if not complete:
                # Any byte makes the server leave watch mode.
                self._send_bytes(b"\n")
                rest, _ = self._read_framed(req_id, 5.0)
                text += rest
        except ConnectionLost as e:
            got = received.decode(errors="replace").strip()
            raise ConnectionLost(
                str(e) + (f"\noutput before that:\n{got}" if got else "")) from e
        return text

    @staticmethod
    def _watch_text(text: str) -> str:
        # Drop the watch banner, and completion markers that a server without an
        # event channel forwards from the agent socket.
        return "\n".join(
            ln for ln in text.splitlines()
            if ln.strip() and not ln.startswith(MARK_OK)
            and not ln.startswith("Watching hook output")
        ).strip("\n")

    # -- module helpers (implemented over exec, correct Lua) --------------------

    def module_list(self) -> list[dict]:
        """Parse Module.list() maps-style output: first mapping per unique .so path."""
        is_err, text = self.exec(
            "local m = Module.list(); if m then print(m) else print('__NIL__') end",
            total_cap=60.0,
        )
        if is_err or "__NIL__" in text:
            if is_err:
                raise RenefError(f"Module.list failed: {text}")
            return []
        mods: list[dict] = []
        seen: set[str] = set()
        for ln in text.splitlines():
            ln = ln.strip()
            if not ln or "-" not in ln:
                continue
            head, _, path = ln.partition(" ")
            path = path.strip()
            if not path or not path.endswith(".so") or path in seen:
                continue
            start_s = head.split("-", 1)[0]
            try:
                base = int(start_s, 16)
            except ValueError:
                continue
            seen.add(path)
            mods.append({"base": base, "name": os.path.basename(path), "path": path})
        mods.sort(key=lambda m: m["base"])
        return mods

    def module_find(self, name: str) -> Optional[int]:
        is_err, text = self.exec(
            f"local a = Module.find({quote(name)}); "
            "if a then print(string.format('%d', a)) else print('__NIL__') end",
            total_cap=30.0,
        )
        if is_err:
            raise RenefError(f"Module.find failed: {text}")
        val = text.strip().splitlines()[-1] if text.strip() else ""
        if not val or "__NIL__" in val:
            return None
        try:
            return int(val)
        except ValueError:
            return None

    def _module_symbols_raw(self, fn: str, name: str) -> str:
        lua = (
            f"local s = Module.{fn}({quote(name)}); "
            "if not s then print('__NIL__') else "
            "for _, x in ipairs(s) do print(string.format('0x%x %s', x.offset, x.name)) end end"
        )
        is_err, text = self.exec(lua, total_cap=60.0)
        if is_err:
            raise RenefError(f"Module.{fn} failed: {text}")
        return text

    def module_exports(self, name: str) -> list[dict]:
        text = self._module_symbols_raw("exports", name)
        if "__NIL__" in text:
            return []
        return self._parse_symbol_lines(text)

    def module_symbols(self, name: str) -> list[dict]:
        text = self._module_symbols_raw("symbols", name)
        if "__NIL__" in text:
            return []
        return self._parse_symbol_lines(text)

    @staticmethod
    def _parse_symbol_lines(text: str) -> list[dict]:
        items = []
        for ln in text.splitlines():
            ln = ln.strip()
            if not ln.startswith("0x"):
                continue
            off_s, _, sym = ln.partition(" ")
            try:
                items.append({"offset": int(off_s, 16), "name": sym.strip()})
            except ValueError:
                continue
        return items

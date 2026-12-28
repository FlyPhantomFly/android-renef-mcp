"""Shared test helpers: scripted TCP socket and a fast clock.

The real client waits 0.3s after a marker and 6s on a silent stream. Tests use
a clock that advances on every time.time() call so those paths complete in
milliseconds without touching the network or sleeping.
"""

from __future__ import annotations

import re
import socket


class FastClock:
    def __init__(self, step: float = 0.05) -> None:
        self.t = 0.0
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


class Responder:
    """Feeds chunks to FakeSocket.recv; callables receive (last_command, nonce)."""

    def __init__(self, *parts) -> None:
        self.parts = list(parts)
        self.i = 0
        self.nonce: str | None = None

    def __call__(self, cmd: bytes) -> bytes | None:
        if self.nonce is None and cmd:
            m = re.search(rb"\[([0-9a-f]{8})\]", cmd)
            if m:
                self.nonce = m.group(1).decode()
        part = self.parts[self.i] if self.i < len(self.parts) else None
        self.i += 1
        if part is None:
            return None
        return part(self.nonce, cmd) if callable(part) else part


class FakeSocket:
    """Minimal socket stand-in driven by a Responder callable.

    A part of b"" means end of stream (the server closed the connection).
    """

    def __init__(self, responder: Responder) -> None:
        self.responder = responder
        self.sent: list[bytes] = []
        self.closed = False

    def setsockopt(self, *args) -> None:
        pass

    def settimeout(self, *args) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, size: int) -> bytes:
        data = self.responder(self.sent[-1] if self.sent else b"")
        if data is None:
            raise socket.timeout()
        return data

    def close(self) -> None:
        self.closed = True


def marker(nonce: str | None) -> bytes:
    return f"✓ Lua executed [{nonce}]\n".encode()


def part_marker(nonce, cmd):
    return marker(nonce)


def done(nonce, cmd):
    """Marker followed by the agent's acknowledgement, as a real exec ends."""
    return marker(nonce) + b"OK\n"


def lua_error(message: str):
    def part(nonce, cmd):
        return f"✗ Lua error [{nonce}] {message}\n".encode()
    return part


class FramedServer:
    """Socket stand-in that answers framed requests by the rules of framing.h.

    ``handler(command)`` returns the bytes the command writes, or None for a
    command that does not finish: its reply goes out with ``release()``.
    ``chunk`` is how many bytes one recv() returns.
    """

    def __init__(self, handler, chunk: int = 65536) -> None:
        self.handler = handler
        self.chunk = chunk
        self.commands: list[str] = []
        self.out = bytearray()
        self.stuck: int | None = None
        self.closed = False

    def setsockopt(self, *args) -> None:
        pass

    def settimeout(self, *args) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        m = re.match(rb"@req (\d+) (\d+)\n", data)
        if m is None:  # any byte ends watch mode
            self.release(b"")
            return
        payload = data[m.end():]
        assert len(payload) == int(m.group(2)), "wrong length in the request header"
        cmd = payload.decode().rstrip("\n")
        self.commands.append(cmd)
        if cmd == "ping":
            reply = b"pong\n"
        else:
            reply = self.handler(cmd)
        if reply is None:
            self.stuck = int(m.group(1))
        else:
            self.out += reply + b"\x1e@done " + m.group(1) + b"\n"

    def release(self, late: bytes) -> None:
        """The stuck command writes *late* and ends, ahead of what came after it."""
        self.out[:0] = late + b"\x1e@done %d ev=3\n" % self.stuck
        self.stuck = None

    def recv(self, size: int) -> bytes:
        if not self.out:
            raise socket.timeout()
        data = bytes(self.out[:self.chunk])
        del self.out[:self.chunk]
        return data

    def close(self) -> None:
        self.closed = True


def lua_done(cmd: str, output: str = "") -> bytes:
    """What an exec command writes when its script completes."""
    nonce = re.search(r"\[([0-9a-f]{8})\]", cmd).group(1)
    return output.encode() + marker(nonce) + b"OK\n"

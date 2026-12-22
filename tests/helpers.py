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

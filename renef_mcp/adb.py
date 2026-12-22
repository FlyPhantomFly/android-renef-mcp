"""adb + raw-TCP helpers for talking to renef_server."""

from __future__ import annotations

import re
import socket
import subprocess

from renef_mcp import config


class AdbError(RuntimeError):
    pass


def run_adb(*args: str, timeout: float = 20.0) -> str:
    """Run an adb command, raise AdbError on failure. Returns stdout."""
    try:
        proc = subprocess.run(
            [config.adb_binary(), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except FileNotFoundError as e:
        raise AdbError(f"adb binary not found: {config.adb_binary()!r}") from e
    except subprocess.TimeoutExpired as e:
        raise AdbError(f"adb {' '.join(args)} timed out") from e
    if proc.returncode != 0:
        raise AdbError(f"adb {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def device_serials() -> tuple[str, ...]:
    """Serials of devices in 'device' state (always fresh: a device can be attached later)."""
    out = run_adb("devices")
    serials = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    return tuple(serials)


def target_serial() -> str:
    """Serial of the one device every tool talks to.

    RENEF_SERIAL / ANDROID_SERIAL decide.  Without them exactly one device must
    be attached: picking the first of several could deploy to, or instrument,
    the wrong phone.
    """
    configured = config.serial()
    if configured:
        return configured
    serials = device_serials()
    if not serials:
        raise AdbError(
            "No adb device in 'device' state found. Connect a device and enable USB debugging."
        )
    if len(serials) > 1:
        raise AdbError(
            f"more than one adb device is attached ({', '.join(serials)}). Set RENEF_SERIAL "
            "to the one to use in the MCP server's environment and restart the MCP client."
        )
    return serials[0]


def device_adb(*args: str, timeout: float = 20.0) -> str:
    """Run an adb command against the selected device."""
    return run_adb("-s", target_serial(), *args, timeout=timeout)


def ensure_forward() -> str:
    """Make sure tcp:<RENEF_PORT> is forwarded to the selected device's server.

    Returns a short human description of what was done. Skips entirely when
    RENEF_HOST points at a remote (non-loopback) server.  A forward on the same
    port that belongs to another device or service is an error: using it would
    instrument the wrong device, and replacing it could break someone else's.
    """
    if not config.uses_local_forward():
        return f"direct TCP mode (RENEF_HOST={config.host()}), no adb forward needed"

    serial = target_serial()
    local = f"tcp:{config.port()}"
    for line in run_adb("forward", "--list").splitlines():
        parts = line.split()
        if len(parts) < 3 or parts[1] != local:
            continue
        if parts[0] == serial and parts[2] == config.FORWARD_REMOTE:
            return f"adb forward already set: {serial} {local} -> {parts[2]}"
        raise AdbError(
            f"{local} is already forwarded to {parts[2]} on {parts[0]}, not to "
            f"renef_server on {serial}. Remove it with 'adb forward --remove {local}', "
            "or set RENEF_PORT to a free port."
        )

    run_adb("-s", serial, "forward", local, config.FORWARD_REMOTE)
    return f"adb forward set: {serial} {local} -> {config.FORWARD_REMOTE}"


def ping_server(timeout: float = 3.0) -> bool:
    """Raw protocol ping: connect to renef_server, send 'ping', expect 'pong'."""
    try:
        with socket.create_connection((config.host(), config.port()), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(b"ping\n")
            data = s.recv(64)
            return b"pong" in data
    except OSError:
        return False


def list_packages(third_party_only: bool = False) -> list[str]:
    """Installed packages via adb (no server required)."""
    args = ["shell", "pm", "list", "packages"]
    if third_party_only:
        args.append("-3")
    out = device_adb(*args, timeout=30.0)
    pkgs = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            pkgs.append(line[len("package:") :])
    return sorted(pkgs)


def list_processes(limit: int = 300) -> list[dict]:
    """Running userland processes via adb: [{'pid': int, 'name': str}, ...]."""
    out = device_adb("shell", "ps", "-A", "-o", "PID,NAME", timeout=30.0)
    procs = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^\s*(\d+)\s+(\S+)$", line)
        if not m:
            continue
        pid_s, name = m.group(1), m.group(2)
        if name.startswith("["):  # kernel thread
            continue
        procs.append({"pid": int(pid_s), "name": name})
        if len(procs) >= limit:
            break
    return procs

"""android-renef-mcp: MCP server exposing Renef to AI agents (stdio transport).

Architecture notes (important for maintenance):
- renef_server on the device is a SINGLE-CLIENT TCP server. renef-mcp keeps one
  TCP connection for everything (status commands and the instrumented session)
  and at most one attached target, all serialized by a lock.
- Tools are plain functions that block on adb and sockets. `tool()` below runs
  each one in a worker thread so the event loop keeps answering pings,
  cancellation and status while a watch or scan is running. `tool()` also carries
  the read-only/destructive MCP annotation and, on mcp 2.x, wraps a tool's own
  error text in ToolError so it still reaches the client.
- Runs on mcp 1.x (FastMCP) and 2.x (MCPServer); the import and ToolError are
  resolved with a try/except. Tests cover both via tests/mcpcompat.py.
- `exec` replies end at a completion marker the client adds; see client.py.
  Most higher-level tools are built over exec with correct Lua; a few use the
  raw server commands events/rpc/memdump (see client.py).
- Module helpers are implemented over exec with correct Lua (the upstream C
  binding's Module.list wrapper is broken: it ipairs-iterates a string).
"""

import functools
import os
import re
import time
from pathlib import Path
from typing import Optional, Union

import anyio.to_thread
try:  # mcp 2.x renamed FastMCP to MCPServer; the decorator API is unchanged.
    from mcp.server.mcpserver import MCPServer as FastMCP
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[no-redef]
from mcp.types import ToolAnnotations

from renef_mcp import adb, config
from renef_mcp import scripts as renef_scripts
from renef_mcp import techniques as technique_docs
from renef_mcp.client import MAX_FULL_SCAN_TIMEOUT, RenefError, clamp_timeout
from renef_mcp.lua import normalize_hex_pattern, quote
from renef_mcp.session import MANAGER, NoSessionError

mcp = FastMCP(
    "renef",
    instructions=(
        "Renef MCP: dynamic instrumentation for Android ARM64 (Frida-like, Lua scripting).\n"
        "Workflow: renef_status -> renef_attach(pid) or renef_spawn(package) -> "
        "renef_exec(lua) / hook tools. Read resource renef://docs/lua-api for the full "
        "Lua API (Module/Memory/Process/hook/Java/Syscall/Thread/File/OS/KCov). Renef is NOT "
        "Frida: use hook() instead of Interceptor.attach, and no Java.perform. "
        "Renef's own NativeFunction(addr[, retType[, argTypes]]) calls native code, and "
        "Interceptor.replace(lib, offset, fn) / revert(lib, offset) swap a function. "
        "Java class names use slashes, e.g. 'com/example/Class'. Use pcall() "
        "around hooks for classes that may not exist."
    ),
)


def tool(read_only: bool = False, destructive: bool = False):
    """Register a blocking function as a tool that runs in a worker thread.

    read_only/destructive become MCP tool annotations (ToolAnnotations), so a
    client can auto-approve safe calls. read_only marks a call that only observes
    (status, listing, reading memory); destructive marks one that changes the
    target or the device (writes, hooks, server lifecycle). The default is
    neither: a call with side effects that are not destructive.

    Returns the original function, so tools can call each other directly.
    """
    annotations = None
    if read_only or destructive:
        annotations = ToolAnnotations(
            readOnlyHint=read_only or None,
            destructiveHint=destructive or None,
        )

    def register(fn):
        @functools.wraps(fn)
        async def run(*args, **kwargs):
            try:
                return await anyio.to_thread.run_sync(
                    functools.partial(fn, *args, **kwargs), abandon_on_cancel=True)
            except ToolError:
                raise
            except Exception as e:
                # mcp 2.x shows the client only "Error executing tool <name>" for
                # anything but ToolError; these messages tell the agent what to do.
                raise ToolError(str(e)) from e

        mcp.tool(annotations=annotations)(run)
        return fn

    return register


MAX_OUTPUT_CHARS = 60_000
MAX_MEM_READ = 4096
LUA_API_DOC = Path(__file__).resolve().parent / "docs" / "lua-api.md"

# On-device install paths (match the upstream server's RENEF_PAYLOAD_PATH).
SERVER_BIN = "/data/local/tmp/renef_server"
SERVER_LOG = "/data/local/tmp/renef_server.log"
AGENT_BIN = "/data/local/tmp/libagent.so"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text) - limit} chars dropped]"


def _run_lua(lua_code: str, total_cap: float = 30.0) -> str:
    """exec Lua in the target; return cleaned output (raises RenefError on Lua error)."""
    is_err, text = MANAGER.exec(lua_code, total_cap=total_cap)
    if is_err:
        raise RenefError(f"Lua execution failed:\n{text}")
    return text or "(no output)"


def _require_session() -> None:
    if not MANAGER.is_active():
        raise NoSessionError(
            "No active target. Use renef_attach(pid) or renef_spawn(package) first "
            "(renef_list_processes / renef_list_apps help find targets)."
        )


def _hexdump(data: bytes, base: int) -> str:
    lines = []
    for off in range(0, len(data), 16):
        row = data[off : off + 16]
        hex_part = " ".join(f"{b:02x}" for b in row).ljust(16 * 3 - 1)
        ascii_part = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        lines.append(f"0x{base + off:016x}  {hex_part}  |{ascii_part}|")
    return "\n".join(lines)


def _format_memdump(raw: str, base: int) -> str:
    """Turn passive-memdump `SEG OK start=.. len=.. hex=..` lines into a hexdump.

    Non-SEG lines (MANIFEST, errors, END) are kept as-is above the dump so a
    partial or failed read is still legible.
    """
    chunks: dict[int, bytes] = {}
    notes = []
    for ln in raw.splitlines():
        ln = ln.strip()
        if ln.startswith("SEG OK"):
            fields = dict(
                part.split("=", 1) for part in ln.split() if "=" in part
            )
            try:
                off = int(fields.get("start", "0x0"), 16)
                chunks[off] = bytes.fromhex(fields.get("hex", ""))
            except ValueError:
                notes.append(ln)
        elif ln.startswith(("MEMDUMP_ERROR", "SEG ERR")):
            notes.append(ln)
    if not chunks:
        return raw.strip() or "(no data read)"
    data = b"".join(chunks[o] for o in sorted(chunks))
    dump = _hexdump(data, base)
    return ("\n".join(notes) + "\n" + dump) if notes else dump


def _is_offset(value: str) -> bool:
    """True when *value* is a plain decimal/0x-hex offset (not a symbol name)."""
    try:
        _to_int(value, "offset")
        return True
    except ValueError:
        return False


def _to_int(value: str, what: str) -> int:
    try:
        result = int(value, 0)  # accepts 0x.. and decimal
    except (TypeError, ValueError) as e:
        raise ValueError(f"{what} must be an integer (dec or 0x-prefixed), got {value!r}") from e
    if result < 0:
        raise ValueError(f"{what} must be non-negative, got {value!r}")
    return result


def _format_symbols(items: list, filter_sub: str, limit: int) -> str:
    if filter_sub:
        f = filter_sub.lower()
        items = [i for i in items if f in i["name"].lower()]
    total = len(items)
    shown = items[: max(1, int(limit))]
    body = "\n".join(f"0x{i['offset']:x}  {i['name']}" for i in shown)
    header = f"{total} match(es)" + (f" (showing {len(shown)})" if total > len(shown) else "")
    return _truncate(f"{header}:\n{body}" if body else f"{header}")


# ---------------------------------------------------------------------------
# status / discovery tools
# ---------------------------------------------------------------------------

def _server_reachable() -> bool:
    """Ping renef_server without disturbing the session.

    The server handles one connection at a time, so while this process holds
    one, a second connection would never be answered.
    """
    with MANAGER.try_lock(1.0) as free:
        if not free:
            return True  # another call is using the connection right now
        if MANAGER.connected():
            return bool(MANAGER.call(lambda c: c.ping()))
        return adb.ping_server()


def _status_text() -> str:
    lines = []

    try:
        serials = adb.device_serials()
        lines.append(f"adb devices: {', '.join(serials) if serials else '(none)'}")
        if config.serial():
            lines.append(f"selected device: {config.serial()}")
    except adb.AdbError as e:
        lines.append(f"adb devices: ERROR ({e})")

    if config.uses_local_forward():
        try:
            lines.append("adb forward: " + adb.ensure_forward())
        except adb.AdbError as e:
            lines.append(f"adb forward: ERROR ({e})")
    else:
        lines.append(f"adb forward: n/a (direct TCP to {config.host()})")

    try:
        reachable = _server_reachable()
        lines.append(f"renef_server ping: {'pong (reachable)' if reachable else 'NO RESPONSE'}")
        if not reachable:
            lines.append(
                "  hint: run renef_server_start. If it is already running, another client may "
                "be connected: the server handles one at a time."
            )
    except Exception as e:  # noqa: BLE001
        lines.append(f"renef_server ping: ERROR ({e})")

    if MANAGER.is_active():
        label = f"session: ACTIVE pid={MANAGER.pid} ({MANAGER.last_action})"
        with MANAGER.try_lock(1.0) as free:
            if not free:
                lines.append(f"{label} busy with another call")
            else:
                try:
                    out = _run_lua("print('alive ' .. OS.getpid())", total_cap=10.0)
                    lines.append(f"{label} eval-check: {out}")
                    waiting = MANAGER.call(lambda c: c.pending_events)
                    if waiting:
                        lines.append(f"hook output waiting: {waiting} line(s), read with renef_events")
                except Exception as e:  # noqa: BLE001
                    lines.append(f"{label} but eval failed: {e}")
    else:
        lines.append("session: none (use renef_attach or renef_spawn)")

    return "\n".join(lines)


@tool(read_only=True)
def renef_status() -> str:
    """Check the whole chain: adb device, adb port forward, renef_server reachability
    (ping/pong), and active target session. Start here."""
    return _status_text()


@tool(read_only=True)
def renef_list_apps(third_party_only: bool = False) -> str:
    """List installed packages on the device (via adb, no session needed).
    Set third_party_only=true to skip system packages."""
    pkgs = adb.list_packages(third_party_only=third_party_only)
    if not pkgs:
        return "(no packages matched)"
    return _truncate(f"{len(pkgs)} packages:\n" + "\n".join(pkgs))


@tool(read_only=True)
def renef_list_processes() -> str:
    """List running userland processes (pid + name) on the device, for renef_attach."""
    procs = adb.list_processes()
    if not procs:
        return "(no processes found)"
    return _truncate(
        f"{len(procs)} processes:\n"
        + "\n".join(f"{p['pid']:>7}  {p['name']}" for p in procs)
    )


# ---------------------------------------------------------------------------
# server lifecycle tools (adb only, no session needed)
# ---------------------------------------------------------------------------

def _parse_md5sums(text: str) -> dict[str, str]:
    """Parse `md5sum` output, tolerating the binary-mode `*path` form."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            # binary mode is "hash *path" (star BEFORE the path); be lenient
            # and also tolerate a trailing star from other implementations.
            out[parts[1].lstrip("*").rstrip("*")] = parts[0]
    return out


def _extract_archive_legacy(tf, dest: Path) -> None:
    """Safe extraction for Python 3.10.0-3.10.11 / 3.11.0-3.11.3 (no PEP 706)."""
    root = dest.resolve()
    for member in tf.getmembers():
        target = (root / member.name).resolve()
        if (not str(target).startswith(str(root) + os.sep)
                or member.issym() or member.islnk() or member.isdev()):
            raise RenefError(f"unsafe archive member: {member.name}")
    tf.extractall(dest)


def _package_version() -> str:
    """This package's version (used to locate the matching binaries release)."""
    from renef_mcp import __version__

    return __version__


def _download_binaries() -> Path:
    """Fetch the pinned, CI-built renef binaries for this package version.

    Trust chain: the binaries are built by this repo's GitHub Actions from the
    renef source pinned in ``renef_mcp/BINARIES_PIN``, attached to the release
    matching this package version, and verified here against the SHA256SUMS.txt
    published alongside them.
    """
    import hashlib
    import shutil
    import tarfile
    import urllib.error
    import urllib.request

    tag = "v" + _package_version()
    cache = Path.home() / ".cache" / "android-renef-mcp" / tag
    server_bin, agent_bin = cache / "renef_server", cache / "libagent.so"
    tarball, sums = cache / "renef-android-arm64.tar.gz", cache / "SHA256SUMS.txt"
    base = f"https://github.com/FlyPhantomFly/android-renef-mcp/releases/download/{tag}"

    def _fetch(dest: Path) -> None:
        url = f"{base}/{dest.name}"
        part = dest.with_name(dest.name + ".part")
        try:
            with urllib.request.urlopen(url, timeout=180) as resp, open(part, "wb") as f:
                shutil.copyfileobj(resp, f)
        except urllib.error.HTTPError as e:
            raise RenefError(
                f"could not download {url} (HTTP {e.code}). If release {tag} is not "
                "published yet, build Renef and use source='build'."
            ) from e
        except OSError as e:
            raise RenefError(f"could not download {url} ({e})") from e
        os.replace(part, dest)

    def _sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _expected_hash() -> str | None:
        hashes = _parse_md5sums(sums.read_text(encoding="utf-8"))
        return next((v for k, v in hashes.items() if k.endswith(tarball.name)), None)

    cache.mkdir(parents=True, exist_ok=True)
    if not (tarball.is_file() and sums.is_file() and _sha256(tarball) == _expected_hash()):
        _fetch(tarball)
        _fetch(sums)

    actual, expected = _sha256(tarball), _expected_hash()
    if not expected or actual != expected:
        shutil.rmtree(cache, ignore_errors=True)
        raise RenefError(
            "downloaded renef-android-arm64.tar.gz failed SHA256 verification "
            f"(sha256 {actual}, expected {expected or 'none'}); refusing to deploy"
        )

    # Always extract again from the archive that was just verified. Extracted
    # files left in the cache have no checksum of their own, and they run as
    # root on the device.
    server_bin.unlink(missing_ok=True)
    agent_bin.unlink(missing_ok=True)
    with tarfile.open(tarball) as tf:
        try:
            tf.extractall(cache, filter="data")  # PEP 706, Python >= 3.12 / backports
        except TypeError:
            _extract_archive_legacy(tf, cache)
    if not (server_bin.is_file() and agent_bin.is_file()):
        shutil.rmtree(cache, ignore_errors=True)
        raise RenefError("downloaded archive did not contain renef_server and libagent.so")
    return cache


def _resolve_bin_dir(source: str) -> tuple[Path, str]:
    """Where the deployable binaries live, per ``source`` mode. Returns (dir, how)."""
    if source == "download":
        # An explicit download request must not be silently overridden by
        # RENEF_BIN_DIR (documented as "always download").
        return _download_binaries(), "downloaded pinned CI build"
    env = os.environ.get("RENEF_BIN_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve(), "RENEF_BIN_DIR"
    local = config.renef_home() / "build" / "android"
    if (local / "renef_server").is_file() and source in ("auto", "build"):
        return local, "local build"
    if source == "auto":
        return _download_binaries(), "downloaded pinned CI build"
    raise FileNotFoundError(
        f"no local renef build at {local} and source='build' requires one "
        f"(cd {config.renef_home()} && make, or set RENEF_BIN_DIR)"
    )


def _server_pid() -> str:
    """Pid(s) of renef_server, "" when it is not running. Raises AdbError when
    the device could not be asked: that is not the same as "not running"."""
    # pidof exits 1 when nothing matches; only real adb failures should raise.
    return adb.device_adb("shell", "pidof renef_server || true").strip()


@tool(destructive=True)
def renef_server_deploy(source: str = "auto") -> str:
    """Push the built renef_server + libagent.so to the device, set permissions
    and the SELinux context the agent needs, and verify by md5.
    source="auto" (default): prefer a local build (RENEF_BIN_DIR, else
    <RENEF_HOME>/build/android); if none exists, download the pinned CI-built
    binaries from this package's GitHub release and SHA256-verify them.
    source="build": require the local build. source="download": always download."""
    source = str(source).strip().lower()
    if source not in ("auto", "build", "download"):
        raise ValueError("source must be 'auto', 'build' or 'download'")
    import hashlib

    bdir, how = _resolve_bin_dir(source)
    server = bdir / "renef_server"
    agent = bdir / "libagent.so"
    for path in (server, agent):
        if not path.is_file():
            raise FileNotFoundError(
                f"{path} not found (source={source}, resolved via {how}). "
                "Build Renef first (cd <RENEF_HOME> && make) or use source='download'."
            )
    adb.device_adb("push", str(server), SERVER_BIN + ".new", timeout=120)
    adb.device_adb("push", str(agent), AGENT_BIN + ".new", timeout=120)
    try:
        adb.device_adb(
            "shell",
            f"su -c 'mv -f {SERVER_BIN}.new {SERVER_BIN} && "
            f"mv -f {AGENT_BIN}.new {AGENT_BIN} && "
            f"chmod 755 {SERVER_BIN} && chmod 777 {AGENT_BIN} && "
            f"chcon u:object_r:app_data_file:s0 {AGENT_BIN} && "
            f"chcon u:object_r:shell_data_file:s0 {SERVER_BIN}'",
            timeout=60,
        )
    finally:
        try:
            adb.device_adb("shell", f"rm -f {SERVER_BIN}.new {AGENT_BIN}.new", timeout=15)
        except adb.AdbError:
            pass

    def _local_md5(path: Path) -> str:
        h = hashlib.md5()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    remote = adb.device_adb("shell", f"su -c 'md5sum {SERVER_BIN} {AGENT_BIN}'", timeout=60)
    hashes = _parse_md5sums(remote)
    results = []
    for local, remote_path in ((server, SERVER_BIN), (agent, AGENT_BIN)):
        got = hashes.get(remote_path, "")
        if got == _local_md5(local):
            results.append(f"{remote_path}: md5 verified")
        else:
            results.append(f"{remote_path}: MD5 MISMATCH (got {got or 'none'})")
    results.append(f"agent path {AGENT_BIN} matches this build's RENEF_PAYLOAD_PATH")
    results.append(f"binaries: {how} ({bdir})")
    try:
        ctx = adb.device_adb("shell", f"su -c 'ls -Z {AGENT_BIN}'", timeout=15).split()[0]
        if "app_data_file" not in ctx:
            results.append(f"WARNING: agent context is {ctx}; targets may not be able to map it")
        else:
            results.append(f"agent context: {ctx}")
    except adb.AdbError:
        pass
    if not all("verified" in r for r in results[:2]):
        raise RenefError("deploy verification failed:\n" + "\n".join(results))
    return "\n".join(results)


@tool(destructive=True)
def renef_server_start() -> str:
    """Start renef_server on the device as root (idempotent) and set up the adb
    port forward. Verifies with a ping."""
    forward = adb.ensure_forward()
    pid = _server_pid()
    if pid:
        reachable = _server_reachable()
        return (f"renef_server already running (pid {pid}, "
                f"{'reachable' if reachable else 'NO RESPONSE to ping'}); {forward}")
    # One shell string: adb joins argv with spaces, so `su -c` must receive a
    # single quoted payload or it only takes the first word as the command.
    adb.device_adb("shell", f"su -c 'nohup {SERVER_BIN} > {SERVER_LOG} 2>&1 &'", timeout=30)
    time.sleep(0.8)
    pid = _server_pid()
    if not pid:
        raise RenefError(
            f"renef_server did not start (no pid). Check the log: adb shell \"su -c 'tail {SERVER_LOG}'\" "
            "or renef_server_logs. Is the device rooted?"
        )
    reachable = adb.ping_server()
    status = "reachable" if reachable else "started but ping failed (may still be binding)"
    return f"renef_server started (pid {pid}, {status}); {forward}"


@tool(destructive=True)
def renef_server_stop() -> str:
    """Stop renef_server on the device (kill as root). Closes the current session."""
    pid = _server_pid()
    if not pid:
        MANAGER.disconnect()
        return "renef_server is not running"
    adb.device_adb("shell", f"su -c 'kill -9 {pid}'", timeout=30)
    deadline = time.monotonic() + 3.0
    while (left := _server_pid()) and time.monotonic() < deadline:
        time.sleep(0.1)
    if left:
        return f"kill sent to pid {pid} but it is still running"
    # After the kill, not before: a running watch or exec holds the session
    # lock, and losing the connection is what ends it.
    MANAGER.disconnect()
    return f"renef_server (pid {pid}) stopped; session closed"


@tool(destructive=True)
def renef_server_restart() -> str:
    """Restart renef_server on the device (stop, then start with port forward).
    Closes the current session: attach or spawn again afterwards."""
    stopped = renef_server_stop()
    if "not running" not in stopped and "still running" not in stopped:
        time.sleep(0.5)
    return stopped + "\n" + renef_server_start()


@tool(read_only=True)
def renef_server_logs(lines: int = 60) -> str:
    """Tail the renef_server log from the device (last <lines> lines, default 60)."""
    lines = max(1, min(int(lines), 500))
    adb.target_serial()  # report a missing or ambiguous device as such
    try:
        out = adb.device_adb("shell", "tail", "-n", str(lines), SERVER_LOG, timeout=30)
    except adb.AdbError:
        try:
            out = adb.device_adb("shell", "tail", "-n", str(lines),
                              "/data/local/tmp/renef.log", timeout=30)
        except adb.AdbError as e:
            raise RenefError(
                f"could not read the server log ({e}). If the server was started "
                "manually without redirection, there is no log file."
            ) from e
    return _truncate(out.strip() or "(log file is empty)")


# ---------------------------------------------------------------------------
# session tools
# ---------------------------------------------------------------------------

@tool(destructive=True)
def renef_attach(pid: int) -> str:
    """Attach to a running process and inject the renef agent.
    If attach is accepted but the agent never answers (Failed to connect to agent)
    and the app restarts with a new pid, injection failed inside the app: often a
    root-hiding module (e.g. SUSFS sus_path) hides /data/local/tmp, where the agent
    library lives."""
    with MANAGER.lock:
        return _attach(int(pid))


def _attach(pid: int) -> str:
    try:
        new_pid = MANAGER.attach(int(pid))
    except (RenefError, OSError):
        MANAGER.disconnect()
        raise
    # verify the agent responds so failures surface immediately
    try:
        _run_lua(f"print('attached ok, pid={new_pid}')")
    except Exception as e:
        MANAGER.disconnect()
        raise RenefError(
            f"attach({pid}) was accepted but agent eval failed - injection may have failed: {e}\n"
            "If the app restarted with a new pid, it crashed during injection. Check that "
            "/data/local/tmp is visible to apps (root-hiding modules such as SUSFS can hide "
            "it) and look for a SIGTRAP in 'adb logcat -b crash'."
        ) from e
    return f"attached to pid {new_pid}. Use renef_exec to run Lua in it."


@tool(destructive=True)
def renef_spawn(package: str, hold: bool = False) -> str:
    """Spawn an app by package name, gated at startup (ptrace pause), inject the agent.
    The first renef_exec auto-resumes the gated process; renef_resume resumes it
    without running a script.
    hold=true keeps the gate closed until renef_resume, so several renef_exec /
    renef_hook_* calls can run against the still-paused process (e.g. install all
    hooks before any app code runs). Nothing resumes it but renef_resume."""
    package = package.strip()
    if not package:
        raise ValueError("package must not be empty")
    try:
        new_pid = MANAGER.spawn(package, hold=hold)
    except (RenefError, OSError):
        MANAGER.disconnect()
        raise
    if hold:
        return (
            f"spawned {package} (pid {new_pid}, gated and held at startup). "
            "Run renef_exec / renef_hook_* against the paused process, then "
            "renef_resume to let it run. renef_exec will NOT auto-resume while held."
        )
    return (
        f"spawned {package} (pid {new_pid}, gated at startup). "
        "Run renef_exec to deliver a script; it auto-resumes the process. "
        "Use renef_resume to resume without running a script."
    )


@tool()
def renef_resume() -> str:
    """Resume a spawn-gated process (after renef_spawn)."""
    def _resume(client) -> str:
        return client.resume()

    out = str(MANAGER.call(_resume))
    return out or "(no response from server)"


@tool()
def renef_disconnect() -> str:
    """Close the current target session (does not kill the target process).
    Hooks stay active in the app: remove native ones with renef_unhook("all")
    first. All hooks are removed on the next attach/spawn or a server stop."""
    was = MANAGER.is_active()
    MANAGER.disconnect()
    return "session closed" if was else "no session was open"


# ---------------------------------------------------------------------------
# execution tools
# ---------------------------------------------------------------------------

@tool()
def renef_exec(lua: str, timeout: float = 30.0) -> str:
    """Execute Lua code in the target process and return print() output.
    Main tool. Examples: "print(Module.list())",
    "print(Memory.readString(Module.find('libc.so') + 1, 3))".
    timeout: seconds to wait for the script to finish (1-600). A script that
    times out keeps running in the target.
    Multi-line Lua is fine. See resource renef://docs/lua-api for the full API."""
    _require_session()
    return _truncate(_run_lua(lua, total_cap=clamp_timeout(timeout)))


@tool()
def renef_load_script(path: str, timeout: float = 60.0) -> str:
    """Load a Lua script file from the MCP host machine and run it in the target.
    timeout: seconds to wait for it to finish (1-600)."""
    _require_session()
    limit = clamp_timeout(timeout)
    is_err, text = MANAGER.with_target(lambda c: c.load_script(path, total_cap=limit))
    if is_err:
        raise RenefError(f"script failed:\n{text}")
    return _truncate(text or "(script ran, no output)")


# ---------------------------------------------------------------------------
# memory tools
# ---------------------------------------------------------------------------

@tool(read_only=True)
def renef_mem_scan(pattern: str, module: str = "", timeout: float = 60.0) -> str:
    """Scan memory for a hex pattern. Prefer module="libfoo.so": it uses Lua
    Memory.search and supports spaces and ?? wildcards (e.g. "CA FE ?? BE").
    Without module, the upstream full-process scan is used: compact hex only, and a
    large app can take tens of seconds.
    timeout: seconds to wait for the result (up to 120 without module, 600 with)."""
    _require_session()
    # Validate locally: the upstream ms command silently corrupts spaced or
    # wildcard patterns instead of rejecting them.
    normalize_hex_pattern(pattern, wildcards=bool(module.strip()))

    limit = clamp_timeout(timeout) if module.strip() else clamp_timeout(
        timeout, MAX_FULL_SCAN_TIMEOUT)
    raw = str(MANAGER.with_target(lambda c: c.memscan(pattern, module, timeout=limit)))
    return _truncate(raw.strip() or "(no matches)")


@tool(read_only=True)
def renef_mem_read(addr: str, size: int = 64) -> str:
    """Read bytes from target memory and return a hexdump. addr accepts decimal or 0x-hex.
    size is capped at 4096 bytes."""
    _require_session()
    address = _to_int(addr, "addr")
    size = max(1, min(int(size), MAX_MEM_READ))
    return _mem_read_impl(address, size)


# Memory.read* dereferences any address it is given, and a bad one kills the app.
# readable(addr, size) says how many bytes from addr on can be read, up to size.
# The top byte of a pointer is a tag (heap pointers have one) and not in the map.
_READABLE_LUA = """
local ranges = Process.enumerateRanges() or {}
local function untag(a) return a & 0x00ffffffffffffff end
local function readable(addr, size)
  local first = untag(addr)
  local p = first
  for _, r in ipairs(ranges) do
    if p >= r.start and p < r['end'] then
      if r.perms:sub(1, 1) ~= 'r' then break end
      p = r['end']
      if p - first >= size then return size end
    end
  end
  return p - first
end
"""


def _mem_read_impl(address: int, size: int) -> str:
    is_err, text = MANAGER.exec(
        _READABLE_LUA +
        f"local data = readable(0x{address:x}, {size}) == {size} and Memory.read("
        f"0x{address:x}, {size}); "
        "if not data then print('__MEMFAIL__') else "
        "local hex = ''; for i = 1, #data do hex = hex .. string.format('%02x', string.byte(data, i)) end; "
        "print(hex) end",
        total_cap=15.0,
    )
    if is_err:
        raise RenefError(f"Memory.read failed: {text}")
    hex_text = text.strip().splitlines()[-1] if text.strip() else ""
    if not hex_text or "__MEMFAIL__" in hex_text:
        raise RenefError(f"could not read {size} bytes at 0x{address:x} (unmapped or protected?)")
    hex_text = "".join(hex_text.split())
    try:
        data = bytes.fromhex(hex_text)
    except ValueError as e:
        raise RenefError(f"bad hex response from agent: {hex_text[:64]!r}") from e
    return _hexdump(data[:size], address)


@tool(read_only=True)
def renef_mem_read_value(addr: str, size: int = 4, signed: bool = False) -> str:
    """Read an integer from target memory. size: 1, 2, 4 or 8 bytes (unsigned unless signed=true)."""
    _require_session()
    address = _to_int(addr, "addr")
    size = int(size)
    if size not in (1, 2, 4, 8):
        raise ValueError("size must be 1, 2, 4 or 8")
    lua = (
        _READABLE_LUA +
        f"local v = readable(0x{address:x}, {size}) == {size} and "
        f"Memory.readU{size * 8}(0x{address:x}); print(v or '__NIL__')"
    )
    out = _run_lua(lua, total_cap=10.0)
    val_s = out.strip().splitlines()[-1] if out.strip() else "__NIL__"
    if "__NIL__" in val_s:
        raise RenefError(f"could not read {size}B at 0x{address:x} (unmapped or protected?)")
    try:
        value = int(val_s)
    except ValueError as e:
        raise RenefError(f"unexpected agent response: {val_s!r}") from e
    # Lua integers are signed 64-bit, so the agent prints large U64 values as
    # negative. Work from the raw bits.
    bits = size * 8
    raw = value & ((1 << bits) - 1)
    value = raw - (1 << bits) if signed and raw >> (bits - 1) else raw
    return f"{addr} ({size}B) = {value} (0x{raw:x})"


@tool(read_only=True)
def renef_mem_read_string(addr: str, max_len: int = 256) -> str:
    """Read a NUL-terminated C string from target memory."""
    _require_session()
    address = _to_int(addr, "addr")
    max_len = max(1, min(int(max_len), 65536))
    out = _run_lua(
        _READABLE_LUA +
        f"local n = readable(0x{address:x}, {max_len}); "
        f"local s = n > 0 and Memory.readString(0x{address:x}, n); if s then print(s) else print('__NIL__') end",
        total_cap=10.0,
    )
    if "__NIL__" in out:
        raise RenefError(f"could not read string at 0x{address:x} (unmapped or protected?)")
    return out


_POINTER_CHAIN_LUA = _READABLE_LUA + """
local module, start, offsets, size = %s
local function where(addr)
  local a, first = untag(addr), {}
  for _, r in ipairs(ranges) do
    if r.path and r.path:sub(1, 1) == '/' and not first[r.path] then first[r.path] = r.start end
    if a >= r.start and a < r['end'] then
      if not r.path or r.path == '' then return '' end
      if r.path:sub(1, 1) ~= '/' then return '  ' .. r.path end
      return string.format('  %%s+0x%%x', r.path:match('[^/]*$'), a - first[r.path])
    end
  end
  return ''
end
local addr = start
if module then
  local base = Module.find(module)
  if not base then print('FAIL module ' .. module .. ' is not loaded'); return end
  addr = base + start
end
if #offsets == 0 then offsets = {0} end
for _, offset in ipairs(offsets) do
  if readable(addr, 8) < 8 then
    print(string.format('FAIL cannot read a pointer at 0x%%x', addr)); return
  end
  local value = Memory.readU64(addr)
  print(string.format('0x%%x%%s -> 0x%%x', addr, where(addr), value))
  addr = value + offset
end
print(string.format('END 0x%%x%%s', addr, where(addr)))
local n = readable(addr, size)
if n == 0 then print('FAIL nothing readable at the end of the chain'); return end
print('DATA ' .. Memory.read(addr, n):gsub('.', function(c) return string.format('%%02x', c:byte()) end))
"""


@tool(read_only=True)
def renef_pointer_chain(base: str, offsets: Optional[list[Union[int, str]]] = None,
                        size: int = 16) -> str:
    """Follow a chain of 64-bit pointers in one call and hexdump what is at its end.
    base: an address, or "libfoo.so+0x1234". The pointer at base is read, offsets[0]
    is added and the pointer there is read, and so on; the last offset is added but
    not followed, so [0x10, 0x8] ends at [[base] + 0x10] + 0x8. No offsets: where the
    pointer at base points. Offsets are integers or strings, and may be negative.
    Shows each step, with library+offset where there is one. A null or bad pointer
    stops the chain and is reported; it does not crash the target.
    size: bytes to dump at the end, up to 4096."""
    _require_session()
    module, plus, offset = base.strip().rpartition("+")
    if plus:
        start = _to_int(offset.strip(), "base offset")
        name = quote(module.strip())
    else:
        start, name = _to_int(base, "base"), "nil"
    steps = []
    for value in offsets or []:
        try:
            steps.append(int(value, 0) if isinstance(value, str) else int(value))
        except ValueError as e:
            raise ValueError(
                f"offsets must be integers (dec or 0x-prefixed), got {value!r}") from e
    if len(steps) > 32:
        raise ValueError("at most 32 offsets")
    size = max(1, min(int(size), MAX_MEM_READ))
    out = _run_lua(
        _POINTER_CHAIN_LUA % f"{name}, 0x{start:x}, {{{', '.join(map(str, steps))}}}, {size}",
        total_cap=20.0)
    shown: list[str] = []
    for line in out.splitlines():
        kind, _, rest = line.partition(" ")
        if kind == "FAIL":
            raise RenefError("\n".join(["pointer chain stopped: " + rest, *shown]))
        if kind == "END":
            end = int(rest.split()[0], 16)
            shown.append(f"end: {rest}")
        elif kind == "DATA":
            shown.append(_hexdump(bytes.fromhex(rest), end))
        else:
            shown.append(line)
    return "\n".join(shown)


@tool(destructive=True)
def renef_mem_write(addr: str, hex_bytes: str) -> str:
    """Write raw bytes to target memory. hex_bytes: hex string, spaces allowed, e.g. "1F 20 03 D5"."""
    _require_session()
    address = _to_int(addr, "addr")
    clean = "".join(hex_bytes.split())
    if clean.startswith(("0x", "0X")):
        clean = clean[2:]  # only a single leading prefix; bytes.fromhex validates the rest
    if not clean or len(clean) % 2 != 0:
        raise ValueError("hex_bytes must be a non-empty even-length hex string")
    try:
        data = bytes.fromhex(clean)
    except ValueError as e:
        raise ValueError(f"invalid hex: {e}") from e
    lua_bytes = "".join(f"\\x{b:02x}" for b in data)
    is_err, text = MANAGER.exec(
        f"local ok = Memory.write(0x{address:x}, \"{lua_bytes}\"); print(ok and 'WROTE' or '__WFAIL__')",
        total_cap=10.0,
    )
    if is_err or "__WFAIL__" in text:
        raise RenefError(f"write failed at 0x{address:x}: {text}")
    return f"wrote {len(data)} bytes at {addr}"


@tool(destructive=True)
def renef_mem_write_value(addr: str, value: Union[int, str], size: int = 4) -> str:
    """Write an integer to target memory. size: 1, 2, 4 or 8 bytes.
    value is unsigned; pass values above 2^53 as a string ("0xffffffffffffffff"),
    because some clients round large JSON numbers."""
    _require_session()
    address = _to_int(addr, "addr")
    value = _to_int(value, "value") if isinstance(value, str) else int(value)
    size = int(size)
    if size not in (1, 2, 4, 8):
        raise ValueError("size must be 1, 2, 4 or 8")
    bits = size * 8
    if not (0 <= value < (1 << bits)):
        raise ValueError(f"value does not fit in {size} byte(s) as unsigned")
    # Lua integers are signed 64-bit; a larger decimal literal becomes a float.
    lua_value = value - (1 << 64) if value >> 63 else value
    # Memory.writeU* returns nothing on success (raw dereference) - verify by reading back
    lua = (
        f"Memory.writeU{bits}(0x{address:x}, {lua_value}); "
        f"print('VERIFY ' .. string.format('0x%x', Memory.readU{bits}(0x{address:x})))"
    )
    is_err, text = MANAGER.exec(lua, total_cap=10.0)
    match = re.search(r"(?m)^VERIFY 0x([0-9a-f]+)$", text)
    if is_err or match is None or int(match.group(1), 16) != value:
        raise RenefError(
            f"write_value failed at 0x{address:x} (read back {text.strip()!r}, "
            f"expected 0x{value:x}) - target may have crashed or memory is not writable"
        )
    return f"wrote {value} (0x{value:x}) as {size}B at {addr} (verified)"


@tool(destructive=True)
def renef_mem_patch(addr: str, hex_bytes: str) -> str:
    """Write raw bytes to target memory using Memory.patch, which handles
    mprotect internally (works on read-only code pages that renef_mem_write
    cannot touch). hex_bytes: hex string, spaces allowed."""
    _require_session()
    address = _to_int(addr, "addr")
    clean = "".join(hex_bytes.split())
    if clean.startswith(("0x", "0X")):
        clean = clean[2:]  # only a single leading prefix; bytes.fromhex validates the rest
    if not clean or len(clean) % 2 != 0:
        raise ValueError("hex_bytes must be a non-empty even-length hex string")
    try:
        data = bytes.fromhex(clean)
    except ValueError as e:
        raise ValueError(f"invalid hex: {e}") from e
    lua_bytes = "".join(f"\\x{b:02x}" for b in data)
    is_err, text = MANAGER.exec(
        f"local ok = Memory.patch(0x{address:x}, \"{lua_bytes}\"); print(ok and 'PATCHED' or '__PFAIL__')",
        total_cap=10.0,
    )
    if is_err or "__PFAIL__" in text:
        raise RenefError(f"patch failed at 0x{address:x}: {text}")
    return f"patched {len(data)} bytes at {addr}"


# ---------------------------------------------------------------------------
# module tools
# ---------------------------------------------------------------------------

@tool(read_only=True)
def renef_module_list() -> str:
    """List loaded modules/libraries in the target process (base address, name, path)."""
    _require_session()

    def _list(client):
        return client.module_list()

    mods = MANAGER.with_target(_list)
    if not mods:
        return "(no modules)"
    return _truncate(
        f"{len(mods)} modules:\n"
        + "\n".join(f"0x{m['base']:016x}  {m['name']}" for m in mods)
    )


@tool(read_only=True)
def renef_module_find(name: str) -> str:
    """Get the base address of a loaded module, e.g. renef_module_find("libc.so")."""
    _require_session()

    def _find(client):
        return client.module_find(name.strip())

    base = MANAGER.with_target(_find)
    if base is None:
        return f"module {name!r} not found (check name with renef_module_list)"
    return f"{name} base = 0x{base:x}"


@tool(read_only=True)
def renef_module_exports(name: str, filter: str = "", limit: int = 200) -> str:
    """List exported symbols of a module. Use filter to substring-match names, limit to cap output."""
    _require_session()

    def _exports(client):
        return client.module_exports(name.strip())

    items = MANAGER.with_target(_exports)
    if not items:
        return f"no exports for {name!r}"
    return _format_symbols(items, filter, int(limit))


@tool(read_only=True)
def renef_module_symbols(name: str, filter: str = "", limit: int = 200) -> str:
    """List all symbols (including non-exported) of a module. filter/limit as in renef_module_exports."""
    _require_session()

    def _symbols(client):
        return client.module_symbols(name.strip())

    items = MANAGER.with_target(_symbols)
    if not items:
        return f"no symbols for {name!r}"
    return _format_symbols(items, filter, int(limit))


@tool(read_only=True)
def renef_find_export(lib: str, pattern: str) -> str:
    """Find exported symbols of a module by glob pattern (Module.findExportByName).
    pattern uses * and ? wildcards; no wildcard means an exact name. Returns each
    match with its offset and absolute address, e.g.
    renef_find_export("libc.so", "pthread_*")."""
    _require_session()
    lua = (
        f"local base = Module.find({quote(lib.strip())}); "
        f"local r = Module.findExportByName({quote(lib.strip())}, {quote(pattern.strip())}); "
        "if not r or #r == 0 then print('__NONE__') else "
        "for _, e in ipairs(r) do "
        "print(string.format('0x%x  %s  (0x%x)', e.offset, e.name, (base or 0) + e.offset)) "
        "end end"
    )
    out = _run_lua(lua, total_cap=20.0)
    if "__NONE__" in out:
        return f"no export of {lib!r} matches {pattern!r}"
    return _truncate(out)


@tool(read_only=True)
def renef_disassemble(addr: str, count: int = 16) -> str:
    """Disassemble instructions at an absolute address (Module.disassemble).
    addr is absolute (use renef_module_find + offset, or a hooked address).
    count is capped at 256 here (1024 in the agent). Returns address, bytes size,
    mnemonic and operands per instruction."""
    _require_session()
    address = _to_int(addr, "addr")
    count = max(1, min(int(count), 256))
    lua = (
        f"local ins = Module.disassemble(0x{address:x}, {count}); "
        "if not ins then print('__NONE__') else "
        "for _, i in ipairs(ins) do "
        "print(string.format('0x%x  %-8s %s', i.address, i.mnemonic, i.op_str)) "
        "end end"
    )
    out = _run_lua(lua, total_cap=20.0)
    if "__NONE__" in out:
        return f"could not disassemble at {addr} (unreadable or not mapped)"
    return _truncate(out)


@tool(read_only=True)
def renef_memory_map(filter: str = "") -> str:
    """List the target's memory ranges (Process.enumerateRanges): start-end, size,
    perms and the mapped path. filter substring-matches the path (e.g. "libc").
    Use it to find where a library is mapped and which pages are writable/exec."""
    _require_session()
    lua = (
        "local r = Process.enumerateRanges(); "
        "if not r then print('__NONE__') else "
        "for _, m in ipairs(r) do "
        "print(string.format('0x%x-0x%x %6dK %s %s', m.start, m['end'], "
        "math.floor(m.size/1024), m.perms, tostring(m.path or ''))) end end"
    )
    out = _run_lua(lua, total_cap=30.0)
    if "__NONE__" in out:
        return "(no ranges)"
    lines = out.splitlines()
    if filter.strip():
        f = filter.strip().lower()
        lines = [ln for ln in lines if f in ln.lower()]
    return _truncate("\n".join(lines) or f"(no range matches {filter!r})")


@tool(read_only=True)
def renef_memdump(pid: int, start: str = "", size: int = 0) -> str:
    """Passively read another process's memory over /proc/<pid>/mem, with NO
    injection and no attach (needs only renef_server running as root).
    With no start: list that pid's memory map (to find ranges). With start+size:
    return a hexdump of that range (size capped at 1 MiB). pid comes from
    renef_list_processes."""
    pid = int(pid)
    if pid <= 0:
        raise ValueError("pid must be positive")
    if not str(start).strip():
        raw = MANAGER.call(lambda c: c.memdump(pid, "--maps"))
        return _truncate(str(raw) or "(no maps)")
    begin = _to_int(start, "start")
    size = int(size)
    if not (0 < size <= 1024 * 1024):
        raise ValueError("size must be 1..1048576 bytes")
    spec = f"{begin:x}-{begin + size:x}"
    raw = str(MANAGER.call(lambda c: c.memdump(pid, spec)))
    return _truncate(_format_memdump(raw, begin))


@tool(read_only=True)
def renef_sections(lib: str) -> str:
    """List ELF sections of a loaded library (upstream `sec` command)."""
    _require_session()
    return _truncate(str(MANAGER.with_target(lambda c: c.sections(lib))))


@tool(read_only=True)
def renef_hook_generate(lib: str, symbol_or_offset: str = "") -> str:
    """Generate a ready-to-run Lua hook template (upstream `hookgen` command).
    With an exported symbol it resolves the offset first (needs a session):
    renef_hook_generate("libc.so", "fopen") or renef_hook_generate("libc.so", "0x1a2b3").
    Symbols are resolved here because upstream's hookgen treats a leading-hex
    symbol such as "fopen" as offset 0xf."""
    _require_session()
    selector = symbol_or_offset.strip()
    if selector and not _is_offset(selector):
        # Upstream's `hookgen <lib> <selector>` first tries sscanf("%x"), so a
        # symbol whose name starts with hex digits ("fopen" -> 0xf) is silently
        # taken as an offset. Resolve exported symbols to an explicit offset.
        def _resolve(client):
            return client.module_exports(lib.strip())

        matches = MANAGER.with_target(_resolve)
        match = next((i for i in matches if i.get("name") == selector), None)
        if match is None:
            raise RenefError(
                f"symbol {selector!r} is not exported by {lib!r}; use an offset "
                "or check renef_module_exports")
        selector = f"0x{match['offset']:x}"
    return _truncate(str(MANAGER.with_target(lambda c: c.hookgen(lib, selector))))


@tool(read_only=True)
def renef_framework_detect() -> str:
    """Detect the app framework (Flutter, React Native, Unity, Xamarin,
    Cordova/Ionic) by checking for its characteristic libraries. Needs a session."""
    _require_session()
    lua = """
local frameworks = {
    flutter = {"libflutter.so", "libapp.so"},
    react_native = {"libhermes.so", "libreactnativejni.so", "libreactnative.so"},
    unity = {"libunity.so", "libil2cpp.so"},
    xamarin = {"libmono-android.so", "libmono.so", "libmonodroid.so"},
    cordova = {"libcordova.so"},
}
local detected = {}
for framework, libs in pairs(frameworks) do
    for _, lib in ipairs(libs) do
        local base = Module.find(lib)
        if base then
            detected[framework] = detected[framework] or {}
            table.insert(detected[framework], string.format("%s @ 0x%x", lib, base))
        end
    end
end
if next(detected) == nil then
    print("Framework: native (no framework libraries found)")
else
    for framework, libs in pairs(detected) do
        print("Framework: " .. framework)
        for _, line in ipairs(libs) do print("  - " .. line) end
    end
end
"""
    return _truncate(_run_lua(lua, total_cap=20.0))


# ---------------------------------------------------------------------------
# hook tools
# ---------------------------------------------------------------------------

def _callback_table(on_enter: str, on_leave: str, caller: str = "",
                    async_: bool = False) -> str:
    """Lua table for hook(). The newline before `end` keeps a trailing `--`
    comment in a callback from swallowing it."""
    fields = []
    if on_enter.strip():
        fields.append(f"onEnter = function(args) {on_enter}\nend")
    if on_leave.strip():
        fields.append(f"onLeave = function(retval) {on_leave}\nend")
    if caller.strip():
        fields.append(f"caller = {quote(caller.strip())}")
    if async_:
        fields.append("async = true")
    return "{ " + ", ".join(fields) + " }"


@tool(destructive=True)
def renef_hook_native(lib: str, offset: str, on_enter: str = "", on_leave: str = "",
                      caller: str = "", async_hook: bool = False) -> str:
    """Install a native hook at offset (from library base) in lib, e.g. renef_hook_native("libc.so", "0x1234",
    on_enter="print('fopen path:', Memory.readString(args[0]))").
    Callbacks are Lua statement strings using args[0..7] (onEnter) / retval (onLeave).
    Find offsets with renef_module_exports first.
    caller selects the upstream PLT/GOT backend (e.g. caller="libtarget.so");
    omit it for a trampoline hook. There is no separate hook_type: upstream
    ignores the old --hook= argument and auto-selects from caller.
    The agent's own calls never trigger hooks. On a very hot function (malloc,
    read, clock_gettime) a printing hook still slows the app and floods output:
    filter inside the callback, or set async_hook=true so onEnter runs later on
    an agent thread (observe-only, no on_leave, no changing args)."""
    _require_session()
    address = _to_int(offset, "offset")
    if async_hook and on_leave.strip():
        raise ValueError("async_hook runs onEnter off the hot path and cannot use on_leave")
    table = _callback_table(on_enter, on_leave, caller, async_=async_hook)
    lua = f"hook({quote(lib.strip())}, 0x{address:x}, {table})"
    _run_lua(lua, total_cap=15.0)
    bits = [f"caller={caller.strip()}"] if caller.strip() else []
    if async_hook:
        bits.append("async")
    suffix = f" ({', '.join(bits)})" if bits else ""
    return f"native hook installed at {lib}+{offset}{suffix}"


@tool(destructive=True)
def renef_hook_java(class_name: str, method: str, signature: str, on_enter: str = "", on_leave: str = "") -> str:
    """Install a Java method hook. class_name in JNI slash format (e.g. "com/example/Class"),
    signature in JNI format (e.g. "(Ljava/lang/String;)Z").
    arg layout: args[0]=ArtMethod* (ignore), args[1]=this (instance methods), args[2..]=parameters.
    Use on_enter="args.skip = true" to bypass void methods. onLeave may return a
    replacement value; for a String result use retval.value for the original and
    return JNI.string("new") to replace it. Confirm the hook with
    renef_java_method_info (hooked=true); Java hooks do not appear in
    renef_list_hooks. Wrap uncertain classes in pcall via renef_exec."""
    _require_session()
    lua = (
        f"hook({quote(class_name.strip())}, {quote(method.strip())}, {quote(signature.strip())}, "
        + _callback_table(on_enter, on_leave) + ")"
    )
    _run_lua(lua, total_cap=15.0)
    return f"java hook installed: {class_name}.{method} {signature}"


@tool(destructive=True)
def renef_replace(lib: str, offset: str, body: str) -> str:
    """Replace a native function entirely (Interceptor.replace). body is the Lua
    body of function(args) ... end; its return value becomes the function's
    result (number, boolean, or nil=0). Example: body="return 1" to force a
    check to pass. Undo with renef_revert. To call the original from inside,
    use NativeFunction on its address. Offset is from the library base."""
    _require_session()
    address = _to_int(offset, "offset")
    if not body.strip():
        raise ValueError("body must not be empty (e.g. body='return 1')")
    lua = (
        f"Interceptor.replace({quote(lib.strip())}, 0x{address:x}, "
        f"function(args) {body}\nend)"
    )
    _run_lua(lua, total_cap=15.0)
    return f"replaced {lib}+{offset} (revert with renef_revert)"


@tool(destructive=True)
def renef_revert(lib: str, offset: str) -> str:
    """Undo a renef_replace or a native renef_hook_native at a function
    (Interceptor.revert). Offset is from the library base."""
    _require_session()
    address = _to_int(offset, "offset")
    lua = f"Interceptor.revert({quote(lib.strip())}, 0x{address:x}); print('reverted')"
    out = _run_lua(lua, total_cap=15.0)
    return f"reverted {lib}+{offset}" if "reverted" in out else _truncate(out)


@tool(destructive=True)
def renef_trace_syscalls(names: str = "", category: str = "", seconds: float = 5.0) -> str:
    """Trace syscalls and collect what fires within a time window.
    Give either names (comma/space separated, e.g. "openat,connect") or a
    category ("file", "network", "memory", "process" or "ipc"). The target is
    exercised from outside (adb or by hand) during the window. Installs the
    trace, watches for `seconds` (capped at 60), then stops tracing.
    Stopping can crash a busy app (a fault in the Renef 0.4.0 agent); the reply
    says so. Naming the few syscalls you need is safer than a category."""
    _require_session()
    seconds = max(0.5, min(float(seconds), 60.0))
    cat = category.strip().lower()
    wanted = [n for n in re.split(r"[,\s]+", names.strip()) if n]
    if cat and wanted:
        raise ValueError("give names or category, not both")
    if cat:
        if cat not in ("file", "network", "memory", "process", "ipc"):
            raise ValueError("category must be file, network, memory, process or ipc")
        install = f"Syscall.trace{{category = {quote(cat)}}}"
    elif wanted:
        for n in wanted:
            if not re.fullmatch(r"[A-Za-z0-9_]+", n):
                raise ValueError(f"invalid syscall name {n!r}")
        args = ", ".join(quote(n) for n in wanted)
        install = f"Syscall.trace({args})"
    else:
        raise ValueError("give at least one syscall name, or a category")
    # Collect via the buffered `events` command rather than streaming `watch`:
    # in legacy mode a flooding category trace never desyncs a bounded
    # request/response, and rpc keeps install/stop replies clean (event output
    # is held in the agent buffer, never appended to a command reply).
    def _trace(client) -> tuple[str, str, bool]:
        reply = client.rpc(install, timeout=15.0)
        m = re.search(r'"value"\s*:\s*([0-9]+)', reply)
        count = f"{m.group(1)} syscalls armed" if m else "armed"
        collected: list[str] = []
        end = time.monotonic() + seconds
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            chunk = client.events(wait_ms=int(min(remaining, 1.0) * 1000))
            if chunk:
                collected.append(chunk)
        tail = client.events(wait_ms=0)
        if tail:
            collected.append(tail)
        try:
            stopped = '"ok":true' in client.rpc("Syscall.stop()", timeout=15.0)
        except RenefError:
            stopped = False
        return count, "\n".join(collected).strip(), stopped

    installed, out, stopped = MANAGER.with_target(_trace)
    header = f"traced ({installed}); stopped after {seconds:g}s"
    if not stopped:
        header = (
            f"traced ({installed}) for {seconds:g}s, but the trace could not be stopped: "
            "the app has probably crashed. Check it, then attach or spawn again."
        )
    return _truncate(f"{header}\n{out}" if out else f"{header}\n(no syscalls seen in the window)")


@tool(read_only=True)
def renef_java_classes(filter: str = "", limit: int = 200) -> str:
    """List loaded Java classes (Java.enumerateLoadedClasses). An app can have
    tens of thousands, so pass a filter substring (e.g. "okhttp") and a limit.
    Class names come back in dotted form; use slashes when hooking."""
    _require_session()
    flt = filter.strip().lower()
    cap = max(1, min(int(limit), 2000))
    # Filter and cap inside the agent so huge class lists never cross the wire.
    lua = (
        "local n, shown = 0, 0; "
        f"local flt = {quote(flt)}; local cap = {cap}; "
        "local cs = Java.enumerateLoadedClasses(); "
        "if not cs then print('__NONE__') else "
        "for _, c in ipairs(cs) do "
        "if flt == '' or string.find(string.lower(c), flt, 1, true) then "
        "n = n + 1; if shown < cap then shown = shown + 1; print(c) end end end; "
        "print(string.format('__COUNT__ %d %d', n, shown)) end"
    )
    out = _run_lua(lua, total_cap=60.0)
    if "__NONE__" in out:
        return "(no loaded classes reported)"
    lines = out.splitlines()
    summary = next((ln for ln in lines if ln.startswith("__COUNT__")), "")
    names = [ln for ln in lines if not ln.startswith("__COUNT__")]
    total = shown = len(names)
    m = re.match(r"__COUNT__ (\d+) (\d+)", summary)
    if m:
        total, shown = int(m.group(1)), int(m.group(2))
    head = f"{total} class(es) match {filter!r}" if flt else f"{total} loaded class(es)"
    if shown < total:
        head += f" (showing {shown}; raise limit or narrow the filter)"
    return _truncate(head + ":\n" + "\n".join(names) if names else head)


@tool()
def renef_java_method_info(class_name: str, method: str, signature: str) -> str:
    """Inspect one Java method's ART record (upstream Java.methodInfo).
    class_name uses JNI slashes; signature is the JNI signature.
    Reports the ArtMethod address, access flags, entry point, native/static/
    hooked state, and for native methods the bound JNI function. Use it to
    confirm a renef_hook_java hook (hooked=true) or to read the original entry
    point. The three-string lookup may run the class's static initializer."""
    _require_session()
    lua = f"""
local info, err = Java.methodInfo({quote(class_name.strip())}, {quote(method.strip())}, {quote(signature.strip())})
if not info then error("Java.methodInfo: " .. tostring(err)) end
print(string.format("method: 0x%x", info.method))
print(string.format("flags: 0x%x", info.flags))
print(string.format("entry: 0x%x", info.entry))
print("native: " .. tostring(info.native))
print("static: " .. tostring(info.static))
print("hooked: " .. tostring(info.hooked))
if info.jni ~= nil then
  print(string.format("jni: 0x%x", info.jni))
  if info.bound ~= nil then print("bound: " .. tostring(info.bound)) end
end
"""
    return _truncate(_run_lua(lua, total_cap=15.0))


@tool(read_only=True)
def renef_list_hooks() -> str:
    """List active native hooks in the target process. Upstream's registry is
    native-only: Java hooks (renef_hook_java) do not appear here and cannot be
    removed by renef_unhook; they are restored when the agent connection closes,
    i.e. on the next attach/spawn."""
    _require_session()

    def _hooks(client) -> str:
        return client.hooks()

    out = str(MANAGER.with_target(_hooks))
    return _truncate(out or "(no active native hooks)")


@tool(destructive=True)
def renef_unhook(hook_id: str) -> str:
    """Remove a native hook by id (from renef_list_hooks), or "all" to remove every
    native hook. Java hooks cannot be removed individually; they go away on the
    next attach/spawn or a server stop."""
    _require_session()
    with MANAGER.lock:  # listing and removal must see the same hooks
        return _unhook(str(hook_id).strip())


def _unhook_one(client, hid: int) -> str:
    return client.unhook(hid)


def _unhook(s: str) -> str:

    if s.lower() == "all":
        listing = str(MANAGER.with_target(lambda c: c.hooks()))
        ids = sorted(
            int(m.group(1))
            for m in re.finditer(r"(?m)^\s*\[(\d+)\](.*)$", listing or "")
            if "(removed)" not in m.group(2)
        )
        if ids:
            results = []
            for hid in ids:
                reply = MANAGER.with_target(functools.partial(_unhook_one, hid=hid))
                results.append(f"#{hid}: {reply.strip() or 'ok'}")
            return f"removed {len(ids)} hook(s):\n" + "\n".join(results)
        # Nothing listed. Upstream also understands a literal `unhook all`.
        raw = str(MANAGER.with_target(lambda c: c.unhook("all"))).strip()
        if raw.lstrip().lower().startswith(("error", "fail")):
            raise RenefError(f"unhook all failed: {raw}")
        return raw or "(no hooks to remove)"
    try:
        hid = int(s, 0)
    except ValueError as e:
        raise ValueError("hook_id must be an integer or 'all'") from e
    out = str(MANAGER.with_target(lambda c: c.unhook(hid))).strip()
    if out.lstrip().lower().startswith(("error", "fail")):
        raise RenefError(f"unhook({hid}) failed: {out}")
    return f"hook #{hid} removed" + (f" ({out})" if out else "")


@tool(read_only=True)
def renef_watch(seconds: float = 5.0) -> str:
    """Collect hook output for a time window. Install hooks first
    (renef_hook_native / renef_hook_java), then call this to capture their prints.
    Other session tools wait until the window ends, so trigger the app from
    outside (adb or by hand). Output from a hook that your own renef_exec script
    triggers comes back in that exec's reply, not here.
    seconds capped at 60."""
    _require_session()
    seconds = max(0.5, min(float(seconds), 60.0))

    def _watch(client) -> str:
        return client.watch_collect(seconds)

    text = str(MANAGER.with_target(_watch)).strip()
    return _truncate(text or f"(no hook output within {seconds}s)")


@tool(read_only=True)
def renef_backtrace() -> str:
    """Print the current thread call stack in the target process (useful inside hook debugging)."""
    _require_session()
    return _truncate(_run_lua("print(Thread.backtrace())"))


@tool(read_only=True)
def renef_events(wait_ms: int = 0) -> str:
    """Collect hook/trace output buffered since the last command, WITHOUT holding
    an exclusive watch window (upstream `events`). wait_ms waits up to that long
    for the first output (0 = only what is already queued; capped at 30000).
    Use this to poll hooks between other tool calls; use renef_watch for a
    dedicated capture window."""
    _require_session()
    wait = max(0, min(int(wait_ms), 30000))
    out = str(MANAGER.with_target(lambda c: c.events(wait))).strip()
    return _truncate(out or "(no buffered output)")


@tool()
def renef_rpc(expression: str, timeout: float = 30.0) -> str:
    """Evaluate ONE Lua expression and get back a single JSON line (upstream
    `rpc`), instead of parsing free-form print() output. Good for reading a
    value out of the target: renef_rpc("Module.find('libc.so')") or
    renef_rpc("Java.use('a/b/C'):call('m','()Z')"). Must be a single expression
    (no statements/newlines); use renef_exec for scripts. timeout is 1-600s."""
    _require_session()
    limit = clamp_timeout(timeout)
    raw = str(MANAGER.with_target(lambda c: c.rpc(expression, timeout=limit)))
    return _truncate(raw)


# ---------------------------------------------------------------------------
# script library (vendored from ahmeth4n/renef-mcp, MIT)
# ---------------------------------------------------------------------------

@tool(read_only=True)
def renef_list_scripts() -> str:
    """List the bundled Renef Lua example scripts: hook/trace demos, the
    flutter_ssl / ssl_unpin / root_bypass bypasses, the upstream recipe templates
    (ssl_pinning_bypass, root_emulator_bypass, root_frida_detection_bypass,
    java_reflection_dump, taint_filter, engine_capture) and crypto_hooks. Load one
    with renef_get_script + renef_load_script, or paste into renef_exec."""
    names = renef_scripts.list_scripts()
    if not names:
        return "(no bundled scripts)"
    return f"{len(names)} scripts:\n" + "\n".join(names)


@tool(read_only=True)
def renef_get_script(name: str) -> str:
    """Return the Lua source of a bundled script (see renef_list_scripts), e.g.
    renef_get_script("flutter_ssl")."""
    try:
        content = renef_scripts.get_script_content(name)
    except FileNotFoundError as e:
        raise ValueError(str(e)) from e
    return _truncate(content)


# ---------------------------------------------------------------------------
# technique documentation (vendored from ahmeth4n/renef-mcp, MIT)
# ---------------------------------------------------------------------------

@tool(read_only=True)
def renef_technique_list() -> str:
    """List available technique knowledge bases and their platforms
    (e.g. ssl_pinning: android_native, flutter, react_native, unity, xamarin, cordova_ionic)."""
    categories = technique_docs.list_categories()
    if not categories:
        return "(no technique docs vendored)"
    lines = [f"{name}: {', '.join(platforms)}" for name, platforms in categories.items()]
    return "technique categories:\n" + "\n".join(lines)


@tool(read_only=True)
def renef_technique(category: str = "ssl_pinning", platform: str = "android") -> str:
    """Return the assembled technique guide for a platform, e.g.
    renef_technique("ssl_pinning", "flutter") or platform="react_native"/"unity"/"xamarin"."""
    try:
        text = technique_docs.get_technique(category, platform)
    except ValueError as e:
        raise ValueError(str(e)) from e
    return _truncate(text or "(empty document set)")


# ---------------------------------------------------------------------------
# resources & prompts
# ---------------------------------------------------------------------------

@mcp.resource("renef://status")
async def resource_status() -> str:
    """Current renef chain status as compact text."""
    try:
        return await anyio.to_thread.run_sync(_status_text, abandon_on_cancel=True)
    except Exception as e:  # noqa: BLE001
        return f"status error: {e}"


@mcp.resource("renef://docs/lua-api")
def resource_lua_api() -> str:
    """Full Renef Lua API reference (Module, Memory, Process, hook, Java, Syscall, Thread, File, OS, KCov)."""
    return LUA_API_DOC.read_text(encoding="utf-8")


@mcp.prompt()
def renef_expert(task: str = "hook a function and log its arguments") -> str:
    """Guidance prompt for writing Renef Lua instrumentation scripts."""
    return (
        "You are writing Lua scripts for Renef (Android ARM64 dynamic instrumentation). "
        "You are NOT writing Frida code: no Interceptor.attach, no Java.perform. "
        "Renef has its own NativeFunction(addr[, retType[, argTypes]]) for calling native "
        "code, and Interceptor.replace(lib, offset, fn) / Interceptor.revert(lib, offset); "
        "the arguments differ from Frida's.\n\n"
        f"Task: {task}\n\n"
        "Workflow:\n"
        "1. renef_status - verify server + session.\n"
        "2. renef_spawn('<package>') or renef_attach(<pid>).\n"
        "3. Discover with renef_module_list / renef_module_exports('libtarget.so', filter='...') "
        "or renef_exec('print(Module.list())'). NEVER guess offsets.\n"
        "4. Install hooks with renef_hook_native / renef_hook_java, or complex logic via "
        "renef_exec with hook(). Wrap possibly-missing classes in pcall. Inspect Java "
        "methods with renef_java_method_info or Java.methodInfo(cls, m, sig); "
        "Java.enumerateLoadedClasses() lists loaded classes.\n"
        "5. Capture output with renef_watch(seconds) or renef_exec prints.\n"
        "6. Clean up with renef_unhook('all') (native hooks). Java hooks are not in "
        "that registry; they are cleared on the next attach or spawn, or a server stop. "
        "renef_disconnect alone leaves every hook running.\n\n"
        "Critical rules: Java class names use slashes (com/example/Class); void-method bypasses "
        "need args.skip=true in onEnter; onLeave may return a new value (integer/boolean). "
        "For a String, retval.value is the original and returning JNI.string('new') replaces it. "
        "Use print() for all logging; find offsets via Module.exports, never hardcode addresses.\n"
        "Full API reference: read resource renef://docs/lua-api."
    )


def main() -> int:
    mcp.run()  # stdio transport (default)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Advanced topics

For when you've outgrown the basics: how the wire protocol behaves under load,
the two hook backends, passive memory forensics, performance limits, running
your own binaries, and the finer points of sessions. Nothing here is required
reading — reach for a section when you hit the thing it describes.

## The wire protocol, in detail

Knowing how a reply is framed explains every timeout and "still busy" message
you'll see.

- **Framed requests.** Since Renef 0.4.0 a command can be sent with an id and its
  length, and the server ends the reply with a marker carrying that id. This
  package asks for it when it connects. The reply then ends exactly at the
  marker, with no waiting for silence, and late output of a command that timed
  out is recognized by its id and dropped.
- **Line mode, for older servers.** Without framing, an `exec` ends at the marker
  described next, and every other command when the stream goes **quiet** for a
  short interval (0.2–1.0s depending on the command) or a total cap is reached.
- **Per-command nonce marker.** Each `renef_exec` wraps your Lua so that when it
  finishes, the agent prints a success marker carrying a random nonce
  (`✓ Lua executed [a1b2c3d4]`), or an error marker (`✗ Lua ...`). It tells a
  script that completed from one that did not, in both modes, and another script
  printing the words "Lua executed" can't fool it.
- **Timeouts never resend.** If a command doesn't complete within its cap, the
  client reports a timeout but **does not resend** — the script may still be
  running in the target. Internally it flags the connection as needing a
  **resync**: the next command first drains any late output (a no-op `exec` with
  a fresh nonce) before doing its work, and if the target is still busy it says
  so rather than interleaving.
- **One connection, one target, one lock.** The server is single-client. This
  package keeps a single TCP connection and at most one attached target, and a
  lock serializes every call. That's why a long `renef_watch` makes the next
  tool wait, and why attaching somewhere new replaces the current session.

The practical upshot: **give slow work a real timeout** (`renef_exec` up to
600s, a whole-process `renef_mem_scan` up to 120s), and don't fire a second
heavy call expecting it to run alongside the first.

## Hook output is buffered separately

Output from hook callbacks and agent threads does **not** come back on whatever
command happens to be running — it goes to the server's **event buffer**. You
drain that buffer two ways:

- **`renef_watch(seconds)`** streams it for a window (≤60s) and holds the
  session while open. Good for live observation while you drive the app.
- **`renef_events(wait_ms)`** (wait_ms ≤30000) does a bounded, non-blocking poll
  of whatever has accumulated. Good for checking in between other calls, and the
  right primitive when output is heavy.

The one exception: output from a hook that *your own* script triggers inline —
e.g. you call the hooked function through `NativeFunction` inside a `renef_exec`
— comes back in that same reply, because you caused it synchronously.

This separation is also why `renef_trace_syscalls` collects over repeated
`renef_events` reads internally rather than a streaming watch: a flooding
category trace would never let a streaming read go quiet, but a bounded poll
handles it cleanly.

## Two native hook backends

`renef_hook_native` installs an **inline trampoline** by default — it patches the
function's prologue. That's what you want almost always.

Pass **`caller="libtarget.so"`** to use the **PLT/GOT** backend instead: rather
than patching the function, it rewrites `libtarget.so`'s import table so that
*that library's* calls to the function are redirected. Use it when the
trampoline won't install (a function you can't safely patch in place) or when you
only want to intercept one caller's use of a shared function.

**Async hooks.** For a function called thousands of times a second where you only
need to observe, `async_hook=True` runs `on_enter` later on an agent thread,
off the hot path. It's observe-only — no `on_leave`, and you can't change
arguments.

**Limits.** 128 native hooks and 128 Java hooks are the agent's ceilings.
`renef_list_hooks` / `renef_unhook` manage native hooks; Java hooks aren't in
that registry and clear on the next attach/spawn or a server stop.

## Replace vs. hook

- **`renef_hook_native`** observes and can tweak arguments/return around the
  original, which still runs.
- **`renef_replace`** substitutes the function entirely — the original never
  runs, and your Lua body's return value becomes the result. Use it to stub a
  check out (`return 1`) or fake a value. `renef_revert` restores the original
  and also removes a native hook at that offset.

## Passive memory reads — no injection at all

`renef_memdump(pid, start, size)` is unusual: it reads another process's memory
through **`/proc/<pid>/mem` on the device**, entirely inside `renef_server`. It
does **not** inject the agent, attach, or run any code in the target. That makes
it the safest way to inspect a process you don't want to disturb — including one
that would crash or detect injection.

- Omit `start` to get the pid's memory map first (so you know what's readable).
- With `start`, it returns a hexdump of that range; size is capped at **1 MiB**
  per call.

Contrast with `renef_mem_read`, which reads through the *attached* agent and so
needs a session.

## Spawn gating and hold

`renef_spawn` starts the app paused by ptrace *before its own code runs*, injects
the agent, and — by default — lets the first `renef_exec` (or an explicit
`renef_resume`) release it. That single auto-resume is enough for most hooks you
install in one go.

**`hold=True`** changes that: the gate stays shut across as many calls as you
make, and only `renef_resume` releases it. Use it when the setup takes several
calls — detect the framework, find offsets, install a handful of hooks — and all
of it must be in place before any app code executes (early pinning, an
`onCreate` root check, anti-debug that arms itself at startup).

## Limits reference

| Tool | Default | Cap |
|---|---|---|
| `renef_exec`, `renef_rpc`, `renef_load_script` timeout | 30 / 30 / 60s | 600s |
| `renef_mem_scan` timeout | 60s | 120s (no module) / 600s (with module) |
| `renef_mem_read` size | 64 | 4096 bytes |
| `renef_mem_read_string` max_len | 256 | 65536 bytes |
| `renef_disassemble` count | 16 | 256 (1024 inside the agent) |
| `renef_memdump` size | — | 1 MiB per call |
| `renef_watch`, `renef_trace_syscalls` seconds | 5 | 60s |
| `renef_events` wait_ms | 0 | 30000 ms |
| `renef_java_classes` limit | 200 | 2000 |
| `renef_server_logs` lines | 60 | 500 |
| native / Java hooks | — | 128 each |

## mcp 1.x vs 2.x, and tool annotations

The server runs on both major versions of the `mcp` library. **`mcp` 2.x needs
Python 3.11+**; on 3.10 it uses 1.x automatically. You don't choose — whichever
is installed is used — but if you pin `mcp<2` yourself, that's fine and tested.

Every tool carries an MCP **annotation**: read-only tools (status, listings,
memory reads, disassembly) are marked `readOnlyHint`; tools that change the
target or device (memory writes, hooks, `Interceptor.replace`, server lifecycle)
are marked `destructiveHint`. A client that understands annotations can
**auto-approve the read-only ones** and prompt only for the destructive ones.
Tools with arbitrary effects (`renef_exec`, `renef_load_script`) carry neither,
so they always prompt.

## Building and pinning your own binaries

By default `renef_server_deploy()` downloads CI-built binaries. For working on
Renef itself, build and deploy your own:

```bash
git clone https://github.com/Byterialab/renef && cd renef
make                                   # build/android/renef_server, libagent.so
```

Then `renef_server_deploy(source="build")` uses your local build (point it with
`RENEF_HOME` / `RENEF_BIN_DIR`). `source="auto"` (the default) prefers a local
build and falls back to the download; `source="download"` always downloads.

The **trust chain** for the download path: CI builds the binaries from the exact
Renef commit pinned in `renef_mcp/BINARIES_PIN`, attaches them to the matching
GitHub release with a `SHA256SUMS.txt`, and `deploy` verifies the downloaded
tarball against that sum before pushing anything. Verified binaries are cached
under `~/.cache/android-renef-mcp/v<version>/`, so later deploys are instant.

## Environment and multiple devices

Set these in the MCP client's environment (nothing is read interactively):

| Variable | Purpose | Default |
|---|---|---|
| `RENEF_SERIAL` | adb serial of the device to use (falls back to `ANDROID_SERIAL`) | — (required with >1 device) |
| `RENEF_HOME` | Renef checkout, for local builds | `~/github/renef` |
| `RENEF_BIN_DIR` | where `deploy` finds built binaries | `<RENEF_HOME>/build/android` |
| `RENEF_HOST` / `RENEF_PORT` | server address over the adb forward | `127.0.0.1` / `1907` |
| `RENEF_ADB` | path to the `adb` binary | `adb` on PATH |

With more than one device attached, the tools **refuse to guess** — set
`RENEF_SERIAL`. If `tcp:1907` is already forwarded elsewhere, `renef_status`
reports it instead of stealing it; free that forward or set `RENEF_PORT` to a
spare port.

## Writing and porting scripts

The 26 bundled scripts (`renef_list_scripts` / `renef_get_script`) are the best
templates — several are complete, working bypasses. To port a Frida script,
start from the translation table in
[Renef Lua in five minutes](lua-primer.md), remembering the three constants:
Lua not JavaScript, offsets for `hook()` but absolute addresses for
`NativeFunction`/`Memory`, and slash-form class names with JNI signatures for
Java. Print from the script — `renef_exec` returns printed output and nothing
else — and use `send(table)` when you want one structured `[event] {json}` line
instead of free text.

---

Back to [the docs index](README.md), or the [project README](../README.md) for
the exhaustive tool reference.

---
name: renef-protocol-audit
description: Deep, evidence-first audit of the renef text protocol implementation in android-renef-mcp. Use when reviewing exec framing, nonce/resync behavior, spawn gating, memscan, hook listing/unhook, deploy (md5 + SELinux), Lua quoting, adb command construction, or after any change to client.py, session.py, adb.py, lua.py, or the deploy tool. Read-only: produces findings, never edits product code. Read the sibling android-renef-mcp-code-review skill for the general review workflow.
---

# Renef Protocol Audit

This skill checks the wire-level assumptions that were learned the hard way. Every rule below is tied to a bug that was actually reproduced; treat a violation as a High finding until proven otherwise.

## Trust model

- Server is single-client. One TCP connection, one lock, one attached target.
- Since 0.4.0 the server accepts framed requests: `@req <id> <len>\n<payload>`, answered by output plus `\x1e@done <id>[ ev=<n>]\n` (upstream `src/librenef/include/renef/framing.h`). `connect()` probes with a framed `ping` and sets `framed`. A server that accepts the connection but stays silent is an error, not a line-mode server.
- An older server gets **line mode**, which has no request IDs: stale bytes can be relayed by the *next* command. Judge the quiet-period and acknowledgement code as line-mode workarounds.
- Since 0.4.0 hook and trace output travels on a separate event channel. The server buffers it, and only `events` and `watch` deliver it.
- The device agent is a native trampoline/hook engine. 0.4.0 keeps the agent's own calls out of native hooks, but very hot functions still flood the output queue and slow the target.

## Checks

### Exec framing (`client.py`)

0. Framed mode: `_read_framed` accepts only markers of requests it sent (`_outstanding`), drops what came before an older one, and handles a marker split over reads. Ids start at a random number, so a script cannot print its own marker. A framed reply that ends is not proof that the script did: the nonce marker still decides that, because the agent may be busy after the server gave up.

1. `wrap_lua()` sends the user script as a quoted string to `load(..., "=script")` and `pcall`s the result, so compile errors are ordinary errors. The success marker and the error line both carry a per-exec nonce; `_read_until_marker` waits for that exact marker, then for the agent's `OK`/`ERROR` acknowledgement line.
2. `exec --timeout <s> \n<wrapper>`: the server's silence limit matches the caller's timeout; the newline makes older servers see a Lua comment.
3. Missing marker → explicit timeout `(True, message)`, **never** a retry; `_needs_resync = True`. A server failure line that ends the reply (`Failed to connect to agent`, ...) stops the wait early and closes the session.
4. Next agent command resyncs with a wrapped no-op. If that no-op does not complete, the command is refused with "still busy" instead of being queued behind the old script.
5. `_interpret_exec` returns everything before this exec's marker unchanged: output lines `OK` and `✗ Lua ...` are output. Only the nonce-bearing error line marks an error.
6. `hooks()` is one request (0.4.0 frames the agent reply). `watch_collect()` keeps hook lines that are exactly `OK`; it drops the banner and completion markers only.

### Spawn gate / session (`client.py`, `session.py`)

7. `spawn` sends `spawn <pkg> --pause`; the first exec auto-resumes via the server's `gated_pid` path; `renef_resume` resumes manually.
8. Package validation happens **before** `_reset_client()`; a bad name must not close a healthy session.
9. `--hook=` is dead upstream; `__hook_type__` is a doc-only global. PLT/GOT selection is the `caller` field. Never reintroduce a `hook_type` parameter.

### Memory scan / Lua (`client.py`, `lua.py`, `server.py`)

10. Compact hex is normalized to spaced bytes (`7f454c46` → `7f 45 4c 46`); `'DEADBEEF'` must not become an ASCII string search.
11. `??` wildcards accepted only with `module=` (Lua `Memory.search`); the upstream `ms` hex parser corrupts them.
12. Full-process `ms`: 0.4.0 waits up to 120s of silence, so `memscan(timeout=)` is capped at `MAX_FULL_SCAN_TIMEOUT` (120). A timeout sets the resync flag and names our own limit.
13. All host-controlled strings are quoted with `lua.quote()`; CLI tokens (`sec`, `hookgen`) pass `_safe_token()`.

### Failure paths

- `Memory.read*` in the agent dereferences any address, and a bad one kills the app. Every read tool goes through `readable()` (`_READABLE_LUA`); a new one must too.
- A Lua compile error must come back as an error with the parser message, in well under a second.
- EOF or a send failure raises `ConnectionLost` and closes the client (`pid = -1`), so `is_active()` turns false. `renef_server_stop`/`restart` call `MANAGER.disconnect()` after the kill.
- There is one limit per exec (`total_cap`), passed to the server as `--timeout`. A silent script is not a timeout until that limit.
- Integer helpers: Lua integers are signed 64-bit. Reads mask to the width; writes of values ≥ 2^63 send the signed literal; verification parses `VERIFY 0x...` and compares integers.
- Tools run in worker threads (`tool()` in `server.py`). A check that a target exists and the work on it must be one locked step: `MANAGER.with_target()` / `MANAGER.exec()`, or hold `MANAGER.lock` across several calls (`renef_attach`, `renef_unhook`).

### Deploy (`server.py`)

13. `su -c` commands are a single argv element (adb joins argv with spaces).
14. Push to `*.new`, rename as root, chmod, `chcon u:object_r:app_data_file:s0` on the agent.
15. Verify md5 of both binaries with `su -c md5sum`; report the SELinux context; verify SHA256 of any downloaded archive.
16. Download fallback uses this package's own version tag (release assets) and caches under `~/.cache/android-renef-mcp/<version>`.

### Content / docs

17. Vendored Lua scripts and technique docs keep their upstream license attribution (MIT for ahmeth4n scripts, Apache-2.0 for Renef examples); their loaders reject path traversal (`Path(name).stem`).
18. README tool count matches `tools/list` (50); tool descriptions match actual behavior; gotchas live in tool descriptions, not the README.
19. In line mode `events`/`rpc` read over quiet detection and passive `memdump` reads until `MEMDUMP_END`/`MEMDUMP_ERROR`. `rpc` passes `--timeout` only in framed mode. A timeout on any of them sets `_needs_resync`.

## Method

1. Read the relevant source with line numbers; quote the exact code for each finding.
2. Prefer a deterministic offline reproduction: a fake socket in a unit test for framing, a temp dir for deploy, a patched `adb.device_adb` (device commands) or `adb.run_adb` (adb itself) for shell calls.
3. Only use the live device for behavior that cannot be reproduced offline; record server/target state before and after. If attach kills the app with `SIGTRAP`, see `../renef-instrumentation/references/susfs.md`.
4. Output: prioritized `file:line` list with impact, evidence, and the smallest fix. Separate confirmed bugs from hypotheses; do not edit product code.

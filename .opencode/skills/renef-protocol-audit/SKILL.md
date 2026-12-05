---
name: renef-protocol-audit
description: Deep, evidence-first audit of the renef text protocol implementation in android-renef-mcp. Use when reviewing exec framing, nonce/resync behavior, spawn gating, memscan, hook listing/unhook, deploy (md5 + SELinux), Lua quoting, adb command construction, or after any change to client.py, session.py, adb.py, lua.py, or the deploy tool. Read-only: produces findings, never edits product code. Read the sibling android-renef-mcp-code-review skill for the general review workflow.
---

# Renef Protocol Audit

This skill checks the wire-level assumptions that were learned the hard way. Every rule below is tied to a bug that was actually reproduced; treat a violation as a High finding until proven otherwise.

## Trust model

- Server is single-client. One TCP connection, one lock, one attached target.
- The server has **no request IDs**. Responses are framed by a Lua marker we print ourselves, and stale bytes can be relayed by the *next* command.
- The device agent is a native trampoline/hook engine. Hooking ultra-hot libc functions or flooding its output path can crash or wedge the target — that is a property of the agent, not our client.

## Checks

### Exec framing (`client.py`)

1. Every exec is wrapped with a per-exec nonce marker; `_read_response` waits for that exact marker, not a quiet period (a 0.35s quiet window previously returned early and the retry executed scripts twice).
2. Missing marker → explicit timeout `(True, message)`, **never** a retry; `_needs_resync = True`.
3. Next agent command resyncs with a harmless wrapped no-op that drains late output. A stale listing/JSON must not appear in the user's next exec.
4. `hooks()` retries *without* resyncing between attempts — the queued `Active hooks` listing surfaces on a later recv; resyncing discarded it. After final failure, flag a resync for the next command.
5. `watch_collect()` drains the watch exit banner and stale `OK`/marker lines.

### Spawn gate / session (`client.py`, `session.py`)

6. `spawn` sends `spawn <pkg> --pause`; the first exec auto-resumes via the server's `gated_pid` path; `renef_resume` resumes manually.
7. Package validation happens **before** `_reset_client()`; a bad name must not close a healthy session.
8. `--hook=` is dead upstream; `__hook_type__` is a doc-only global. PLT/GOT selection is the `caller` field. Never reintroduce a `hook_type` parameter.

### Memory scan / Lua (`client.py`, `lua.py`, `server.py`)

9. Compact hex is normalized to spaced bytes (`7f454c46` → `7f 45 4c 46`); `'DEADBEEF'` must not become an ASCII string search.
10. `??` wildcards accepted only with `module=` (Lua `Memory.search`); the upstream `ms` hex parser corrupts them.
11. Full-process `ms` has a ~10s server cap; timeout gives an actionable error and sets the resync flag.
12. All host-controlled strings are quoted with `lua.quote()`; CLI tokens (`sec`, `hookgen`) pass `_safe_token()`.

### Deploy (`server.py`)

13. `su -c` commands are a single argv element (adb joins argv with spaces).
14. Push to `*.new`, rename as root, chmod, `chcon u:object_r:app_data_file:s0` on the agent.
15. Verify md5 of both binaries with `su -c md5sum`; report the SELinux context; verify SHA256 of any downloaded archive.
16. Download fallback uses this package's own version tag (release assets) and caches under `~/.cache/android-renef-mcp/<version>`.

### Content / docs

17. Vendored Lua scripts and technique docs keep their upstream license attribution (MIT for ahmeth4n scripts, Apache-2.0 for Renef examples); their loaders reject path traversal (`Path(name).stem`).
18. README tool count matches `tools/list`; tool descriptions match actual behavior; gotchas live in tool descriptions, not the README.

## Method

1. Read the relevant source with line numbers; quote the exact code for each finding.
2. Prefer a deterministic offline reproduction: a fake socket in a unit test for framing, a temp dir for deploy, a monkeypatched `adb.run_adb` for shell calls.
3. Only use the live device for behavior that cannot be reproduced offline; record server/target state before and after.
4. Output: prioritized `file:line` list with impact, evidence, and the smallest fix. Separate confirmed bugs from hypotheses; do not edit product code.

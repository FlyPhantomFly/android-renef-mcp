# Review checklist — android-renef-mcp

## Tool registry and schemas

- Every tool is registered with `@tool()` (worker thread) and appears in `tools/list`; no dead parameters. The README lists each tool with its real parameter names.
- Descriptions match behavior: `renef_hook_native(caller=)` selects PLT/GOT; `renef_spawn` really gates with `--pause`; `renef_mem_scan` without `module` is the limited upstream path; `renef_hook_generate` resolves exported symbols before calling `hookgen`; `renef_java_method_info` wraps `Java.methodInfo`.
- Heavy outputs are truncated (`_truncate`, `MAX_OUTPUT_CHARS`).

## Protocol and session state

- One connection, one lock; no method touches `client._sock` outside the manager lock.
- `exec()`: user code compiled with `load()`; nonce marker; one `timeout` passed to the server as `--timeout`; no blind retry; explicit timeout; `_needs_resync` set on timeout and cleared on success/resync; EOF/send failure raises `ConnectionLost` and closes the session.
- Every adb call goes through `adb.device_adb()` (serial from `RENEF_SERIAL`/`ANDROID_SERIAL`, or the only device). `ensure_forward()` rejects a forward on the port that belongs to another device or destination.
- Tools are registered with `tool()` (worker threads). Target checks and target work happen under one lock (`with_target`, `exec`, or `MANAGER.lock`).
- `hooks()` is a single request (0.4.0 frames the reply); `unhook("all")` removes the listed ids and falls back to a literal `unhook all`.
- `watch_collect()` enters and leaves watch cleanly, keeps hook output lines (including a line that is exactly `OK`), and drops only the banner and completion markers.
- No time-of-check/time-of-use races on the single client's `_needs_resync` flag.

## Input validation and Lua generation

- All host-controlled strings (module, lib, class, method, signature, paths) go through `lua.quote()` or a strict regex — never f-string interpolation into quotes.
- Hex patterns go through `normalize_hex_pattern()` before reaching `ms` or `Memory.search`.
- Package names are validated before `SessionManager._reset_client()` and before any shell command.
- CLI tokens for `sec`/`hookgen` pass `_safe_token()`.

## adb / deploy

- `su -c` payloads are a single shell string; adb joins argv with spaces.
- Every adb call must work with several devices attached; the forward must belong to the device the other commands use.
- Stopping or restarting the server must also drop the host session.
- Deploy uses temp push + root rename (in-use files can't be overwritten), md5 verification, chmod, and `chcon u:object_r:app_data_file:s0` on the agent.
- `source="auto|build|download"` precedence: RENEF_BIN_DIR → local build → pinned release download; caches under `~/.cache/android-renef-mcp/<version>`; the archive is verified against the release's `SHA256SUMS.txt` and re-extracted on every use (extracted files have no checksum of their own).
- Download failures never leave partial files that look valid.

## Content and packaging

- `renef_mcp/scripts/*.lua` and `renef_mcp/techniques/**` are intact; upstream license attribution (MIT for ahmeth4n scripts, Apache-2.0 for Renef examples) and LICENSE files stay in place.
- Wheel contains all data files; wheel installs and boots as a standalone console script (`android-renef-mcp`).
- Docs that embed a script (`Solution_*.md`) match the `.lua` file verbatim.
- README tool count matches `tools/list`; docs don't claim gotchas that were removed.

## Tests

- Offline unit tests cover framing, validation, quoting, session state, deploy modes, and data loaders.
- E2E suite needs a device; its skips/failures must be attributed to environment vs code explicitly.
- An assertion must be able to fail: check that e2e steps test the captured output, not just that a call returned.
- Any behavioral fix has a regression test.

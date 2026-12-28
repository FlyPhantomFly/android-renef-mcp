# Troubleshooting

The handful of things that trip people up the first time, and exactly what each
one means. When anything misbehaves, run **`renef_status`** first — it shows
which link in the chain is the problem before you start guessing.

## "No devices" / it refuses to pick a device

The tools will not guess between attached devices. If `adb devices` lists more
than one (a phone and an emulator, say), set `RENEF_SERIAL` to the serial you
want in the MCP client's environment:

```bash
claude mcp add renef -e RENEF_SERIAL=ABCD1234 -- android-renef-mcp
```

(It also honors adb's own `ANDROID_SERIAL`.) With exactly one device attached,
you don't need either.

## `renef_server` won't start, or status says "no response"

- **The first time, that's normal** — you haven't deployed yet. Run
  `renef_server_deploy()` then `renef_server_start()`.
- **After a reboot** the server is not running. The binaries normally stay in
  `/data/local/tmp`, so `renef_server_start()` is enough; deploy again only if it
  says they are missing.
- **"did not start (no pid)"** usually means the device isn't actually rooted,
  or `su` didn't grant root. Check `renef_server_logs()` for the reason.

## The port is already forwarded

If `tcp:1907` is forwarded to something else, `renef_status` reports that rather
than hijacking it. Remove the stale forward (`adb forward --remove tcp:1907`), or
set `RENEF_PORT` to a free port in the client's environment.

## Attach crashes the app — the SUSFS trap

This is the big one, and the error is specific:

> `attach(...) was accepted but agent eval failed ... Failed to connect to
> agent`, and the app restarts under a new pid.

Check `adb logcat -b crash` and you'll see a **`SIGTRAP`**. What happened: the
agent library is injected from `/data/local/tmp`, and a **root-hiding module is
hiding that path from apps**. The classic culprit is SUSFS, whose
`sus_path.txt` lists `/data/local/tmp` — so the app can't load the agent and
dies.

The fix is to stop hiding `/data/local/tmp` for the duration of your work:

1. Back up the module's path list, then remove the `/data/local/tmp` entry
   (for SUSFS: the line in `/data/adb/susfs4ksu/sus_path.txt`).
2. **Reboot** — the hide list is applied at boot.
3. Do your instrumentation.
4. Restore the backup and reboot again to return the device to its protected
   state.

Treat that as a deliberate, reversible change to a device you own — it lowers a
protection while you work and should be put back afterward.

## A hook never fires

- **Wrong offset.** A hook needs an **offset from the library base**, not an
  absolute address, and not a guess. Find it with `renef_find_export` or
  `renef_module_exports` and use exactly what they print.
- **The code already ran.** If you `renef_attach`ed, anything that happens during
  startup is already past. Use `renef_spawn` (with `hold=True` to install the
  hook before any app code runs).
- **Nothing triggered it.** The agent's *own* calls don't trip hooks, and the
  app has to actually reach the function. Exercise the app, and collect with
  `renef_watch` or `renef_events`.
- **Inlined or wrong signature (Java).** A small static method may be inlined and
  never hit the hook — hook the caller. Double-check the slash-form class name
  and the JNI signature; `renef_java_method_info(...)` confirms a Java hook with
  `hooked=true`.

## "exec timed out"

The script didn't finish within `timeout`. It may **still be running** in the
target, and it is **never sent twice**. The next command waits for the target to
free up and will tell you it's still busy. Raise `timeout` for genuinely slow
work — up to 600s for `renef_exec`/`renef_rpc`/`renef_load_script`, or a scoped
`renef_mem_scan(..., module=...)`; a full-process scan (no `module`) caps lower,
at 120s.

## "connection lost" / the session closed itself

The server or the target went away, so the session was dropped. Attach or spawn
again. Note that `renef_server_stop` and `renef_server_restart` close the session
on purpose — that's expected, not a fault.

## The app crashes during or after a syscall trace

Tracing a busy category such as `file` can crash an app that makes those calls
from many threads, usually at the moment the trace stops. This comes from the
Renef agent, not from your script. `renef_trace_syscalls` reports that the trace
could not be stopped; attach or spawn again. Tracing a few names
(`names="openat, connect"`) instead of a category makes it less likely.

## A whole-process memory scan takes forever

`renef_mem_scan` without a `module` is the upstream full-process scanner —
compact hex only, and a large app can take tens of seconds (hence the 60s
default timeout). Whenever you can, scope it: `renef_mem_scan("CA FE ?? BE",
module="libtarget.so")` is far faster and accepts `??` wildcards and spaces.

## Which Python / which `mcp`?

The server runs on `mcp` 1.x and 2.x. `mcp` 2.x needs **Python 3.11+**; on
Python 3.10 it uses `mcp` 1.x automatically. If you pinned `mcp<2` yourself,
that's fine — both are supported and tested.

---

Still stuck? [`renef_server_logs()`](../README.md) shows the device-side log,
and the [project README](../README.md) has the exhaustive tool and
environment-variable reference.

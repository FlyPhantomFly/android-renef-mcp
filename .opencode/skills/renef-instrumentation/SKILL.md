---
name: renef-instrumentation
description: Drive an Android app at runtime with the renef MCP tools (renef_status, renef_spawn, renef_attach, renef_exec, renef_hook_native, renef_hook_java, renef_watch). Use when the task is to hook, trace, patch or read memory in a running Android ARM64 process with Renef, to write or debug a Renef Lua script, or to port a Frida script to Renef. Also use when a renef tool times out, a hook never fires, or attach fails. Not for reviewing this repo's code (android-renef-mcp-code-review) or its protocol (renef-protocol-audit).
---

# Instrumenting an app with Renef

Work only on apps and devices the user is authorized to test. Do static analysis first: offsets, class names and signatures should come from the binary, not from guesses.

## 1. Check the chain

Call `renef_status`. Confirm four things: the right device, a forward that belongs to that device, `pong`, and the session state.

- Server missing: `renef_server_deploy`, then `renef_server_start`.
- `more than one adb device is attached`: `RENEF_SERIAL` (or `ANDROID_SERIAL`) must be set in the MCP server's environment, which needs a client restart. Tell the user; do not disconnect their other device.
- `tcp:1907 is already forwarded to ...`: another tool owns the port. Do not remove its forward yourself; ask, or have the user set `RENEF_PORT`.

## 2. Attach or spawn

| Situation | Use |
|---|---|
| App already running | `renef_attach(pid)` |
| Need hooks in place before app code runs | `renef_spawn(package)`, then install hooks with the first `renef_exec` |
| Attach returns `no response from server` | Restart the app and attach again, or use spawn. Do not keep retrying the same pid: each try can block for 60s |
| Attach is accepted, then `agent eval failed ... Failed to connect to agent`, and the app has a new pid | Injection crashed the app. See the `SIGTRAP` row in section 5 |
| Target checks `TracerPid` | Prefer attach. Spawn holds the process with ptrace until it resumes |

The first `renef_exec` or `renef_load_script` after a spawn resumes the app. Hooks for a library that is not loaded yet are deferred and installed when it loads.

## 3. Write Lua, not Frida JavaScript

| Frida | Renef |
|---|---|
| `Interceptor.attach(addr, {...})` | `hook("lib.so", offset, {onEnter=function(args) end, onLeave=function(retval) end})` |
| `Interceptor.replace` | `Interceptor.replace("lib.so", offset, function(args) return 0 end)`; undo with `Interceptor.revert("lib.so", offset)` |
| `new NativeFunction(p, 'int', ['pointer'])` | `NativeFunction(addr, "int", {"pointer"})` |
| `Java.perform(...)` | not needed |
| `Java.use("a.b.C")` | `Java.use("a/b/C")`, then `:new(sig, ...)` or `:call(method, sig, ...)` |
| `Cls.m.implementation = ...` | `hook("a/b/C", "m", "(I)Z", {onEnter=..., onLeave=...})` |
| `Module.findExportByName` | `Module.findExportByName("lib.so", "glob*")` returns a table of `{name, offset}` |
| `Instruction.parse` | `Module.disassemble(addr, count)` |
| `Process.enumerateRanges` | `Process.enumerateRanges()` |
| `send(obj)` | `send(table)`, which prints one `[event] {json}` line |

Many of these have a dedicated tool, so you rarely hand-write the Lua:
`renef_find_export`, `renef_disassemble`, `renef_memory_map` (attached target) or
`renef_memdump` (any pid, no injection), `renef_pointer_chain` (a global to a
field of an object, instead of one read per pointer), `renef_replace` / `renef_revert`,
`renef_trace_syscalls`, `renef_java_classes`, and `renef_rpc` for a single value
as JSON. `renef_events` polls buffered hook output without holding a watch
window; `renef_spawn(hold=true)` keeps the process paused across several calls;
`renef_hook_native(async_hook=true)` runs `onEnter` off a hot path. Drop to
`renef_exec` only for logic these do not cover.

Details that cause most failures:

- `hook` takes an **offset from the library base**. `NativeFunction`, `Module.disassemble` and `Memory.*` take **absolute addresses**: `Module.find(lib) + offset`.
- Java hooks: `args[1]` is `this` and parameters start at `args[2]`. For static methods, parameters start at `args[1]`.
- To bypass a void method, set `args.skip = true` in `onEnter`.
- To replace a String result, `return JNI.string("new")`. `retval.value` holds the original.
- `__hook_type__` does nothing. Pass `caller="libfoo.so"` to hook through PLT/GOT.
- If `Java.use` returns nil for an app class, set the agent thread's context class loader first. The code is in `scripts/Frida_Labs_Examples/_prelude.lua`.
- Do not call a hooked Java method from inside its own hook.
- Small static methods may be inlined and never hit the hook. Hook the caller instead.
- Print from the script; `renef_exec` returns only printed output. `print(a, b)` puts each argument on its own line.

`renef://docs/lua-api` is this package's reference for the pinned agent (`renef_mcp/docs/lua-api.md`), written from the 0.4.0 source. Upstream's `RENEF_AI_PROMPT.md` is out of date: it forbids `NativeFunction` and documents `__hook_type__`. Do not use it.

## 4. Confirm the hook, then collect

1. Native: `renef_list_hooks`. Java: `renef_java_method_info`, expecting `hooked: true`.
2. Start `renef_watch(seconds)` and have the app exercised. The server buffers output from the app's own threads between commands. If your script triggers the hook itself, the print comes back in that `renef_exec` reply instead.
3. `renef_watch` holds the session: other session tools wait until it ends (status and pings still answer). Trigger the app from outside this server (adb or by hand), and keep windows short.

An empty watch means the code path did not run or the hook is in the wrong place. It does not prove the function is unused.

## 5. When a call fails

| Symptom | Likely cause |
|---|---|
| `error: script:N: ...` | A Lua error in your script, line N. Syntax errors are reported the same way |
| `exec timed out: no completion after Ns` | The script did not finish within `timeout` and may still be running. Do not resend it; raise `timeout` (up to 600) for slow work |
| `the target is still busy with an earlier command` | A timed-out script is still running. Wait and retry, or disconnect and attach again |
| `connection to renef_server lost` | The server or app died; the session is already closed. Check `renef_status`, then attach or spawn again |
| `The target process or its agent is gone` | Same: the session is closed |
| `full-process scan did not finish within Ns` | Raise `timeout` (up to 120), or pass `module=` |
| The target dies right after attach or spawn with `SIGTRAP (TRAP_BRKPT)` at an address ending in `060` | The injector could not `dlopen` `/data/local/tmp/libagent.so`. A root-hiding module (for example SUSFS `sus_path.txt`) hides `/data/local/tmp` from apps. Tell the user and ask before changing it; [references/susfs.md](references/susfs.md) has the steps to unhide it for a test and to restore it |

After a crash or timeout, check that the app is still alive before trusting later results.

## 6. Clean up

`renef_unhook("all")` removes native hooks, and `renef_revert(lib, offset)` undoes a `renef_replace` or a single native hook. Java hooks stay until the next attach or spawn, or a server stop; `renef_disconnect` alone leaves every hook running in the app. Finish with `renef_disconnect`, and stop the server if you started it. In the report, give the app version, library name and build ID with every offset.

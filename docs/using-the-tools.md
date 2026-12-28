# Using the tools

Task by task. Each section is self-contained — find what you want to do and
copy the example. For the one-line description of every tool and its arguments,
see the [project README](../README.md); for the Lua you write inside hooks, see
[Renef Lua in five minutes](lua-primer.md).

All of these assume the chain is up (`renef_status` is green) and you have a
session, unless the task is about getting one.

## Start every session with status

**`renef_status`** is read-only and touches nothing. Run it first. It tells you
the device, the port forward, whether the server answers, and whether you have a
session. If something later fails, come back here before guessing.

## Get a session: attach or spawn

Attach to a running app by pid (find it with `renef_list_processes`):

```
renef_attach(12345)
```

Spawn a fresh, startup-gated instance by package name (find it with
`renef_list_apps(third_party_only=True)`):

```
renef_spawn("com.example.app")
```

Use **spawn** when you need to catch something that happens during startup;
**attach** when the app is already where you want it. See
[How it works](how-it-works.md#attach-vs-spawn) for the why.

To install hooks before *any* app code runs, hold the gate shut:

```
renef_spawn("com.example.app", hold=True)
renef_hook_java("com/example/Pinning", "check", "()V", on_enter="args.skip = true")
renef_resume()          # now the app runs, with the hook already in place
```

End the session with **`renef_disconnect`**. The app keeps running.

## Run Lua in the target

**`renef_exec`** is the workhorse. Give it Lua; get back whatever it `print`s.

```
renef_exec("print('2 + 2 =', 2 + 2)")
renef_exec([[
  local base = Module.find('libc.so')
  print('libc base:', base)
]])
```

Multi-line is fine. The default timeout is 30s (up to 600s) — that's how long to
wait for the script, not a rate limit.

When you only want a **single value** back, `renef_rpc` is cleaner than parsing
`print` output — it returns one JSON line:

```
renef_rpc("Module.find('libc.so')")
# → {"__rpc_call":true,"ok":true,"value":512408092672}
```

To run a Lua file from your computer, use **`renef_load_script("/path/to.lua")`**.

## Find a function to hook

Hooks work on an **offset from a library's base**. Find the offset first:

```
renef_module_find("libcrypto.so")                      # is it loaded? what base?
renef_find_export("libcrypto.so", "EVP_*")             # exported names by glob
renef_module_exports("libcrypto.so", filter="encrypt") # exports matching a word
renef_module_symbols("libcrypto.so", filter="aes")     # including non-exported
```

`renef_find_export` prints each symbol's **offset** (what hooks want) and its
**absolute address** (what `Module.disassemble`, `NativeFunction` and `Memory.*`
want). To look at the code before hooking:

```
renef_disassemble("0x774df19024", count=8)
```

## Hook a native function

Give the library, the offset, and Lua for `on_enter` / `on_leave`. In the
callbacks, `args[0..7]` are the incoming arguments and `retval` is the return
value:

```
renef_hook_native("libc.so", "0xA9024",
    on_enter="print('[open]', Memory.readString(args[0]))",
    on_leave="print('  -> fd', retval)")
```

Then collect what it prints while you exercise the app:

```
renef_watch(5)        # stream hook output for 5 seconds
```

Notes that save time:

- Find the offset with `renef_find_export` / `renef_module_exports` first; a hook
  at the wrong offset does nothing or crashes.
- For a function reached through the PLT/GOT, pass `caller="libtarget.so"`.
- For a *very* hot function you only want to observe, `async_hook=True` runs
  `on_enter` off the hot path (no `on_leave` then).
- The agent's own calls don't trip hooks; a call you make through
  `NativeFunction` does, and its output comes back in that `renef_exec` reply.

## Hook a Java (ART) method

Class names use **slashes**, and you give the JNI **signature**. `args[1]` is
`this`; parameters start at `args[2]` (for a static method, at `args[1]`):

```
renef_hook_java("com/example/Login", "setPassword", "(Ljava/lang/String;)V",
    on_enter="print('[password]', tostring(args[2]))")
```

Useful moves:

- **Skip a void method:** `on_enter="args.skip = true"`.
- **Replace a String result:** in `on_leave`, `retval.value` is the original and
  returning `JNI.string("new")` replaces it.
- **Confirm a hook took:** `renef_java_method_info("com/example/Login",
  "setPassword", "(Ljava/lang/String;)V")` shows `hooked=true`. Java hooks are
  not in the native hook registry, so `renef_list_hooks` won't show them; they
  clear on the next attach/spawn or a server stop.
- **Find class names:** `renef_java_classes(filter="okhttp")` lists loaded
  classes (filter, because an app can have tens of thousands).

## Replace a function outright

When a hook isn't enough and you want to *change* behavior, replace the function
body; its return becomes the result. Revert when done:

```
renef_replace("libc.so", "0x90fb0", "return 4242")   # getpid() now returns 4242
renef_revert("libc.so", "0x90fb0")                   # back to normal
```

`renef_revert` also removes a native `renef_hook_native` at that offset.

## Read and write memory

```
renef_mem_read("0x774de70000", size=64)              # hexdump, up to 4096 bytes
renef_mem_read_value("0x7fff0000", size=4, signed=True)
renef_mem_read_string("0x7fff0010", max_len=128)
renef_mem_write("0x7fff0000", "deadbeef")            # raw bytes
renef_mem_write_value("0x7fff0000", 42, size=4)      # integer, verified
renef_mem_patch("0x774df19024", "1f2003d5")          # handles read-only code pages
```

To get from a global to a field of an object, follow the pointers in one call:

```
renef_pointer_chain("libfoo.so+0x1234", ["0x10", "0x8"], size=32)
```

That reads the pointer at `libfoo.so+0x1234`, adds `0x10`, reads the pointer
there, adds `0x8` and dumps 32 bytes. The last offset is added but not followed.
Each step is shown, so you see where a chain breaks.

The read tools check that an address is mapped and readable first, so a wrong
one gives you an error and not a dead app. The write tools don't check.

To see the memory layout first:

```
renef_memory_map(filter="libc.so")                   # ranges, perms, paths
```

And to read **another process's** memory without attaching to it at all —
passive, no injection:

```
renef_memdump(12345)                                 # list that pid's map
renef_memdump(12345, start="0x774de70000", size=64)  # hexdump a range
```

## Search memory for a pattern

```
renef_mem_scan("CA FE ?? BE", module="libtarget.so")  # wildcards, one module — fast
renef_mem_scan("7F454C46")                             # whole process — slower
```

Prefer the `module=` form: it uses `Memory.search` and accepts `??` wildcards and
spaces. The whole-process form is upstream's scanner — compact hex only, and a
big app can take tens of seconds.

## Trace syscalls

Trace by name, or by category (`file`, `network`, `memory`, `process`, `ipc`),
for a window; it stops itself at the end:

```
renef_trace_syscalls(category="file", seconds=5)
renef_trace_syscalls(names="openat, connect", seconds=5)
```

Prefer a few names over a whole category. In a busy app, a broad trace can crash
the target, most often when it stops; the tool says so if that happens (see
[Troubleshooting](troubleshooting.md)).

## Collect output: watch vs. events

Hook and trace output is buffered on the device. Two ways to get it:

- **`renef_watch(seconds)`** — open a streaming window (up to 60s). It holds the
  session while open, so other tools wait. Best when you're actively driving the
  app and want to see things as they happen.
- **`renef_events(wait_ms)`** — a quick, non-blocking poll of whatever has
  buffered since last time. Best for checking in between other calls without
  stopping to watch.

## Use the bundled scripts and technique guides

Renef ships 26 ready-made Lua scripts and a knowledge base of bypass techniques:

```
renef_list_scripts()                          # names: ssl_unpin, root_bypass, ...
renef_get_script("ssl_unpin")                 # the Lua source
renef_load_script("/path/you/saved/it.lua")   # or paste it into renef_exec

renef_technique_list()                        # categories + platforms
renef_technique("ssl_pinning", "flutter")     # the assembled guide
```

## Clean up

```
renef_unhook("all")     # remove native hooks (Java hooks clear on re-attach)
renef_disconnect()      # end the session; app and its remaining hooks live on
renef_server_stop()     # optional: stop the device server entirely
```

---

Stuck on one of these? **[Troubleshooting](troubleshooting.md)** covers the
common failures and what each message means.

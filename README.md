# android-renef-mcp

An MCP server for [Renef](https://renef.io), a Frida-like dynamic instrumentation toolkit for Android ARM64. With it, an AI agent can attach to a process on a rooted device (or spawn one, held paused at startup), run Lua inside the target, hook native and Java methods, read and write process memory, and collect hook output.

Renef runs Lua instead of JavaScript, the API is its own (`hook()`, `Module.*`, `Memory.*`, `Java.use`, `Syscall.trace`), and nothing frida-related has to be on the device. Just the `renef_server` and a rooted phone.

```
┌──────────────┐   stdio/MCP   ┌─────────────┐  TCP :1907   ┌───────────────┐
│ MCP client   │ ◄───────────► │android-renef│ ◄──────────► │ renef_server  │
│ (AI agent)   │               │    -mcp     │  (adb fwd)   │ on device(adb)│
└──────────────┘               └─────────────┘              └──────┬────────┘
                                                                   │ agent socket
                                                                   ▼
                                                          ┌─────────────────┐
                                                          │ libagent.so     │
                                                          │ inside target   │
                                                          │ app (Lua VM)    │
                                                          └─────────────────┘
```

## Documentation

New to this? The [`docs/`](docs/) folder is a guided introduction written for
newcomers: [getting started](docs/getting-started.md) (install to first hook),
[how it works](docs/how-it-works.md) (the architecture), [using the
tools](docs/using-the-tools.md) (task-by-task walkthroughs), [Renef Lua in five
minutes](docs/lua-primer.md), and [troubleshooting](docs/troubleshooting.md).
There's also a worked [SSL-unpinning walkthrough](docs/walkthrough-ssl-unpinning.md)
and an [advanced topics](docs/advanced.md) guide. The rest of this README is the
reference.

## Relationship to renef-mcp

There is another MCP server for Renef,
[ahmeth4n/renef-mcp](https://github.com/ahmeth4n/renef-mcp). Since its 0.4.0
release it also talks to `renef_server` over a direct TCP connection instead of
scraping the `renef>` CLI prompt. Both use the framed requests (`@req`/`@done`)
added in Renef 0.4.0; this package also still works with an older server, in the
original line mode. The differences are packaging and tool surface:

| | android-renef-mcp (this package) | renef-mcp 0.4.0 |
|---|---|---|
| Packaging | ~165 KB Python wheel (stdlib + `mcp`) | ~59 MB unpacked; ships Linux, macOS and Android binaries |
| Device binaries | downloaded from this repo's pinned, CI-built release assets and SHA256-verified | bundled in the package |
| Tool surface | 50 focused tools | 47 tools (broader catalog) |

Upstream's bundled binaries are convenient offline, but they make the package
much larger and couple each release to a binary set. This package keeps the
wheel small and downloads the pinned, CI-built `renef_server`/`libagent.so`
only when needed.

Credit where due: the server lifecycle tools, framework detection, the Lua
script library and the SSL-pinning knowledge base here are adapted from
[ahmeth4n/renef-mcp](https://github.com/ahmeth4n/renef-mcp) (MIT) and the
Renef examples (Apache-2.0), credited in their sections below.

## Tools (50)

**Status and discovery** (no target needed)

- `renef_status()` — adb devices, port forward, server ping/pong, session state
- `renef_list_apps(third_party_only)` — installed packages
- `renef_list_processes()` — running processes, for `renef_attach`

**Server lifecycle** (no session needed)

- `renef_server_deploy(source)` — push `renef_server` + `libagent.so` to the
  device, set permissions and the SELinux context the agent needs, verify by md5.
  With the default `source="auto"` it prefers a local Renef build and otherwise
  downloads the pinned, CI-built binaries (SHA-verified) — no NDK required
- `renef_server_start()` / `renef_server_stop()` / `renef_server_restart()` —
  root-managed lifecycle with ping verification
- `renef_server_logs(lines)` — tail the server log on the device

**Session**

- `renef_attach(pid)` — inject the agent into a running process
- `renef_spawn(package, hold)` — spawn an app gated at startup (ptrace pause)
  and inject the agent. The first exec auto-resumes it, or call `renef_resume`
  without a script. With `hold=true` the gate stays shut until `renef_resume`,
  so you can install every hook before any app code runs
- `renef_resume()` — resume a spawn-gated process
- `renef_disconnect()` — close the session; the target keeps running, and so
  do its hooks until the next attach/spawn or a server stop

**Execution**

- `renef_exec(lua, timeout)` — run Lua in the target and get back its `print()`
  output. The workhorse, and multi-line Lua is fine. `timeout` (default 30s,
  up to 600s) is how long to wait for the script to finish. Syntax errors come
  back as errors with the parser's message
- `renef_load_script(path, timeout)` — run a Lua file from the host machine
- `renef_rpc(expression, timeout)` — evaluate one Lua expression and get back a
  single JSON line, instead of parsing `print()` text. Good for reading a value:
  `renef_rpc("Module.find('libc.so')")`

**Memory**

- `renef_mem_scan(pattern, module, timeout)` — scan for a hex pattern. Prefer `module="libfoo.so"`, which uses Lua `Memory.search` and takes spaces and `??` wildcards. Without a module it's the upstream full-process scan: compact hex only, and a large app can take tens of seconds (`timeout` defaults to 60s, up to 120s)
- `renef_mem_read(addr, size)` — hexdump, up to 4096 bytes
- `renef_mem_read_value(addr, size, signed)` — integer read, 1/2/4/8 bytes,
  unsigned unless `signed=true`
- `renef_mem_read_string(addr, max_len)` — NUL-terminated C string
- `renef_pointer_chain(base, offsets, size)` — follow a chain of pointers in one
  call and dump what is at its end: `renef_pointer_chain("libfoo.so+0x1234",
  ["0x10", "0x8"])` ends at `[[libfoo.so+0x1234] + 0x10] + 0x8`. Shows each step;
  a null or bad pointer is reported instead of crashing the app
- `renef_mem_write(addr, hex_bytes)` — write raw bytes
- `renef_mem_write_value(addr, value, size)` — write an integer, verified by
  reading it back. Pass values above 2^53 as a string such as
  `"0xffffffffffffffff"`
- `renef_mem_patch(addr, hex_bytes)` — like `mem_write` but via `Memory.patch`,
  which handles `mprotect` itself, so read-only code pages are fair game
- `renef_memory_map(filter)` — the target's memory ranges (start-end, size,
  perms, path) from `Process.enumerateRanges`; `filter` substring-matches the path
- `renef_memdump(pid, start, size)` — read another process's memory over
  `/proc/<pid>/mem` with **no injection and no attach** (server-only). Omit
  `start` to list that pid's map first

**Modules**

- `renef_module_list()` and `renef_module_find(name)` — loaded libraries, base
  addresses
- `renef_module_exports(name, filter, limit)` / `renef_module_symbols(name, filter, limit)`
- `renef_sections(lib)` — ELF sections of a loaded library
- `renef_find_export(lib, pattern)` — exported symbols by glob (`pthread_*`),
  with offset and absolute address
- `renef_disassemble(addr, count)` — disassemble instructions at an absolute
  address (`Module.disassemble`)
- `renef_framework_detect()` — flags Flutter, React Native, Unity, Xamarin or
  Cordova by their characteristic libraries
- `renef_hook_generate(lib, symbol_or_offset)` — server-generated Lua hook
  template; give it a symbol and it resolves the offset first

**Hooks**

- `renef_hook_native(lib, offset, on_enter, on_leave, caller, async_hook)` —
  trampoline hook by default; pass `caller="libtarget.so"` for the PLT/GOT
  backend. Callbacks are Lua statements over `args[0..7]` (onEnter) and `retval`
  (onLeave). Find offsets with `renef_module_exports` first. `async_hook=true`
  runs `onEnter` off the hot path (observe-only) for very hot functions
- `renef_replace(lib, offset, body)` / `renef_revert(lib, offset)` — replace a
  native function wholesale (`Interceptor.replace`); the body's return becomes
  the result. `renef_revert` also undoes a native `renef_hook_native`
- `renef_hook_java(class_name, method, signature, on_enter, on_leave)` — ART method
  hook. Classes in slash form (`com/example/Class`), JNI signatures. `args[0]`
  is the ArtMethod pointer, `args[1]` is `this`, `args[2..]` are the parameters,
  and `args.skip = true` bypasses a void method. `onLeave` can replace the
  result; for a String, `retval.value` is the original and returning
  `JNI.string("new")` replaces it
- `renef_java_method_info(class_name, method, signature)` — inspect the ART record
  behind a Java method: ArtMethod address, flags, entry point, native/static/
  hooked state, and for native methods the bound JNI function. This is the way
  to confirm a `renef_hook_java` hook (`hooked=true`)
- `renef_list_hooks()` / `renef_unhook(hook_id | "all")` — native hooks only.
  Java hooks aren't in the upstream registry; they're cleared on the next
  attach/spawn or a server stop (use `renef_java_method_info` to confirm one)
- `renef_watch(seconds)` — capture hook/strace output for a window. Holds the
  session (other session tools wait), capped at 60s, and shows nothing if the
  app does nothing. Output from a hook your own script triggers comes back in
  that `renef_exec` reply instead
- `renef_events(wait_ms)` — collect buffered hook/trace output *without* holding
  a watch window; poll it between other calls
- `renef_trace_syscalls(names, category, seconds)` — trace syscalls (by name, or
  a `file`/`network`/`memory`/`process`/`ipc` category), watch for a window, then
  stop. Prefer a few names: a whole category can crash a busy app when it stops
- `renef_java_classes(filter, limit)` — list loaded Java classes, filtered in the
  target (an app can have tens of thousands)

**Diagnostics**

- `renef_backtrace()` — current-thread call stack

**Script library** (vendored from [ahmeth4n/renef-mcp](https://github.com/ahmeth4n/renef-mcp), MIT, and the Renef examples, Apache-2.0; both licenses ship in `renef_mcp/scripts/`)

- `renef_list_scripts()` — 26 bundled examples: hook demos, tracing, working
  bypasses like `flutter_ssl`, `ssl_unpin` and `root_bypass`, the upstream
  recipe templates (`ssl_pinning_bypass`, `root_emulator_bypass`,
  `root_frida_detection_bypass`, `java_reflection_dump`, `taint_filter`,
  `engine_capture`), `crypto_hooks`, and `java_hook_engine_test`
- `renef_get_script(name)` — the Lua source, ready for `renef_load_script`

**Technique knowledge base** (vendored from ahmeth4n/renef-mcp, MIT)

- `renef_technique_list()` — categories and platforms; currently `ssl_pinning`
  for android_native, flutter, react_native, unity, xamarin and cordova_ionic
- `renef_technique(category, platform)` — the assembled guide, e.g.
  `renef_technique("ssl_pinning", "flutter")`

Resources: `renef://status` for live chain status, `renef://docs/lua-api` for the
Lua API reference of the pinned Renef version. It ships with the package
(`renef_mcp/docs/lua-api.md`), so no Renef checkout is needed. There's also a
`renef_expert(task)` prompt that keeps agents from accidentally writing Frida
code.

Every tool carries an MCP annotation: read-only tools (status, listings, memory
reads, disassembly) are marked `readOnlyHint`, and ones that change the target or
device (writes, hooks, `Interceptor.replace`, server lifecycle) `destructiveHint`,
so a client can auto-approve the safe ones. The server runs on both `mcp` 1.x and
`mcp` 2.x (`mcp` 2.x needs Python 3.11+).

## Usage

Requirements: Python 3.10+, `adb`, and a rooted ARM64 device on which apps can
read `/data/local/tmp` (the agent library is injected from there). The Renef binaries
themselves you have two ways to get:

- **No build needed.** `renef_server_deploy()` downloads `renef_server` and `libagent.so` that CI builds from the pinned renef source (see
  `renef_mcp/BINARIES_PIN`), SHA-verified against the release's checksums, and caches them under `~/.cache/android-renef-mcp/`.
- **Build your own.** If you want binaries from your own checkout (useful while
  hacking on Renef itself):

```bash
git clone https://github.com/Byterialab/renef
cd renef
make                # produces build/android/renef_server and libagent.so
```

Then install this package and register it with your MCP client. It's on PyPI,
so this is all you need:

```bash
pip install android-renef-mcp
```
```bash
claude mcp add renef -- android-renef-mcp
```

From a source checkout meanwhile:

```bash
git clone https://github.com/FlyPhantomFly/android-renef-mcp
cd android-renef-mcp
uv sync
claude mcp add renef -- uv run --directory ~/github/android-renef-mcp android-renef-mcp
```

Or the JSON form most clients accept:

```json
{
  "mcpServers": {
    "renef": {
      "command": "uv",
      "args": ["run", "--directory", "/home/<you>/android-renef-mcp", "android-renef-mcp"]
    }
  }
}
```

After that you don't need to touch adb yourself: `renef_server_deploy()` gets
the binaries (downloaded or local) onto the device, `renef_server_start()`
starts the server as root and sets up the port forward, and `renef_status()`
confirms the chain. If you'd rather do it
by hand, the old route still works:

```bash
adb shell "su -c '/data/local/tmp/renef_server'"   # start the server (root)
```

The server takes no arguments. Environment variables, should you need them:
`RENEF_SERIAL` (adb serial of the device to use; falls back to
`ANDROID_SERIAL`), `RENEF_HOME` (Renef checkout, for local builds; default
`~/github/renef`), `RENEF_BIN_DIR` (where `renef_server_deploy` finds the built
binaries; default `<RENEF_HOME>/build/android`), `RENEF_HOST`/`RENEF_PORT`
(server address, default `127.0.0.1:1907` over the adb forward) and `RENEF_ADB`
(adb binary path).

### More than one device

With a second phone or an emulator attached, choose one with `RENEF_SERIAL`
(or adb's own `ANDROID_SERIAL`) in the MCP client's environment:

```bash
claude mcp add renef -e RENEF_SERIAL=<serial> -- android-renef-mcp
```

Every adb call and the port forward then go to that device. Without it, the
tools refuse to guess and say which devices are attached. If `tcp:1907` is
already forwarded to something else, `renef_status` reports it instead of
reusing it; remove that forward or set `RENEF_PORT` to a free port.

### When a call fails

- `exec timed out` means the script did not finish within `timeout`. It may
  still be running in the target and is never sent twice. The next command
  waits for it to finish first, and says so if the target is still busy.
- If the server or the target goes away, the call says the connection was
  lost and the session is closed; attach or spawn again. `renef_server_stop`
  and `renef_server_restart` close the session themselves.
- `attach(...) was accepted but agent eval failed ... Failed to connect to
  agent`, with the app restarting under a new pid, means the app crashed while
  the agent was injected (`adb logcat -b crash` shows a `SIGTRAP`). The usual
  cause is a root-hiding module, such as SUSFS's `sus_path`, hiding
  `/data/local/tmp` from apps.

A session then looks like this:

```
renef_status
renef_spawn("com.example.app")
renef_module_exports("libtarget.so", filter="crypt")
renef_hook_native("libtarget.so", "0x1a2b3",
                  on_enter="print('arg:', Memory.readString(args[0]))")
renef_watch(5)
renef_unhook("all")
renef_disconnect()
```

## Worked examples

If you want to see what the tools actually look like on a real target, there
are eleven worked challenges in
[`scripts/Frida_Labs_Examples`](scripts/Frida_Labs_Examples/). Each one is a
Frida_Labs exercise translated to Renef Lua, with a step-by-step solution next
to it. All eleven were verified twice on a rooted ARM64 device — Java hooks,
native hooks, reflection, and a direct native call through Renef's
`NativeFunction`.

## Local development

A small Makefile wraps the usual loop (it is not the Renef build — device
binaries are built in the renef checkout as shown above):

```
make test          # offline unit tests, no device needed
make e2e           # device suite on a connected device
make check         # compileall + unit tests
make wheel         # sdist + wheel into dist/
make lab N=0x4     # run one Frida_Labs verification live
```

The offline unit tests are in `tests/` and run in CI on Python 3.10 to 3.14.
The device suites (`test_e2e.py`, the Frida_Labs harness) and `reports/` are
kept local and gitignored; on a fresh clone `make e2e` and `make lab` say so
instead of failing. With several devices attached, export `RENEF_SERIAL` and
`ANDROID_SERIAL` before `make e2e` or `make lab`. The device suite expects
`renef_server` to be running and the test app freshly started; it restarts the
server near the end, so stop it afterwards if it was not running before.

Releases: pushing a `v*` tag runs one workflow that tests, builds the device
binaries from the pinned Renef commit, attaches them to the GitHub release,
and only then publishes to PyPI.

### Agent skills

Project skills live in `.opencode/skills/` and are linked from `.claude/skills/`,
so opencode and Claude Code read the same files. Edit the `.opencode` copy.

| Skill | Use it for |
|---|---|
| `renef-instrumentation` | driving a target through the MCP tools |
| `renef-upstream-sync` | moving to a newer Renef and preparing a release |
| `android-renef-mcp-code-review` | reviewing changes to this repo |
| `renef-protocol-audit` | auditing the wire protocol, session and deploy code |
| `renef-mcp-count-sync` | keeping stated tool and script counts right after a change |

## Planned integration

This server is planned for integration into
[android-re-mcp](https://github.com/FlyPhantomFly/android-re-mcp) as its
Frida-alternative dynamic instrumentation layer. Until then, this repo is the
standalone source.

## Community

<p align="center">
  <a href="https://t.me/+WeB9czfzI54zNWY5">
    <img src="https://img.shields.io/badge/Telegram-Reverse%20Engineering%20Discussion-2CA5E0?style=for-the-badge&logo=telegram&logoColor=white" alt="Telegram: Reverse Engineering Discussion" />
  </a><br />
  <a href="https://t.me/Fly_Phantom_Fly">
    <img src="https://img.shields.io/badge/Telegram-%40Fly__Phantom__Fly-26A5E4?style=for-the-badge&logo=telegram&logoColor=white" alt="Telegram: @Fly_Phantom_Fly" />
  </a>
</p>

## License

Apache-2.0, © 2026 FlyPhantomFly. The bundled Lua scripts and technique
documents come from [ahmeth4n/renef-mcp](https://github.com/ahmeth4n/renef-mcp)
(MIT, © 2025 Byteria) and the Renef examples (Apache-2.0, © Byterialab).
License texts live in `renef_mcp/scripts/` (MIT and Apache-2.0) and
`renef_mcp/techniques/` (MIT).

# How it works

Once you can picture the four pieces between your agent and the app, every tool
falls into place. This page is conceptual — no commands to run, just the model.

## The chain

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

Read it left to right:

1. **The MCP client** is your agent. It calls tools like `renef_attach` by
   sending JSON over stdin/stdout. It never talks to the phone directly.
2. **android-renef-mcp** is this package — a small Python program the client
   launches. It turns each tool call into Renef commands, and it is the only
   piece that knows about `adb`. Everything it does is on your computer.
3. **`renef_server`** runs *on the phone*, as root. It is reached over a plain
   TCP socket that `adb forward` exposes on your computer as `127.0.0.1:1907`.
   It is what actually injects code, reads memory, and installs hooks.
4. **`libagent.so`** is the Renef agent. When you attach to or spawn an app, the
   server loads this library *inside that app's process*. It hosts a small
   **Lua virtual machine** — the Lua you write in `renef_exec` and in hook
   callbacks runs here, with the app's own memory as its playground.

So a hook you install is code running inside the target app; the output travels
back agent → server → this package → your client.

## Why the device must be rooted

Loading a library into another process and reading its memory are things
Android forbids by default. `renef_server` needs root to do them. The agent
library is staged in `/data/local/tmp` and injected from there, so that path
must be visible to the app — which is exactly what some root-hiding modules
block (see [Troubleshooting](troubleshooting.md)).

Nothing Frida-related is installed on the phone. The only two files pushed are
`renef_server` and `libagent.so`, and they live in `/data/local/tmp`, which a
reboot clears — hence you re-deploy after a reboot.

## Renef, not Frida

If you've used Frida, the shape is familiar but three things differ:

- You write **Lua**, not JavaScript.
- The API is Renef's own: `hook()`, `Module.*`, `Memory.*`, `Java.use`,
  `Syscall.trace`, `Interceptor.replace`. There is a one-page translation table
  in [Renef Lua in five minutes](lua-primer.md).
- It uses a **trampoline** hook engine by default, with a PLT/GOT backend
  available when you need it.

## What a "session" is

A **session** is one attached (or spawned) target. The rules are simple and
worth knowing, because most "why did that fail?" moments come from them:

- **One target at a time.** The server is single-client, and this package keeps
  **one** TCP connection and at most **one** attached target, with a lock
  serializing everything. Attaching somewhere new, or spawning, replaces the
  current session.
- **The session is separate from the server.** `renef_disconnect` ends the
  session but leaves `renef_server` running and the app alive. Stopping or
  restarting the server ends any session with it.
- **Hooks outlive a disconnect.** Native and Java hooks keep running in the app
  after `renef_disconnect`, until the next attach/spawn into it or a server
  stop. `renef_unhook` is how you take native hooks out deliberately.
- **Calls are serialized.** If one tool is still working (a long `renef_watch`,
  a full-process `renef_mem_scan`), the next waits for it rather than
  interleaving. A tool never sends the same command to the target twice.

## Attach vs. spawn

Two ways to get a session, for two situations:

- **`renef_attach(pid)`** injects into an app that is **already running**. Use it
  when the thing you care about happens after startup, or the app is already in
  the state you want.
- **`renef_spawn(package)`** starts the app **gated at startup** — paused by
  ptrace before its own code runs — injects the agent, then lets it go. Use it
  when you need to hook something that happens *during* startup (certificate
  pinning set up in `onCreate`, an early root check), because with attach the
  app has already run past it.

Spawn has a **hold** mode (`renef_spawn(package, hold=True)`): the app stays
paused across as many calls as you like, so you can install every hook first and
only then call `renef_resume`. Without hold, the first `renef_exec` (or an
explicit `renef_resume`) lets the app run.

## The wire protocol, briefly

You never see this, but it explains a couple of behaviors. This package talks to
`renef_server` in its original **line mode**: it sends a command, then reads
lines back until a **completion marker** (a unique nonce) tells it the reply is
done. That's why:

- A command that doesn't finish in time reports a **timeout** but is never
  resent — it may still be running, and the next call waits for the target to
  free up.
- **Hook and trace output is buffered separately** from command replies. You
  pull it with `renef_watch` (a streaming window) or `renef_events` (a quick,
  non-blocking poll). Output from a hook that *your own* `renef_exec` triggers
  comes back in that same reply, because you caused it inline.

(Renef 0.4.0 also has a newer *framed* protocol. This package deliberately stays
on line mode, which is simple and battle-tested here; the newer
[ahmeth4n/renef-mcp](https://github.com/ahmeth4n/renef-mcp) uses the framed one.
See the project README for the full comparison.)

## Getting the binaries

`renef_server` and `libagent.so` are built by this repo's CI from a **pinned**
Renef commit (recorded in `renef_mcp/BINARIES_PIN`) and attached to each GitHub
release. `renef_server_deploy()` downloads the set matching the package version,
checks it against the release's published SHA256 sums, and caches it under
`~/.cache/android-renef-mcp/`. If you're hacking on Renef itself you can point it
at your own build instead (`source="build"`); the README covers that.

---

Now that the model is clear, **[Using the tools](using-the-tools.md)** walks
through the common tasks.

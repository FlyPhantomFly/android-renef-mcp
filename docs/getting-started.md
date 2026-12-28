# Getting started

By the end of this page you will have attached to a running app and watched one
of its functions get called. The whole thing is five tool calls once the setup
is done.

## What you need

- **A rooted Android phone with an ARM64 CPU** (almost all modern phones), or a
  rooted ARM64 emulator. Renef injects its agent from `/data/local/tmp`, so that
  directory has to be readable by apps (see the note on SUSFS in
  [Troubleshooting](troubleshooting.md) if you use a root-hiding module).
- **`adb`** (Android Debug Bridge) on your computer, and the phone connected and
  authorized — `adb devices` should list it.
- **Python 3.10 or newer.**
- **An MCP client.** This guide uses [Claude Code](https://claude.ai/code), but
  any MCP client works; the tool names are the same everywhere.

You do **not** need to build Renef or install anything on the phone by hand. The
server downloads the device binaries for you.

## 1. Install the package

It is on PyPI:

```bash
pip install android-renef-mcp
```

## 2. Register it with your MCP client

For Claude Code:

```bash
claude mcp add renef -- android-renef-mcp
```

Most other clients take a JSON block instead:

```json
{
  "mcpServers": {
    "renef": { "command": "android-renef-mcp" }
  }
}
```

If more than one device is attached (a phone **and** an emulator, say), tell it
which one to use with the device's adb serial — the string `adb devices`
prints:

```bash
claude mcp add renef -e RENEF_SERIAL=ABCD1234 -- android-renef-mcp
```

Restart the client so it picks up the new server. You should now see the
`renef_*` tools available.

## 3. Check the chain

Ask the agent to run **`renef_status`**. This is the first thing to run in every
session — it touches every link without changing anything, and tells you what is
and isn't ready:

```
adb devices: ABCD1234
selected device: ABCD1234
adb forward: set ABCD1234 tcp:1907 -> ...
renef_server ping: no response (not started)
session: none
```

"No response" is expected the first time — the server isn't on the phone yet.

## 4. Put the server on the phone and start it

Two calls. Deploy once per phone (and again after upgrading this package); start
again after every reboot, since the files stay but the server does not:

- **`renef_server_deploy()`** downloads the pinned `renef_server` and
  `libagent.so` (CI-built, checksum-verified), pushes them to the phone, and
  sets the permissions and SELinux context the agent needs.
- **`renef_server_start()`** starts the server as root and sets up the
  `adb forward` so your computer can reach it.

Run `renef_status` again and the ping should now say **reachable**. The chain is
up.

## 5. Attach to an app and hook a function

Pick any third-party app that is running. `renef_list_processes` shows what's
running with its pid; `renef_list_apps(third_party_only=True)` lists what's
installed.

Attach to it by pid:

```
renef_attach(12345)
```

Now run some Lua inside it to prove the agent is live:

```
renef_exec("print('hello from inside', OS.getpid())")
```

Then hook a very common libc function — `open`, which fires whenever the app
touches a file. First find its offset, then hook it:

```
renef_find_export("libc.so", "open")
renef_hook_native("libc.so", "0xA9024",
                  on_enter="print('[open]', Memory.readString(args[0]))")
```

(Use the offset `renef_find_export` printed, not `0xA9024` — yours will differ.)

Finally, **`renef_watch(5)`** collects whatever the hook prints for five seconds.
Tap around in the app and you'll see the file paths it opens stream back.

## 6. Clean up

```
renef_unhook("all")     # remove the native hook
renef_disconnect()      # end the session; the app keeps running
```

The app is untouched after this except for any changes you made. You can leave
`renef_server` running for the next session, or stop it with
`renef_server_stop()`.

---

That's the whole shape of it: **status → deploy/start → attach → exec/hook →
watch → clean up.** Everything else is variations on those steps.

Next, read **[How it works](how-it-works.md)** to understand what each of those
calls is actually doing — it makes the rest of the tools obvious — or jump to
**[Using the tools](using-the-tools.md)** for more tasks.

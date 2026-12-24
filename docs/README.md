# android-renef-mcp documentation

This is the guide to **android-renef-mcp** — a small server that lets an AI
agent (or any [MCP](https://modelcontextprotocol.io) client) instrument live
Android apps with [Renef](https://renef.io). If you have never used Renef,
Frida, or an MCP server before, start at the top and work down.

The project's [README](../README.md) is the reference: a one-line description
of every tool and every setting. These docs are the opposite — they explain the
ideas and walk you through real tasks, so the reference makes sense when you
reach for it.

## Start here

1. **[Getting started](getting-started.md)** — what you need, how to install it,
   and a first session that attaches to an app and hooks a function. About
   fifteen minutes end to end.
2. **[How it works](how-it-works.md)** — the four pieces between your agent and
   the app, why the device has to be rooted, and what a "session" really is.
   Read this once and the rest of the tools stop being mysterious.

## Then, as you need it

3. **[Using the tools](using-the-tools.md)** — task by task: attach vs. spawn,
   running Lua, finding a function, hooking native and Java code, replacing a
   function, reading and writing memory, tracing syscalls, and collecting
   output. Each with a copy-pasteable example.
4. **[Renef Lua in five minutes](lua-primer.md)** — the little language you write
   inside hooks. If you know Frida's JavaScript, this is mostly a translation
   table. The full API reference ships with the package at
   [`renef://docs/lua-api`](../renef_mcp/docs/lua-api.md).
5. **[Troubleshooting](troubleshooting.md)** — the handful of things that go
   wrong the first time (a crash on attach, a hook that never fires, a timeout,
   two devices attached) and exactly what each one means.

## Worked examples and deeper material

6. **[Worked example: defeating SSL pinning](walkthrough-ssl-unpinning.md)** — a
   full session end to end: identify the stack, spawn held, apply a bypass,
   verify, clean up. The Java, native, and Flutter cases.
7. **[Advanced topics](advanced.md)** — the line protocol under load, the two
   hook backends, passive memory forensics, a limits reference, running your own
   binaries, mcp 1.x/2.x and tool annotations.

## A note on safety and scope

Renef is a dynamic-instrumentation tool for **security research, app analysis,
and debugging on devices you control**. It attaches to processes, reads and
writes their memory, and changes how their code behaves. Point it only at apps
and devices you are authorized to test. Everything here assumes that context.

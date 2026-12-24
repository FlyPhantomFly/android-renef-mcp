# Renef Lua in five minutes

The code you put in `renef_exec` and in hook callbacks is **Lua**, running
inside the target app, using Renef's API. This page is the quick version. The
complete reference ships with the package and is served at
[`renef://docs/lua-api`](../renef_mcp/docs/lua-api.md) — read that when you need
the exact arguments.

## The absolute basics

- `print(x, y)` returns output to you — **one line per argument**, not
  tab-joined.
- Hex and numbers are ordinary Lua: `0x1a2b`, `base + 0x40`.
- Lua integers are signed 64-bit, so a pointer at or above 2^63 prints as a
  negative number. Use `string.format("0x%x", v)` to see the bits.
- Strings in the app's memory are read with `Memory.readString(ptr)`.

## Addresses vs. offsets — the one thing to get right

- An **offset** is relative to a library's load base. `hook()` takes an offset.
- An **address** is absolute. `Module.disassemble`, `NativeFunction` and
  `Memory.*` take an address.
- Convert with `Module.find(lib) + offset`.

Mixing these up is the most common reason a hook does nothing or crashes.

## If you know Frida

| Frida (JavaScript) | Renef (Lua) |
|---|---|
| `Interceptor.attach(addr, {...})` | `hook("lib.so", offset, {onEnter=function(args) end, onLeave=function(retval) end})` |
| `Interceptor.replace` | `Interceptor.replace("lib.so", offset, function(args) return 0 end)` |
| `Interceptor.revert` | `Interceptor.revert("lib.so", offset)` |
| `new NativeFunction(p, 'int', ['pointer'])` | `NativeFunction(addr, "int", {"pointer"})` |
| `Module.findExportByName(lib, name)` | `Module.findExportByName("lib.so", "glob*")` → table of `{name, offset}` |
| `Module.getBaseAddress(lib)` | `Module.find("lib.so")` |
| `Instruction.parse` | `Module.disassemble(addr, count)` |
| `Process.enumerateRanges()` | `Process.enumerateRanges()` |
| `Java.perform(fn)` | not needed — you're already in the right context |
| `Java.use("a.b.C")` | `Java.use("a/b/C")`, then `:new(sig, ...)` or `:call(method, sig, ...)` |
| `Cls.m.implementation = ...` | `hook("a/b/C", "m", "(I)Z", {onEnter=..., onLeave=...})` |
| `send(obj)` | `send(table)` → one `[event] {json}` line |

## Hooks, from inside Lua

The MCP tools `renef_hook_native` / `renef_hook_java` take your callback bodies
as **strings** and wrap them in the real `hook()` call for you. When you write
raw Lua in `renef_exec`, you call `hook()` directly:

```lua
-- native
hook("libc.so", 0xA9024, {
  onEnter = function(args)
    print("[open]", Memory.readString(args[0]))   -- args[0]..args[7] = x0..x7
  end,
  onLeave = function(retval)                       -- retval is x0
    print("  -> fd", retval)
  end,
})

-- java (ART): class uses slashes, signature is JNI
hook("com/example/Login", "setPassword", "(Ljava/lang/String;)V", {
  onEnter = function(args)
    -- args[0] = ArtMethod, args[1] = this, args[2..] = parameters
    print("[password]", tostring(args[2]))
    -- args.skip = true  -- skip the original (needed to bypass a void method)
  end,
})
```

For a Java method that returns a String, `retval.value` is the original text and
returning `JNI.string("new")` replaces it.

## Calling the app's own functions

```lua
local base  = Module.find("libc.so")
local fopen = NativeFunction(base + 0x90000, "pointer", {"pointer", "pointer"})
local fp    = fopen("/proc/self/cmdline", "r")
```

A call you make this way **does** trip any hook you installed on it, and that
hook's output comes back in the same `renef_exec` reply.

## Handy building blocks

| Call | What it gives you |
|---|---|
| `Module.find("lib.so")` | load base, or nil if not loaded |
| `Module.findExportByName("lib.so", "glob*")` | `{ {name, offset}, ... }` |
| `Module.disassemble(addr, count)` | instructions (count capped at 1024) |
| `Process.enumerateRanges()` | `{ {start, end, size, perms, path}, ... }` |
| `Process.enumerateThreads()` | thread ids |
| `OS.getpid()` | this process's pid |
| `Memory.readString(ptr)` / `Memory.read*` | read memory |
| `Memory.patch(addr, bytes)` | write even to read-only code pages |
| `Java.use("a/b/C")` | a handle for `:new(...)` / `:call(...)` |
| `Java.enumerateLoadedClasses()` | every loaded class (there are many) |
| `Syscall.trace{category="file"}` … `Syscall.stop()` | syscall tracing |
| `send(table)` | emit one structured `[event] {json}` line |

## A gotcha or two

- Printing from the script is the only way to see a value — `renef_exec` returns
  **printed** output, nothing else.
- Don't call a hooked Java method from inside its own hook.
- Small static methods can be inlined and never hit a Java hook; hook the caller
  instead.

That's enough to read and write most scripts. Everything precise — every
argument, every return shape, the hook limits — is in the full
[Lua API reference](../renef_mcp/docs/lua-api.md).

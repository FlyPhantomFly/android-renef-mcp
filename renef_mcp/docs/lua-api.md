# Renef Lua API reference

For the Renef agent pinned in `renef_mcp/BINARIES_PIN` (Renef 0.4.0). Written
from the agent's registration code in `src/agent/lua/` and `src/agent/hook/`;
when the two disagree, the source wins. Renef is not Frida: the names below
are the whole API, and several that look like Frida's take different
arguments.

Conventions: an *address* is an absolute integer; an *offset* is relative to a
library's load base (`Module.find(lib) + offset` is the address). Lua integers
are signed 64-bit, so a pointer or value at or above 2^63 prints as negative;
`string.format("0x%x", v)` shows the bits correctly.

## Output

| Call | Result |
|---|---|
| `print(...)` | One output line **per argument** (not tab-joined). Queued, so it never blocks the target |
| `console.log(msg)` | One line |
| `send(table)` | One line `[event] <compact JSON>`. A plain sequence becomes an array, anything else an object. Written immediately, so it can appear before earlier `print` lines |
| `RED`, `GREEN`, `YELLOW`, `BLUE`, `MAGENTA`, `CYAN`, `WHITE`, `RESET` | ANSI colour strings |

Output from hook callbacks and agent threads goes to the server's event
buffer, not to the command that happens to be running. `renef_watch` collects
it. Output from a hook that the running script triggered itself (for example
through `NativeFunction` or a `Java.use` call) comes back in that script's reply.

## Hooks

### `hook(lib, offset, callbacks)` — native

- `callbacks.onEnter = function(args)`: `args[0]`..`args[7]` are x0–x7.
  Assigning `args[i] = v` changes the argument the original receives.
- `callbacks.onLeave = function(retval)`: `retval` is x0 as an integer. Return
  nil to keep it, an integer (or `JNI.int/long/boolean(v)`) to replace it, or
  `JNI.string(s)` to return a new Java string from a JNI function.
- `callbacks.caller = "libapp.so"` (or a table of names): patch that library's
  PLT/GOT entries instead of the function itself. Without it the hook is an
  inline trampoline. There is no `__hook_type__`; the old global does nothing.
- `callbacks.async = true`: `onEnter` runs later on an agent thread and can
  only observe. Native hooks only, no `onLeave`.
- A library that is not loaded yet is hooked when it loads.
- Errors: `Failed to install native hook`, or the hook limit (128 native,
  128 Java).

### `hook(class, method, signature, callbacks)` — Java (ART)

- `class` uses slashes: `"com/example/Foo"`. `signature` is JNI:
  `"(Ljava/lang/String;I)Z"`.
- `onEnter(args)`: `args[0]` is the ArtMethod pointer, `args[1]` is `this` for
  instance methods, parameters follow. For static methods parameters start at
  `args[1]`. `args.class`, `args.method`, `args.signature` and `args.isStatic`
  describe the call. `args.skip = true` skips the original (needed for void
  methods you want to bypass).
- `onLeave(retval)`: `retval.raw` is the raw return register; for a String,
  `retval.value` holds its text. Return a replacement like `onLeave` above.
- Error text names the reason, for example a missing class or method.
- Java hooks are not listed by `hooks`/`renef_list_hooks` and are not removed
  by `unhook`; they are restored when the agent connection closes, which the
  server does on the next attach/spawn or when it stops. Closing the MCP
  session (`renef_disconnect`) leaves every hook, native or Java, in place.

### `Interceptor`

| Call | Effect |
|---|---|
| `Interceptor.replace(lib, offset, fn [, caller])` | `fn(args)` runs **instead of** the function; its return (number, boolean, nil = 0) is the result |
| `Interceptor.revert(lib, offset)` | Removes a `hook()` or `replace` at that place. Raises an error if nothing is installed there |

Inside a replacement, calling the function's own address through
`NativeFunction` runs the original.

### `NativeFunction(address [, retType [, argTypes]])`

Returns a callable. Up to 8 integer/pointer and 8 float/double arguments.
Numbers pass by value, strings as a pointer to their bytes, booleans as 0/1.
`argTypes` marks float slots (`{"pointer", "double"}`). `retType`: `"pointer"`
(default), `"int"`, `"long"`, `"uint"`, `"bool"`, `"string"`, `"float"`,
`"double"`, `"void"`. Calls made this way **do** trigger hooks.

The agent never triggers hooks with its own calls (its Lua VM, allocator and
output threads), so hooking a libc function the agent also uses is safe.

## Module

| Call | Result |
|---|---|
| `Module.list()` | One string: maps-style lines of loaded libraries |
| `Module.find(name)` | Base address, or nil |
| `Module.exports(name)` | `{ {name=, offset=}, ... }`, or nil |
| `Module.symbols(name)` | Same, from the symbol table (includes non-exported) |
| `Module.findExportByName(name, pattern)` | Exports matching a glob (`*`, `?`; no wildcard = exact name) |
| `Module.disassemble(address, count)` | `{ {address, size, mnemonic, op_str, is_branch, is_call, is_jump}, ... }`, at most 1024. Raises an error for unreadable memory |

## Memory

| Call | Result |
|---|---|
| `Memory.read(address, size)` | Raw bytes as a string |
| `Memory.write(address, bytes)` | `true`. Needs writable memory |
| `Memory.patch(address, bytes)` | `true`/`false`. Changes page protection itself, so it works on code |
| `Memory.readU8(address)`, `readU16`, `readU32`, `readU64` | Integer (`readU64` is signed in Lua) |
| `Memory.writeU8(address, value)`, `writeU16`, `writeU32`, `writeU64` | Nothing |
| `Memory.readString(address [, maxLen=256])`, `Memory.readStr` | String; nil for address 0 |
| `Memory.alloc(size [, prot="rw-"])` | Address of a new mapping, or `nil, err` |
| `Memory.allocStr(s)` | Address of a NUL-terminated copy |
| `Memory.free(address [, size])` | `true`, or `false, err` |
| `Memory.protect(address, size, prot)` | `true`, or `false, err`. `prot` like `"r-x"` |
| `Memory.search(pattern [, lib])` | `{ {library, addr, offset, hex, ascii}, ... }`, at most 1000. A pattern with spaces or `??` is hex bytes; otherwise it is a literal string |
| `Memory.scan`, `Memory.dump(results)` | Older scan helpers; `dump` prints `search` results |
| `hexdump(target [, length])`, `Memory.hexdump` | Formatted dump string of an address, string, Java object or byte table |

Reading or writing an unmapped address crashes the target; check with
`Process.enumerateRanges()` first when unsure.

## Process, Thread, OS, File

| Call | Result |
|---|---|
| `Process.enumerateRanges()` | `{ {start, end, size, perms, path}, ... }` for every mapping |
| `Process.enumerateThreads()` | Thread ids |
| `Thread.backtrace([fp])` | Frames `{index, pc, module, symbol, path, base, offset}`; `tostring()` or `print()` formats them. Inside a hook it starts at the hooked call |
| `Thread.id()` | Current thread id |
| `OS.getpid()`, `OS.kill(pid, sig)`, `OS.tgkill(tgid, tid, sig)` | Integers |
| `OS.listdir(path)` | Names without dotfiles, or nil |
| `File.read(path)`, `File.readlink(path)`, `File.fdpath(fd)` | String or nil |
| `File.exists(path)` | Boolean |
| `File.write(path, address, size)` | Writes target memory to a file (max 100 MB); `true` or `false, err` |

## Java

| Call | Result |
|---|---|
| `Java.use(class)` | Class wrapper, or `nil, err`. Slash form |
| `wrapper:new([sig="()V"], ...)` | Instance, or `nil, err` |
| `wrapper:call(method, sig, ...)` | Static call. Strings come back as Lua strings, other objects as instances |
| `instance:call(method, sig, ...)` | Instance call |
| `instance.raw` | Raw object pointer |
| `Java.array(type, data)` | Java array. `type` is a class or a primitive (`"byte"`, `"[B"`, `"int"`, ...); `data` is a table, or a string for bytes |
| `Java.registerClass{implements={...}, methods={name=fn}}` | Proxy object implementing the interfaces |
| `Java.methodInfo(class, method, sig)` or `Java.methodInfo(reflectedMethod)` | `{method, flags, entry, native, static, hooked, jni, bound}`, or `nil, err`. The string form may run the class's static initialiser |
| `Java.enumerateLoadedClasses()` | Class names from the app's class loader; can be tens of thousands |
| `JNI.string(s)`, `JNI.int(v)`, `JNI.long(v)`, `JNI.boolean(b)` | Typed return values for `onLeave` |
| `Jni.newStringUTF(s)`, `Jni.getStringUTF(ref)`, `Jni.getStringLength(ref)`, `Jni.deleteGlobalRef(ref)` | Raw JNI string helpers |

Calls through `Java.use` run on the agent's thread with the app's context
class loader once it is available. If an app class is not found, set that
thread's context class loader first (see `scripts/Frida_Labs_Examples/_prelude.lua`
in the source repository).

## Syscall tracing

| Call | Result |
|---|---|
| `Syscall.trace(name, ... [, opts])` | Number installed. `opts.onCall(info)`, `opts.onReturn(info)`, `opts.caller` |
| `Syscall.trace{category="file"}` | Categories: `file`, `network`, `memory`, `process`, `ipc` |
| `Syscall.traceAll()` | Every known syscall except `getpid`/`getuid` |
| `Syscall.untrace(name, ...)`, `Syscall.stop()` | Remove some or all |
| `Syscall.list([category])`, `Syscall.active()` | Tables, and also printed |

`onCall` gets `{name, tid, formatted, args}` (`args[1]..`, writable) and may set
`info.skip = true` with `info.retval`. `onReturn` gets `{name, tid, retval,
errno_str}` and may return a new result. Without callbacks each call prints
one formatted line.

## KCov

`KCov.open([entries])` returns a coverage object (needs a kernel with
`CONFIG_KCOV`) with `:enable()`, `:disable()`, `:collect([max])`, `:count()`,
`:reset()`, `:edges()`, `:diff(old_edges)` and `:close()`. Only the thread that
calls `enable()` is traced.

## Example

```lua
local base = Module.find("libc.so")
for _, e in ipairs(Module.findExportByName("libc.so", "open")) do
  print(string.format("%s at 0x%x", e.name, base + e.offset))
  hook("libc.so", e.offset, {
    onEnter = function(args) print("open " .. tostring(Memory.readString(args[0]))) end,
  })
end
```

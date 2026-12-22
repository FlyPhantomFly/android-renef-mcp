## Prerequisites

- A rooted ARM64 Android device with `adb` access.
- `renef_server` running on the device and `android-renef-mcp` registered in your MCP client.
- The challenge APK installed (`~/github/Frida_Labs/Frida 0xA/Challenge 0xA.apk`).
- Basic jadx/dex skills and small Lua snippets.
- Important: this is Renef, not Frida. There is no `Java.perform` and no
  `Interceptor.attach`. Renef 0.4.0 has its own `NativeFunction` and
  `Interceptor.replace`/`revert`, with Lua signatures that differ from Frida's.

## Getting ready

Start the app through the MCP with a gated spawn so the script runs before the
app's own code:

```
renef_spawn("<package>")
renef_load_script("<path-to-script>")
```

The first `renef_exec` (including `renef_load_script`) automatically resumes the
gated process. Nothing else needs to be attached.

## Challenge 0xA

The flag is produced by a native function `_Z8get_flagii` in
`libfrida0xa.so`. The Frida solution calls it with `new NativeFunction(...)` —
and since Renef 0.4.0, Renef has an equivalent (no `new`, and it takes a
plain address), so this is close to a direct translation. The function checks that the two arguments sum to `3`; we pass
`(1, 2)`.

On agents older than 0.4.0 there is no `NativeFunction`; the fallback there is
to patch the entry of `stringFromJNI()` (which the app does call) with three
hand-encoded ARM64 instructions that set `w0=1`, `w1=2` and branch to
`get_flag`.

```lua
-- Frida Labs 0xA: the flag comes from a native get_flag(int,int) in
-- libfrida0xa.so that the app never calls. Since Renef 0.4.0 there is a
-- NativeFunction API, so we can call it directly: the function checks that
-- the two arguments sum to 3 and logs the decoded flag.

local lib = 'libfrida0xa.so'
local base = Module.find(lib)
if not base then
    print('[0xA] ' .. lib .. ' not loaded; reload after the app draws')
    return
end

-- _Z8get_flagii @ 0x1dd60 (readelf), takes two ints, returns void
local get_flag = NativeFunction(base + 0x1dd60, 'void', { 'int', 'int' })
get_flag(1, 2)
print('[0xA] get_flag(1,2) called; check logcat tag FLAG')
```

## Running it

Package: `com.ad2001.frida0xa`. Script: `challenge_0xA.lua`.

Load the script, then bring the app back to the foreground (an `am start` of
the activity is enough). Check logcat:

```
D FLAG    : Decrypted Flag: FRIDA{DONT_CALL_ME}
```

The script calls `get_flag` directly and patches nothing, so the app's own UI
is unaffected; the flag appears only in the log.

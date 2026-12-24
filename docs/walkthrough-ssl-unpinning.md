# Worked example: defeating SSL pinning

This is a full session from start to finish — the kind of thing you'd actually
do. The goal: get an app that **pins its TLS certificate** to accept a proxy's
certificate instead, so you can read its HTTPS traffic in a tool like mitmproxy.

It assumes you've read [Getting started](getting-started.md) and have the chain
up (`renef_status` green). It does **not** assume you know which pinning library
the app uses — figuring that out is part of the job.

> **Scope.** Do this only on an app and device you're authorized to test.
> Pinning exists to stop exactly this; you're removing a protection on software
> you control, for analysis.

## The shape of the problem

Most apps pin in one of three places:

- **Java**, through a library like OkHttp, Conscrypt, or Android's own
  `TrustManagerImpl`. The most common case.
- **Native**, through OpenSSL/BoringSSL's `SSL_CTX_set_verify` inside some
  `.so`.
- **Flutter**, which does its own verification inside `libflutter.so` and
  ignores the system proxy entirely.

Pinning is set up **early** — often before the first screen. That's the key
decision: you'll `renef_spawn` with **hold**, install the bypass, *then* let the
app run, so verification never happens un-bypassed.

## 1. See what you're dealing with

Start the app once by hand (or `renef_attach` to it) and ask what framework it
is:

```
renef_framework_detect()
```

This flags Flutter, React Native, Unity, Xamarin, or Cordova by their
characteristic libraries. A plain-Java app matches none of them — that's your
signal it's the Java case. If it says **Flutter**, jump to
[the Flutter case](#the-flutter-case) below.

While you're attached, a quick look at what's loaded confirms the stack:

```
renef_module_list()                       # libflutter.so? libmonochrome.so?
renef_java_classes(filter="okhttp")       # OkHttp present?
renef_java_classes(filter="TrustManager") # Conscrypt / platform pinning?
```

Disconnect when you're done looking: `renef_disconnect()`.

## 2. The Java case (most apps): the bundled bypass

The package ships a Lua script, **`ssl_unpin`**, that hooks 30-plus known
pinning points at once — OkHttp 2/3, TrustManagerImpl, Conscrypt, Trustkit,
Appcelerator, Cordova, WebView, and more. You rarely need to know *which* one
the app uses; you install them all and the right ones take.

Fetch the source:

```
renef_get_script("ssl_unpin")
```

Now spawn the app **held**, run the bypass while it's still paused, and only
then resume — so pinning is neutralized before any network code runs:

```
renef_spawn("com.example.app", hold=True)
renef_exec(<<the ssl_unpin source you just fetched>>)
renef_resume()
```

`renef_exec` takes multi-line Lua, so pasting the whole script is fine. (If you
prefer a file, save the fetched source and use
`renef_load_script("/path/ssl_unpin.lua")` instead.) You'll see it print a line
per hook it installed:

```
=== Renef SSL Pinning Bypass ===
[1] TrustManagerImpl...
  [+] TrustManagerImpl.verifyChain
  [+] OkHttp3 CertificatePinner.check
  [-] Trustkit (not found)
  ...
```

`[+]` means a hook took; `[-]` just means that library isn't in this app, which
is expected.

## 3. Verify it worked

Point the device at your intercepting proxy and open a screen in the app that
makes a request. If traffic now shows up decrypted in the proxy, you're done.

If it *doesn't*, watch what the app is doing at the TLS layer:

```
renef_trace_syscalls(category="network", seconds=8)
```

Connections that still fail, or an app that falls back to no network at all,
point you at a pinning path the bundled script didn't cover — usually native or
Flutter.

## The native case

If the app pins in native code (common in games and apps with a C++ core), hook
BoringSSL's verify function and force it to succeed. Find it, then neuter it:

```
renef_find_export("libssl.so", "SSL_CTX_set_verify")
renef_module_find("libssl.so")        # confirm it's loaded and get the base
```

The cleanest fix is to **replace** the custom verify callback so it always
returns 1 (OK). When you know the offset of the app's verify routine:

```
renef_replace("libtarget.so", "0x4a1c0", "return 1")
```

Not sure which function it is? The technique knowledge base has a guide for this
exact stack:

```
renef_technique("ssl_pinning", "android_native")
```

Revert when you're finished: `renef_revert("libtarget.so", "0x4a1c0")`.

## The Flutter case

Flutter is its own world — it bundles BoringSSL inside `libflutter.so` and does
not honor the system proxy. The knowledge base and a dedicated bundled script
cover it:

```
renef_technique("ssl_pinning", "flutter")   # read this first — it's stack-specific
renef_get_script("flutter_ssl")             # pattern/offset-based libflutter bypass
```

Spawn held, run `flutter_ssl` the same way as `ssl_unpin` in step 2, resume, and
set your proxy. Flutter versions shift the verify routine's offset, so if the
pattern scan misses, the technique guide explains how to locate it for your
build.

## 4. Clean up

```
renef_unhook("all")     # remove native hooks (the Java hooks clear on re-attach)
renef_disconnect()      # end the session
```

## What you just learned

The pattern generalizes to almost any "make the app stop doing X" task:

1. **Identify the stack** (`renef_framework_detect`, `renef_module_list`,
   `renef_java_classes`).
2. **Spawn held** so you install before the app acts.
3. **Apply a known bypass** — a bundled script, or a targeted
   `renef_hook_java` / `renef_replace` guided by `renef_technique`.
4. **Verify** against real behavior, and **trace** (`renef_trace_syscalls`,
   `renef_watch`) when it doesn't work the first time.
5. **Clean up.**

For the individual tools used here, see [Using the tools](using-the-tools.md);
for the Lua inside the hooks, [Renef Lua in five minutes](lua-primer.md).

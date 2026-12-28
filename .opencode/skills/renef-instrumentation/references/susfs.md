# Testing Renef on a phone where SUSFS hides /data/local/tmp

Renef loads its agent from `/data/local/tmp/libagent.so`; the path is compiled in. When SUSFS hides `/data/local/tmp` from apps, attach is accepted, the app dies with `SIGTRAP` at an address ending in `060`, and the tool answers `Failed to connect to agent`.

## Try this first: a test process of your own

SUSFS hides the path from apps only. A Java process started from `adb shell` still sees it and runs the same Android runtime, so attach, exec, memory, module, native and Java hook tools can be tested in it with no change to the phone. An app does not help even if it has root. What needs a real app is `renef_spawn` and `renef_java_classes`.

```java
public class Loop { public static void main(String[] a) throws Exception {   // the injector waits for a malloc call
  for (int i = 0; i < 3; i++) new Thread(() -> { while (true) try {
    new java.io.FileInputStream("/proc/self/stat").close(); Thread.sleep(50); } catch (Throwable t) {} }).start();
  Thread.sleep(1800000); System.exit(0); } }
```

```bash
javac --release 8 Loop.java && d8 --min-api 26 --output . *.class && adb -s $S push classes.dex /data/local/tmp/renef_loop.dex
adb -s $S shell "CLASSPATH=/data/local/tmp/renef_loop.dex nohup app_process64 /system/bin --nice-name=renef_loop Loop >/dev/null 2>&1 &"
adb -s $S shell pidof renef_loop      # attach to this pid; afterwards kill it and delete the dex
```

A plain `sh` loop is no substitute: attach gets no answer and blocks the server for a minute.

## Unhiding the path

This lowers a protection of the user's phone and reboots it twice. Ask each time, name both, and wait for a yes. An approval for one test run does not cover the next. Restore the file whatever the result of the tests.

Set `S` to the phone's serial, and pass it on every adb command: an emulator may be attached too.

### 1. Confirm the cause

```bash
adb -s $S logcat -b crash -d | grep SIGTRAP | tail -3                            # fault addr ends in 060
adb -s $S shell "su -c 'grep -n local/tmp /data/adb/susfs4ksu/sus_path.txt'"     # the line is there
```

If only one of the two holds, the cause is something else: stop here. If a `sus_path.txt.renef-bak` already exists, an earlier run was not restored: compare it with the live file and tell the user before going on.

### 2. Back up, remove the line, reboot

Keep a second copy on the computer. Note the md5 for step 4.

```bash
F=/data/adb/susfs4ksu/sus_path.txt
adb -s $S shell "su -c 'cp -p $F $F.renef-bak && md5sum $F $F.renef-bak'"
adb -s $S shell "su -c 'cat $F.renef-bak'" > sus_path.txt.orig
adb -s $S shell "su -c 'sed -i \"/^\/data\/local\/tmp\$/d\" $F; grep -c local/tmp $F'"    # 0
adb -s $S reboot
```

SUSFS applies the list from a script that runs after boot. Wait for `getprop sys.boot_completed` to print 1, then 30 to 40 seconds more. The phone must be unlocked once before apps start normally.

### 3. Test

The binaries in `/data/local/tmp` survive the reboot; `renef_server` does not, so run `renef_server_start`. For the device suite, open the target app first:

```bash
RENEF_SERIAL=$S ANDROID_SERIAL=$S make e2e
```

### 4. Restore, reboot, check

```bash
# renef_disconnect and renef_server_stop first; force-stop the test app
adb -s $S shell "su -c 'cp -p $F.renef-bak $F && md5sum $F && grep -c local/tmp $F'"      # the md5 of step 2, and 1
adb -s $S shell "su -c 'rm $F.renef-bak'"                                                 # only when the md5 matches
adb -s $S reboot
adb -s $S shell "su -c 'dmesg | grep -i susfs | grep local/tmp | tail -3'"                # after boot: flagged again
```

Tell the user that the file is back, with the md5, and that the path is hidden again.

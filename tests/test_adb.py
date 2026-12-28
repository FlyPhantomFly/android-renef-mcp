"""F1: device selection and forward ownership."""

import os
import unittest
from unittest import mock

from renef_mcp import adb, config

DEVICES = "List of devices attached\nf982678d\tdevice\nemulator-5554\tdevice\n"


class FakeAdb:
    def __init__(self, devices=DEVICES, forwards=""):
        self.devices, self.forwards, self.calls = devices, forwards, []

    def __call__(self, *args, timeout=20.0):
        self.calls.append(args)
        if args == ("devices",):
            return self.devices
        if args == ("forward", "--list"):
            return self.forwards
        return ""


def env(**values):
    clean = {k: v for k, v in os.environ.items()
             if k not in ("RENEF_SERIAL", "ANDROID_SERIAL", "RENEF_HOST", "RENEF_PORT")}
    clean.update(values)
    return mock.patch.dict(os.environ, clean, clear=True)


class ListProcessesTests(unittest.TestCase):
    def test_the_newest_app_is_listed_on_a_busy_phone(self):
        # ps lists by pid, so the app started last comes last.
        lines = ["  PID NAME                       ", "    1 init", "    2 [kthreadd]"]
        lines += [f"{pid:5} com.android.systemui" for pid in range(2428, 2828)]
        lines += ["16494 com.liuzh.deviceinfo"]
        with mock.patch.object(adb, "device_adb", return_value="\n".join(lines)):
            procs = adb.list_processes()
        self.assertEqual(procs[-1], {"pid": 16494, "name": "com.liuzh.deviceinfo"})
        self.assertEqual(len(procs), 402)


class SerialTests(unittest.TestCase):
    def test_several_devices_without_choice_is_an_error(self):
        with env(), mock.patch.object(adb, "run_adb", FakeAdb()):
            with self.assertRaises(adb.AdbError) as ctx:
                adb.target_serial()
        self.assertIn("RENEF_SERIAL", str(ctx.exception))

    def test_renef_serial_wins(self):
        with env(RENEF_SERIAL="f982678d", ANDROID_SERIAL="emulator-5554"):
            self.assertEqual(adb.target_serial(), "f982678d")

    def test_android_serial_fallback(self):
        with env(ANDROID_SERIAL="emulator-5554"):
            self.assertEqual(adb.target_serial(), "emulator-5554")

    def test_single_device_needs_no_choice(self):
        one = "List of devices attached\nf982678d\tdevice\n"
        with env(), mock.patch.object(adb, "run_adb", FakeAdb(one)):
            self.assertEqual(adb.target_serial(), "f982678d")

    def test_device_commands_pass_serial(self):
        fake = FakeAdb()
        with env(RENEF_SERIAL="f982678d"), mock.patch.object(adb, "run_adb", fake):
            adb.list_processes()
        self.assertEqual(fake.calls[-1][:2], ("-s", "f982678d"))


class ForwardTests(unittest.TestCase):
    def test_foreign_forward_is_rejected(self):
        fake = FakeAdb(forwards="emulator-5554 tcp:1907 tcp:9999\n")
        with env(RENEF_SERIAL="f982678d"), mock.patch.object(adb, "run_adb", fake):
            with self.assertRaises(adb.AdbError):
                adb.ensure_forward()

    def test_matching_forward_is_reused(self):
        fake = FakeAdb(forwards=f"f982678d tcp:1907 {config.FORWARD_REMOTE}\n")
        with env(RENEF_SERIAL="f982678d"), mock.patch.object(adb, "run_adb", fake):
            self.assertIn("already set", adb.ensure_forward())
        self.assertNotIn("forward", [c[2] for c in fake.calls if len(c) > 2])

    def test_new_forward_targets_selected_device(self):
        fake = FakeAdb()
        with env(RENEF_SERIAL="f982678d"), mock.patch.object(adb, "run_adb", fake):
            adb.ensure_forward()
        self.assertIn(("-s", "f982678d", "forward", "tcp:1907", config.FORWARD_REMOTE),
                      fake.calls)


if __name__ == "__main__":
    unittest.main()

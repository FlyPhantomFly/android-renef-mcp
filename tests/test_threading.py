"""F9: blocking tools run in worker threads, so the server keeps answering."""

import asyncio
import threading
import time
import unittest
from unittest import mock

from mcpcompat import is_error, memory_session

from renef_mcp import server


class ToolThreadTests(unittest.TestCase):
    def test_ping_answers_during_a_blocking_tool(self):
        started = threading.Event()

        def slow_watch(fn):
            started.set()
            time.sleep(1.5)
            return "done"

        async def scenario():
            async with memory_session(server.mcp) as s:
                with mock.patch.object(server.MANAGER, "is_active", return_value=True), \
                     mock.patch.object(server.MANAGER, "with_target", side_effect=slow_watch):
                    call = asyncio.create_task(s.call_tool("renef_watch", {"seconds": 1}))
                    while not started.is_set():
                        await asyncio.sleep(0.01)
                    # Any cheap request shows the event loop is free. (mcp 2.x
                    # clients in the newer protocol mode no longer send ping.)
                    t0 = time.monotonic()
                    await s.list_tools()
                    ping_time = time.monotonic() - t0
                    result = await call
                return ping_time, result

        ping_time, result = asyncio.run(scenario())
        self.assertLess(ping_time, 0.5)
        self.assertFalse(is_error(result))

    def test_tools_stay_callable_directly(self):
        with mock.patch.object(server, "_status_text", return_value="ok"):
            self.assertEqual(server.renef_status(), "ok")


class SessionLockTests(unittest.TestCase):
    def test_try_lock_times_out_while_held(self):
        from renef_mcp.session import SessionManager

        m = SessionManager()
        held = threading.Event()
        release = threading.Event()

        def hold():
            with m.lock:
                held.set()
                release.wait(2)

        t = threading.Thread(target=hold)
        t.start()
        held.wait(2)
        with m.try_lock(0.1) as free:
            self.assertFalse(free)
        release.set()
        t.join()
        with m.try_lock(0.1) as free:
            self.assertTrue(free)


if __name__ == "__main__":
    unittest.main()


class ToolErrorTests(unittest.TestCase):
    def test_error_message_reaches_the_client(self):
        # mcp 2.x hides the text of any exception that is not a ToolError.
        async def scenario():
            async with memory_session(server.mcp) as s:
                with mock.patch.object(server.MANAGER, "is_active", return_value=False):
                    return await s.call_tool("renef_exec", {"lua": "print(1)"})

        result = asyncio.run(scenario())
        self.assertTrue(is_error(result))
        text = "\n".join(getattr(c, "text", "") for c in result.content)
        self.assertIn("Error executing tool renef_exec: No active target", text)

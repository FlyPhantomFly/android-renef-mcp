import unittest
from unittest import mock

from renef_mcp.session import NoSessionError, SessionManager


class FakeClient:
    def __init__(self):
        self.pid = 4242
        self.closed = False

    def connected(self):
        return True

    def close(self):
        self.closed = True
        self.pid = -1

    def attach(self, pid):
        return pid


class SessionTests(unittest.TestCase):
    def make_manager(self):
        m = SessionManager()
        fake = FakeClient()
        m._client = fake
        return m, fake

    def test_invalid_attach_does_not_drop_live_session(self):
        m, fake = self.make_manager()
        with self.assertRaises(ValueError):
            m.attach(-1)
        self.assertFalse(fake.closed)
        self.assertEqual(fake.pid, 4242)

    def test_invalid_package_does_not_drop_live_session(self):
        m, fake = self.make_manager()
        with self.assertRaises(ValueError):
            m.spawn("com.foo;id")
        self.assertFalse(fake.closed)
        self.assertEqual(fake.pid, 4242)

    def test_require_target_without_session_raises(self):
        m = SessionManager()
        with self.assertRaises(NoSessionError):
            m.require_target()

    def test_last_action_set_on_valid_attach(self):
        m = SessionManager()
        fake = FakeClient()
        m._client = fake
        m.attach_ok = None
        with mock.patch.object(fake, "attach", return_value=4242):
            m.attach(4242)
        self.assertIn("4242", m.last_action)


if __name__ == "__main__":
    unittest.main()

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from muse_sdk import login as login_mod  # noqa: E402
from muse_sdk.errors import AuthError  # noqa: E402

JAR = [{"name": "hatch_sess", "value": "secret", "domain": ".muse.ai",
        "path": "/", "secure": True, "expires": time.time() + 86400}]


class LoginTest(unittest.TestCase):
    def test_chrome_login_waits_and_saves(self):
        import json as _json
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "cookies.txt")
            calls = {"n": 0}

            class FakeWS:
                def send(self, _msg):
                    calls["n"] += 1

                def recv(self, timeout=None):
                    jar = [] if calls["n"] < 2 else JAR
                    return _json.dumps(
                        {"id": calls["n"],
                         "result": {"cookies": jar}})

                def close(self):
                    pass

            class FakeResp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return b"{}"

            with mock.patch.object(login_mod, "launch_dedicated_chrome",
                                   return_value=None), \
                 mock.patch("urllib.request.urlopen",
                            return_value=FakeResp()), \
                 mock.patch("json.load",
                            return_value={"webSocketDebuggerUrl": "ws://x"}), \
                 mock.patch("websockets.sync.client.connect",
                            return_value=FakeWS()), \
                 mock.patch.object(login_mod.time, "sleep", lambda s: None):
                path, count, source, status = login_mod.login(
                    method="chrome", timeout=60, dest=dest,
                    verify=lambda: {"vm_id": "vm-1"}, log=lambda *a: None)
            self.assertEqual((path, count), (dest, 1))
            self.assertEqual(status, {"vm_id": "vm-1"})
            with open(dest) as fh:
                self.assertIn("hatch_sess", fh.read())

    def test_login_timeout(self):
        with mock.patch.object(login_mod, "launch_dedicated_chrome",
                               return_value=None), \
             mock.patch("urllib.request.urlopen",
                        side_effect=OSError("down")):
            with self.assertRaises(AuthError):
                login_mod.login(method="chrome", timeout=0.1,
                                dest="/tmp/nope-cookies.txt",
                                log=lambda *a: None)

    def test_auto_prefers_firefox(self):
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "cookies.txt")
            with mock.patch.object(login_mod.browsers, "read_cookies",
                                   return_value=(JAR, "Firefox")):
                path, count, source, _ = login_mod.login(
                    method="auto", reuse=True, dest=dest, log=lambda *a: None)
            self.assertEqual(source, "Firefox")
            self.assertTrue(os.path.exists(dest))

    def test_find_chrome_env(self):
        with tempfile.NamedTemporaryFile(delete=False) as fh:
            path = fh.name
        try:
            with mock.patch.dict(os.environ, {"MUSE_SDK_CHROME": path}):
                self.assertEqual(login_mod.find_chrome(), path)
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()


class DesktopMethodTest(unittest.TestCase):
    def test_desktop_method_uses_native_session_without_cookies(self):
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "cookies.txt")
            with mock.patch("muse_sdk.desktop.desktop_gateway_credentials",
                            return_value={"vm_id": "vm-test",
                                          "access_token": "access-test",
                                          "hatch_token": "hatch-test"}) as provider:
                path, count, source, _ = login_mod.login(
                    method="desktop", dest=dest, log=lambda *a: None)
            self.assertIsNone(path)
            self.assertEqual(count, 0)
            self.assertEqual(source, "Muse Desktop native sign-in")
            self.assertFalse(os.path.exists(dest))
            provider.assert_called_once()

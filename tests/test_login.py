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
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "cookies.txt")
            calls = {"n": 0}

            def fake_cdp(cdp_port=None, profile_dir=None):
                calls["n"] += 1
                return ([], "x") if calls["n"] < 2 else (JAR, "x")

            with mock.patch.object(login_mod, "launch_dedicated_chrome",
                                   return_value=None), \
                 mock.patch.object(login_mod, "_cdp_cookies", fake_cdp), \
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
             mock.patch.object(login_mod, "_cdp_cookies",
                               return_value=([], "x")):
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
                    method="auto", dest=dest, log=lambda *a: None)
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

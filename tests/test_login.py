import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from muse_sdk import login as login_mod  # noqa: E402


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


class NativeMethodTest(unittest.TestCase):
    def test_native_method_saves_credentials_without_browser_or_desktop(self):
        credentials = {
            "abra_access_token": "abra-access",
            "abra_user_id": "user-1",
            "frl_access_token": "frl-access",
            "frl_account_id": "account-1",
            "id_for_aymh": "aymh-id",
            "datr": "datr-id",
        }
        with tempfile.TemporaryDirectory() as td:
            destination = os.path.join(td, "native.auth.bin")
            with mock.patch("muse_sdk.native_auth.NativeAuthAPI.authenticate",
                            return_value=credentials) as authenticate, \
                 mock.patch("muse_sdk.desktop.desktop_gateway_credentials",
                            side_effect=AssertionError):
                path, count, source, status = login_mod.login(
                    method="native", dest=destination, config_dir=td,
                    contact_point="me@example.com",
                    verify=lambda: {"vm_id": "vm-1"},
                    log=lambda *_: None)
            self.assertEqual(path, destination)
            self.assertEqual(count, 0)
            self.assertEqual(source, "Muse SDK native sign-in")
            self.assertEqual(status, {"vm_id": "vm-1"})
            authenticate.assert_called_once()
            if os.name == "nt":
                with open(destination, "rb") as fh:
                    self.assertNotIn(b"abra-access", fh.read())
            else:
                self.assertEqual(os.stat(destination).st_mode & 0o777, 0o600)


class RemovedLoginTest(unittest.TestCase):
    def test_rejects_browser_login(self):
        with self.assertRaises(login_mod.AuthError):
            login_mod.login(method="chrome")

    def test_logout_removes_only_default_login(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "native.auth.bin")
            open(path, "wb").close()
            login_mod.logout(config_dir=root, log=lambda _: None)
            self.assertFalse(os.path.exists(path))

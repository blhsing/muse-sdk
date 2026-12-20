import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from muse_sdk import login as login_mod  # noqa: E402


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
                            return_value=credentials) as authenticate:
                path, count, source, status = login_mod.login(
                    dest=destination, config_dir=td,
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
    def test_cli_rejects_method_selection(self):
        import io
        from muse_sdk import cli

        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as error:
            cli.main(["auth", "login", "--method", "desktop"])
        self.assertEqual(error.exception.code, 2)

    def test_no_method_selector(self):
        with self.assertRaises(TypeError):
            login_mod.login(method="desktop")

    def test_logout_removes_only_default_login(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "native.auth.bin")
            open(path, "wb").close()
            login_mod.logout(config_dir=root, log=lambda _: None)
            self.assertFalse(os.path.exists(path))

import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from muse_sdk import MuseClient, MuseConfig, AuthError  # noqa: E402
from muse_sdk import desktop  # noqa: E402
from muse_sdk import auth  # noqa: E402
from muse_sdk.transport import wake_vm  # noqa: E402


class GatewayCredentialsTest(unittest.TestCase):
    def test_desktop_profile_selects_saved_token_record(self):
        with tempfile.TemporaryDirectory() as config_dir:
            paths = auth.profile_paths(config_dir, "work")
            os.makedirs(paths["directory"])
            with open(paths["desktop"], "wb") as token_file:
                token_file.write(b"encrypted-record")
            config = MuseConfig(config_dir=config_dir, profile="work")
            with mock.patch("muse_sdk.desktop.desktop_gateway_credentials",
                            return_value={
                                "vm_id": "vm-work", "access_token": "access",
                                "hatch_token": "hatch", "native_auth": True,
                            }) as get_credentials, \
                 mock.patch("muse_sdk.auth.Gateway") as gateway:
                config.connect_gateway()
            self.assertEqual(config.auth_method, "desktop")
            get_credentials.assert_called_once_with(
                vm_id=None, proxy=config.proxy, ca_bundle=config.ca_bundle,
                token_path=paths["desktop"])
            gateway.assert_called_once()

    def test_obsolete_login_is_ignored(self):
        with tempfile.TemporaryDirectory() as root:
            paths = auth.profile_paths(root, "old")
            os.makedirs(paths["directory"])
            Path(paths["directory"], "cookies.txt").touch()
            self.assertEqual(auth.list_profiles(root), [])
            with self.assertRaises(AuthError):
                MuseConfig(config_dir=root, profile="old")
            with self.assertRaises(AuthError):
                MuseConfig(config_dir=root, auth_method="cookies")

    def test_profiles_list_and_reject_path_traversal(self):
        with tempfile.TemporaryDirectory() as config_dir:
            paths = auth.profile_paths(config_dir, "test-1")
            os.makedirs(paths["directory"])
            Path(paths["native"]).touch()
            self.assertEqual(auth.list_profiles(config_dir),
                             [("test-1", "native")])
            with self.assertRaises(AuthError):
                auth.profile_paths(config_dir, "../outside")

    def test_save_desktop_profile_copies_encrypted_record(self):
        with tempfile.TemporaryDirectory() as root:
            config_dir = os.path.join(root, "config")
            source = os.path.join(root, "native.bin")
            with open(source, "wb") as token_file:
                token_file.write(b"opaque-encrypted-record")
            with mock.patch("muse_sdk.desktop._native_token_path",
                            return_value=source):
                saved = auth.save_desktop_profile("work", config_dir)
            with open(saved, "rb") as token_file:
                self.assertEqual(token_file.read(), b"opaque-encrypted-record")

    def test_connect_and_reconnect_with_provider_without_cookies(self):
        credentials = {"vm_id": "vm-test", "access_token": "access-test",
                       "hatch_token": "hatch-test"}
        refreshed = dict(credentials, hatch_token="hatch-refreshed")
        provider = mock.Mock(side_effect=[credentials, refreshed])
        with tempfile.TemporaryDirectory() as config_dir:
            config = MuseConfig(config_dir=config_dir, vm_id="vm-test",
                                gateway_credentials=provider)
            with mock.patch("muse_sdk.auth.Gateway") as gateway:
                gateway.return_value.closed = False
                with MuseClient(config=config) as client:
                    client.gateway()
                    gateway.assert_called_once_with(proxy=config.proxy,
                                                    ca_bundle=config.ca_bundle,
                                                    native_auth=True,
                                                    **credentials)
                    client.reconnect()
                    gateway.assert_called_with(proxy=config.proxy,
                                               ca_bundle=config.ca_bundle,
                                               native_auth=True,
                                               **refreshed)
                self.assertEqual(provider.call_count, 2)

    def test_invalid_credentials_fail_before_connect(self):
        with tempfile.TemporaryDirectory() as config_dir:
            config = MuseConfig(config_dir=config_dir, vm_id="vm-test",
                                gateway_credentials=lambda: {"vm_id": "other"})
            with mock.patch("muse_sdk.auth.Gateway") as gateway:
                with self.assertRaises(AuthError):
                    config.connect_gateway()
                config.gateway_credentials = lambda: {
                    "vm_id": "other", "access_token": "test-access",
                    "hatch_token": "test-hatch"}
                with self.assertRaises(AuthError):
                    config.connect_gateway()
                gateway.assert_not_called()

    def test_default_native_profile_is_selected_without_desktop(self):
        credentials = {"vm_id": "vm-native", "access_token": "access-native",
                       "hatch_token": "hatch-native", "native_auth": True}
        with tempfile.TemporaryDirectory() as config_dir:
            native_path = os.path.join(config_dir, "native.auth.bin")
            with open(native_path, "wb") as fh:
                fh.write(b"saved")
            config = MuseConfig(config_dir=config_dir)
            self.assertEqual(config.auth_method, "native")
            with mock.patch("muse_sdk.native_auth.native_gateway_credentials",
                            return_value=credentials) as get_credentials, \
                 mock.patch("muse_sdk.auth.Gateway") as gateway:
                gateway.return_value.closed = False
                config.connect_gateway()
            get_credentials.assert_called_once_with(
                vm_id=None, proxy=config.proxy, ca_bundle=config.ca_bundle,
                token_path=native_path)
            gateway.assert_called_once_with(
                vm_id="vm-native", access_token="access-native",
                hatch_token="hatch-native", proxy=config.proxy,
                ca_bundle=config.ca_bundle, native_auth=True)

    def test_desktop_credentials_use_bearer_and_selected_vm(self):
        payload = {"vm_list": [
            {"vm_id": "vm-one", "vm_name": "one", "default": True,
             "vm_auth_token": "one-token", "vm_ws_url": "wss://vm-one.metaaivm.com/"},
            {"vm_id": "vm-two", "vm_name": "two", "default": False,
             "vm_auth_token": "two-token", "vm_ws_url": "wss://vm-two.metaaivm.com/"},
        ]}
        response = mock.Mock(status_code=200)
        response.json.return_value = payload
        snapshot = {"abraToken": "abra-token", "abraUserID": "user-test",
                    "frlToken": "frl-token", "requiresIdentityVerification": False}
        with mock.patch.object(desktop, "_native_token_path", return_value="native.bin"), \
             mock.patch.object(desktop, "_unprotect_native_record", return_value=snapshot), \
             mock.patch("curl_cffi.requests.get", return_value=response) as get:
            credentials = desktop.desktop_gateway_credentials(
                vm_id="vm-two", proxy="https://proxy.test", ca_bundle="roots.pem")

        self.assertEqual(credentials["vm_id"], "vm-two")
        self.assertEqual(credentials["access_token"], "abra-token")
        self.assertEqual(credentials["hatch_token"], "two-token")
        self.assertTrue(credentials["native_auth"])
        request = get.call_args
        self.assertEqual(request.args[0],
                         "https://hatch-api.meta.ai/hatch/fetch_vms?notary_token=true")
        self.assertEqual(request.kwargs["headers"]["Authorization"],
                         "Bearer abra-token")
        self.assertNotIn("Cookie", request.kwargs["headers"])
        self.assertEqual(request.kwargs["proxies"]["https"], "https://proxy.test")
        self.assertEqual(request.kwargs["verify"], "roots.pem")

    def test_saved_desktop_profile_renews_from_frl_token(self):
        unauthorized = mock.Mock(status_code=401)
        response = mock.Mock(status_code=200)
        response.json.return_value = {"vm_list": [{
            "vm_id": "vm-saved", "vm_auth_token": "hatch-saved",
            "default": True,
        }]}
        snapshot = {"abraToken": "revocable-access", "abraUserID": "user-test",
                    "frlToken": "saved-frl", "requiresIdentityVerification": False}
        with mock.patch.object(desktop, "_unprotect_native_record",
                               return_value=snapshot), \
             mock.patch.object(desktop, "_exchange_frl_token",
                               return_value="fresh-access") as exchange, \
             mock.patch("curl_cffi.requests.get",
                        side_effect=[unauthorized, response]) as get, \
             mock.patch.dict(os.environ, {"MUSE_SDK_PROXY": "",
                                          "MUSE_SDK_CA_BUNDLE": ""}):
            credentials = desktop.desktop_gateway_credentials(
                token_path="profile.auth.bin")
        exchange.assert_called_once_with("saved-frl", "", "")
        self.assertEqual(credentials["access_token"], "fresh-access")
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"],
                         "Bearer fresh-access")

    def test_desktop_wake_uses_native_bearer_without_cookie(self):
        response = mock.Mock(status_code=200, text="")
        with mock.patch("muse_sdk.transport.rq.post", return_value=response) as post:
            status, body = wake_vm("abra-token", "vm-test",
                                   proxy="https://proxy.test",
                                   ca_bundle="roots.pem")
        self.assertEqual((status, body), (200, None))
        request = post.call_args
        self.assertEqual(request.args[0],
                         "https://hatch-api.meta.ai/hatch/vm/wake")
        self.assertEqual(request.kwargs["headers"]["Authorization"],
                         "Bearer abra-token")
        self.assertNotIn("Cookie", request.kwargs["headers"])
        self.assertEqual(request.kwargs["json"]["vm_id"], "vm-test")
        self.assertEqual(request.kwargs["json"]["wake_trigger"], "native_ladder")


if __name__ == "__main__":
    unittest.main()

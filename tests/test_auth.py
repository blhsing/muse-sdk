import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from muse_sdk import MuseClient, MuseConfig, AuthError  # noqa: E402
from muse_sdk import desktop  # noqa: E402
from muse_sdk.transport import _hatch_headers, wake_vm  # noqa: E402


class GatewayCredentialsTest(unittest.TestCase):
    def test_connect_and_reconnect_with_provider_without_cookies(self):
        credentials = {"vm_id": "vm-test", "access_token": "access-test",
                       "hatch_token": "hatch-test"}
        refreshed = dict(credentials, hatch_token="hatch-refreshed")
        provider = mock.Mock(side_effect=[credentials, refreshed])
        with tempfile.TemporaryDirectory() as config_dir:
            config = MuseConfig(config_dir=config_dir, vm_id="vm-test",
                                gateway_credentials=provider)
            with mock.patch.object(config, "cookie_string") as cookies, \
                 mock.patch.object(config, "_save_tokens") as save, \
                 mock.patch("muse_sdk.auth.Gateway") as gateway:
                gateway.return_value.closed = False
                with MuseClient(config=config) as client:
                    client.gateway()
                    gateway.assert_called_once_with(None, proxy=config.proxy,
                                                    ca_bundle=config.ca_bundle,
                                                    native_auth=False,
                                                    **credentials)
                    client.reconnect()
                    gateway.assert_called_with(None, proxy=config.proxy,
                                               ca_bundle=config.ca_bundle,
                                               native_auth=False,
                                               **refreshed)
                self.assertEqual(provider.call_count, 2)
                cookies.assert_not_called()
                save.assert_not_called()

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

    def test_no_cookie_header_when_using_bearer(self):
        headers = _hatch_headers(None, "test-access")
        self.assertNotIn("Cookie", headers)
        self.assertEqual(headers["Authorization"], "Bearer test-access")

    def test_auto_uses_desktop_credentials_without_cookie_file(self):
        credentials = {"vm_id": "vm-test", "access_token": "access-test",
                       "hatch_token": "hatch-test", "native_auth": True}
        with tempfile.TemporaryDirectory() as config_dir:
            config = MuseConfig(config_dir=config_dir)
            with mock.patch("muse_sdk.desktop.desktop_auth_available",
                            return_value=True), \
                 mock.patch("muse_sdk.desktop.desktop_gateway_credentials",
                            return_value=credentials), \
                 mock.patch.object(config, "cookie_string") as cookies, \
                 mock.patch("muse_sdk.auth.Gateway") as gateway:
                gateway.return_value.closed = False
                config.connect_gateway()
                gateway.assert_called_once_with(
                    None, vm_id="vm-test", access_token="access-test",
                    hatch_token="hatch-test", proxy=config.proxy,
                    ca_bundle=config.ca_bundle, native_auth=True)
                cookies.assert_not_called()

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

    def test_desktop_wake_uses_native_bearer_without_cookie(self):
        response = mock.Mock(status_code=200, text="")
        with mock.patch("muse_sdk.transport.rq.post", return_value=response) as post:
            status, body = wake_vm(None, "abra-token", "vm-test",
                                   proxy="https://proxy.test",
                                   ca_bundle="roots.pem", native_auth=True)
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

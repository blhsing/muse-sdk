import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from muse_sdk import MuseClient, MuseConfig, auth  # noqa: E402
from fake_gateway import FakeGateway  # noqa: E402


class SubscriptionTest(unittest.TestCase):
    def _profile_client(self):
        config_dir = tempfile.TemporaryDirectory()
        paths = auth.profile_paths(config_dir.name, "work")
        os.makedirs(paths["directory"])
        with open(paths["cookies"], "w", encoding="utf-8") as cookie_file:
            cookie_file.write("# Netscape HTTP Cookie File\n")
        config = MuseConfig(config_dir=config_dir.name, profile="work")
        gateway = FakeGateway()
        gateway._account_token = "selected-profile-token"
        config.connect_gateway = mock.Mock(return_value=gateway)
        client = MuseClient(config=config)
        self.addCleanup(client.close)
        self.addCleanup(config_dir.cleanup)
        return config, client

    def test_quota_usage_uses_selected_profile_and_desktop_endpoint(self):
        _config, client = self._profile_client()
        usage = {"state": "AVAILABLE", "percent_used": 25}
        response = mock.Mock(status_code=200)
        response.json.return_value = {"tier": {"tierId": "basic"},
                                      "usage": usage}

        with mock.patch("curl_cffi.requests.get", return_value=response) as get:
            self.assertEqual(client.quota_usage(), usage)

        get.assert_called_once()
        args, kwargs = get.call_args
        self.assertEqual(args[0],
                         "https://hatch-api.meta.ai/hatch/subscription")
        self.assertEqual(kwargs["headers"]["Authorization"],
                         "Bearer selected-profile-token")
        self.assertEqual(kwargs["headers"]["X-API-Version"], "1.0.0")
        self.assertEqual(kwargs["timeout"], 10)

    def test_subscription_can_include_agreement(self):
        _config, client = self._profile_client()
        payload = {"usage": {"state": "AVAILABLE"}}
        response = mock.Mock(status_code=200)
        response.json.return_value = payload

        with mock.patch("curl_cffi.requests.get", return_value=response) as get:
            self.assertEqual(client.subscription(include_agreement=True),
                             payload)

        self.assertEqual(
            get.call_args.args[0],
            "https://hatch-api.meta.ai/hatch/subscription?include=agreement")

    def test_unauthorized_subscription_read_refreshes_once(self):
        _config, client = self._profile_client()
        refreshed_gateway = FakeGateway()
        refreshed_gateway._account_token = "refreshed-profile-token"
        client.gateway()._account_token = "expired-profile-token"

        unauthorized = mock.Mock(status_code=401)
        success = mock.Mock(status_code=200)
        success.json.return_value = {"usage": {"state": "AVAILABLE"}}
        with mock.patch("curl_cffi.requests.get",
                        side_effect=[unauthorized, success]) as get, \
                mock.patch.object(client, "reconnect",
                                  side_effect=lambda: setattr(
                                      client, "_transport", refreshed_gateway)):
            self.assertEqual(client.quota_usage(), {"state": "AVAILABLE"})

        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            [call.kwargs["headers"]["Authorization"]
             for call in get.call_args_list],
            ["Bearer expired-profile-token", "Bearer refreshed-profile-token"])


if __name__ == "__main__":
    unittest.main()

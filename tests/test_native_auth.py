import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from muse_sdk import auth  # noqa: E402
from muse_sdk.errors import AuthError  # noqa: E402
from muse_sdk.native_auth import (NativeAuthAPI, load_native_credentials,
                                  native_gateway_credentials,
                                  save_native_credentials)  # noqa: E402
from muse_sdk.auth_tokens import exchange_frl_token  # noqa: E402


def response(status, payload):
    result = mock.Mock(status_code=status)
    result.json.return_value = payload
    return result


def session_payload():
    return {
        "abra_access_token": "abra-access",
        "abra_user_id": "user-1",
        "frl_access_token": "frl-access",
        "frl_account_id": "account-1",
    }


class NativeAuthFlowTest(unittest.TestCase):
    def test_frl_exchange_matches_native_muse_request(self):
        with mock.patch("curl_cffi.requests.post",
                        return_value=response(200, {
                            "access_token": "fresh-access",
                            "abra_user_id": "user-1",
                        })) as post:
            token = exchange_frl_token(
                "frl-secret", proxy="https://proxy.test", ca_bundle="roots.pem")
        self.assertEqual(token, "fresh-access")
        post.assert_called_once()
        request = post.call_args
        self.assertEqual(request.args[0],
                         "https://api.meta.ai/proton/login")
        self.assertEqual(request.kwargs["headers"], {
            "Authorization": "Bearer frl-secret",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })
        self.assertEqual(request.kwargs["json"], {
            "frl_access_token": "frl-secret",
        })
        self.assertEqual(request.kwargs["proxies"]["https"],
                         "https://proxy.test")
        self.assertEqual(request.kwargs["verify"], "roots.pem")

    def test_email_code_login_uses_desktop_hatch_endpoints(self):
        calls = [
            response(200, {"needs_cookie_consent": False, "datr": "datr-id"}),
            response(200, {"access_token": "temporary", "id_for_aymh": "aymh-id"}),
            response(200, {"auth_state": "otp-state", "code_sent": True,
                           "flow": "login"}),
            response(200, session_payload()),
        ]
        with tempfile.TemporaryDirectory() as config_dir:
            transport = mock.Mock(side_effect=calls)
            api = NativeAuthAPI(config_dir, transport=transport,
                                device_id="DEVICE-ID",
                                waterfall_id="WATERFALL-ID")
            credentials = api.authenticate(
                "me@example.com", code_prompt=lambda _prompt: "123456")

        self.assertEqual(credentials["abra_access_token"], "abra-access")
        self.assertEqual(credentials["frl_access_token"], "frl-access")
        self.assertEqual(credentials["id_for_aymh"], "aymh-id")
        self.assertEqual(credentials["datr"], "datr-id")
        urls = [call.args[0] for call in transport.call_args_list]
        self.assertEqual(urls, [
            "https://hatch-api.meta.ai/hatch/consent",
            "https://hatch-api.meta.ai/hatch/auth/start",
            "https://hatch-api.meta.ai/hatch/auth/send_otp",
            "https://hatch-api.meta.ai/hatch/auth/confirm_otp",
        ])
        start = transport.call_args_list[1].kwargs
        self.assertEqual(start["json"], {
            "id_for_aymh": "datr-id", "device_id": "DEVICE-ID",
            "waterfall_id": "WATERFALL-ID",
        })
        self.assertEqual(start["headers"]["Cookie"], "datr=datr-id")
        sent = transport.call_args_list[2].kwargs
        self.assertEqual(sent["headers"]["Authorization"], "Bearer temporary")
        self.assertEqual(sent["json"]["contact_point"], "me@example.com")
        self.assertEqual(sent["json"]["caa_reg_entry_point"], "login_home")
        confirmed = transport.call_args_list[3].kwargs
        self.assertEqual(confirmed["json"]["otp_code"], "123456")
        self.assertEqual(confirmed["json"]["auth_state"], "otp-state")
        self.assertTrue(confirmed["json"]["supports_account_selection"])

    def test_sms_second_factor_sends_code_then_accepts_terminal_code(self):
        calls = [
            response(200, {"needs_cookie_consent": False}),
            response(200, {"access_token": "temporary"}),
            response(200, {"auth_state": "otp-state", "code_sent": True,
                           "flow": "login"}),
            response(200, {
                "two_factor_required": True,
                "two_factor_state": "two-factor-state",
                "two_factor_methods": [{
                    "method_type": "SMS", "method_id": "sms-1",
                    "label": "Text message",
                }],
            }),
            response(204, None),
            response(200, session_payload()),
        ]
        codes = iter(("123456", "654321"))
        with tempfile.TemporaryDirectory() as config_dir:
            transport = mock.Mock(side_effect=calls)
            api = NativeAuthAPI(config_dir, transport=transport,
                                device_id="DEVICE-ID",
                                waterfall_id="WATERFALL-ID")
            credentials = api.authenticate(
                "me@example.com", code_prompt=lambda _prompt: next(codes))
        self.assertEqual(credentials["frl_account_id"], "account-1")
        self.assertTrue(transport.call_args_list[4].args[0].endswith(
            "/hatch/auth/two_factor/send_code"))
        self.assertTrue(transport.call_args_list[5].args[0].endswith(
            "/hatch/auth/two_factor"))
        self.assertEqual(transport.call_args_list[5].kwargs["json"]["code"],
                         "654321")

    def test_account_selection_uses_the_selected_account_reference(self):
        calls = [
            response(200, {"needs_cookie_consent": False}),
            response(200, {"access_token": "temporary"}),
            response(200, {"auth_state": "otp-state", "code_sent": True,
                           "flow": "login"}),
            response(200, {
                "account_selection_required": True,
                "selection_state": "selection-state",
                "accounts": [
                    {"account_ref": "account-ref-1", "profiles": [
                        {"display_name": "First"}]},
                    {"account_ref": "account-ref-2", "profiles": [
                        {"display_name": "Second"}]},
                ],
            }),
            response(200, session_payload()),
        ]
        with tempfile.TemporaryDirectory() as config_dir:
            transport = mock.Mock(side_effect=calls)
            api = NativeAuthAPI(config_dir, transport=transport,
                                device_id="DEVICE-ID",
                                waterfall_id="WATERFALL-ID")
            credentials = api.authenticate(
                "me@example.com", code_prompt=lambda _prompt: "123456",
                choose=lambda _prompt, choices: choices.index("Second"))
        self.assertEqual(credentials["abra_user_id"], "user-1")
        selected = transport.call_args_list[4]
        self.assertTrue(selected.args[0].endswith("/hatch/auth/select_account"))
        self.assertEqual(selected.kwargs["json"]["account_ref"], "account-ref-2")

    def test_invalid_otp_is_reprompted_without_exposing_code(self):
        calls = [
            response(200, {"needs_cookie_consent": False}),
            response(200, {"access_token": "temporary"}),
            response(200, {"auth_state": "otp-state", "code_sent": True,
                           "flow": "login"}),
            response(400, {"type": "invalidCode"}),
            response(200, session_payload()),
        ]
        prompts = []
        codes = iter(("wrong-code", "123456"))
        with tempfile.TemporaryDirectory() as config_dir:
            api = NativeAuthAPI(
                config_dir, transport=mock.Mock(side_effect=calls),
                device_id="DEVICE-ID", waterfall_id="WATERFALL-ID")
            credentials = api.authenticate(
                "me@example.com",
                code_prompt=lambda prompt: (prompts.append(prompt),
                                            next(codes))[1])
        self.assertEqual(credentials["abra_user_id"], "user-1")
        self.assertEqual(len(prompts), 2)
        self.assertIn("***@example.com", prompts[0])
        self.assertNotIn("me@example.com", prompts[0])

    def test_records_essential_consent_before_start(self):
        calls = [
            response(200, {"needs_cookie_consent": True, "datr": "datr-id"}),
            response(200, {"success": True}),
            response(200, {"access_token": "temporary"}),
            response(200, {"auth_state": "otp-state", "code_sent": True,
                           "flow": "login"}),
            response(200, session_payload()),
        ]
        with tempfile.TemporaryDirectory() as config_dir:
            transport = mock.Mock(side_effect=calls)
            api = NativeAuthAPI(config_dir, transport=transport,
                                device_id="DEVICE-ID",
                                waterfall_id="WATERFALL-ID")
            api.authenticate("me@example.com",
                             code_prompt=lambda _prompt: "123456")
        self.assertTrue(transport.call_args_list[1].args[0].endswith(
            "/hatch/consent_record"))
        self.assertEqual(transport.call_args_list[1].kwargs["json"], {
            "accept_only_essential": True, "consent_to_everything": False,
        })
        self.assertTrue(transport.call_args_list[2].args[0].endswith(
            "/hatch/auth/start"))

    def test_rejects_registration_flow_without_saving_session(self):
        calls = [
            response(200, {"needs_cookie_consent": False}),
            response(200, {"access_token": "temporary"}),
            response(200, {"registration_state": "sign_up_on_web"}),
        ]
        with tempfile.TemporaryDirectory() as config_dir:
            api = NativeAuthAPI(config_dir, transport=mock.Mock(side_effect=calls),
                                device_id="DEVICE-ID",
                                waterfall_id="WATERFALL-ID")
            with self.assertRaisesRegex(AuthError, "does not have a Muse account"):
                api.authenticate("new@example.com",
                                 code_prompt=lambda _prompt: "123456")

    def test_native_profile_is_protected_and_detected_as_its_own_auth_type(self):
        with tempfile.TemporaryDirectory() as config_dir:
            paths = auth.profile_paths(config_dir, "work")
            saved = auth.save_native_profile(
                "work", dict(session_payload(), id_for_aymh="aymh-id"),
                config_dir)
            self.assertEqual(saved, paths["native"])
            self.assertEqual(auth.profile_kind(config_dir, "work"), "native")
            self.assertEqual(auth.list_profiles(config_dir), [("work", "native")])
            loaded = load_native_credentials(saved)
            self.assertEqual(loaded["abra_access_token"], "abra-access")
            if os.name == "nt":
                with open(saved, "rb") as fh:
                    self.assertNotIn(b"abra-access", fh.read())
            else:
                self.assertEqual(os.stat(saved).st_mode & 0o777, 0o600)

    def test_native_profile_exchanges_to_a_cookie_free_gateway_login(self):
        vm_response = response(200, {"vm_list": [{
            "vm_id": "vm-native", "vm_auth_token": "vm-token",
            "default": True,
        }]})
        with tempfile.TemporaryDirectory() as config_dir:
            path = os.path.join(config_dir, "native.auth.bin")
            save_native_credentials(path, session_payload())
            with mock.patch("curl_cffi.requests.get",
                            return_value=vm_response) as get:
                credentials = native_gateway_credentials(
                    path, proxy="https://proxy.test", ca_bundle="roots.pem")
        self.assertEqual(credentials, {
            "vm_id": "vm-native", "access_token": "abra-access",
            "hatch_token": "vm-token", "native_auth": True,
        })
        headers = get.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer abra-access")
        self.assertNotIn("Cookie", headers)

    def test_native_profile_cannot_overwrite_desktop_profile(self):
        with tempfile.TemporaryDirectory() as config_dir:
            paths = auth.profile_paths(config_dir, "personal")
            os.makedirs(paths["directory"])
            with open(paths["desktop"], "w", encoding="utf-8") as fh:
                fh.write("desktop")
            with self.assertRaisesRegex(AuthError, "already uses desktop"):
                auth.save_native_profile("personal", session_payload(), config_dir)


if __name__ == "__main__":
    unittest.main()

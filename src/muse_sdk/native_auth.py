"""Direct Muse native sign-in and SDK-owned credential profiles.

The request flow mirrors Muse Desktop's Hatch auth client: consent status,
temporary session, email/phone OTP, optional second factor, and credential
exchange. No Muse Desktop process or local Desktop token record is needed.
"""
from __future__ import annotations

import ctypes
import getpass
import json
import locale
import os
import platform
import re
import tempfile
import uuid
from ctypes import wintypes

from curl_cffi import requests as rq

from .auth_tokens import gateway_credentials_from_tokens
from .errors import AuthError

HATCH_API = "https://hatch-api.meta.ai"
API_VERSION = "1.0.0"
_PLAIN_PREFIX = b"MUSESDK-NATIVE-AUTH-1\n"
_DPAPI_PREFIX = b"MUSESDK-NATIVE-AUTH-DPAPI-1\n"
_TOKEN_FIELDS = ("abra_access_token", "abra_user_id", "frl_access_token",
                 "frl_account_id")
_LANDING_PRESENTATIONS = [
    "neutral", "registration_data_choice_v1",
    "registration_data_choice_uk_v1",
    "registration_data_choice_post_factor_v1",
]
_DISCLOSURE_PRESENTATIONS = ["dedicated_prose_screen",
                             "itemized_consent_screen"]
_CONFIRM_DISCLOSURE_PRESENTATIONS = ["itemized_consent_screen"]


class _AuthApiError(AuthError):
    def __init__(self, status, problem_type=None, title=None):
        self.status = status
        self.problem_type = problem_type
        self.title = title
        label = problem_type or title or "request failed"
        super().__init__(f"Muse sign-in returned HTTP {status} ({label})")


def _user_agent():
    from . import __version__

    system = platform.system()
    release = platform.release()
    machine = platform.machine()
    return f"MuseSDK/{__version__} ({system} {release}; {machine})"


def _device_id(config_dir):
    path = os.path.join(config_dir, "auth-device-id")
    try:
        with open(path, encoding="ascii") as fh:
            value = str(uuid.UUID(fh.read().strip())).upper()
        return value
    except (OSError, ValueError, AttributeError):
        value = str(uuid.uuid4()).upper()
    try:
        os.makedirs(config_dir, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".auth-device-", dir=config_dir)
        try:
            os.chmod(temporary, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(value)
            os.replace(temporary, path)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.remove(temporary)
            except OSError:
                pass
            raise
    except OSError:
        # A launch-scoped ID is still valid when the config directory is
        # temporarily unavailable; durable storage is preferred.
        pass
    return value


def _region_hint():
    """Return a two-letter locale region when Python exposes one."""
    try:
        name = locale.getlocale()[0] or ""
    except (ValueError, TypeError):
        return None
    match = re.search(r"[_-]([A-Za-z]{2})(?:\.|$)", name)
    return match.group(1).upper() if match else None


def _mask_contact(contact):
    if "@" in contact:
        local, domain = contact.rsplit("@", 1)
        return (local[:1] + "***@" + domain) if local else "***@" + domain
    digits = "".join(char for char in contact if char.isdigit())
    return "***-***-" + digits[-4:] if len(digits) >= 4 else "phone number"


def _json_object(response, status, endpoint, required=True):
    try:
        value = response.json()
    except (ValueError, AttributeError):
        value = None
    if not 200 <= status < 300:
        if not isinstance(value, dict):
            value = {}
        problem_type = value.get("type")
        title = value.get("title")
        if status == 400 and title == "Invalid Code" and not problem_type:
            problem_type = "invalidCode"
        if isinstance(problem_type, str):
            problem_type = re.sub(r"[^A-Za-z0-9_.-]", "", problem_type)[:80]
        if isinstance(title, str):
            title = re.sub(r"[^A-Za-z0-9 _.-]", "", title)[:80]
        raise _AuthApiError(status, problem_type, title)
    if not isinstance(value, dict):
        if not required:
            return {}
        raise AuthError(f"Muse sign-in {endpoint} returned an invalid response")
    return value


class NativeAuthAPI:
    """Small HTTP client for the same native email/phone flow as Muse Desktop."""

    def __init__(self, config_dir, proxy=None, ca_bundle=None, transport=None,
                 device_id=None, waterfall_id=None, datr=None):
        self.proxy = proxy or os.environ.get("MUSE_SDK_PROXY")
        self.ca_bundle = ca_bundle or os.environ.get("MUSE_SDK_CA_BUNDLE")
        self.transport = transport or rq.post
        self.device_id = device_id or _device_id(config_dir)
        self.waterfall_id = waterfall_id or str(uuid.uuid4())
        self.user_agent = _user_agent()
        self.datr = (datr if isinstance(datr, str) and
                     re.fullmatch(r"[A-Za-z0-9_-]{1,3000}", datr) else None)

    def _analytics(self, body, registration=False):
        body = dict(body)
        body["device_id"] = self.device_id
        body["waterfall_id"] = self.waterfall_id
        if registration:
            # Muse Desktop starts the native login flow at LoginHome.
            body["caa_reg_entry_point"] = "login_home"
        return body

    def _post(self, endpoint, body=None, bearer=None, analytics=False,
              registration=False, datr=True, expect_json=True):
        headers = {
            "Content-Type": "application/json",
            "X-API-Version": API_VERSION,
            "User-Agent": self.user_agent,
        }
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        if datr and self.datr:
            headers["Cookie"] = "datr=" + self.datr
        payload = dict(body or {})
        if analytics:
            payload = self._analytics(payload, registration=registration)
        try:
            response = self.transport(
                HATCH_API + endpoint, headers=headers, json=payload,
                impersonate="chrome", timeout=20, allow_redirects=False,
                proxies={"http": self.proxy, "https": self.proxy}
                if self.proxy else None,
                verify=self.ca_bundle or True)
        except Exception as e:
            raise AuthError(
                f"Muse sign-in request failed ({type(e).__name__})") from None
        return _json_object(response, response.status_code, endpoint,
                            required=expect_json)

    def _start(self, id_for_aymh=None):
        consent = self._post("/hatch/consent", {})
        datr = consent.get("datr")
        if isinstance(datr, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,3000}", datr):
            self.datr = datr
        if consent.get("needs_cookie_consent") is True:
            result = self._post(
                "/hatch/consent_record",
                {"accept_only_essential": True,
                 "consent_to_everything": False})
            if result.get("success") is not True:
                raise AuthError("Muse sign-in could not record cookie consent")
        if not id_for_aymh:
            id_for_aymh = self.datr
        body = {"id_for_aymh": id_for_aymh} if id_for_aymh else {}
        start = self._post("/hatch/auth/start", body, analytics=True)
        token = start.get("access_token")
        if not isinstance(token, str) or not token:
            raise AuthError("Muse sign-in did not return a temporary session")
        returned_id = start.get("id_for_aymh")
        if not isinstance(returned_id, str) or not returned_id:
            returned_id = id_for_aymh
        return token, returned_id

    def _send_otp(self, contact_point, temp_token, auth_state=None):
        body = {
            "contact_point": contact_point,
            "supported_landing_presentations": _LANDING_PRESENTATIONS,
        }
        region = _region_hint()
        if region:
            body["region"] = region
        if auth_state:
            body["auth_state"] = auth_state
        sent = self._post(
            "/hatch/auth/send_otp", body, bearer=temp_token,
            analytics=True, registration=True)
        if sent.get("registration_state") == "sign_up_on_web":
            raise AuthError(
                "This contact does not have a Muse account. Create the account "
                "at muse.ai first, then sign in here.")
        if sent.get("flow") == "register":
            raise AuthError(
                "Muse returned a registration flow. Create the account at "
                "muse.ai first, then sign in here.")
        if sent.get("code_sent") is False:
            raise AuthError("Muse did not send a verification code")
        state = sent.get("auth_state")
        if not isinstance(state, str) or not state:
            raise AuthError("Muse sign-in did not return an OTP state")
        return state

    def _confirm_otp(self, auth_state, code, temp_token):
        body = {
            "auth_state": auth_state,
            "otp_code": code,
            "supports_account_selection": True,
            "supports_reactivation": True,
            "supports_inactive_account_labels": True,
            "supported_disclosure_presentations":
                _CONFIRM_DISCLOSURE_PRESENTATIONS,
            "supported_ntp_upsell_disclosure_presentations":
                _DISCLOSURE_PRESENTATIONS,
        }
        return self._post(
            "/hatch/auth/confirm_otp", body, bearer=temp_token,
            analytics=True, registration=True)

    def _code_for(self, label, prompt_code, submit):
        for attempt in range(3):
            prompt = label if attempt == 0 else (
                "That code was not accepted. " + label)
            code = prompt_code(prompt)
            if not isinstance(code, str) or not code.strip():
                raise AuthError("A verification code is required")
            try:
                return submit(code.strip())
            except _AuthApiError as e:
                if e.problem_type != "invalidCode" or attempt == 2:
                    raise
        raise AuthError("Muse sign-in could not verify the code")

    @staticmethod
    def _choose(prompt, choices, choose):
        if len(choices) == 1:
            return 0
        if choose is not None:
            selection = choose(prompt, choices)
            if isinstance(selection, int) and 0 <= selection < len(choices):
                return selection
            raise AuthError("The selected Muse sign-in option is invalid")
        print(prompt)
        for index, choice in enumerate(choices, 1):
            print(f"  {index}. {choice}")
        while True:
            try:
                answer = input("Choose an option: ").strip()
            except EOFError:
                raise AuthError("Muse sign-in needs a terminal selection") from None
            if answer.isdigit() and 1 <= int(answer) <= len(choices):
                return int(answer) - 1

    def _continue(self, result, temp_token, prompt_code, choose):
        for _ in range(6):
            required = [result.get(key) for key in _TOKEN_FIELDS]
            if all(isinstance(value, str) and value for value in required):
                return {
                    "abra_access_token": result["abra_access_token"],
                    "abra_user_id": result["abra_user_id"],
                    "frl_access_token": result["frl_access_token"],
                    "frl_account_id": result["frl_account_id"],
                    "refresh_token": result.get("refresh_token"),
                }

            if result.get("two_factor_required") is True:
                state = result.get("two_factor_state")
                methods = result.get("two_factor_methods")
                methods = methods if isinstance(methods, list) else []
                methods = [method for method in methods
                           if isinstance(method, dict)
                           and method.get("method_type") in
                           ("SMS", "TOTP", "RECOVERY_CODES", "ADMIN_CODES")
                           and isinstance(method.get("method_id"), str)]
                if not isinstance(state, str) or not state or not methods:
                    raise AuthError(
                        "Muse requires a second factor that this terminal flow "
                        "cannot complete")
                labels = [str(method.get("label") or
                              method.get("method_type") or "Verification code")
                          for method in methods]
                method = methods[self._choose(
                    "Choose a Muse second-factor method:", labels, choose)]
                method_type = method["method_type"]
                if method_type == "SMS":
                    self._post(
                        "/hatch/auth/two_factor/send_code",
                        self._analytics({"two_factor_state": state,
                                         "method_id": method["method_id"]}),
                        bearer=temp_token, expect_json=False)
                prompt = "Enter the Muse second-factor code: "
                result = self._code_for(
                    prompt, prompt_code,
                    lambda code: self._post(
                        "/hatch/auth/two_factor",
                        self._analytics({
                            "two_factor_state": state,
                            "method_id": method["method_id"],
                            "code": code,
                            "supports_reactivation": True,
                            "supported_disclosure_presentations":
                                _CONFIRM_DISCLOSURE_PRESENTATIONS,
                            "supported_ntp_upsell_disclosure_presentations":
                                _DISCLOSURE_PRESENTATIONS,
                        }), bearer=temp_token))
                continue

            if result.get("account_selection_required") is True:
                state = result.get("selection_state")
                accounts = result.get("accounts")
                accounts = accounts if isinstance(accounts, list) else []
                accounts = [account for account in accounts
                            if isinstance(account, dict)
                            and isinstance(account.get("account_ref"), str)]
                if not isinstance(state, str) or not state or not accounts:
                    raise AuthError("Muse returned an unusable account selection")
                labels = []
                for index, account in enumerate(accounts, 1):
                    profiles = account.get("profiles")
                    name = (profiles[0].get("display_name")
                            if isinstance(profiles, list) and profiles
                            and isinstance(profiles[0], dict) else None)
                    labels.append(str(name or f"Muse account {index}"))
                account = accounts[self._choose(
                    "Choose the Muse account to sign in:", labels, choose)]
                result = self._post(
                    "/hatch/auth/select_account",
                    self._analytics({
                        "selection_state": state,
                        "account_ref": account["account_ref"],
                        "supports_reactivation": True,
                    }), bearer=temp_token)
                continue

            if result.get("checkpoint_required") is True:
                raise AuthError(
                    "Muse requires an account checkpoint. Complete it in a "
                    "Muse or browser sign-in, then retry this login.")
            if result.get("reactivation_required") is True:
                raise AuthError(
                    "Muse requires account reactivation. Complete it in a "
                    "Muse or browser sign-in, then retry this login.")
            state = result.get("registration_state")
            if state in ("proceed_to_completion", "name_completion",
                         "ntp_upsell", "confirm_contact_point"):
                raise AuthError(
                    "Muse returned an account setup or linking step that the "
                    "terminal sign-in flow cannot complete. Finish setup at "
                    "muse.ai, then retry.")
            if state == "login_required":
                raise AuthError(
                    "Muse requires another sign-in method for this account; "
                    "try the browser sign-in method.")
            raise AuthError(
                "Muse sign-in did not return an authenticated session")
        raise AuthError("Muse sign-in returned too many additional steps")

    def authenticate(self, contact_point, code_prompt=None, choose=None,
                     id_for_aymh=None):
        if not isinstance(contact_point, str):
            raise AuthError("Enter a Muse email address or phone number")
        contact_point = contact_point.strip()
        if not contact_point:
            raise AuthError("Enter a Muse email address or phone number")
        prompt_code = code_prompt or getpass.getpass
        token, id_for_aymh = self._start(id_for_aymh)
        state = self._send_otp(contact_point, token)
        masked = _mask_contact(contact_point)
        result = self._code_for(
            f"Enter the verification code sent to {masked}: ", prompt_code,
            lambda code: self._confirm_otp(state, code, token))
        credentials = self._continue(
            result, token, prompt_code, choose)
        credentials["id_for_aymh"] = id_for_aymh
        credentials["datr"] = self.datr
        return credentials


def _dpapi(data, protect):
    class DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32.dll", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    input_buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    input_blob = DataBlob(len(data), input_buffer)
    output_blob = DataBlob()
    if protect:
        function = crypt32.CryptProtectData
        function.argtypes = [ctypes.POINTER(DataBlob), wintypes.LPCWSTR,
                             ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.c_void_p, wintypes.DWORD,
                             ctypes.POINTER(DataBlob)]
        function.restype = wintypes.BOOL
        ok = function(ctypes.byref(input_blob), "Muse SDK auth profile",
                      None, None, None, 1, ctypes.byref(output_blob))
    else:
        function = crypt32.CryptUnprotectData
        function.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.c_void_p, wintypes.DWORD,
                             ctypes.POINTER(DataBlob)]
        function.restype = wintypes.BOOL
        ok = function(ctypes.byref(input_blob), None, None, None,
                      None, 1, ctypes.byref(output_blob))
    if not ok:
        raise AuthError("Windows could not protect or open the native auth profile")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(output_blob.pbData)


def default_native_path(config_dir):
    return os.path.join(config_dir, "native.auth.bin")


def save_native_credentials(path, credentials):
    path = os.path.abspath(os.fspath(path))
    if not isinstance(credentials, dict) or any(
            not isinstance(credentials.get(key), str)
            or not credentials[key] for key in _TOKEN_FIELDS):
        raise AuthError("Muse sign-in returned incomplete account credentials")
    record = {key: credentials[key] for key in _TOKEN_FIELDS}
    record.update({key: credentials.get(key) for key in (
        "refresh_token", "id_for_aymh", "datr")})
    plain = json.dumps(record, separators=(",", ":")).encode("utf-8")
    if os.name == "nt":
        data = _DPAPI_PREFIX + _dpapi(plain, protect=True)
    else:
        data = _PLAIN_PREFIX + plain
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".native-auth-", dir=directory)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(temporary, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as e:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise AuthError(f"could not save the Muse auth profile: {e}") from e
    return path


def load_native_credentials(path):
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as e:
        raise AuthError(f"Muse SDK native auth profile was not found: {path}") from e
    try:
        if data.startswith(_DPAPI_PREFIX):
            if os.name != "nt":
                raise AuthError(
                    "This native auth profile is protected for its Windows user")
            plain = _dpapi(data[len(_DPAPI_PREFIX):], protect=False)
        elif data.startswith(_PLAIN_PREFIX):
            plain = data[len(_PLAIN_PREFIX):]
        else:
            raise AuthError("Muse SDK native auth profile has an unknown format")
        record = json.loads(plain)
    except (UnicodeDecodeError, ValueError, TypeError) as e:
        raise AuthError("Muse SDK native auth profile is invalid") from e
    if not isinstance(record, dict) or any(
            not isinstance(record.get(key), str) or not record[key]
            for key in _TOKEN_FIELDS):
        raise AuthError("Muse SDK native auth profile has no usable credentials")
    if not isinstance(record.get("id_for_aymh"), str):
        record["id_for_aymh"] = None
    if not isinstance(record.get("datr"), str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,3000}", record["datr"]):
        record["datr"] = None
    return record


def native_gateway_credentials(token_path, vm_id=None, proxy=None,
                               ca_bundle=None):
    record = load_native_credentials(token_path)
    return gateway_credentials_from_tokens(
        record.get("abra_access_token"), record.get("frl_access_token"),
        record.get("abra_user_id"), vm_id=vm_id, proxy=proxy,
        ca_bundle=ca_bundle, source="Muse SDK native profile")

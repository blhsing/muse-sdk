"""Reuse Muse Desktop's native sign-in on Windows.

The desktop app stores its auth snapshot in a Windows user-protected
record. This module reads that record with ``NCryptUnprotectSecret`` and
uses its bearer tokens to request the user's VM gateway token. It does
not read the WebView2 cookie database or write SDK cookie files.

The older WebView2 cookie reader remains available for explicit cookie
export, but normal SDK auth prefers the native record when it exists.
"""
from __future__ import annotations

import base64
import glob
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from urllib.parse import urlsplit

from .errors import AuthError


_NATIVE_CREDENTIAL_ACCOUNT = "native_credentials_v1"
_HATCH_API = "https://hatch-api.meta.ai"
_ABRA_LOGIN = "https://api.meta.ai/proton/login"


def _native_token_path():
    if sys.platform != "win32":
        return None
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        return None
    filename = _NATIVE_CREDENTIAL_ACCOUNT.encode("utf-8").hex().upper() + ".bin"
    pattern = os.path.join(
        local_app_data, "Packages", "Facebook.Muse_*", "LocalState",
        "auth", "muse.auth.tokens", filename)
    return next(iter(sorted(glob.glob(pattern))), None)


def desktop_auth_available():
    """Whether Muse Desktop has a native credential record on this machine."""
    return _native_token_path() is not None


def _unprotect_native_record(path):
    """Read a Muse Auth DataProtectionProvider (LOCAL=user) record."""
    import ctypes

    ncrypt = ctypes.WinDLL("ncrypt.dll", use_last_error=True)
    byte = ctypes.c_ubyte
    byte_pointer = ctypes.POINTER(byte)
    handle = ctypes.c_void_p
    unprotect = ncrypt.NCryptUnprotectSecret
    unprotect.argtypes = [
        ctypes.POINTER(handle), ctypes.c_uint32, byte_pointer,
        ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(byte_pointer), ctypes.POINTER(ctypes.c_uint32),
    ]
    unprotect.restype = ctypes.c_long
    free = ncrypt.NCryptFreeBuffer
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_long

    with open(path, "rb") as token_file:
        sealed = token_file.read()
    sealed_buffer = (byte * len(sealed)).from_buffer_copy(sealed)
    descriptor = handle()
    clear_buffer = byte_pointer()
    clear_length = ctypes.c_uint32()
    status = unprotect(
        ctypes.byref(descriptor), 0, sealed_buffer, len(sealed), None, None,
        ctypes.byref(clear_buffer), ctypes.byref(clear_length))
    if status:
        raise AuthError(
            "Windows could not open Muse Desktop's token record for this "
            "user. Sign in to Muse Desktop with this Windows account.")
    try:
        cleartext = ctypes.string_at(clear_buffer, clear_length.value)
    finally:
        free(clear_buffer)
        if descriptor:
            free(descriptor)
    try:
        record = json.loads(cleartext)
    except (UnicodeDecodeError, ValueError) as e:
        raise AuthError("Muse Desktop's native token record is invalid") from e
    snapshot = record.get("snapshot") if isinstance(record, dict) else None
    if not isinstance(snapshot, dict):
        raise AuthError("Muse Desktop's native token record has no session")
    return snapshot


def _native_headers(access_token, json_body=False):
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "X-API-Version": "1.0.0",
    }
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def _exchange_frl_token(frl_token, proxy=None, ca_bundle=None):
    from curl_cffi import requests as rq

    try:
        response = rq.post(
            _ABRA_LOGIN,
            headers=_native_headers(frl_token, json_body=True),
            json={"frl_access_token": frl_token},
            impersonate="chrome", timeout=20,
            proxies={"http": proxy, "https": proxy} if proxy else None,
            verify=ca_bundle or True)
    except Exception as e:
        raise AuthError(f"Muse Desktop session refresh failed ({type(e).__name__})") from None
    if response.status_code != 200:
        raise AuthError(f"Muse Desktop session refresh returned HTTP {response.status_code}")
    try:
        access_token = response.json().get("access_token")
    except (ValueError, AttributeError):
        access_token = None
    if not isinstance(access_token, str) or not access_token:
        raise AuthError("Muse Desktop session refresh returned no access token")
    return access_token


def _jwt_near_expiry(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        expiry = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return isinstance(expiry, (int, float)) and expiry <= time.time() + 60
    except (IndexError, ValueError, TypeError):
        return False


def desktop_gateway_credentials(vm_id=None, proxy=None, ca_bundle=None,
                               token_path=None):
    """Return in-memory gateway credentials from Muse Desktop's native login.

    Muse Desktop protects this record with Windows DataProtectionProvider
    using ``LOCAL=user``. The FRL bearer token authorizes a VM-list request,
    which returns the short-lived VM gateway token used by the SDK Noise
    connection. No browser cookies are read or written.
    """
    proxy = proxy or os.environ.get("MUSE_SDK_PROXY")
    ca_bundle = ca_bundle or os.environ.get("MUSE_SDK_CA_BUNDLE")
    path = token_path or _native_token_path()
    if path is None:
        raise AuthError(
            "Muse Desktop's native token record was not found. Sign in to "
            "Muse Desktop, then retry on Windows.")
    snapshot = _unprotect_native_record(path)
    if snapshot.get("requiresIdentityVerification"):
        raise AuthError("Muse Desktop requires identity verification before the SDK can connect")
    if not snapshot.get("abraUserID"):
        raise AuthError("Muse Desktop has no active signed-in account")

    access_token = snapshot.get("abraToken")
    frl_token = snapshot.get("frlToken")
    if not isinstance(access_token, str) or not access_token:
        if not isinstance(frl_token, str) or not frl_token:
            raise AuthError("Muse Desktop has no usable native session token")
        access_token = _exchange_frl_token(frl_token, proxy, ca_bundle)
    elif _jwt_near_expiry(access_token) and isinstance(frl_token, str) and frl_token:
        access_token = _exchange_frl_token(frl_token, proxy, ca_bundle)

    from curl_cffi import requests as rq

    url = f"{_HATCH_API}/hatch/fetch_vms?notary_token=true"
    request_options = {
        "headers": _native_headers(access_token),
        "impersonate": "chrome",
        "timeout": 20,
        "proxies": {"http": proxy, "https": proxy} if proxy else None,
        "verify": ca_bundle or True,
    }
    try:
        response = rq.get(url, **request_options)
        if response.status_code == 401 and isinstance(frl_token, str) and frl_token:
            access_token = _exchange_frl_token(frl_token, proxy, ca_bundle)
            request_options["headers"] = _native_headers(access_token)
            response = rq.get(url, **request_options)
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"Muse Desktop VM lookup failed ({type(e).__name__})") from None
    if response.status_code != 200:
        raise AuthError(f"Muse Desktop VM lookup returned HTTP {response.status_code}")
    try:
        rows = response.json().get("vm_list")
    except (ValueError, AttributeError):
        rows = None
    if not isinstance(rows, list) or not rows:
        raise AuthError("Muse Desktop account has no available VM")

    selected = None
    if vm_id:
        for row in rows:
            endpoint = row.get("vm_ws_url") or row.get("vm_url") or ""
            host_id = urlsplit(endpoint).hostname
            host_id = host_id.removesuffix(".metaaivm.com") if host_id else None
            if vm_id in (row.get("vm_id"), row.get("vm_name"), host_id):
                selected = row
                break
        if selected is None:
            raise AuthError(f"Muse Desktop did not return the configured VM {vm_id!r}")
    else:
        selected = next((row for row in rows if row.get("default")), rows[0])

    selected_vm_id = selected.get("vm_id")
    vm_token = selected.get("vm_auth_token")
    if not isinstance(selected_vm_id, str) or not selected_vm_id:
        raise AuthError("Muse Desktop VM record has no VM id")
    if not isinstance(vm_token, str) or not vm_token:
        raise AuthError("Muse Desktop VM record has no gateway token")
    return {
        "vm_id": selected_vm_id,
        "access_token": access_token,
        "hatch_token": vm_token,
        "native_auth": True,
    }


def _dpapi_unprotect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = Blob()
    if not crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0,
            ctypes.byref(blob_out)):
        raise AuthError("DPAPI could not unprotect the WebView2 key "
                        f"(error {ctypes.get_last_error()}); are you the "
                        "same Windows user who runs Muse desktop?")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _aes_gcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes,
                     tag: bytes) -> bytes:
    """AES-GCM via Windows BCrypt (no extra dependency)."""
    import ctypes
    from ctypes import wintypes

    bcrypt = ctypes.WinDLL("bcrypt", use_last_error=True)

    class AuthInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.ULONG), ("dwInfoVersion", wintypes.ULONG),
            ("pbNonce", ctypes.POINTER(ctypes.c_ubyte)),
            ("cbNonce", wintypes.ULONG),
            ("pbAuthData", ctypes.POINTER(ctypes.c_ubyte)),
            ("cbAuthData", wintypes.ULONG),
            ("pbTag", ctypes.POINTER(ctypes.c_ubyte)),
            ("cbTag", wintypes.ULONG),
            ("pbMacContext", ctypes.POINTER(ctypes.c_ubyte)),
            ("cbMacContext", wintypes.ULONG),
            ("cbAAD", wintypes.ULONG), ("cbData", ctypes.c_ulonglong),
            ("dwFlags", wintypes.ULONG),
        ]

    def check(status, what):
        if status != 0:
            raise AuthError(f"BCrypt {what} failed (status {status:#x})")

    alg = wintypes.HANDLE()
    check(bcrypt.BCryptOpenAlgorithmProvider(
        ctypes.byref(alg), "AES", None, 0), "open AES")
    try:
        mode = ctypes.create_unicode_buffer("ChainingModeGCM")
        check(bcrypt.BCryptSetProperty(
            alg, "ChainingMode", mode, ctypes.sizeof(mode), 0), "set GCM")
        key_handle = wintypes.HANDLE()
        key_buf = ctypes.create_string_buffer(key, len(key))
        check(bcrypt.BCryptGenerateSymmetricKey(
            alg, ctypes.byref(key_handle), None, 0, key_buf, len(key), 0),
            "generate key")
        try:
            nonce_buf = ctypes.create_string_buffer(nonce, len(nonce))
            tag_buf = ctypes.create_string_buffer(tag, len(tag))
            info = AuthInfo()
            info.cbSize = ctypes.sizeof(info)
            info.dwInfoVersion = 1
            info.pbNonce = ctypes.cast(
                nonce_buf, ctypes.POINTER(ctypes.c_ubyte))
            info.cbNonce = len(nonce)
            info.pbTag = ctypes.cast(tag_buf, ctypes.POINTER(ctypes.c_ubyte))
            info.cbTag = len(tag)
            ct_buf = ctypes.create_string_buffer(ciphertext, len(ciphertext))
            out = ctypes.create_string_buffer(len(ciphertext))
            out_len = wintypes.ULONG(0)
            check(bcrypt.BCryptDecrypt(
                key_handle, ct_buf, len(ciphertext), ctypes.byref(info),
                None, 0, out, len(ciphertext), ctypes.byref(out_len), 0),
                "decrypt cookie")
            return out.raw[:out_len.value]
        finally:
            bcrypt.BCryptDestroyKey(key_handle)
    finally:
        bcrypt.BCryptCloseAlgorithmProvider(alg, 0)


def _webview_dir():
    if sys.platform != "win32":
        raise AuthError("--method desktop is Windows-only (the Muse "
                        "desktop WebView2 profile). Use --method chrome.")
    pattern = os.path.join(
        os.environ.get("LOCALAPPDATA", ""), "Packages", "Facebook.Muse_*",
        "LocalState", "WebView2", "EBWebView")
    matches = sorted(glob.glob(pattern))
    if not matches:
        raise AuthError("Muse desktop WebView2 profile not found under "
                        "%LOCALAPPDATA%\\Packages\\Facebook.Muse_*; "
                        "is the Muse desktop app installed and signed in?")
    return matches[0]


def _chromium_key(ebwebview):
    with open(os.path.join(ebwebview, "Local State"), encoding="utf-8") as fh:
        state = json.load(fh)
    os_crypt = state.get("os_crypt", {})
    if os_crypt.get("app_bound_encrypted_key"):
        raise AuthError("this WebView2 profile uses app-bound encryption; "
                        "cookies cannot be reused outside the app. "
                        "Use --method chrome.")
    raw = base64.b64decode(os_crypt.get("encrypted_key", ""))
    if not raw.startswith(b"DPAPI"):
        raise AuthError("unexpected WebView2 key format; cannot reuse "
                        "the desktop login. Use --method chrome.")
    return _dpapi_unprotect(raw[5:])


def _read_profile_cookies(db_path, key):
    tmp = tempfile.mktemp(suffix=".db")
    try:
        try:
            shutil.copyfile(db_path, tmp)
        except PermissionError:
            raise AuthError(
                "the Muse desktop cookies database is locked. Close "
                "the Muse desktop app completely, then rerun "
                "`muse-sdk auth login --method desktop`.")
        con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT host_key, name, encrypted_value, path, is_secure, "
                "expires_utc FROM cookies WHERE host_key LIKE '%muse.ai%'"
            ).fetchall()
        finally:
            con.close()
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

    jar = []
    for host, name, encrypted, path, secure, expires_utc in rows:
        encrypted = bytes(encrypted or b"")
        if encrypted[:3] == b"v20":
            raise AuthError("desktop cookies use app-bound encryption "
                            "(v20); cannot reuse. Use --method chrome.")
        if encrypted[:3] != b"v10" or len(encrypted) < 3 + 12 + 16:
            continue
        nonce, rest = encrypted[3:15], encrypted[15:]
        plaintext = _aes_gcm_decrypt(key, nonce, rest[:-16], rest[-16:])
        # Chromium may prefix the plaintext with a 32-byte SHA256 of
        # the host key (newer versions); strip it when present.
        if len(plaintext) > 32:
            import hashlib
            if plaintext[:32] == hashlib.sha256(host.encode()).digest():
                plaintext = plaintext[32:]
        # Chrome epoch (1601) microseconds -> Unix seconds.
        expires = (expires_utc / 1_000_000 - 11644473600) if expires_utc else 0
        jar.append({
            "name": name, "value": plaintext.decode("utf-8", "replace"),
            "domain": host, "path": path or "/",
            "secure": bool(secure), "expires": expires,
        })
    return jar


def desktop_cookies():
    """Return (jar, source) from the Muse desktop WebView2 profile."""
    ebwebview = _webview_dir()
    key = _chromium_key(ebwebview)
    best = []
    for db in sorted(glob.glob(os.path.join(
            ebwebview, "*", "Network", "Cookies"))):
        jar = _read_profile_cookies(db, key)
        if any(c["name"] == "hatch_sess" for c in jar):
            return jar, "Muse desktop (experimental)"
        best = jar or best
    if best:
        return best, "Muse desktop (experimental)"
    raise AuthError(
        "no muse.ai cookies in the Muse desktop WebView2 profile. "
        "Verified 2026-12-18: the desktop app keeps its session in "
        "LocalState/auth/muse.auth.tokens/*.bin (DER/CMS blobs, not "
        "plain DPAPI) and its WebView2 cookie jars are empty, so "
        "there is nothing reusable here. Use --method chrome.")

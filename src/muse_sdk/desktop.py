"""Experimental: reuse the Muse desktop app's login (Windows only).

Reads the muse.ai cookies from the desktop app's WebView2 profile
(``%LOCALAPPDATA%\\Packages\\Facebook.Muse_*\\LocalState\\WebView2``)
and decrypts them with the same DPAPI-protected key Chromium uses.

This is deliberately *not* part of ``auth login --method auto`` and is
not advertised by the installer: extracting another app's session
cookies is fragile (profile layout, app-bound encryption) and looks
like credential theft to AV/EDR. It exists for local experimentation
on your own machine, with your own account, when you explicitly ask
for ``--method desktop``. The supported route is the dedicated
Chrome profile login.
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

from .errors import AuthError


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

"""Legacy explicit reuse of Muse Desktop's native sign-in on Windows.

The desktop app stores its auth snapshot in a Windows user-protected
record. This module reads that record with ``NCryptUnprotectSecret`` and
uses its bearer tokens to request the user's VM gateway token. It does
not read the WebView2 cookie database or write SDK cookie files.

Direct SDK sign-in is implemented in :mod:`muse_sdk.native_auth`. This
module remains only for users who explicitly select a saved Desktop auth
profile or the legacy Desktop login method.
"""
from __future__ import annotations

import glob
import json
import os
import sys

from .errors import AuthError


_NATIVE_CREDENTIAL_ACCOUNT = "native_credentials_v1"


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


def _exchange_frl_token(frl_token, proxy=None, ca_bundle=None):
    from .auth_tokens import exchange_frl_token

    return exchange_frl_token(frl_token, proxy, ca_bundle)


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
    from .auth_tokens import gateway_credentials_from_tokens

    return gateway_credentials_from_tokens(
        snapshot.get("abraToken"), snapshot.get("frlToken"),
        snapshot.get("abraUserID"), vm_id=vm_id, proxy=proxy,
        ca_bundle=ca_bundle, exchange=_exchange_frl_token,
        source="Muse Desktop")

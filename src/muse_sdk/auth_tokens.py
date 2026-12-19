"""Shared exchange from Muse Abra/FRL credentials to gateway credentials."""
from __future__ import annotations

import base64
import json
import time
from urllib.parse import urlsplit

from .errors import AuthError

HATCH_API = "https://hatch-api.meta.ai"
ABRA_LOGIN = "https://api.meta.ai/proton/login"


class _AccountResponseError(AuthError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Muse account request returned HTTP {status}")


def _headers(access_token, json_body=False):
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "X-API-Version": "1.0.0",
    }
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def exchange_frl_token(frl_token, proxy=None, ca_bundle=None):
    from curl_cffi import requests as rq

    try:
        response = rq.post(
            ABRA_LOGIN,
            headers={
                "Authorization": f"Bearer {frl_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json={"frl_access_token": frl_token},
            impersonate="chrome", timeout=20,
            proxies={"http": proxy, "https": proxy} if proxy else None,
            verify=ca_bundle or True)
    except Exception as e:
        raise AuthError(
            f"Muse session refresh failed ({type(e).__name__})") from None
    if response.status_code != 200:
        raise AuthError(
            f"Muse session refresh returned HTTP {response.status_code}")
    try:
        payload = response.json()
        access_token = payload.get("access_token")
    except (ValueError, AttributeError):
        access_token = None
    if not isinstance(access_token, str) or not access_token:
        raise AuthError("Muse session refresh returned no access token")
    return access_token


def fetch_subscription(access_token, proxy=None, ca_bundle=None,
                       include_agreement=False):
    """Read the Hatch subscription resource used by Muse Desktop."""
    from curl_cffi import requests as rq

    if not isinstance(access_token, str) or not access_token:
        raise AuthError("Muse account request has no access token")
    path = "/hatch/subscription"
    if include_agreement:
        path += "?include=agreement"
    try:
        response = rq.get(
            HATCH_API + path,
            headers=_headers(access_token),
            impersonate="chrome", timeout=10,
            proxies={"http": proxy, "https": proxy} if proxy else None,
            verify=ca_bundle or True)
    except Exception as e:
        raise AuthError(
            f"Muse subscription lookup failed ({type(e).__name__})") from None
    if response.status_code != 200:
        raise _AccountResponseError(response.status_code)
    try:
        payload = response.json()
    except (ValueError, TypeError):
        raise AuthError("Muse subscription response was not valid JSON") from None
    if not isinstance(payload, dict):
        raise AuthError("Muse subscription response was not a JSON object")
    return payload


def _jwt_near_expiry(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        expiry = json.loads(base64.urlsafe_b64decode(payload)).get("exp")
        return isinstance(expiry, (int, float)) and expiry <= time.time() + 60
    except (IndexError, ValueError, TypeError):
        return False


def gateway_credentials_from_tokens(access_token, frl_token, user_id,
                                    vm_id=None, proxy=None, ca_bundle=None,
                                    exchange=exchange_frl_token,
                                    source="Muse sign-in"):
    """Return a fresh VM gateway login from saved native auth credentials."""
    if not isinstance(user_id, str) or not user_id:
        raise AuthError(f"{source} has no active signed-in account")
    if not isinstance(access_token, str) or not access_token:
        if not isinstance(frl_token, str) or not frl_token:
            raise AuthError(f"{source} has no usable session token")
        access_token = exchange(frl_token, proxy, ca_bundle)
    elif (_jwt_near_expiry(access_token)
          and isinstance(frl_token, str) and frl_token):
        access_token = exchange(frl_token, proxy, ca_bundle)

    from curl_cffi import requests as rq

    url = f"{HATCH_API}/hatch/fetch_vms?notary_token=true"
    options = {
        "headers": _headers(access_token),
        "impersonate": "chrome",
        "timeout": 20,
        "proxies": {"http": proxy, "https": proxy} if proxy else None,
        "verify": ca_bundle or True,
    }
    try:
        response = rq.get(url, **options)
        if response.status_code == 401 and isinstance(frl_token, str) and frl_token:
            access_token = exchange(frl_token, proxy, ca_bundle)
            options["headers"] = _headers(access_token)
            response = rq.get(url, **options)
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(
            f"{source} VM lookup failed ({type(e).__name__})") from None
    if response.status_code != 200:
        raise AuthError(
            f"{source} VM lookup returned HTTP {response.status_code}")
    try:
        rows = response.json().get("vm_list")
    except (ValueError, AttributeError):
        rows = None
    if not isinstance(rows, list) or not rows:
        raise AuthError(f"{source} account has no available VM")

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
            raise AuthError(
                f"{source} did not return the configured VM {vm_id!r}")
    else:
        selected = next((row for row in rows if row.get("default")), rows[0])

    selected_vm_id = selected.get("vm_id")
    vm_token = selected.get("vm_auth_token")
    if not isinstance(selected_vm_id, str) or not selected_vm_id:
        raise AuthError(f"{source} VM record has no VM id")
    if not isinstance(vm_token, str) or not vm_token:
        raise AuthError(f"{source} VM record has no gateway token")
    return {
        "vm_id": selected_vm_id,
        "access_token": access_token,
        "hatch_token": vm_token,
        "native_auth": True,
    }

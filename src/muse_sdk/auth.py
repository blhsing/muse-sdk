"""Direct Muse sign-in and explicit Windows Desktop profiles."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
from collections.abc import Mapping

from .errors import AuthError
from .transport import Gateway

CONFIG_DIR = os.path.expanduser("~/.config/muse-sdk")
PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def profile_paths(config_dir, name):
    if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
        raise AuthError("profile names must use 1-64 letters, numbers, dots, "
                        "underscores or hyphens")
    directory = os.path.join(config_dir, "profiles", name)
    return {
        "directory": directory,
        "native": os.path.join(directory, "native.auth.bin"),
        "desktop": os.path.join(directory, "desktop.auth.bin"),
    }


def profile_kind(config_dir, name):
    paths = profile_paths(config_dir, name)
    kinds = [kind for kind in ("native", "desktop") if os.path.isfile(paths[kind])]
    if len(kinds) > 1:
        raise AuthError(f"profile {name!r} contains multiple auth methods")
    return kinds[0] if kinds else None


def list_profiles(config_dir=None):
    config_dir = config_dir or CONFIG_DIR
    root = os.path.join(config_dir, "profiles")
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    profiles = []
    for name in names:
        if not PROFILE_NAME.fullmatch(name):
            continue
        try:
            kind = profile_kind(config_dir, name)
        except AuthError:
            kind = "invalid"
        if kind:
            profiles.append((name, kind))
    return profiles


def save_desktop_profile(name, config_dir=None):
    """Save the active Desktop token record as an encrypted named profile."""
    from .desktop import _native_token_path

    config_dir = config_dir or CONFIG_DIR
    paths = profile_paths(config_dir, name)
    existing = profile_kind(config_dir, name)
    if existing and existing != "desktop":
        raise AuthError(f"profile {name!r} already uses {existing} authentication")
    source = _native_token_path()
    if source is None:
        raise AuthError("Muse Desktop's native token record was not found")
    with open(source, "rb") as token_file:
        sealed = token_file.read()
    if not sealed:
        raise AuthError("Muse Desktop's native token record is empty")
    os.makedirs(paths["directory"], exist_ok=True)
    temporary = paths["desktop"] + ".tmp"
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as token_file:
            token_file.write(sealed)
        os.replace(temporary, paths["desktop"])
    except OSError:
        try:
            os.remove(temporary)
        except OSError:
            pass
        raise
    return paths["desktop"]


def save_native_profile(name, credentials, config_dir=None):
    """Save a direct Muse sign-in as a named SDK profile."""
    from .native_auth import save_native_credentials

    config_dir = config_dir or CONFIG_DIR
    paths = profile_paths(config_dir, name)
    existing = profile_kind(config_dir, name)
    if existing and existing != "native":
        raise AuthError(f"profile {name!r} already uses {existing} authentication")
    return save_native_credentials(paths["native"], credentials)


def remove_profile(name, config_dir=None):
    paths = profile_paths(config_dir or CONFIG_DIR, name)
    if not os.path.isdir(paths["directory"]):
        raise AuthError(f"auth profile {name!r} was not found")
    try:
        shutil.rmtree(paths["directory"])
    except OSError as e:
        raise AuthError(f"could not remove auth profile {name!r}: {e}") from e
    return paths["directory"]


class MuseConfig:
    def __init__(self, vm_id=None, node_id=None, config_dir=None, proxy=None,
                 ca_bundle=None, gateway_credentials=None, auth_method=None,
                 profile=None):
        self.gateway_credentials = gateway_credentials
        self.config_dir = config_dir or CONFIG_DIR
        self.profile = profile or os.environ.get("MUSE_SDK_PROFILE") or None
        self.profile_token_path = None
        self.native_token_path = os.path.join(self.config_dir, "native.auth.bin")
        if self.profile:
            if gateway_credentials is not None:
                raise ValueError("pass either profile or gateway_credentials")
            kind = profile_kind(self.config_dir, self.profile)
            if not kind:
                raise AuthError(f"Run muse-sdk auth login --profile {self.profile}")
            if auth_method and auth_method != kind:
                raise AuthError(f"profile {self.profile!r} uses {kind} authentication")
            self.auth_method = kind
            self.profile_token_path = profile_paths(self.config_dir, self.profile)[kind]
            if kind == "native":
                self.native_token_path = self.profile_token_path
        else:
            self.auth_method = auth_method or os.getenv("MUSE_SDK_AUTH_METHOD") or "native"
            if self.auth_method not in ("native", "desktop"):
                raise AuthError("Choose native or desktop authentication. Run muse-sdk auth login.")
        self.vm_id = vm_id or os.environ.get("MUSE_VM_ID") or None
        self.proxy = proxy or os.environ.get("MUSE_SDK_PROXY") or None
        self.ca_bundle = (ca_bundle
                          or os.environ.get("MUSE_SDK_CA_BUNDLE") or None)
        self.node_id = node_id or os.environ.get("MUSE_NODE_ID") or self._load_node_id()

    def _load_node_id(self):
        path = os.path.join(self.config_dir, "config.json")
        cfg = {}
        if os.path.exists(path):
            try:
                with open(path) as fh:
                    cfg = json.load(fh)
            except (OSError, ValueError):
                cfg = {}
        if cfg.get("node_id"):
            return cfg["node_id"]
        node_id = secrets.token_hex(8)
        try:
            os.makedirs(self.config_dir, exist_ok=True)
            cfg["node_id"] = node_id
            with open(path, "w") as fh:
                json.dump(cfg, fh, indent=2)
        except OSError:
            pass
        return node_id

    def connect_gateway(self, fresh_tokens=False):
        if self.gateway_credentials is not None:
            credentials = self.gateway_credentials()
            keys = ("vm_id", "access_token", "hatch_token")
            if not isinstance(credentials, Mapping) or any(
                    not isinstance(credentials.get(key), str)
                    or not credentials[key].strip() for key in keys):
                raise AuthError("gateway credential provider must supply "
                                "vm_id, access_token and hatch_token")
            if self.vm_id is not None and credentials["vm_id"] != self.vm_id:
                raise AuthError("gateway credential provider returned a "
                                "different VM than the configured VM")
            return Gateway(proxy=self.proxy, ca_bundle=self.ca_bundle,
                           native_auth=bool(credentials.get("native_auth", True)),
                           **{key: credentials[key] for key in keys})

        if self.auth_method == "desktop":
            from .desktop import desktop_gateway_credentials
            provider = desktop_gateway_credentials
            path = self.profile_token_path
        else:
            from .native_auth import native_gateway_credentials
            provider = native_gateway_credentials
            path = self.native_token_path
        credentials = provider(token_path=path, vm_id=self.vm_id,
                               proxy=self.proxy, ca_bundle=self.ca_bundle)
        return Gateway(proxy=self.proxy, ca_bundle=self.ca_bundle, **credentials)

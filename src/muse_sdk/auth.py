"""Direct Muse sign-in and saved profiles."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil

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
    }


def profile_kind(config_dir, name):
    paths = profile_paths(config_dir, name)
    return "native" if os.path.isfile(paths["native"]) else None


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


def save_native_profile(name, credentials, config_dir=None):
    """Save a direct Muse sign-in as a named SDK profile."""
    from .native_auth import save_native_credentials

    config_dir = config_dir or CONFIG_DIR
    paths = profile_paths(config_dir, name)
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
                 ca_bundle=None, profile=None):
        self.config_dir = config_dir or CONFIG_DIR
        self.profile = profile or os.environ.get("MUSE_SDK_PROFILE") or None
        if self.profile:
            self.native_token_path = profile_paths(self.config_dir, self.profile)["native"]
            if not os.path.isfile(self.native_token_path):
                raise AuthError(f"Run muse-sdk auth login --profile {self.profile}")
        else:
            self.native_token_path = os.path.join(self.config_dir, "native.auth.bin")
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
        from .native_auth import native_gateway_credentials

        credentials = native_gateway_credentials(
            token_path=self.native_token_path, vm_id=self.vm_id,
            proxy=self.proxy, ca_bundle=self.ca_bundle)
        return Gateway(proxy=self.proxy, ca_bundle=self.ca_bundle, **credentials)

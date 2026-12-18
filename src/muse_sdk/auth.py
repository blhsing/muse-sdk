"""Login state: cookie discovery, token cache, browser cookie export.

The SDK reuses the same login muse-cli does: browser cookies for muse.ai,
saved once to a 0600 file. By default it looks in ``~/.config/muse-sdk/``
first and then falls back to muse-cli's ``~/.config/muse-cli/cookies.txt``,
so an existing muse-cli login just works. Environment overrides:
``MUSE_SDK_COOKIES_FILE``, ``MUSE_COOKIES_FILE``, ``MUSE_COOKIES`` (the
cookie string itself), ``MUSE_VM_ID``, ``MUSE_NODE_ID``,
``MUSE_SDK_PROXY`` (explicit proxy for muse.ai + the gateway
WebSocket, overriding HTTP_PROXY/ALL_PROXY), ``MUSE_SDK_CA_BUNDLE``
(PEM bundle for TLS behind a MITM proxy).
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import time

from . import browsers
from .errors import AuthError
from .transport import (Gateway, fetch_access_token, fetch_hatch_token,
                        fetch_session_info, load_cookies)

CONFIG_DIR = os.path.expanduser("~/.config/muse-sdk")
LEGACY_CONFIG_DIR = os.path.expanduser("~/.config/muse-cli")
TOKEN_TTL = 15 * 60


class MuseConfig:
    def __init__(self, cookies_file=None, cookies=None, vm_id=None,
                 node_id=None, config_dir=None, proxy=None, ca_bundle=None):
        self.config_dir = config_dir or CONFIG_DIR
        self.cookies = cookies or os.environ.get("MUSE_COOKIES") or None
        self.cookies_file = (
            cookies_file
            or os.environ.get("MUSE_SDK_COOKIES_FILE")
            or os.environ.get("MUSE_COOKIES_FILE")
            or self._default_cookies_file())
        self.vm_id = vm_id or os.environ.get("MUSE_VM_ID") or None
        self.proxy = proxy or os.environ.get("MUSE_SDK_PROXY") or None
        self.ca_bundle = (ca_bundle
                          or os.environ.get("MUSE_SDK_CA_BUNDLE") or None)
        self.node_id = node_id or os.environ.get("MUSE_NODE_ID") or self._load_node_id()

    def _default_cookies_file(self):
        own = os.path.join(self.config_dir, "cookies.txt")
        if os.path.exists(own):
            return own
        legacy = os.path.join(LEGACY_CONFIG_DIR, "cookies.txt")
        if os.path.exists(legacy):
            return legacy
        return own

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

    def cookie_string(self):
        if self.cookies:
            return self.cookies
        if not os.path.exists(self.cookies_file):
            raise AuthError(
                f"no cookies at {self.cookies_file}. Log in at "
                "https://muse.ai/ in your browser, then run "
                "`muse-sdk auth export` (Firefox anywhere; Chromium on "
                "macOS; Chrome elsewhere via agent-browser), or save the "
                "muse.ai cookies there by hand (hatch_sess is required).")
        cookies = load_cookies(self.cookies_file)
        if not cookies.strip():
            raise AuthError(f"cookies file {self.cookies_file} is empty; "
                            "run `muse-sdk auth export`")
        return cookies

    # -- gateway token cache (short-lived login, kept 0600) ------------------
    def _tokens_file(self):
        return os.path.join(self.config_dir, "tokens.json")

    def _cached_tokens(self, cookies):
        try:
            with open(self._tokens_file()) as fh:
                d = json.load(fh)
            key = hashlib.sha256(cookies.encode()).hexdigest()
            if d["key"] == key and 0 <= time.time() - d["at"] < TOKEN_TTL:
                return {k: str(d[k]) for k in ("vm_id", "access_token", "hatch_token")}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _save_tokens(self, cookies, tokens):
        try:
            os.makedirs(self.config_dir, exist_ok=True)
            tmp = self._tokens_file() + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            with os.fdopen(fd, "w") as fh:
                json.dump(dict(tokens,
                               key=hashlib.sha256(cookies.encode()).hexdigest(),
                               at=time.time()), fh)
            os.replace(tmp, self._tokens_file())
        except OSError:
            pass

    def _drop_tokens(self):
        try:
            os.remove(self._tokens_file())
        except OSError:
            pass

    def connect_gateway(self, fresh_tokens=False):
        cookies = self.cookie_string()
        if not fresh_tokens:
            cached = self._cached_tokens(cookies)
            if cached and self.vm_id in (None, cached["vm_id"]):
                try:
                    return Gateway(cookies, proxy=self.proxy, ca_bundle=self.ca_bundle, **cached)
                except TimeoutError:
                    raise
                except Exception:
                    self._drop_tokens()
        vm_id = self.vm_id or fetch_session_info(cookies, proxy=self.proxy, ca_bundle=self.ca_bundle)["vm_id"]
        access_token = fetch_access_token(cookies, proxy=self.proxy, ca_bundle=self.ca_bundle)
        hatch_token = fetch_hatch_token(cookies, access_token, vm_id, proxy=self.proxy, ca_bundle=self.ca_bundle)
        gw = Gateway(cookies, vm_id=vm_id, access_token=access_token,
                     hatch_token=hatch_token, proxy=self.proxy, ca_bundle=self.ca_bundle)
        self._save_tokens(cookies, {"vm_id": vm_id,
                                    "access_token": access_token,
                                    "hatch_token": hatch_token})
        return gw


# -- cookie export ------------------------------------------------------------

def _agent_browser_cookies():
    """Read muse.ai cookies from the user's own Chrome via agent-browser.

    Auto-connect attaches to the real profile (Chrome 144+ remote debugging
    must be on, with a logged-in muse.ai tab). A fresh browser has no
    login, so this never launches one.
    """
    if shutil.which("agent-browser") is None:
        raise AuthError(
            "agent-browser is not installed. Install Node.js, then "
            "`npm i -g agent-browser`, enable remote debugging at "
            "chrome://inspect/#remote-debugging in the Chrome profile "
            "where you use muse.ai, open https://muse.ai/ logged in, "
            "and retry. Or log in with Firefox and use --browser firefox.")
    base = ["agent-browser", "--headed", "--auto-connect"]

    def run(argv):
        r = subprocess.run(argv, capture_output=True, text=True)
        text = (r.stdout or "").strip()
        for blob in [text] + [ln.strip() for ln in reversed(text.splitlines())
                              if ln.strip().startswith("{")]:
            try:
                doc = json.loads(blob)
            except ValueError:
                continue
            if isinstance(doc, dict):
                if doc.get("success") is False:
                    raise AuthError(str(doc.get("error") or "agent-browser failed")[:400])
                data = doc.get("data")
                return data if data is not None else doc
        raise AuthError((r.stderr or text or "agent-browser failed")[:400])

    data = run(base + ["tab", "list", "--json"])
    tabs = data.get("tabs", []) if isinstance(data, dict) else []
    muse_tabs = [t for t in tabs if isinstance(t, dict)
                 and "muse.ai" in (t.get("url") or "")
                 and (t.get("id") or t.get("tabId"))]
    if not muse_tabs:
        raise AuthError("no muse.ai tab open in Chrome; open https://muse.ai/ "
                        "logged in, leave the tab in front, and retry")
    tab_id = muse_tabs[0].get("id") or muse_tabs[0].get("tabId")
    try:
        run(base + ["tab", str(tab_id), "--json"])
    except AuthError:
        pass  # tab switch may answer in plain text; cookies are the real test
    data = run(base + ["cookies", "get", "--json"])
    raw = []
    if isinstance(data, list):
        raw = data
    elif isinstance(data, dict):
        for key in ("cookies", "items"):
            if isinstance(data.get(key), list):
                raw = data[key]
                break
    jar = [c for c in raw if isinstance(c, dict)
           and "muse.ai" in (c.get("domain") or c.get("url") or "")]
    return jar, "Chrome (agent-browser)"


def export_cookies(browser="auto", dest=None):
    """Save the browser's muse.ai login to the SDK cookies file (0600).

    Returns ``(path, count, source)``. Never overwrites a working login
    with a jar that lacks a valid ``hatch_sess``.
    """
    dest = dest or os.path.join(CONFIG_DIR, "cookies.txt")
    if browser == "agent-browser":
        jar, source = _agent_browser_cookies()
    else:
        try:
            jar, source = browsers.read_cookies(browser)
        except browsers.BrowserCookieError as e:
            if browser != "auto":
                raise AuthError(str(e)) from None
            try:
                jar, source = _agent_browser_cookies()
            except AuthError as ab:
                raise AuthError(f"{e}; {ab}") from None
    now = time.time()
    if not any(c.get("name") == "hatch_sess" and c.get("value")
               and (float(c.get("expires") or 0) <= 0
                    or float(c["expires"]) > now)
               for c in jar):
        raise AuthError("the browser answered, but its cookies do not include "
                        "a valid hatch_sess; log in at https://muse.ai/ "
                        f"first. Left {dest} unchanged.")
    lines = ["# Netscape HTTP Cookie File"]
    for c in jar:
        dom = c.get("domain") or "muse.ai"
        lines.append("\t".join([
            dom, "TRUE" if dom.startswith(".") else "FALSE",
            c.get("path") or "/", "TRUE" if c.get("secure") else "FALSE",
            str(int(c.get("expires") or 0)), c["name"], c["value"],
        ]))
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    if os.path.exists(dest):
        os.replace(dest, dest + ".bak")
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    return dest, len(jar), source

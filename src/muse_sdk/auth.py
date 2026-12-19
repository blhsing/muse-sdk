"""Login state: SDK-owned Muse credentials, cookies and token cache.

Direct Muse auth profiles are preferred in auto mode. Cookie auth looks in
``~/.config/muse-sdk/`` first, then falls back to muse-cli's
``~/.config/muse-cli/cookies.txt``. Muse Desktop token records are available
only through an explicit legacy Desktop profile. Environment overrides:
``MUSE_SDK_PROFILE``, ``MUSE_SDK_COOKIES_FILE``, ``MUSE_COOKIES_FILE``,
``MUSE_COOKIES`` (the cookie string itself), ``MUSE_SDK_AUTH_METHOD``
(auto, native, desktop or cookies),
``MUSE_VM_ID``, ``MUSE_NODE_ID``,
``MUSE_SDK_PROXY`` (explicit proxy for muse.ai + the gateway
WebSocket, overriding HTTP_PROXY/ALL_PROXY), ``MUSE_SDK_CA_BUNDLE``
(PEM bundle for TLS behind a MITM proxy).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import time
from collections.abc import Mapping

from . import browsers
from .errors import AuthError
from .transport import (Gateway, fetch_access_token, fetch_hatch_token,
                        fetch_session_info, load_cookies)

CONFIG_DIR = os.path.expanduser("~/.config/muse-sdk")
LEGACY_CONFIG_DIR = os.path.expanduser("~/.config/muse-cli")
TOKEN_TTL = 15 * 60
PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def profile_paths(config_dir, name):
    if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
        raise AuthError("profile names must use 1-64 letters, numbers, dots, "
                        "underscores or hyphens")
    directory = os.path.join(config_dir, "profiles", name)
    return {
        "directory": directory,
        "cookies": os.path.join(directory, "cookies.txt"),
        "native": os.path.join(directory, "native.auth.bin"),
        "desktop": os.path.join(directory, "desktop.auth.bin"),
    }


def profile_kind(config_dir, name):
    paths = profile_paths(config_dir, name)
    has_cookies = os.path.isfile(paths["cookies"])
    has_native = os.path.isfile(paths["native"])
    has_desktop = os.path.isfile(paths["desktop"])
    kinds = [kind for kind, present in (("cookies", has_cookies),
                                        ("native", has_native),
                                        ("desktop", has_desktop))
             if present]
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
    def __init__(self, cookies_file=None, cookies=None, vm_id=None,
                 node_id=None, config_dir=None, proxy=None, ca_bundle=None,
                 gateway_credentials=None, auth_method=None, profile=None):
        # An authorized credential provider can issue a fresh gateway login
        # on every connection, without involving the browser cookie cache.
        self.gateway_credentials = gateway_credentials
        self.config_dir = config_dir or CONFIG_DIR
        self.profile = profile or os.environ.get("MUSE_SDK_PROFILE") or None
        self.profile_token_path = None
        profile_auth = None
        if self.profile:
            paths = profile_paths(self.config_dir, self.profile)
            profile_auth = profile_kind(self.config_dir, self.profile)
            if profile_auth is None:
                raise AuthError(f"auth profile {self.profile!r} was not found")
            if cookies is not None or cookies_file is not None:
                raise ValueError("pass either profile or cookie credentials, not both")
            if profile_auth == "cookies":
                cookies_file = paths["cookies"]
            elif profile_auth == "native":
                self.profile_token_path = paths["native"]
            else:
                self.profile_token_path = paths["desktop"]
            if gateway_credentials is not None:
                raise ValueError("pass either profile or gateway_credentials, not both")
        explicit_cookie_auth = any((
            cookies is not None, cookies_file is not None,
            os.environ.get("MUSE_COOKIES"),
            os.environ.get("MUSE_SDK_COOKIES_FILE"),
            os.environ.get("MUSE_COOKIES_FILE"),
        ))
        selected_method = auth_method or os.environ.get("MUSE_SDK_AUTH_METHOD")
        if profile_auth:
            if auth_method not in (None, "auto", profile_auth):
                raise AuthError(f"auth profile {self.profile!r} uses "
                                f"{profile_auth} authentication")
            self.auth_method = profile_auth
        else:
            native_path = os.path.join(self.config_dir, "native.auth.bin")
            self.auth_method = (selected_method
                                or ("cookies" if explicit_cookie_auth else
                                    "native" if os.path.isfile(native_path)
                                    else "auto"))
        if self.auth_method not in ("auto", "native", "desktop", "cookies"):
            raise ValueError("auth_method must be 'auto', 'native', 'desktop' or 'cookies'")
        self.native_token_path = (
            self.profile_token_path if profile_auth == "native" else
            os.path.join(self.config_dir, "native.auth.bin"))
        self.cookies = (None if self.profile else
                        cookies or os.environ.get("MUSE_COOKIES") or None)
        self.cookies_file = (
            cookies_file
            or (None if self.profile else
                os.environ.get("MUSE_SDK_COOKIES_FILE")
                or os.environ.get("MUSE_COOKIES_FILE"))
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
                f"no cookies at {self.cookies_file}. Run "
                "`muse-sdk auth login` for direct Muse sign-in, or "
                "`muse-sdk auth login --method chrome` for browser "
                "cookie sign-in.")
        cookies = load_cookies(self.cookies_file)
        if not cookies.strip():
            raise AuthError(f"cookies file {self.cookies_file} is empty; "
                            "run `muse-sdk auth export`")
        return cookies

    # -- gateway token cache (short-lived login, kept 0600) ------------------
    def _tokens_file(self):
        if self.profile:
            return os.path.join(self.config_dir, "profiles", self.profile,
                                "tokens.json")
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
            return Gateway(None, proxy=self.proxy, ca_bundle=self.ca_bundle,
                           native_auth=bool(credentials.get("native_auth")),
                           **{key: credentials[key] for key in keys})

        use_native = (self.auth_method == "native"
                      or (self.auth_method == "auto" and not self.cookies
                          and os.path.isfile(self.native_token_path)))
        if use_native:
            from .native_auth import native_gateway_credentials

            try:
                credentials = native_gateway_credentials(
                    vm_id=self.vm_id, proxy=self.proxy,
                    ca_bundle=self.ca_bundle,
                    token_path=self.native_token_path)
            except AuthError:
                if (self.auth_method != "auto"
                        or not os.path.exists(self.cookies_file)):
                    raise
            else:
                return Gateway(
                    None, vm_id=credentials["vm_id"],
                    access_token=credentials["access_token"],
                    hatch_token=credentials["hatch_token"], proxy=self.proxy,
                    ca_bundle=self.ca_bundle,
                    native_auth=bool(credentials.get("native_auth")))

        if self.auth_method == "native":
            raise AuthError(
                "no saved Muse native sign-in; run muse-sdk auth login")

        if self.auth_method == "desktop":
            from .desktop import desktop_gateway_credentials

            credentials = desktop_gateway_credentials(
                vm_id=self.vm_id, proxy=self.proxy,
                ca_bundle=self.ca_bundle,
                token_path=self.profile_token_path)
            return Gateway(
                None, vm_id=credentials["vm_id"],
                access_token=credentials["access_token"],
                hatch_token=credentials["hatch_token"], proxy=self.proxy,
                ca_bundle=self.ca_bundle,
                native_auth=bool(credentials.get("native_auth")))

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
    # Resolve the full path: on Windows the npm shim is agent-browser.cmd,
    # which CreateProcess cannot find from the bare name.
    agent_browser = shutil.which("agent-browser")
    if agent_browser is None:
        raise AuthError(
            "agent-browser is not installed. Install Node.js, then "
            "`npm i -g agent-browser`, enable remote debugging at "
            "chrome://inspect/#remote-debugging in the Chrome profile "
            "where you use muse.ai, open https://muse.ai/ logged in, "
            "and retry. Or log in with Firefox and use --browser firefox.")
    base = [agent_browser, "--headed", "--auto-connect"]

    def run(argv):
        r = subprocess.run(argv, capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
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


def _cdp_cookies(cdp_port=None, profile_dir=None):
    """Read muse.ai cookies from a running Chrome via DevTools protocol.

    Needs Chrome's remote debugging enabled (chrome://inspect/
    #remote-debugging); Chrome may show an approval prompt for the
    connection. No Node/agent-browser required.
    """
    import urllib.request
    from curl_cffi.requests import WebSocket

    if cdp_port:
        # Explicit classic --remote-debugging-port (dedicated profile):
        # use only that port. Never fall back to the main profile's
        # DevToolsActivePort (chrome://inspect), which prompts for
        # approval and reads the wrong profile's cookies.
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{cdp_port}/json/version",
                    timeout=10) as r:
                ws_url = json.load(r)["webSocketDebuggerUrl"]
        except Exception as e:
            raise AuthError(
                f"could not reach Chrome DevTools on port {cdp_port}: {e}")
        return _cdp_read_cookies(ws_url)
    candidates = []
    if profile_dir:
        candidates.append(os.path.join(profile_dir, "DevToolsActivePort"))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(
            local, "Google", "Chrome", "User Data", "DevToolsActivePort"))
    home = os.path.expanduser("~")
    candidates += [
        os.path.join(home, "Library", "Application Support", "Google",
                     "Chrome", "DevToolsActivePort"),
        os.path.join(home, ".config", "google-chrome", "DevToolsActivePort"),
    ]
    port_file = next((c for c in candidates if os.path.exists(c)), None)
    if port_file is None and cdp_port:
        # Classic --remote-debugging-port launch: HTTP discovery works
        # and no per-connection approval prompt appears.
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{cdp_port}/json/version",
                    timeout=10) as r:
                ws_url = json.load(r)["webSocketDebuggerUrl"]
        except Exception as e:
            raise AuthError(
                f"could not reach Chrome DevTools on port {cdp_port}: {e}")
        return _cdp_read_cookies(ws_url)
    if port_file is None:
        raise AuthError(
            "Chrome remote debugging is not enabled (no DevToolsActivePort). "
            "Enable it at chrome://inspect/#remote-debugging, open "
            "https://muse.ai/ logged in, and retry.")
    with open(port_file) as fh:
        lines = [ln.strip() for ln in fh if ln.strip()]
    port = lines[0]
    if len(lines) > 1 and lines[1].startswith("/"):
        # Remote debugging via chrome://inspect: HTTP discovery is off,
        # the browser websocket path is in DevToolsActivePort itself.
        ws_url = f"ws://127.0.0.1:{port}{lines[1]}"
    else:
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/version", timeout=10) as r:
                ws_url = json.load(r)["webSocketDebuggerUrl"]
        except Exception as e:
            raise AuthError(
                f"could not reach Chrome DevTools on port {port}: {e}")
    return _cdp_read_cookies(ws_url)


class _MiniWebSocket:
    """Minimal RFC 6455 client for the local Chrome DevTools socket.

    curl_cffi's WebSocket gets its connection closed by Chrome's CDP
    server (observed on Chrome 159: handshake succeeds, first recv is
    EOF), while a plain socket client works. CDP is localhost-only
    here, so a small stdlib implementation avoids a new dependency.
    """

    def __init__(self, url, timeout=15):
        import base64
        import os as _os
        import socket
        from urllib.parse import urlparse

        parsed = urlparse(url)
        self.sock = socket.create_connection(
            (parsed.hostname, parsed.port or 80), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = b""
        key = base64.b64encode(_os.urandom(16)).decode()
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self.sock.sendall((
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
            "\r\n").encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise AuthError("Chrome DevTools closed during handshake "
                                "(approve the remote-debugging prompt?)")
            response += chunk
        head, _, rest = response.partition(b"\r\n\r\n")
        if b" 101" not in head.split(b"\r\n", 1)[0]:
            raise AuthError(
                "Chrome DevTools refused the websocket upgrade: "
                + head.split(b"\r\n", 1)[0].decode("utf-8", "replace"))
        self._buf = rest

    def _read_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise AuthError("Chrome DevTools connection closed (EOF); "
                                "approve the remote-debugging prompt in "
                                "Chrome and retry")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_text(self, text):
        import os as _os
        import struct

        payload = text.encode()
        mask = _os.urandom(4)
        header = bytearray([0x81])
        if len(payload) < 126:
            header.append(0x80 | len(payload))
        elif len(payload) < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", len(payload))
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", len(payload))
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def recv_text(self, timeout=15):
        import struct

        self.sock.settimeout(timeout)
        fragments = []
        while True:
            b0, b1 = self._read_exact(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            if b1 & 0x80:
                mask = self._read_exact(4)
                payload = bytes(
                    b ^ mask[i % 4]
                    for i, b in enumerate(self._read_exact(length)))
            else:
                payload = self._read_exact(length)
            if opcode == 0x8:
                raise AuthError("Chrome DevTools closed the connection; "
                                "approve the remote-debugging prompt in "
                                "Chrome and retry")
            if opcode == 0x9:  # ping -> pong
                self.sock.sendall(bytes([0x8A, 0x80]) + b"\x00\x00\x00\x00")
                continue
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", "replace")

    def close(self):
        # Send a proper close frame: Chrome's CDP server appears to
        # hold a client slot for sockets that vanish without one,
        # ignoring later handshakes until they time out.
        try:
            import os as _os
            mask = _os.urandom(4)
            self.sock.sendall(bytes([0x88, 0x80]) + mask)
            self.sock.settimeout(2)
            try:
                self.sock.recv(4096)
            except Exception:
                pass
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def _cdp_read_cookies(ws_url):
    # Chrome's CDP socket intermittently ignores a handshake (observed
    # on Chrome 159); a fresh connection usually answers.
    last = None
    for attempt in range(2):
        try:
            return _cdp_read_cookies_once(ws_url)
        except AuthError as e:
            last = e
            if "Storage.getCookies failed" in str(e):
                raise
            time.sleep(2)
    raise last


def _cdp_read_cookies_once(ws_url):
    # websockets (sync client) is reliable against Chrome's CDP socket;
    # curl_cffi gets EOF and a hand-rolled client intermittently gets
    # its handshake ignored (both observed on Chrome 159).
    try:
        from websockets.sync.client import connect as ws_connect
        ws = ws_connect(ws_url, open_timeout=10, max_size=None)
        send = ws.send
        recv = lambda timeout: ws.recv(timeout=timeout)  # noqa: E731
    except ImportError:
        ws = _MiniWebSocket(ws_url, timeout=8)
        send = ws.send_text
        recv = ws.recv_text
    except Exception as e:
        raise AuthError(f"Chrome DevTools connection failed: {e}")
    try:
        send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
        deadline = time.time() + 30
        while time.time() < deadline:
            doc = json.loads(recv(timeout=max(1, deadline - time.time())))
            if doc.get("id") != 1:
                continue
            if "error" in doc:
                raise AuthError(f"Storage.getCookies failed: {doc['error']}")
            raw = doc.get("result", {}).get("cookies", [])
            break
        else:
            raise AuthError("timed out waiting for Chrome cookies "
                            "(approval prompt not answered?)")
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"Chrome DevTools connection failed: {e} "
                        "(approve the remote-debugging prompt in Chrome "
                        "and retry)")
    finally:
        ws.close()
    jar = [c for c in raw if isinstance(c, dict)
           and "muse.ai" in (c.get("domain") or "")]
    return jar, "Chrome (CDP)"


def export_cookies(browser="auto", dest=None, cdp_port=None,
                   profile_dir=None):
    """Save the browser's muse.ai login to the SDK cookies file (0600).

    Returns ``(path, count, source)``. Never overwrites a working login
    with a jar that lacks a valid ``hatch_sess``.
    """
    dest = dest or os.path.join(CONFIG_DIR, "cookies.txt")
    if browser == "agent-browser":
        jar, source = _agent_browser_cookies()
    elif browser == "cdp":
        jar, source = _cdp_cookies(cdp_port=cdp_port, profile_dir=profile_dir)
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
    return _save_jar(jar, source, dest)


def _valid_hatch_sess(jar):
    now = time.time()
    return any(c.get("name") == "hatch_sess" and c.get("value")
               and (float(c.get("expires") or 0) <= 0
                    or float(c["expires"]) > now)
               for c in jar)


def _save_jar(jar, source, dest):
    """Write a cookie jar to dest (0600); refuse jars without a login."""
    if not _valid_hatch_sess(jar):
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

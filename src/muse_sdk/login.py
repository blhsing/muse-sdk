"""Login entry points for direct Muse auth and browser cookies.

The default CLI method performs the native email/phone code flow directly.
Chrome and Firefox remain available for cookie authentication, and
``auth export`` remains the low-level cookie export primitive.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import urllib.request

from . import browsers
from .auth import (CONFIG_DIR, _agent_browser_cookies, _cdp_cookies,
                   _save_jar, _valid_hatch_sess)
from .errors import AuthError

DEFAULT_CDP_PORT = 9223
# ?aymh_complete=1 skips Meta's AYMH account-discovery redirect
# cycle (facebook.com -> instagram.com -> auth.meta.com), which
# dead-ends on networks that block facebook.com. The email/phone
# login box itself needs no facebook.com. Verified 2026-12-18.
LOGIN_URL = "https://muse.ai/?aymh_complete=1"


def default_profile_dir():
    return os.path.join(CONFIG_DIR, "chrome-profile")


def fresh_profile_dir():
    """A brand-new dedicated profile, so each login can be a
    different Muse account instead of silently reusing the
    account already logged in in the previous profile."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = os.path.join(CONFIG_DIR, f"chrome-profile-{stamp}")
    candidate, n = base, 2
    while os.path.exists(candidate):
        candidate = f"{base}-{n}"; n += 1
    return candidate


def find_chrome():
    """Locate a Chrome/Chromium executable, or None."""
    env = os.environ.get("MUSE_SDK_CHROME")
    if env and os.path.exists(env):
        return env
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    candidates = []
    if sys.platform == "win32":
        for root in (os.environ.get("ProgramFiles"),
                     os.environ.get("ProgramFiles(x86)"),
                     os.environ.get("LOCALAPPDATA")):
            if root:
                candidates.append(os.path.join(
                    root, "Google", "Chrome", "Application", "chrome.exe"))
    elif sys.platform == "darwin":
        candidates.append(
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        candidates.append(
            "/Applications/Chromium.app/Contents/MacOS/Chromium")
    return next((c for c in candidates if os.path.exists(c)), None)


def _cdp_up(port):
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def _chrome_uses_profile(port, profile_dir):
    """Best-effort: does the Chrome on this CDP port use profile_dir?"""
    try:
        if sys.platform == "win32":
            needle = profile_dir.replace("'", "''")
            ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                  f"Where-Object {{ $_.CommandLine -like '*{needle}*' }} | "
                  "Select-Object -First 1 -ExpandProperty ProcessId")
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=30)
            return bool(out.stdout.strip())
        out = subprocess.run(["pgrep", "-f", profile_dir],
                             capture_output=True, text=True, timeout=10)
        return bool(out.stdout.strip())
    except Exception:
        return True


def _kill_dedicated_chrome(profile_dir):
    """Kill only Chrome processes using our dedicated profile dir.

    Chrome 159's CDP server can wedge (handshakes ignored) after a
    client disconnects abnormally; the only recovery is restarting
    that Chrome. Matching on --user-data-dir keeps the user's normal
    Chrome untouched. Returns True if anything was killed.
    """
    killed = False
    try:
        if sys.platform == "win32":
            needle = profile_dir.replace("'", "''")
            ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
                  f"Where-Object {{ $_.CommandLine -like '*{needle}*' }} | "
                  "ForEach-Object { Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }")
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True, text=True, timeout=30)
            killed = bool(out.stdout.strip())
        else:
            out = subprocess.run(["pgrep", "-f", profile_dir],
                                 capture_output=True, text=True, timeout=10)
            for pid in out.stdout.split():
                try:
                    os.kill(int(pid), 9)
                    killed = True
                except Exception:
                    pass
    except Exception:
        pass
    if killed:
        time.sleep(2)
    return killed


def launch_dedicated_chrome(profile_dir, port, chrome=None, log=print,
                            proxy=None):
    """Start (or reuse) the dedicated-profile Chrome; return when CDP is up."""
    if _cdp_up(port):
        # A previous dedicated Chrome holds the port. If it is not
        # this profile, close it (its session stays in its profile
        # on disk) so the fresh profile can launch in a new window.
        if not _chrome_uses_profile(port, profile_dir):
            log("Closing the previous dedicated Chrome window "
                "(its login stays in its profile)...")
            _kill_dedicated_chrome(CONFIG_DIR)
        try:
            _cdp_cookies(cdp_port=port)
            log(f"Reusing the dedicated Chrome already running on port {port}.")
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/json/new?{LOGIN_URL}",
                    method="PUT")
                urllib.request.urlopen(req, timeout=5).read()
            except Exception:
                pass
            return None
        except Exception as e:
            if _cdp_up(port):
                log(f"Dedicated Chrome on port {port} is not answering "
                    f"DevTools ({e}); restarting it...")
                if not _kill_dedicated_chrome(CONFIG_DIR):
                    raise AuthError(
                        f"a Chrome is already on port {port} but its "
                        f"DevTools socket refuses clients ({e}), and it "
                        "does not look like the muse-sdk dedicated "
                        "profile. Close it or retry with --cdp-port "
                        "<free port>.")
    chrome = chrome or find_chrome()
    if not chrome:
        raise AuthError(
            "Chrome was not found. Install Google Chrome, set "
            "MUSE_SDK_CHROME to its path, or log in with Firefox and run "
            "`muse-sdk auth login --method firefox`.")
    os.makedirs(profile_dir, exist_ok=True)
    # Corporate networks: muse.ai/hatch may only be reachable through
    # a forward proxy (and facebook.com may be blocked outright, so
    # log in with email/phone, not the Facebook button). Default to
    # the same proxy the SDK itself uses.
    proxy = proxy or os.environ.get("MUSE_SDK_PROXY")
    log("Opening a dedicated Chrome window for muse.ai login...")
    log(f"  profile: {profile_dir}")
    if proxy:
        log(f"  proxy: {proxy}")
    log("Tip: log in with your Meta account email/phone + code; "
        "the Facebook button needs facebook.com, which some "
        "corporate networks block.")
    args = [chrome, f"--remote-debugging-port={port}",
            # Chrome 111+ rejects DevTools websocket clients whose
            # Origin is not allow-listed; without this the socket
            # closes (EOF).
            "--remote-allow-origins=*",
            f"--user-data-dir={profile_dir}", "--no-first-run", "--new-window"]
    if proxy:
        args.append(f"--proxy-server={proxy}")
    args.append(LOGIN_URL)
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    deadline = time.time() + 30
    while time.time() < deadline:
        if _cdp_up(port):
            return proc
        if proc.poll() is not None:
            raise AuthError(
                f"Chrome exited early (code {proc.returncode}). Is port "
                f"{port} taken? Retry with --cdp-port <free port>.")
        time.sleep(0.5)
    raise AuthError(f"Chrome did not open its debugging port {port} "
                    "within 30s; retry with --cdp-port <free port>.")


def _wait_for_login(port, timeout, log=print):
    """Poll the dedicated Chrome until a valid hatch_sess appears.

    One persistent DevTools connection is reused for polling: Chrome
    159's CDP server starts ignoring handshakes after many short-lived
    connections (observed live), so reconnect-per-poll wedges it.
    """
    import json as _json
    import urllib.request as _urlreq

    deadline = time.time() + timeout
    announced = False
    ws = None
    msg_id = 0
    while True:
        jar = []
        try:
            if ws is None:
                with _urlreq.urlopen(
                        f"http://127.0.0.1:{port}/json/version",
                        timeout=10) as r:
                    ws_url = _json.load(r)["webSocketDebuggerUrl"]
                from websockets.sync.client import connect as ws_connect
                ws = ws_connect(ws_url, open_timeout=10, max_size=None)
            msg_id += 1
            ws.send(_json.dumps(
                {"id": msg_id, "method": "Storage.getCookies"}))
            while True:
                doc = _json.loads(ws.recv(timeout=10))
                if doc.get("id") == msg_id:
                    jar = [c for c in
                           doc.get("result", {}).get("cookies", [])
                           if "muse.ai" in (c.get("domain") or "")]
                    break
        except Exception:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
                ws = None
            jar = []
        if _valid_hatch_sess(jar):
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            return jar
        if time.time() >= deadline:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
            raise AuthError(
                f"no muse.ai login appeared within {int(timeout)}s. "
                "Log in in the dedicated Chrome window, then run "
                "`muse-sdk auth login` again (it will reuse the window).")
        if not announced:
            log("Waiting for you to log in at muse.ai in that window...")
            announced = True
        time.sleep(3)


def login(method="native", timeout=300, cdp_port=DEFAULT_CDP_PORT,
          profile_dir=None, dest=None, verify=None, log=print,
          proxy=None, reuse=False, config_dir=CONFIG_DIR,
          contact_point=None, code_prompt=None, choose=None):
    """Run the guided login; return (path, count, source, status|None).

    ``verify`` is an optional zero-arg callable returning a status dict.
    Native sign-ins save SDK-owned account credentials; browser logins save
    cookies. The legacy Desktop route does not create an SDK credential file.
    """
    if method == "native":
        from .native_auth import (NativeAuthAPI, default_native_path,
                                  load_native_credentials,
                                  save_native_credentials)

        destination = dest or default_native_path(config_dir)
        if contact_point is None:
            try:
                contact_point = input(
                    "Muse account email or phone (include country code): ")
            except EOFError:
                raise AuthError("Muse sign-in needs a terminal email or phone") from None
        saved = {}
        if os.path.isfile(destination):
            try:
                saved = load_native_credentials(destination)
            except AuthError:
                saved = {}
        credentials = NativeAuthAPI(
            config_dir, proxy=proxy, datr=saved.get("datr")).authenticate(
                contact_point,
                code_prompt=code_prompt,
                choose=choose,
                id_for_aymh=saved.get("id_for_aymh") or saved.get("datr"))
        destination = save_native_credentials(destination, credentials)
        log(f"Saved Muse SDK native sign-in to {destination}.")
        status = _verify(verify, log) if verify is not None else None
        return destination, 0, "Muse SDK native sign-in", status

    if method == "desktop":
        from .desktop import desktop_gateway_credentials

        log("Using Muse Desktop's native sign-in.")
        desktop_gateway_credentials(
            vm_id=os.environ.get("MUSE_VM_ID"), proxy=proxy,
            ca_bundle=os.environ.get("MUSE_SDK_CA_BUNDLE"))
        status = None
        if verify is not None:
            log("Verifying the Muse Desktop sign-in...")
            status = verify()
            log("Muse Desktop sign-in verified.")
        return None, 0, "Muse Desktop native sign-in", status

    dest = dest or os.path.join(CONFIG_DIR, "cookies.txt")
    # Default: a fresh profile + new window every login, so a
    # second Muse account can be registered; the previous
    # profile (and its session) stays on disk untouched.
    # --reuse / explicit --profile-dir keeps the old behaviour.
    if profile_dir is None:
        if reuse:
            marker = os.path.join(CONFIG_DIR, "last-profile.txt")
            try:
                with open(marker) as fh:
                    profile_dir = fh.read().strip() or default_profile_dir()
            except Exception:
                profile_dir = default_profile_dir()
        else:
            profile_dir = fresh_profile_dir()
            try:
                os.makedirs(CONFIG_DIR, exist_ok=True)
                with open(os.path.join(CONFIG_DIR, "last-profile.txt"),
                          "w") as fh:
                    fh.write(profile_dir)
            except Exception:
                pass

    if method == "auto" and reuse:
        # A Firefox login needs no window and no prompts; prefer it
        # when reusing an existing login.
        try:
            jar, source = browsers.read_cookies("firefox")
            if _valid_hatch_sess(jar):
                log("Found an existing muse.ai login in Firefox.")
                path, count, source = _save_jar(jar, source, dest)
                return path, count, source, _verify(verify, log)
        except Exception:
            pass
        method = "chrome"
    elif method == "auto":
        method = "chrome"

    if method == "firefox":
        jar, source = browsers.read_cookies("firefox")
        path, count, source = _save_jar(jar, source, dest)
    elif method == "agent-browser":
        jar, source = _agent_browser_cookies()
        path, count, source = _save_jar(jar, source, dest)
    elif method == "chrome":
        launch_dedicated_chrome(profile_dir, cdp_port, log=log,
                                proxy=proxy)
        jar = _wait_for_login(cdp_port, timeout, log=log)
        path, count, source = _save_jar(
            jar, "dedicated Chrome profile", dest)
    else:
        raise AuthError(f"unknown login method {method!r} "
                        "(native | auto | chrome | firefox | agent-browser | desktop)")

    log(f"Saved {count} muse.ai cookies to {path}.")
    return path, count, source, _verify(verify, log)


def _verify(verify, log):
    if verify is None:
        return None
    log("Verifying the login against muse.ai...")
    status = verify()
    log("Login verified. You can close the dedicated Chrome window; "
        "the SDK no longer needs it.")
    return status


def logout(remove_profile=False, profile_dir=None, log=print):
    """Delete saved cookies/tokens (and optionally the Chrome profile)."""
    removed = []
    for name in ("cookies.txt", "cookies.txt.bak", "tokens.json",
                 "native.auth.bin"):
        path = os.path.join(CONFIG_DIR, name)
        if os.path.exists(path):
            os.remove(path)
            removed.append(path)
    if remove_profile:
        profile_dir = profile_dir or default_profile_dir()
        if os.path.isdir(profile_dir):
            shutil.rmtree(profile_dir, ignore_errors=True)
            removed.append(profile_dir)
    if removed:
        for path in removed:
            log(f"removed {path}")
    else:
        log("Nothing to remove; no saved login found.")
    return removed

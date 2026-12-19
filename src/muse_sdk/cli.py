"""Command line: guided auth login, status, the JSONL server, one run.

This is deliberately not a chat frontend. ``run`` exists to demonstrate
and smoke-test steering: while the turn runs, each line typed on stdin is
sent as a mid-turn steer; Ctrl-C interrupts the agent.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading

from . import __version__
from .auth import (CONFIG_DIR, MuseConfig, export_cookies, list_profiles,
                  profile_kind, profile_paths, remove_profile,
                  save_desktop_profile)
from .login import login as guided_login, logout as do_logout
from .client import MuseClient
from .errors import AuthError, MuseError
from .events import MessageDelta, TurnCompleted, TurnFailed, TurnInterrupted
from .server import serve


def _cmd_auth_export(args):
    path, count, source = export_cookies(browser=args.browser,
                                         cdp_port=args.cdp_port,
                                         profile_dir=args.profile_dir)
    print(f"saved {count} muse.ai cookies to {path} (from {source})")
    return 0


def _verify_status(profile=None):
    with MuseClient(profile=profile) as muse:
        return muse.status()


def _cmd_auth_login(args):
    destination = None
    if args.profile:
        paths = profile_paths(CONFIG_DIR, args.profile)
        expected = ("desktop" if args.method == "desktop" else
                    "native" if args.method == "native" else "cookies")
        existing = profile_kind(CONFIG_DIR, args.profile)
        if existing and existing != expected:
            raise AuthError(f"profile {args.profile!r} already uses "
                            f"{existing} authentication")
        if expected == "desktop":
            save_desktop_profile(args.profile, CONFIG_DIR)
        elif expected == "native":
            destination = paths["native"]
        else:
            destination = paths["cookies"]
    path, count, source, status = guided_login(
        method=args.method, timeout=args.timeout, cdp_port=args.cdp_port,
        profile_dir=args.profile_dir, dest=destination, proxy=args.proxy,
        reuse=args.reuse,
        config_dir=CONFIG_DIR,
        verify=None if args.no_verify else lambda: _verify_status(args.profile))
    if source == "Muse Desktop native sign-in":
        if status:
            print(json.dumps(status, indent=2, ensure_ascii=False, default=str))
        print("Using Muse Desktop sign-in. No cookie file was created.")
        return 0
    if source == "Muse SDK native sign-in":
        if status:
            print(json.dumps(status, indent=2, ensure_ascii=False, default=str))
        print("Using Muse SDK native sign-in. No browser or Muse Desktop session is required.")
        return 0
    if status:
        print(json.dumps(status, indent=2, ensure_ascii=False, default=str))
    print("Next: `muse-sdk status`, or in Python: "
          "from muse_sdk import MuseClient")
    return 0


def _cmd_auth_status(args):
    import os
    import time
    cfg = MuseConfig(profile=args.profile)
    native_available = (cfg.auth_method == "native"
                        or (cfg.auth_method == "auto"
                            and not cfg.cookies
                            and os.path.isfile(cfg.native_token_path)))
    if native_available:
        source = (f"profile {cfg.profile!r} (Muse SDK native)"
                  if cfg.profile else "Muse SDK native sign-in")
        print(f"login source: {source}")
        if not os.path.isfile(cfg.native_token_path):
            print("native credential profile not found; run muse-sdk auth login")
            return 1
        if not args.no_verify:
            print(json.dumps(_verify_status(args.profile), indent=2,
                             ensure_ascii=False, default=str))
        else:
            print("native credential profile: available")
        return 0
    if cfg.auth_method == "desktop":
        from .desktop import desktop_auth_available

        desktop_record = (os.path.isfile(cfg.profile_token_path)
                          if cfg.profile_token_path else desktop_auth_available())
        if cfg.auth_method == "desktop" and not desktop_record:
            print("Muse Desktop native token record not found")
            return 1
        source = (f"profile {cfg.profile!r} (Muse Desktop)" if cfg.profile
                  else "Muse Desktop native sign-in")
        print(f"login source: {source}")
        if not args.no_verify:
            print(json.dumps(_verify_status(args.profile), indent=2,
                             ensure_ascii=False, default=str))
        else:
            print("native token record: available")
        return 0
    print(f"cookies file: {cfg.cookies_file}")
    if not os.path.exists(cfg.cookies_file):
        print("not logged in; run `muse-sdk auth login`")
        return 1
    expiry = None
    with open(cfg.cookies_file) as fh:
        for line in fh:
            cols = line.rstrip("\n").split("\t")
            if len(cols) >= 7 and cols[5] == "hatch_sess":
                expiry = int(cols[4] or 0)
    if expiry:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(expiry))
        state = "expired" if expiry < time.time() else "valid"
        print(f"hatch_sess: {state} until {when}")
    else:
        print("hatch_sess: session cookie (no expiry recorded)")
    if not args.no_verify:
        print(json.dumps(_verify_status(args.profile), indent=2,
                         ensure_ascii=False, default=str))
    return 0


def _cmd_auth_logout(args):
    if args.name:
        print(f"removed auth profile {remove_profile(args.name)}")
        return 0
    if args.profile and not args.yes:
        answer = input("Also delete the dedicated Chrome profile "
                       "(you will need to log in again)? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            args.profile = False
    do_logout(remove_profile=args.profile)
    return 0


def _cmd_status(_args):
    with MuseClient(profile=_args.profile) as muse:
        print(json.dumps(muse.status(), indent=2, ensure_ascii=False, default=str))
    return 0


def _cmd_quota(_args):
    with MuseClient(profile=_args.profile) as muse:
        print(json.dumps(muse.quota_usage(), indent=2,
                         ensure_ascii=False, default=str))
    return 0


def _cmd_auth_profiles(_args):
    profiles = list_profiles()
    if not profiles:
        print("no named auth profiles")
    else:
        for name, kind in profiles:
            print(f"{name}\t{kind}")
    return 0


def _cmd_serve(_args):
    serve(client=MuseClient(profile=_args.profile) if _args.profile else None)
    return 0


def _cmd_run(args):
    with MuseClient(profile=args.profile) as muse:
        thread = (muse.resume_thread(args.thread) if args.thread
                  else muse.start_thread(title=args.title) if args.new
                  else muse.main_thread())
        turn = thread.turn(args.prompt, timeout=args.timeout,
                           quiet_seconds=args.quiet)
        print(f"[thread {thread.id or 'main'}] type a line + Enter to steer, "
              "Ctrl-C to interrupt", file=sys.stderr)

        def steer_loop():
            for line in sys.stdin:
                text = line.strip()
                if not text or turn.done:
                    continue
                try:
                    turn.steer(text)
                    print(f"[steer sent] {text}", file=sys.stderr)
                except MuseError as e:
                    print(f"[steer failed] {e}", file=sys.stderr)
                    return
        threading.Thread(target=steer_loop, daemon=True).start()
        try:
            for ev in turn.stream():
                if isinstance(ev, MessageDelta):
                    sys.stdout.write(ev.delta)
                    sys.stdout.flush()
                elif isinstance(ev, (TurnCompleted, TurnInterrupted, TurnFailed)):
                    print(f"\n[{ev.type}]", file=sys.stderr)
        except KeyboardInterrupt:
            turn.interrupt()
            print("\n[interrupt sent]", file=sys.stderr)
            turn.wait()
        result = turn.result
        if args.json:
            print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
        return 0 if result.status in ("completed", "interrupted") else 1


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="muse-sdk",
        description="Programmatic SDK for your personal muse.ai agent: "
                    "threads, turns, mid-turn steering, approvals.")
    parser.add_argument("--version", action="version",
                        version=f"muse-sdk {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("auth", help="login management")
    auth_sub = p.add_subparsers(dest="auth_command", required=True)
    pe = auth_sub.add_parser("export", help="save the browser muse.ai login")
    pe.add_argument("--browser", default="auto",
                    help="auto | firefox | chrome | brave | arc | edge | "
                         "chromium | agent-browser | cdp")
    pe.add_argument("--cdp-port", type=int, default=None,
                    help="Chrome --remote-debugging-port (with --browser cdp)")
    pe.add_argument("--profile-dir", default=None,
                    help="dedicated Chrome --user-data-dir (with --browser cdp)")
    pe.set_defaults(fn=_cmd_auth_export)

    pl = auth_sub.add_parser(
        "login", help="sign in directly with a Muse email or phone code")
    pl.add_argument("--method", default="native",
                    choices=["auto", "chrome", "firefox", "agent-browser",
                             "desktop", "native"],
                    help="native signs in directly and prompts for verification "
                         "codes in the terminal (default); auto opens "
                         "dedicated Chrome, or prefers Firefox with --reuse; "
                         "desktop verifies and reuses Muse Desktop's "
                         "native sign-in (legacy, Windows only)")
    pl.add_argument("--timeout", type=float, default=300,
                    help="seconds to wait for login (default: 300)")
    pl.add_argument("--cdp-port", type=int, default=9223,
                    help="dedicated Chrome debugging port (default: 9223)")
    pl.add_argument("--profile-dir", default=None,
                    help="dedicated Chrome profile directory")
    pl.add_argument("--profile", default=None,
                    help="save this sign-in as a named SDK auth profile")
    pl.add_argument("--proxy", default=None,
                    help="proxy for Muse auth requests and the Chrome window "
                         "(default: $MUSE_SDK_PROXY); for corporate "
                         "networks where muse.ai needs a forward proxy")
    pl.add_argument("--reuse", action="store_true",
                    help="reuse the existing dedicated Chrome profile / "
                         "Firefox login instead of opening a fresh "
                         "profile window for a (possibly different) "
                         "Muse account")
    pl.add_argument("--no-verify", action="store_true",
                    help="skip the live verification call")
    pl.set_defaults(fn=_cmd_auth_login)

    ps = auth_sub.add_parser("status", help="saved login + live check")
    ps.add_argument("--no-verify", action="store_true")
    ps.add_argument("--profile", default=None,
                    help="check a named SDK auth profile")
    ps.set_defaults(fn=_cmd_auth_status)

    pp = auth_sub.add_parser("profiles", help="list named auth profiles")
    pp.set_defaults(fn=_cmd_auth_profiles)

    po = auth_sub.add_parser("logout", help="delete saved cookies/tokens")
    po.add_argument("--profile", action="store_true",
                    help="also delete the dedicated Chrome profile")
    po.add_argument("--name", default=None,
                    help="delete this named SDK auth profile")
    po.add_argument("--yes", action="store_true", help="do not ask")
    po.set_defaults(fn=_cmd_auth_logout)

    p = sub.add_parser("status", help="VM id, session count, identity (JSON)")
    p.add_argument("--profile", default=None,
                   help="use a named SDK auth profile")
    p.set_defaults(fn=_cmd_status)

    p = sub.add_parser("quota", help="show account quota usage (JSON)")
    p.add_argument("--profile", default=None,
                   help="use a named SDK auth profile")
    p.set_defaults(fn=_cmd_quota)

    p = sub.add_parser("serve", help="JSONL app-server on stdin/stdout")
    p.add_argument("--profile", default=None,
                   help="use a named SDK auth profile")
    p.set_defaults(fn=_cmd_serve)

    p = sub.add_parser("run", help="run one turn; stdin lines steer it")
    p.add_argument("prompt")
    p.add_argument("--thread", help="side chat session id (default: main chat)")
    p.add_argument("--new", action="store_true", help="start a new side chat")
    p.add_argument("--title", help="title for --new")
    p.add_argument("--timeout", type=float, default=1800)
    p.add_argument("--quiet", type=float, default=2.5)
    p.add_argument("--json", action="store_true", help="print TurnResult JSON")
    p.add_argument("--profile", default=None,
                   help="use a named SDK auth profile")
    p.set_defaults(fn=_cmd_run)

    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except AuthError as e:
        print(f"auth error: {e}", file=sys.stderr)
        return 2
    except MuseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    except TimeoutError as e:
        print(f"timeout: {e}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())

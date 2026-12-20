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
import os
from .auth import (CONFIG_DIR, MuseConfig, list_profiles,
                  profile_kind, profile_paths, remove_profile,
                  save_desktop_profile)
from .login import login as guided_login, logout as do_logout
from .client import MuseClient
from .errors import AuthError, MuseError
from .events import MessageDelta, TurnCompleted, TurnFailed, TurnInterrupted
from .server import serve


def _verify_status(profile=None):
    with MuseClient(profile=profile) as muse:
        return muse.status()


def _cmd_auth_login(args):
    args.profile = args.profile or os.getenv("MUSE_SDK_PROFILE")
    destination = None
    if args.profile:
        paths = profile_paths(CONFIG_DIR, args.profile)
        expected = args.method
        existing = profile_kind(CONFIG_DIR, args.profile)
        if existing and existing != expected:
            raise AuthError(f"profile {args.profile!r} already uses "
                            f"{existing} authentication")
        if expected == "desktop":
            save_desktop_profile(args.profile, CONFIG_DIR)
        elif expected == "native":
            destination = paths["native"]

    def verify():
        with MuseClient(profile=args.profile, auth_method=args.method,
                        proxy=args.proxy) as client:
            return client.status()

    _, _, _, status = guided_login(
        method=args.method, dest=destination, proxy=args.proxy,
        config_dir=CONFIG_DIR, verify=None if args.no_verify else verify)
    if status:
        print(json.dumps(status, indent=2, ensure_ascii=False, default=str))
    return 0


def _cmd_auth_status(args):
    cfg = MuseConfig(profile=args.profile)
    if cfg.auth_method == "native":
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


def _cmd_auth_logout(args):
    args.name = args.name or os.getenv("MUSE_SDK_PROFILE")
    if args.name:
        print(f"removed auth profile {remove_profile(args.name)}")
        return 0
    do_logout()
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
    pl = auth_sub.add_parser(
        "login", help="sign in directly with a Muse email or phone code")
    pl.add_argument("--method", default="native",
                    choices=["native", "desktop"],
                    help="direct verification code (default) or Windows Desktop")
    pl.add_argument("--profile", default=None,
                    help="save this sign-in as a named SDK auth profile")
    pl.add_argument("--proxy", default=None,
                    help="forward proxy for sign-in and verification")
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

    po = auth_sub.add_parser("logout", help="remove a saved SDK sign-in")
    po.add_argument("--name", default=None,
                    help="delete this named SDK auth profile")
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

"""Minimal command line: auth, status, the JSONL server, one steerable run.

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
from .auth import export_cookies
from .client import MuseClient
from .errors import AuthError, MuseError
from .events import MessageDelta, TurnCompleted, TurnFailed, TurnInterrupted
from .server import serve


def _cmd_auth_export(args):
    path, count, source = export_cookies(browser=args.browser)
    print(f"saved {count} muse.ai cookies to {path} (from {source})")
    return 0


def _cmd_status(_args):
    with MuseClient() as muse:
        print(json.dumps(muse.status(), indent=2, ensure_ascii=False, default=str))
    return 0


def _cmd_serve(_args):
    serve()
    return 0


def _cmd_run(args):
    with MuseClient() as muse:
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
                         "chromium | agent-browser")
    pe.set_defaults(fn=_cmd_auth_export)

    p = sub.add_parser("status", help="VM id, session count, identity (JSON)")
    p.set_defaults(fn=_cmd_status)

    p = sub.add_parser("serve", help="JSONL app-server on stdin/stdout")
    p.set_defaults(fn=_cmd_serve)

    p = sub.add_parser("run", help="run one turn; stdin lines steer it")
    p.add_argument("prompt")
    p.add_argument("--thread", help="side chat session id (default: main chat)")
    p.add_argument("--new", action="store_true", help="start a new side chat")
    p.add_argument("--title", help="title for --new")
    p.add_argument("--timeout", type=float, default=1800)
    p.add_argument("--quiet", type=float, default=2.5)
    p.add_argument("--json", action="store_true", help="print TurnResult JSON")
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

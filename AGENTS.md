# AGENTS.md

Programmatic SDK for a personal muse.ai agent: threads, turns,
streaming events, mid-turn steering, interrupts, approvals. No frontend.
Read `docs/DESIGN.md` before changing turn/steer semantics, and `NOTICE`
for what is adapted from muse-cli (MIT).

## Layout

- `src/muse_sdk/transport.py` — multiplexed gateway: one reader thread
  dispatching frames by stream id; unary + subscriptions + concurrent
  sends on one Noise WebSocket. Never add a second socket consumer.
- `src/muse_sdk/client.py` — `MuseClient` / `Thread` / `TurnHandle`
  (sync) and the asyncio facade. Steering, completion and approval logic
  live here.
- `src/muse_sdk/events.py` — typed events; `type` strings are protocol
  (shared with the JSONL server), do not rename casually.
- `src/muse_sdk/auth.py` — Muse Desktop native credentials on Windows,
  cookie discovery, token cache and cookie export. Cookie auth falls back
  to muse-cli's cookies file.
- `src/muse_sdk/login.py` — guided `auth login` (dedicated Chrome
  profile with `--remote-allow-origins=*`, or Firefox). This is the
  supported login route the installer uses.
- `src/muse_sdk/desktop.py` — Windows Muse Desktop native token reader,
  plus the legacy WebView2 cookie experiment. Keep the token store
  read-only and use Windows `NCryptUnprotectSecret` for its user scope.
- `src/muse_sdk/server.py` — JSONL app-server (`muse-sdk serve`).
- `src/muse_sdk/cli.py` — auth/status/serve/run only; not a chat UI.
- `src/muse_sdk/browsers.py`, `routes.json`, `desc0.bin`, `desc1.bin` —
  adapted/generated protocol data. Do not hand-edit the data files.
- `tests/` — unittest, scripted fake gateway, no network. Keep it that
  way; never run live sends in tests.

## Rules

- Whenever you make repository changes, commit and push them to the
  configured remote branch after completing the applicable checks.
- Baseline seq is read before every prompt/steer; if it fails, send
  nothing. An old reply counted as the new answer is the worst failure.
- Sends are never auto-retried (lost ack ambiguity). Idempotent reads
  may reconnect-and-retry once. Refused-ack capability fallback is the
  only send retry.
- History is the source of truth for completion; live deltas are an
  accelerator with a per-turn source lock. Proactive pushes never
  satisfy a turn.
- Cookies/tokens are a login: 0600 files, never print, log or commit
  them. `.gitignore` covers the filenames; keep it that way.
- Add a fake-gateway test for every behavior change, especially steer
  timing (pre-steer reply landing before/after the steered reply).

## Checks

- `uv run python -m unittest discover -s tests -v`
- `uv run muse-sdk --help` and `uv run muse-sdk run --help`
- Live checks need a real login (`muse-sdk auth export`); see the
  "Not yet verified live" list in `docs/DESIGN.md` and update it with
  what you observe.

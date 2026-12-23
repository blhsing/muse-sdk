"""Native Muse reasoning configuration and process-wide VM coordination."""
from __future__ import annotations

import threading
import time
import weakref

from .errors import TurnError

REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_AGENTS = ("root_agent", "subagent")
_states = weakref.WeakValueDictionary()
_states_lock = threading.Lock()


class _State:
    def __init__(self):
        self.condition = threading.Condition()
        self.active = 0
        self.effort = None
        self.checked = 0.0


class ReasoningLease:
    """Reservation of the current account configuration until released."""

    def __init__(self, state):
        self._state = state
        self._released = False

    def release(self):
        state = self._state
        with state.condition:
            if self._released:
                return
            self._released = True
            state.active -= 1
            state.condition.notify_all()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


class ReasoningEffort:
    """Manage the native root-agent and subagent effort for a Muse VM.

    All instances targeting the same VM in this process share reservations.
    A gateway spanning processes must additionally coordinate its replicas.
    """

    def __init__(self, client):
        self.client = client
        self._identity = None
        self._state = None

    def _account_state(self):
        identity = self.client.vm_id
        with _states_lock:
            if self._identity != identity:
                self._state = _states.setdefault(identity, _State())
                self._identity = identity
            return self._state

    @staticmethod
    def _read(config):
        reasoning = config["llm"]["reasoning"]
        values = tuple(reasoning[agent]["effort"] for agent in _AGENTS)
        if any(value not in REASONING_EFFORTS for value in values):
            raise TurnError("Muse returned an invalid reasoning configuration")
        return values

    def _refresh(self, state, now):
        state.effort = self._read(self.client.call_json("config.get"))
        state.checked = now

    def _ensure(self, state, requested):
        if requested is None:
            if time.monotonic() - state.checked >= 60:
                state.effort = None
            return
        now = time.monotonic()
        if state.effort is None or now - state.checked >= 60:
            self._refresh(state, now)
        if state.effort == (requested, requested):
            return
        state.effort = None
        patch = {"llm": {"reasoning": {
            agent: {"effort": requested} for agent in _AGENTS}}}
        response = self.client.call_json("config.update", body=patch)
        try:
            confirmed = self._read(response)
        except (KeyError, TypeError):
            confirmed = self._read(self.client.call_json("config.get"))
        if confirmed != (requested, requested):
            raise TurnError("Muse did not confirm the requested reasoning effort")
        state.effort = confirmed
        state.checked = time.monotonic()

    def acquire(self, requested=None, *, wait=True):
        """Reserve the requested effort, or return None if incompatible and busy."""
        if requested is not None and requested not in REASONING_EFFORTS:
            raise ValueError(f"Reasoning effort must be one of {REASONING_EFFORTS}")
        state = self._account_state()
        with state.condition:
            while state.active and requested is not None and state.effort != (requested, requested):
                if not wait:
                    return None
                state.condition.wait()
            if not state.active:
                self._ensure(state, requested)
            state.active += 1
            return ReasoningLease(state)

    def get(self):
        """Read the current native (root-agent, subagent) effort pair."""
        state = self._account_state()
        with state.condition:
            values = self._read(self.client.call_json("config.get"))
            if not state.active:
                state.effort = values
                state.checked = time.monotonic()
            return values

    def set(self, requested):
        """Change both native efforts after incompatible turns complete."""
        with self.acquire(requested):
            return self.get()

    def wait_idle(self):
        state = self._account_state()
        with state.condition:
            state.condition.wait_for(lambda: not state.active)

"""Steer a running turn from Python.

    uv run python examples/steer.py
"""
import threading
import time

from muse_sdk import MuseClient


def main():
    with MuseClient() as muse:
        thread = muse.start_thread(title="sdk steer demo")
        print(f"thread {thread.id}")
        turn = thread.turn(
            "Write a long, detailed essay about the history of bridges. "
            "Take your time and be thorough.")

        def redirect():
            time.sleep(8)
            if not turn.done:
                turn.steer("Change of plan: stop the essay. Instead reply "
                           "with exactly one sentence about bridges.")
                print("\n[steer sent]", flush=True)

        threading.Thread(target=redirect, daemon=True).start()
        for event in turn.stream():
            if event.type == "message.delta":
                print(event.delta, end="", flush=True)
            elif event.type.startswith("turn."):
                print(f"\n[{event.type}]")
        result = turn.wait()
        print(f"\nfinal: {result.final_response}")


if __name__ == "__main__":
    main()

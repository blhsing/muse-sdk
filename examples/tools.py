"""Client-side tools with an executor callback.

    uv run python examples/tools.py
"""
from muse_sdk import MuseClient


def get_weather(city: str) -> str:
    """Get the current weather for a city."""
    return f"{city}: sunny, 30C (fake data)"


def main():
    with MuseClient() as muse:
        thread = muse.start_thread(title="sdk tools demo")
        # Callable tools execute themselves; pass on_tool_call=(name,
        # arguments) -> result to override, or dict tools + no executor
        # to get result.tool_calls back and run them yourself.
        turn = thread.turn(
            "What is the weather in Taipei? Use the tool, then answer "
            "in one sentence.",
            tools=[get_weather])
        for event in turn.stream():
            if event.type in ("tool.call", "tool.result"):
                print(f"[{event.type}] {event.name}")
        print(turn.wait().final_response)


if __name__ == "__main__":
    main()

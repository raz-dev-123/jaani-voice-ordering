"""Text-mode test of the agent (no phone needed). Needs ANTHROPIC_API_KEY.

    python simulate.py            # uses menu.json
    MENU_PATH=menu.sample.json python simulate.py
"""
import asyncio
import os

from dotenv import load_dotenv

load_dotenv()
from agent import CallSession  # noqa: E402
from menu import Menu  # noqa: E402


async def main():
    session = CallSession(Menu.load(os.getenv("MENU_PATH", "menu.json")), caller="+61400000000", call_sid="SIM")
    print("(type what the caller says; Ctrl-C to quit)\n")
    while True:
        text = input("caller> ")
        print("agent> ", end="", flush=True)

        async def tok(t):
            print(t, end="", flush=True)

        result = await session.respond(text, tok)
        print()
        if result.end:
            print("[call ended]" + (f" handoff={result.handoff}" if result.handoff else ""))
            break


asyncio.run(main())

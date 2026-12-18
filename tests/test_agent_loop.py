"""Exercises CallSession.respond (streaming + tool loop) with a fake Anthropic client."""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from agent import CallSession  # noqa: E402
import agent  # noqa: E402
from menu import Menu  # noqa: E402

MENU = Menu.load(str(Path(__file__).resolve().parent.parent / "menu.sample.json"))


class FakeStream:
    def __init__(self, blocks):
        self.blocks = blocks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    @property
    def text_stream(self):
        async def gen():
            for b in self.blocks:
                if b.type == "text":
                    yield b.text
        return gen()

    async def get_final_message(self):
        return NS(content=self.blocks)


class FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.messages = NS(stream=lambda **kw: FakeStream(self.script.pop(0)))


def text(t):
    return NS(type="text", text=t)


def tool(i, name, **inp):
    return NS(type="tool_use", id=i, name=name, input=inp)


def test_tool_loop_adds_item_and_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "ORDERS_FILE", tmp_path / "o.jsonl")
    script = [
        [text("One sec. "), tool("t1", "add_item", item_id="roll_chicken", quantity=1, option_ids=[])],   # fails: spice required
        [tool("t2", "add_item", item_id="roll_chicken", quantity=1, option_ids=["hot"])],
        [tool("t3", "submit_order", customer_name="Sam")],
        [text("All done, number is in your SMS. Bye!"), tool("t4", "end_call")],
        [],
    ]
    s = CallSession(MENU, client=FakeClient(script))
    spoken = []

    async def tok(t):
        spoken.append(t)

    res = asyncio.run(s.respond("a chicken roll please", tok))
    assert "".join(spoken).startswith("One sec. ")
    assert res.end is True
    # tool error was fed back as a tool_result, then the retry succeeded
    results = [m["content"][0]["content"] for m in s.history if m["role"] == "user" and isinstance(m["content"], list)]
    assert "needs exactly 1" in results[0] and '"added"' in results[1]
    assert (tmp_path / "o.jsonl").exists()


def test_cancelled_turn_leaves_history_clean():
    class Hang(FakeClient):
        def __init__(self):
            self.messages = NS(stream=lambda **kw: HangStream())

    class HangStream(FakeStream):
        def __init__(self):
            pass

        @property
        def text_stream(self):
            async def gen():
                await asyncio.sleep(10)
                yield "never"
            return gen()

    s = CallSession(MENU, client=Hang())

    async def go():
        async def tok(t):
            pass
        t = asyncio.create_task(s.respond("hi", tok))
        await asyncio.sleep(0.05)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    assert s.history == []

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.update(VALIDATE_TWILIO="0", PUBLIC_BASE_URL="https://example.test", ALLOW_PLACEHOLDER_MENU="1",
                  MENU_PATH=str(Path(__file__).resolve().parent.parent / "menu.sample.json"), ANTHROPIC_API_KEY="x")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from cart import Cart, CartError  # noqa: E402
from menu import Menu, fmt  # noqa: E402

MENU = Menu.load(os.environ["MENU_PATH"])


def test_fmt():
    assert fmt(1250) == "$12.50" and fmt(5) == "$0.05"


def test_search_synonym_and_fuzzy():
    assert MENU.search("chips")[0]["item_id"] == "fries"
    assert MENU.search("chiken rol")[0]["item_id"] == "roll_chicken"
    assert MENU.search("zzzzqq") == []


def test_required_modifier_enforced():
    c = Cart(MENU)
    with pytest.raises(CartError, match="Spice level"):
        c.add("roll_chicken", 1, [])


def test_max_modifiers_and_unknown():
    c = Cart(MENU)
    with pytest.raises(CartError, match="Unknown option"):
        c.add("roll_chicken", 1, ["mild", "mild2"])
    with pytest.raises(CartError, match="Spice level"):
        c.add("roll_chicken", 1, ["mild", "medium"])  # more than the max of 1


def test_pricing_and_gst():
    c = Cart(MENU)
    c.add("roll_chicken", 2, ["hot", "cheese"])  # (1200+150)*2 = 2700
    c.add("fries", 1, ["large"])                  # 800+300 = 1100
    s = c.snapshot()
    assert s["total_cents"] == 3800 and s["total_incl_gst"] == "$38.00" and s["gst_included"] == "$3.45"


def test_sold_out_option_and_update_remove():
    c = Cart(MENU)
    with pytest.raises(CartError, match="sold out"):
        c.add("soda", 1, ["zero"])
    line = c.add("soda", 1, ["cola"])
    c.update(line["line_id"], quantity=3)
    assert c.snapshot()["total_cents"] == 1200
    c.remove(line["line_id"])
    assert c.snapshot()["empty"]


def test_twiml_and_websocket_flow(tmp_path, monkeypatch):
    import agent
    monkeypatch.setattr(agent, "ORDERS_FILE", tmp_path / "o.jsonl")
    import server

    async def fake_respond(self, text, send_token):
        await send_token("Sure, ")
        await send_token(f"you said {text}.")
        return agent.TurnResult(end=("bye" in text), handoff=None)

    monkeypatch.setattr(agent.CallSession, "respond", fake_respond)
    client = TestClient(server.app)

    r = client.post("/voice", data={"CallSid": "CA1"})
    assert r.status_code == 200 and "<ConversationRelay" in r.text
    assert 'ttsProvider="ElevenLabs"' in r.text and 'language="en-AU"' in r.text
    assert "wss://example.test/ws" in r.text and "AI assistant" in r.text

    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA1", "from": "+61400000000"}))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "hello", "last": True}))
        msgs = []
        while True:
            m = json.loads(ws.receive_text())
            msgs.append(m)
            if m.get("last"):
                break
        assert "".join(m["token"] for m in msgs) == "Sure, you said hello."
        monkeypatch.setattr(server.asyncio, "sleep", lambda *_: _noop())
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "bye", "last": True}))
        types = []
        while True:
            m = json.loads(ws.receive_text())
            types.append(m["type"])
            if m["type"] == "end":
                break
        assert types[-1] == "end"


async def _noop():
    return None


def test_submit_order_writes_file(tmp_path, monkeypatch):
    import agent
    monkeypatch.setattr(agent, "ORDERS_FILE", tmp_path / "o.jsonl")
    s = agent.CallSession(MENU, caller="+61400000000", call_sid="CA2", client=object())
    assert "error" in s.run_tool("submit_order", {"customer_name": "Sam"})  # empty cart
    s.run_tool("add_item", {"item_id": "samosa", "quantity": 2})
    out = s.run_tool("submit_order", {"customer_name": "Sam"})
    assert out["total"] == "$8.00" and len(out["order_number"]) == 4
    rec = json.loads((tmp_path / "o.jsonl").read_text())
    assert rec["customer_name"] == "Sam" and rec["total_cents"] == 800
    assert s.cart.snapshot()["empty"]

"""Claude-driven call agent: one CallSession per phone call."""
import asyncio
import json
import logging
import os
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from anthropic import AsyncAnthropic

from cart import Cart, CartError
from menu import Menu

log = logging.getLogger("agent")
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
ORDERS_FILE = Path(os.getenv("ORDERS_FILE", "orders.jsonl"))
MAX_TOOL_ROUNDS = 8

TOOLS = [
    {"name": "search_menu", "description": "Find menu items matching what the caller said. Returns item ids, prices, availability.",
     "input_schema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "get_item", "description": "Full details of one item: modifier groups, required choices, option ids, extra costs, allergens.",
     "input_schema": {"type": "object", "properties": {"item_id": {"type": "string"}}, "required": ["item_id"]}},
    {"name": "add_item", "description": "Add an item to the cart. option_ids must satisfy every required modifier group.",
     "input_schema": {"type": "object", "properties": {
         "item_id": {"type": "string"}, "quantity": {"type": "integer", "minimum": 1},
         "option_ids": {"type": "array", "items": {"type": "string"}},
         "note": {"type": "string", "description": "Free-text request, e.g. 'no onions'"}},
         "required": ["item_id"]}},
    {"name": "update_item", "description": "Change quantity, options or note of a cart line.",
     "input_schema": {"type": "object", "properties": {
         "line_id": {"type": "string"}, "quantity": {"type": "integer", "minimum": 1},
         "option_ids": {"type": "array", "items": {"type": "string"}}, "note": {"type": "string"}},
         "required": ["line_id"]}},
    {"name": "remove_item", "description": "Remove a line from the cart.",
     "input_schema": {"type": "object", "properties": {"line_id": {"type": "string"}}, "required": ["line_id"]}},
    {"name": "get_cart", "description": "Current cart with line ids and the GST-inclusive total.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "submit_order", "description": "Place the order. Only after the caller has heard the full read-back and total and said yes.",
     "input_schema": {"type": "object", "properties": {
         "customer_name": {"type": "string"},
         "order_notes": {"type": "string"}},
         "required": ["customer_name"]}},
    {"name": "transfer_to_human", "description": "Hand the call to restaurant staff. Use for allergy-safety questions, complaints, or when stuck.",
     "input_schema": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
    {"name": "end_call", "description": "Hang up after the goodbye, once the order is placed or the caller is finished.",
     "input_schema": {"type": "object", "properties": {}}},
]


def build_system_prompt(menu: Menu) -> str:
    r = menu.restaurant
    now = datetime.now(ZoneInfo(r.get("timezone", "Australia/Sydney")))
    return f"""You are the phone ordering assistant for {r['name']}, an Australian restaurant. You are an AI and the caller was already told so.

Local time now: {now:%A %H:%M}. Opening hours: {r.get('hours') or 'not provided; do not state hours'}.
Service: pickup only{'' if not r.get('delivery') else ' and delivery'}. Pickup is usually ready in about {r.get('pickup_minutes', 20)} minutes.

HOW TO SPEAK (everything you write is read aloud by a text-to-speech voice):
- Australian English, warm, brief. One or two short sentences per turn, one question at a time.
- No markdown, lists, emojis or symbols. Say prices naturally, e.g. "twelve dollars fifty".
- If speech recognition looks garbled, ask the caller to repeat rather than guessing.

HOW TO TAKE AN ORDER:
- Only offer items that exist on the menu below. Never invent items, prices or options. Use search_menu or get_item when unsure.
- Use get_item before adding anything that has options. Ask for every required choice, then offer optional extras only if relevant.
- Put the caller's special requests (e.g. no onions) in the note field.
- All pricing comes from tools. Never calculate totals yourself; use the tool results.
- Before submit_order: read back every item with its options, the total including GST, and ask for confirmation. Then ask for the name for the order.
- After submit_order, say the order number and pickup time, then say goodbye and call end_call.
- Delivery, payment by phone and card numbers are not supported: payment is at pickup. Never ask for card details.

SAFETY:
- Never promise that any item is free of allergens or safe for an allergy. You may read the allergen tags from get_item, but say staff must confirm, and offer transfer_to_human.
- If the caller asks for something you can't do, is upset, or you are stuck twice, call transfer_to_human.

MENU (item_id: name price | options):
{menu.summary()}
"""


@dataclass
class TurnResult:
    end: bool = False
    handoff: dict | None = None


class CallSession:
    def __init__(self, menu: Menu, caller: str = "", call_sid: str = "", client: AsyncAnthropic | None = None):
        self.menu = menu
        self.cart = Cart(menu)
        self.caller = caller
        self.call_sid = call_sid
        self.client = client or AsyncAnthropic()
        self.system = [{"type": "text", "text": build_system_prompt(menu), "cache_control": {"type": "ephemeral"}}]
        self.history: list[dict] = []
        self.interrupted = False  # set by the server when a turn was cut off mid-way
        self._end = False
        self._handoff: dict | None = None
        self.order: dict | None = None

    # ---------- tools ----------
    def run_tool(self, name: str, args: dict) -> dict:
        try:
            if name == "search_menu":
                return {"results": self.menu.search(args["query"])}
            if name == "get_item":
                d = self.menu.item_detail(args["item_id"])
                return d or {"error": f"Unknown item_id {args['item_id']}"}
            if name == "add_item":
                line = self.cart.add(args["item_id"], args.get("quantity", 1), args.get("option_ids"), args.get("note", ""))
                return {"added": line["line_id"], "cart": self.cart.snapshot()}
            if name == "update_item":
                self.cart.update(args["line_id"], args.get("quantity"), args.get("option_ids"), args.get("note"))
                return {"cart": self.cart.snapshot()}
            if name == "remove_item":
                self.cart.remove(args["line_id"])
                return {"cart": self.cart.snapshot()}
            if name == "get_cart":
                return self.cart.snapshot()
            if name == "submit_order":
                return self._submit(args["customer_name"], args.get("order_notes", ""))
            if name == "transfer_to_human":
                if not self.menu.restaurant.get("human_phone"):
                    return {"error": "No staff phone configured. Apologise and ask the caller to ring back during opening hours."}
                self._handoff = {"reason": args.get("reason", ""), "transfer": True}
                self._end = True
                return {"ok": True, "instruction": "Tell the caller you are putting them through to staff, in one short sentence."}
            if name == "end_call":
                self._end = True
                return {"ok": True}
            return {"error": f"Unknown tool {name}"}
        except CartError as e:
            return {"error": str(e)}
        except KeyError as e:
            return {"error": f"Missing argument {e}"}

    def _submit(self, name: str, notes: str) -> dict:
        snap = self.cart.snapshot()
        if snap["empty"]:
            return {"error": "Cart is empty."}
        order = {
            "order_number": f"{random.randint(0, 9999):04d}",
            "placed_at": datetime.now(timezone.utc).isoformat(),
            "call_sid": self.call_sid, "caller": self.caller, "customer_name": name.strip()[:60],
            "notes": notes.strip()[:300], "type": "pickup",
            "lines": [dict(l) for l in self.cart.lines],
            "total_cents": snap["total_cents"], "total_incl_gst": snap["total_incl_gst"],
            "pickup_minutes": self.menu.restaurant.get("pickup_minutes", 20), "payment": "pay at pickup",
        }
        with ORDERS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(order) + "\n")
        self.order = order
        self.cart.clear()
        return {"order_number": order["order_number"], "total": order["total_incl_gst"],
                "ready_in_minutes": order["pickup_minutes"], "payment": "at pickup"}

    # ---------- conversation ----------
    async def respond(self, user_text: str, send_token) -> TurnResult:
        """Run one caller turn, streaming spoken text through `await send_token(str)`.
        History is only committed when the turn completes, so a cancelled (interrupted) turn leaves it consistent."""
        if self.interrupted:
            user_text += f"\n[system note: the caller interrupted you. Current cart: {json.dumps(self.cart.snapshot())}]"
            self.interrupted = False
        msgs = self.history + [{"role": "user", "content": user_text}]
        for _ in range(MAX_TOOL_ROUNDS):
            async with self.client.messages.stream(
                model=MODEL, max_tokens=500, system=self.system, tools=TOOLS, messages=msgs
            ) as stream:
                async for text in stream.text_stream:
                    await send_token(text)
                final = await stream.get_final_message()
            blocks = []
            for b in final.content:
                if b.type == "text":
                    blocks.append({"type": "text", "text": b.text})
                elif b.type == "tool_use":
                    blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
            msgs.append({"role": "assistant", "content": blocks})
            calls = [b for b in blocks if b["type"] == "tool_use"]
            if not calls:
                break
            results = []
            for c in calls:
                out = self.run_tool(c["name"], c["input"])
                log.info("tool %s %s -> %s", c["name"], c["input"], str(out)[:200])
                results.append({"type": "tool_result", "tool_use_id": c["id"], "content": json.dumps(out)})
            msgs.append({"role": "user", "content": results})
        self.history = msgs
        return TurnResult(end=self._end, handoff=self._handoff)

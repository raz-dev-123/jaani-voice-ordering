"""Server-side cart. The LLM never does pricing or validation; this module does."""
from menu import Menu, fmt


class CartError(Exception):
    pass


class Cart:
    MAX_QTY = 20

    def __init__(self, menu: Menu):
        self.menu = menu
        self.lines: list[dict] = []
        self._n = 0

    def _resolve(self, item: dict, option_ids: list[str]) -> list[dict]:
        option_ids = list(dict.fromkeys(option_ids))
        by_id = {}
        for g in item.get("modifier_groups", []):
            for o in g["options"]:
                by_id[o["id"]] = (g, o)
        unknown = [o for o in option_ids if o not in by_id]
        if unknown:
            raise CartError(
                f"Unknown option_id(s) for {item['name']}: {unknown}. Call get_item to see valid options."
            )
        chosen: dict[str, list[dict]] = {g["id"]: [] for g in item.get("modifier_groups", [])}
        for oid in option_ids:
            g, o = by_id[oid]
            if not o.get("available", True):
                raise CartError(f"'{o['name']}' is sold out.")
            chosen[g["id"]].append(o)
        flat = []
        for g in item.get("modifier_groups", []):
            n = len(chosen[g["id"]])
            mn, mx = g.get("min", 0), g.get("max", len(g["options"]))
            if n < mn or n > mx:
                names = ", ".join(f"{o['name']} ({o['id']})" for o in g["options"] if o.get("available", True))
                need = f"exactly {mn}" if mn == mx else f"{mn} to {mx}"
                raise CartError(f"'{g['name']}' needs {need} choice(s); got {n}. Options: {names}")
            for o in chosen[g["id"]]:
                flat.append({"group": g["name"], "id": o["id"], "name": o["name"], "price_delta": o.get("price_delta", 0)})
        return flat

    @staticmethod
    def _price(item: dict, opts: list[dict], qty: int) -> tuple[int, int]:
        unit = item["price"] + sum(o["price_delta"] for o in opts)
        return unit, unit * qty

    def add(self, item_id: str, quantity: int = 1, option_ids: list[str] | None = None, note: str = "") -> dict:
        item = self.menu.items.get(item_id)
        if not item:
            raise CartError(f"Unknown item_id '{item_id}'. Use search_menu.")
        if not item.get("available", True):
            raise CartError(f"{item['name']} is sold out.")
        if not 1 <= quantity <= self.MAX_QTY:
            raise CartError(f"Quantity must be 1 to {self.MAX_QTY}.")
        opts = self._resolve(item, option_ids or [])
        unit, total = self._price(item, opts, quantity)
        self._n += 1
        line = {
            "line_id": f"L{self._n}", "item_id": item_id, "name": item["name"], "quantity": quantity,
            "options": opts, "note": note.strip()[:200], "unit_price": unit, "line_total": total,
        }
        self.lines.append(line)
        return line

    def _find(self, line_id: str) -> dict:
        for l in self.lines:
            if l["line_id"] == line_id:
                return l
        raise CartError(f"No cart line '{line_id}'. Call get_cart.")

    def update(self, line_id: str, quantity: int | None = None, option_ids: list[str] | None = None, note: str | None = None) -> dict:
        line = self._find(line_id)
        item = self.menu.items[line["item_id"]]
        qty = line["quantity"] if quantity is None else quantity
        if not 1 <= qty <= self.MAX_QTY:
            raise CartError(f"Quantity must be 1 to {self.MAX_QTY}.")
        opts = line["options"] if option_ids is None else self._resolve(item, option_ids)
        unit, total = self._price(item, opts, qty)
        line.update(quantity=qty, options=opts, unit_price=unit, line_total=total)
        if note is not None:
            line["note"] = note.strip()[:200]
        return line

    def remove(self, line_id: str) -> None:
        self.lines.remove(self._find(line_id))

    def clear(self) -> None:
        self.lines = []

    def snapshot(self) -> dict:
        total = sum(l["line_total"] for l in self.lines)
        gst = round(total / 11)  # prices are GST-inclusive (10%)
        return {
            "lines": [
                {
                    "line_id": l["line_id"], "quantity": l["quantity"], "name": l["name"],
                    "options": [o["name"] for o in l["options"]], "note": l["note"],
                    "line_total": fmt(l["line_total"]),
                }
                for l in self.lines
            ],
            "total_incl_gst": fmt(total),
            "gst_included": fmt(gst),
            "total_cents": total,
            "empty": not self.lines,
        }

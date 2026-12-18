"""Menu model: loading, formatting and fuzzy search. All prices are integer cents, GST-inclusive."""
import difflib
import json
import re
from pathlib import Path


def fmt(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(int(cents))
    return f"{sign}${cents // 100}.{cents % 100:02d}"


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", s.lower()).strip()


class Menu:
    def __init__(self, data: dict):
        self.data = data
        self.restaurant = data["restaurant"]
        self.categories = {c["id"]: c for c in data["categories"]}
        self.items = {i["id"]: i for i in data["items"]}
        self.placeholder = bool(data.get("_placeholder"))

    @classmethod
    def load(cls, path: str | Path) -> "Menu":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def item_detail(self, item_id: str) -> dict | None:
        item = self.items.get(item_id)
        if not item:
            return None
        return {
            "item_id": item["id"],
            "name": item["name"],
            "price": fmt(item["price"]),
            "description": item.get("description", ""),
            "dietary": item.get("dietary", []),
            "allergens": item.get("allergens", []),
            "available": item.get("available", True),
            "modifier_groups": [
                {
                    "group_id": g["id"],
                    "name": g["name"],
                    "min_choices": g.get("min", 0),
                    "max_choices": g.get("max", len(g["options"])),
                    "options": [
                        {
                            "option_id": o["id"],
                            "name": o["name"],
                            "extra_cost": fmt(o.get("price_delta", 0)),
                            "available": o.get("available", True),
                        }
                        for o in g["options"]
                    ],
                }
                for g in item.get("modifier_groups", [])
            ],
        }

    def summary(self) -> str:
        """Compact menu for the system prompt (fine for menus up to a few hundred items)."""
        lines = []
        for cid, cat in self.categories.items():
            items = [i for i in self.items.values() if i["category"] == cid]
            if not items:
                continue
            lines.append(f"## {cat['name']}")
            for i in items:
                flag = "" if i.get("available", True) else " [SOLD OUT]"
                opts = ""
                if i.get("modifier_groups"):
                    opts = " | options: " + "; ".join(
                        f"{g['name']}{' (required)' if g.get('min', 0) else ''}"
                        for g in i["modifier_groups"]
                    )
                lines.append(f"- {i['id']}: {i['name']} {fmt(i['price'])}{flag}{opts}")
        return "\n".join(lines)

    def search(self, query: str, limit: int = 5) -> list[dict]:
        q = _norm(query)
        if not q:
            return []
        qtokens = set(q.split())
        scored = []
        for item in self.items.values():
            names = [item["name"]] + item.get("synonyms", [])
            best = 0.0
            for n in names:
                nn = _norm(n)
                best = max(best, difflib.SequenceMatcher(None, q, nn).ratio())
                if q in nn or nn in q:
                    best = max(best, 0.85)
            corpus = _norm(" ".join(names + [item.get("description", ""), self.categories[item["category"]]["name"]]))
            overlap = len(qtokens & set(corpus.split())) / max(len(qtokens), 1)
            score = max(best, 0.4 + 0.5 * overlap if overlap else 0)
            if score >= 0.5:
                scored.append((score, item))
        scored.sort(key=lambda t: -t[0])
        return [
            {
                "item_id": i["id"],
                "name": i["name"],
                "price": fmt(i["price"]),
                "category": self.categories[i["category"]]["name"],
                "available": i.get("available", True),
                "has_options": bool(i.get("modifier_groups")),
            }
            for _, i in scored[:limit]
        ]

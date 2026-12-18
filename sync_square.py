"""Pull the restaurant's menu from the Square Catalog API and write menu.json.

Usage:
    SQUARE_ACCESS_TOKEN=... python sync_square.py [--env production|sandbox] [--out menu.json]

The token is the restaurant's Square access token (or an OAuth token they authorise).
Needs the ITEMS_READ permission. Prices are converted to integer cents (AUD, GST-inclusive).
Review the output: Square menus often have messy names and in-store-only modifiers.
"""
import argparse
import json
import os
import re
import sys

import httpx

HOSTS = {"production": "https://connect.squareup.com", "sandbox": "https://connect.squareupsandbox.com"}


def list_catalog(host: str, token: str) -> list[dict]:
    objs, cursor = [], None
    headers = {"Authorization": f"Bearer {token}", "Square-Version": "2025-10-16"}
    while True:
        params = {"types": "ITEM,CATEGORY,MODIFIER_LIST"}
        if cursor:
            params["cursor"] = cursor
        r = httpx.get(f"{host}/v2/catalog/list", headers=headers, params=params, timeout=30)
        r.raise_for_status()
        body = r.json()
        objs += body.get("objects", [])
        cursor = body.get("cursor")
        if not cursor:
            return objs


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") or "x"


def tidy(name: str) -> str:
    return name.title() if name.isupper() else name.strip()


def build(objs: list[dict], restaurant_name: str) -> dict:
    cats = {o["id"]: o["category_data"]["name"] for o in objs if o["type"] == "CATEGORY"}
    mlists = {o["id"]: o for o in objs if o["type"] == "MODIFIER_LIST"}
    categories = [{"id": cid, "name": tidy(n)} for cid, n in cats.items()]
    items = []
    for o in objs:
        if o["type"] != "ITEM" or o.get("is_deleted"):
            continue
        d = o["item_data"]
        cat_id = d.get("category_id") or (d.get("categories") or [{}])[0].get("id")
        if cat_id not in cats:
            cat_id = "uncategorised"
            if not any(c["id"] == cat_id for c in categories):
                categories.append({"id": cat_id, "name": "Other"})
        variations = d.get("variations", [])
        prices = [v["item_variation_data"].get("price_money", {}).get("amount", 0) for v in variations]
        base = min(prices) if prices else 0
        groups = []
        if len(variations) > 1:
            groups.append({
                "id": "variation", "name": "Size or type", "min": 1, "max": 1,
                "options": [
                    {"id": v["id"], "name": v["item_variation_data"]["name"],
                     "price_delta": v["item_variation_data"].get("price_money", {}).get("amount", 0) - base}
                    for v in variations
                ],
            })
        for info in d.get("modifier_list_info", []):
            ml = mlists.get(info["modifier_list_id"])
            if not ml or not info.get("enabled", True):
                continue
            md = ml["modifier_list_data"]
            single = md.get("selection_type") == "SINGLE"
            options = [
                {"id": m["id"], "name": tidy(m["modifier_data"]["name"]),
                 "price_delta": m["modifier_data"].get("price_money", {}).get("amount", 0)}
                for m in md.get("modifiers", [])
            ]
            mn = max(info.get("min_selected_modifiers", 0), 0)
            mx = info.get("max_selected_modifiers", -1)
            mx = (1 if single else len(options)) if mx in (-1, None) else mx
            groups.append({"id": ml["id"], "name": tidy(md["name"]), "min": mn, "max": max(mx, mn), "options": options})
        items.append({
            "id": o["id"], "category": cat_id, "name": tidy(d["name"]), "price": base,
            "description": d.get("description", "") or "", "synonyms": [], "dietary": [], "allergens": [],
            "available": not d.get("is_archived", False), "modifier_groups": groups,
        })
    return {
        "restaurant": {"name": restaurant_name, "timezone": "Australia/Sydney", "hours": "",
                       "pickup_minutes": 20, "delivery": False, "human_phone": ""},
        "categories": categories,
        "items": items,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=os.getenv("SQUARE_ENV", "production"), choices=HOSTS)
    ap.add_argument("--out", default="menu.json")
    ap.add_argument("--name", default="Jaani Street Food")
    args = ap.parse_args()
    token = os.getenv("SQUARE_ACCESS_TOKEN")
    if not token:
        sys.exit("Set SQUARE_ACCESS_TOKEN")
    menu = build(list_catalog(HOSTS[args.env], token), args.name)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(menu, f, indent=2, ensure_ascii=False)
    print(f"Wrote {len(menu['items'])} items in {len(menu['categories'])} categories to {args.out}")
    print("Next: add synonyms/allergens/dietary tags, restaurant hours and human_phone by hand.")


if __name__ == "__main__":
    main()

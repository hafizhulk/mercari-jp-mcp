"""Smoke test: connect to server.py over stdio and call every tool once.

Run:  .venv/bin/python check_server.py
Live network calls are made (api.mercari.jp); set MERCARI_CACHE_TTL=0 to bypass cache.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile

from fastmcp import Client

SERVER_FILE = "server.py"
EXPECTED_TOOLS = {
    "search_mercari_jp",
    "search_summary",
    "get_item_detail",
    "seller_check",
    "price_check",
    "watch_add",
    "watch_list",
    "watch_remove",
    "watch_check",
}


def _payload(res) -> dict:
    """Extract the JSON dict a tool returned from a CallToolResult."""
    txt = res.content[0].text if getattr(res, "content", None) else ""
    try:
        return json.loads(txt)
    except (TypeError, ValueError):
        return {"raw": txt}


async def check_server() -> int:
    failures: list[str] = []

    def check(cond: bool, msg: str) -> None:
        print(("  PASS " if cond else "  FAIL ") + msg)
        if not cond:
            failures.append(msg)

    async with Client(SERVER_FILE) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools}
        print(f"tools ({len(names)}): {sorted(names)}")
        check(EXPECTED_TOOLS <= names, "all expected tools present")

        # 1. search (price asc)
        r = _payload(
            await client.call_tool(
                "search_mercari_jp",
                {
                    "keyword": "iPhone15 Pro 256GB",
                    "exclude_keywords": "junk",
                    "limit": 5,
                    "sort": "price",
                    "order": "asc",
                },
            )
        )
        items = r.get("items", [])
        prices = [i["price"] for i in items]
        print("search:", r.get("count"), "items, prices", prices, "pages", r.get("pages_fetched"))
        check(r.get("count", 0) > 0, "search returns items")
        check(prices == sorted(prices), "search honours sort=price asc")
        check(all("ジャンク" not in i["name"] for i in items), "exclude junk applied")
        check(all(i.get("id") and i.get("url") and i.get("image") for i in items), "items carry id/url/image")

        # 1b. native price filter
        r2 = _payload(
            await client.call_tool(
                "search_mercari_jp",
                {"keyword": "iPhone15 Pro 256GB", "min_price": 150000, "max_price": 170000, "limit": 10},
            )
        )
        check(
            all(150000 <= i["price"] <= 170000 for i in r2.get("items", [])),
            "native price filter respected",
        )

        # 2. detail
        if items:
            det = _payload(await client.call_tool("get_item_detail", {"item": items[0]["url"]}))
            print("detail:", det.get("name"), "|", det.get("condition"), "| seller", (det.get("seller") or {}).get("name"))
            check(det.get("id") == items[0]["id"], "detail resolves URL to the same item id")
            check(bool(det.get("condition")) and bool(det.get("seller")), "detail has condition + seller")
            check("error" not in det, "detail has no error")

            # 3. seller check
            sc = _payload(await client.call_tool("seller_check", {"item": items[0]["id"]}))
            print("seller:", (sc.get("seller") or {}).get("name"), "| level", (sc.get("assessment") or {}).get("level"))
            check("assessment" in sc, "seller_check returns assessment")

        # 4. price check (sold comps)
        pc = _payload(
            await client.call_tool(
                "price_check",
                {"keyword": "iPhone15 Pro 256GB", "sample_size": 120, "compare_price": 100000},
            )
        )
        print("price_check:", pc.get("sample"), "| stats", pc.get("stats"))
        check(bool(pc.get("stats")), "price_check returns stats")
        check("assessment" in pc, "price_check assesses compare_price")

        # 5. summary
        sm = _payload(
            await client.call_tool(
                "search_summary",
                {"keyword": "iPhone15 Pro 256GB", "limit": 20, "enrich_top": 3},
            )
        )
        print("summary: n=", sm.get("sample_size"), "stats=", bool(sm.get("stats")), "by_condition=", len(sm.get("by_condition") or []))
        check(bool(sm.get("stats")) and len(sm.get("cheapest") or []) > 0, "summary has stats + cheapest")
        check(bool(sm.get("by_condition")), "summary enriched condition groups")

        # 6. watchlist lifecycle (temp data dir already set by caller)
        w = _payload(
            await client.call_tool(
                "watch_add", {"keyword": "iPhone15 Pro 256GB", "max_price": 120000, "name": "smoke test"}
            )
        )
        wid = w.get("id")
        check(bool(wid), "watch_add returns id")
        wcheck = _payload(await client.call_tool("watch_check", {"watch_id": wid, "limit": 5}))
        res0 = (wcheck.get("results") or [{}])[0]
        check(res0.get("baseline") is True, "first watch_check is a baseline")
        wl = _payload(await client.call_tool("watch_list", {}))
        check(any(x["id"] == wid for x in wl.get("watches", [])), "watch_list shows the watch")
        rm = _payload(await client.call_tool("watch_remove", {"watch_id": wid}))
        check(rm.get("removed") is True, "watch_remove works")

    print("\nRESULT:", "SUCCESS" if not failures else f"FAILURE ({len(failures)})")
    return 0 if not failures else 1


if __name__ == "__main__":
    if not os.environ.get("MERCARI_MCP_DATA_DIR"):
        os.environ["MERCARI_MCP_DATA_DIR"] = tempfile.mkdtemp(prefix="mercari-mcp-smoke-")
    sys.exit(asyncio.run(check_server()))

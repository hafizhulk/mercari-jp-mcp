"""Mercari JP MCP server (FastMCP).

Tools:
  search_mercari_jp  - filtered search over active (or sold) listings
  search_summary     - search + price stats + cheapest-by-condition
  get_item_detail    - full detail of one item (condition, seller, shipping…)
  price_check        - sold-listing price stats (market price comps)
  seller_check       - seller profile + risk read for the seller of an item
  watch_add / watch_list / watch_remove / watch_check - saved-search monitor
"""

from __future__ import annotations

import os
from typing import Any, Optional

from fastmcp import FastMCP

import mercari_client as mc
import watchlist as wl

# The original stdio integration remains the default; HTTP is explicitly
# enabled and refuses to start unless owner-restricted OAuth is configured.
_transport = os.environ.get("MERCARI_MCP_TRANSPORT", "stdio").lower()
if _transport == "http":
    from remote_config import RemoteConfig

    _remote = RemoteConfig.from_env()
    mcp = FastMCP(name="MercariJP", auth=_remote.build_auth())
elif _transport == "stdio":
    mcp = FastMCP(name="MercariJP")
else:
    raise ValueError("MERCARI_MCP_TRANSPORT must be stdio or http")


@mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
async def healthz(request):
    from starlette.responses import JSONResponse

    return JSONResponse({"status": "ok"})


def _safe(fn, *args, **kwargs) -> dict[str, Any]:
    try:
        return fn(*args, **kwargs)
    except mc.MercariError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # network / API errors
        return {"error": f"{type(exc).__name__}: {exc}"}


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------

@mcp.tool(
    name="search_mercari_jp",
    annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description="""Search Mercari Japan (jp.mercari.com) listings.

Parameters:
- keyword (str, required): search words. Every word must appear in the item name
  (substring, case/space-insensitive: "iPhone15" == "iPhone 15"). Japanese or
  romaji keywords work best.
- exclude_keywords (str): space-separated words to drop (e.g. "ジャンク ケース カバー").
  English words are auto-mapped to Japanese (junk->ジャンク, case->ケース, …).
- exclude_accessories (bool, default false): also drop typical accessory/junk
  terms (ケース カバー フィルム ストラップ 充電器 ケーブル ジャンク 訳あり 難あり).
- min_price / max_price (int, JPY): native price filter.
- limit (int, default 20, max 500): how many items to return.
- sort: "score" (relevance, default) | "price" | "created" (newest) | "likes" | "default".
- order: "desc" (default) | "asc".
- status: "on_sale" (default) | "sold_out" | "all".
- strict_match (bool, default true): require every keyword token in the item name.
  Set false to trust Mercari relevance only.

Returns: {query, count, pages_fetched, stats (min/median/p90/max), items:[{id, name,
price, url, image, status, created_at, listed_days_ago, auction}]}.""",
)
def search_mercari_jp(
    keyword: str,
    exclude_keywords: str = "",
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    limit: int = 20,
    sort: str = "score",
    order: str = "desc",
    status: str = "on_sale",
    exclude_accessories: bool = False,
    strict_match: bool = True,
) -> dict[str, Any]:
    def run() -> dict[str, Any]:
        res = mc.search_items(
            keyword,
            exclude_keywords=exclude_keywords,
            min_price=min_price,
            max_price=max_price,
            limit=limit,
            sort=sort,
            order=order,
            status=status,
            exclude_accessories=exclude_accessories,
            strict_match=strict_match,
        )
        stats = mc.price_stats(it["price"] for it in res["items"] if it["price"] is not None)
        return {
            "query": res["query"],
            "count": res["count"],
            "pages_fetched": res["pages_fetched"],
            "stats": stats,
            "items": res["items"],
        }

    return _safe(run)


@mcp.tool(
    name="search_summary",
    annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description="""Summary view of a Mercari JP search: price stats, the 5 cheapest
listings, and the cheapest listing per item condition.

Parameters: keyword, exclude_keywords, min_price, max_price (same meaning as
search_mercari_jp), limit (sample size, default 60), exclude_accessories,
enrich_top (how many cheapest listings to fetch condition for, default 10, 0 to skip).

Returns {query, sample_size, stats, cheapest:[...], by_condition:[{condition,
items_in_sample, min, median, cheapest:{...}}]}.""",
)
def search_summary(
    keyword: str,
    exclude_keywords: str = "",
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    limit: int = 60,
    exclude_accessories: bool = False,
    enrich_top: int = 10,
) -> dict[str, Any]:
    return _safe(
        mc.search_summary,
        keyword,
        exclude_keywords=exclude_keywords,
        min_price=min_price,
        max_price=max_price,
        limit=limit,
        exclude_accessories=exclude_accessories,
        enrich_top=enrich_top,
    )


# --------------------------------------------------------------------------
# item detail
# --------------------------------------------------------------------------

@mcp.tool(
    name="get_item_detail",
    annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description="""Full detail of one Mercari JP item. Accepts an item id (e.g.
"m62744854996") or a product URL (https://jp.mercari.com/item/m...).

Returns: id, name, price, url, status, condition (+ condition_note), brand,
category path, description, seller (name, ratings good/normal/bad, bad_ratio_pct,
num_sell_items, quick_shipper, is_official, member_since), shipping (payer,
method, from_area, duration, fee_jpy), likes, comments, offerable, photos,
attributes, created_at, listed_days_ago, auction.""",
)
def get_item_detail(item: str) -> dict[str, Any]:
    return _safe(mc.get_item_detail, item)


@mcp.tool(
    name="seller_check",
    annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description="""Seller profile and risk assessment for the seller of an item.
Pass an item id or URL. Returns the item brief, the seller block (ratings,
bad_ratio_pct, num_sell_items, quick_shipper, is_official, member_since) and an
assessment {level: low|medium|high|unknown, flags[]}.""",
)
def seller_check(item: str) -> dict[str, Any]:
    return _safe(mc.seller_check, item)


# --------------------------------------------------------------------------
# price check (sold comps)
# --------------------------------------------------------------------------

@mcp.tool(
    name="price_check",
    annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True},
    description="""Market-price check from SOLD listings (status sold_out).

Parameters: keyword, exclude_keywords, min_price, max_price, sample_size
(default 240, max 480), exclude_accessories, strict_match,
max_age_days (prefer sold items listed within this window, default 365; null = all),
compare_price (optional, JPY: judge this price against the sample).

Returns {query, sample:{fetched, prices_used, window_days, pages_fetched},
stats:{count, min, p10, p25, median, p75, p90, max, mean},
assessment?:{percentile, cheaper_than_pct, vs_median_pct, verdict}, examples:[5 cheapest]}.""",
)
def price_check(
    keyword: str,
    exclude_keywords: str = "",
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    sample_size: int = 240,
    compare_price: Optional[int] = None,
    exclude_accessories: bool = False,
    strict_match: bool = True,
    max_age_days: Optional[int] = 365,
) -> dict[str, Any]:
    return _safe(
        mc.price_check,
        keyword,
        exclude_keywords=exclude_keywords,
        min_price=min_price,
        max_price=max_price,
        sample_size=sample_size,
        compare_price=compare_price,
        exclude_accessories=exclude_accessories,
        strict_match=strict_match,
        max_age_days=max_age_days,
    )


# --------------------------------------------------------------------------
# watchlist
# --------------------------------------------------------------------------

@mcp.tool(
    name="watch_add",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    description="""Save a Mercari search as a watch for monitoring. The first
watch_check stores a baseline; later checks report NEW listings and price drops.

Parameters: keyword (required), exclude_keywords, min_price, max_price,
exclude_accessories, name (optional label), note (optional text).
Returns the saved watch with its id (w_xxxxxxxx).""",
)
def watch_add(
    keyword: str,
    exclude_keywords: str = "",
    min_price: Optional[int] = None,
    max_price: Optional[int] = None,
    exclude_accessories: bool = False,
    name: Optional[str] = None,
    note: str = "",
) -> dict[str, Any]:
    return _safe(
        wl.add_watch,
        keyword,
        exclude_keywords=exclude_keywords,
        min_price=min_price,
        max_price=max_price,
        exclude_accessories=exclude_accessories,
        name=name,
        note=note,
    )


@mcp.tool(name="watch_list", annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}, description="List all saved Mercari watches (id, keyword, filters, tracked_items, last_checked).")
def watch_list() -> dict[str, Any]:
    def run() -> dict[str, Any]:
        watches = wl.list_watches()
        return {"count": len(watches), "watches": watches}

    return _safe(run)


@mcp.tool(name="watch_remove", annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False}, description="Remove a saved watch by its id (w_xxxxxxxx).")
def watch_remove(watch_id: str) -> dict[str, Any]:
    def run() -> dict[str, Any]:
        ok = wl.remove_watch(watch_id)
        return {"removed": ok, "watch_id": watch_id}

    return _safe(run)


@mcp.tool(
    name="watch_check",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    description="""Run the saved watches now: searches active listings (newest
first, up to `limit` items per watch, default 60) and reports new listings and
price drops since the previous check. First run for a watch stores a baseline
(no items reported as new). Omit watch_id to check every watch.

Returns {checked_at, results:[{watch_id, name, keyword, baseline, items_checked,
new_count, new_items[], price_drops[], error}]}.""",
)
def watch_check(watch_id: Optional[str] = None, limit: int = 60) -> dict[str, Any]:
    def run() -> dict[str, Any]:
        from datetime import datetime, timedelta, timezone

        results = wl.check_watches(watch_id, limit=limit)
        now = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M JST")
        return {"checked_at": now, "results": results}

    return _safe(run)


if __name__ == "__main__":
    if _transport == "http":
        # Stateless MCP requests recover cleanly after Railway sleeps.
        # Disable access logs to avoid logging OAuth callback query strings.
        mcp.run(
            transport="http", host="0.0.0.0", port=_remote.port, path="/mcp",
            stateless_http=True, json_response=True, show_banner=False,
            uvicorn_config={"access_log": False},
        )
    else:
        mcp.run()

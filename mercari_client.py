"""Mercari JP API client + helpers for the Mercari MCP server.

Wraps api.mercari.jp (search + item detail) with:
- native search filters (priceMin/priceMax, sort/order/status)
- early-stop pagination (never walks every page like ``mercari.search()`` does)
- keyword / exclude normalisation (EN <-> JP) and accessory auto-exclude
- small thread-safe in-memory TTL cache
- safe item-detail parsing (the vendored ``getItemInfo`` parser crashes on
  some responses, so we parse the raw JSON ourselves)
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from math import ceil, floor
from typing import Any, Iterable

import patches  # noqa: F401  (DPoP ES256 zero-pad fix + retry) -- import first
import mercari.mercari as _m

JST = timezone(timedelta(hours=9))
ITEM_PAGE = "https://jp.mercari.com/item/"
SEARCH_URL = _m.searchURL
DETAIL_URL = _m.itemInfoURL

SORT_MAP = {
    "score": "SORT_SCORE",
    "price": "SORT_PRICE",
    "created": "SORT_CREATED_TIME",
    "likes": "SORT_NUM_LIKES",
    "default": "SORT_DEFAULT",
}
ORDER_MAP = {"asc": "ORDER_ASC", "desc": "ORDER_DESC"}
STATUS_MAP = {
    "on_sale": "STATUS_ON_SALE",
    "sold_out": "STATUS_SOLD_OUT",
    "all": "STATUS_DEFAULT",
}

# Terms that almost never describe the product itself (accessories / junk).
ACCESSORY_EXCLUDES_JP = [
    "ケース",
    "カバー",
    "フィルム",
    "保護フィルム",
    "ストラップ",
    "充電器",
    "ケーブル",
    "ジャンク",
    "訳あり",
    "難あり",
    "空箱",
    "箱のみ",
]

# Common English exclude words -> Japanese equivalent (Mercari titles are JP).
EN_JP_EXCLUDE = {
    "junk": "ジャンク",
    "case": "ケース",
    "cover": "カバー",
    "film": "フィルム",
    "protector": "保護フィルム",
    "strap": "ストラップ",
    "charger": "充電器",
    "cable": "ケーブル",
    "cracked": "割れ",
    "broken": "故障",
    "forparts": "部品取り",
    "parts": "部品取り",
    "scratches": "傷あり",
    "translation": "翻訳",
}


class MercariError(RuntimeError):
    """Raised for invalid arguments or unparseable API responses."""


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------

_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 512


def cache_ttl(default: float = 300.0) -> float:
    """TTL (seconds) from MERCARI_CACHE_TTL; 0 disables the cache."""
    raw = os.environ.get("MERCARI_CACHE_TTL")
    if raw is None:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _cache_key(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


def _cache_get(key: str) -> Any:
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if not hit:
            return None
        expires, value = hit
        if expires < time.time():
            _CACHE.pop(key, None)
            return None
        return value


def _cache_set(key: str, value: Any, ttl: float) -> None:
    if ttl <= 0:
        return
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            now = time.time()
            for k in [k for k, (exp, _) in _CACHE.items() if exp < now]:
                _CACHE.pop(k, None)
            if len(_CACHE) >= _CACHE_MAX:  # still full -> drop oldest half
                for k in list(_CACHE)[: _CACHE_MAX // 2]:
                    _CACHE.pop(k, None)
        _CACHE[key] = (time.time() + ttl, value)


def clear_cache() -> int:
    """Drop everything cached; returns how many entries were removed."""
    with _CACHE_LOCK:
        n = len(_CACHE)
        _CACHE.clear()
        return n


def cache_stats() -> dict[str, Any]:
    with _CACHE_LOCK:
        now = time.time()
        live = sum(1 for exp, _ in _CACHE.values() if exp >= now)
        return {"entries": len(_CACHE), "alive": live, "ttl": cache_ttl()}


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------


def canon(text: str) -> str:
    """Lowercase, NFKC, whitespace-free form used for substring matching."""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"\s+", "", s)


def _int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _iso(ts: Any) -> str | None:
    n = _int(ts)
    if n is None:
        return None
    try:
        return datetime.fromtimestamp(n, tz=JST).strftime("%Y-%m-%d %H:%M JST")
    except (OverflowError, OSError, ValueError):
        return None


def _age_days(ts: Any, now: float | None = None) -> int | None:
    n = _int(ts)
    if n is None:
        return None
    return int(((now or time.time()) - n) // 86400)


def _pick(value: str, mapping: dict[str, str], field: str) -> str:
    key = str(value or "").strip().lower()
    if key not in mapping:
        raise MercariError(
            f"{field}=[{value}] tidak dikenal; pilih salah satu: {', '.join(mapping)}"
        )
    return mapping[key]


def _choice_name(value: str, mapping: dict[str, str], field: str) -> str:
    """Normalise a user-facing choice name (validates against mapping)."""
    key = str(value or "").strip().lower()
    if key not in mapping:
        raise MercariError(
            f"{field}=[{value}] tidak dikenal; pilih salah satu: {', '.join(mapping)}"
        )
    return key


def build_excludes(
    keyword: str,
    exclude_keywords: str = "",
    exclude_accessories: bool = False,
) -> list[str]:
    """Expand, de-duplicate and sanitise the exclude list.

    - English exclude words get their Japanese counterpart (``junk`` -> ``ジャンク``)
    - ``exclude_accessories`` adds common accessory/junk terms, unless that term
      is part of the keyword itself (searching for a case stays possible)
    - an exclude token that appears inside the keyword is dropped (it would
      filter out every result)
    """
    keyword_canon = canon(keyword)
    out: list[str] = []
    seen: set[str] = set()

    def add(term: str) -> None:
        term = term.strip()
        if not term:
            return
        c = canon(term)
        if c in seen:
            return
        seen.add(c)
        out.append(term)

    for token in (exclude_keywords or "").split():
        add(token)
        jp = EN_JP_EXCLUDE.get(token.lower())
        if jp:
            add(jp)

    if exclude_accessories:
        for term in ACCESSORY_EXCLUDES_JP:
            if canon(term) not in keyword_canon:
                add(term)

    return [t for t in out if canon(t) not in keyword_canon]


def item_matches(
    name: str,
    keyword: str,
    excludes: Iterable[str],
    strict: bool = True,
) -> bool:
    """True if the listing name passes the keyword/exclude post-filter."""
    cname = canon(name)
    if strict:
        for token in keyword.split():
            if canon(token) not in cname:
                return False
    for term in excludes:
        c = canon(term)
        if c and c in cname:
            return False
    return True


def parse_item_id(value: str) -> str:
    """Accept a bare item id or a jp.mercari.com/item/<id> URL."""
    s = (value or "").strip()
    if not s:
        raise MercariError("item kosong; beri item id (mis. m123...) atau URL")
    m = re.search(r"/item/([A-Za-z0-9]+)", s)
    if m:
        return m.group(1)
    s = s.rstrip("/")
    if re.fullmatch(r"[A-Za-z0-9]{5,32}", s):
        return s
    raise MercariError(f"item id/URL tidak valid: {value!r}")


def price_stats(prices: Iterable[int]) -> dict[str, Any] | None:
    """Summary stats (JPY) over a list of prices."""
    vals = sorted(p for p in prices if p is not None)
    if not vals:
        return None

    def pct(q: float) -> int:
        k = (len(vals) - 1) * q
        lo, hi = floor(k), ceil(k)
        if lo == hi:
            return vals[int(k)]
        return int(round(vals[lo] * (hi - k) + vals[hi] * (k - lo)))

    return {
        "count": len(vals),
        "min": vals[0],
        "p10": pct(0.10),
        "p25": pct(0.25),
        "median": pct(0.50),
        "p75": pct(0.75),
        "p90": pct(0.90),
        "max": vals[-1],
        "mean": int(round(sum(vals) / len(vals))),
    }


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------


def _parse_search(resp: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    items = resp.get("items") or []
    meta = resp.get("meta") or {}
    token = meta.get("nextPageToken") or None
    return items, token


def _search_page(
    *,
    keyword: str,
    exclude_api: str,
    min_price: int | None,
    max_price: int | None,
    sort_api: str,
    order_api: str,
    status_api: str,
    page_token: str,
    page_size: int = 120,
) -> tuple[list[dict[str, Any]], str | None]:
    sid = f"MERCARI_BOT_{uuid.uuid4()}"
    cond: dict[str, Any] = {
        "keyword": keyword,
        "sort": sort_api,
        "order": order_api,
        "status": [status_api],
    }
    if exclude_api:
        cond["excludeKeyword"] = exclude_api
    if min_price is not None:
        cond["priceMin"] = str(int(min_price))
    if max_price is not None:
        cond["priceMax"] = str(int(max_price))

    payload = {
        "userId": sid,
        "pageSize": page_size,
        "pageToken": page_token,
        "searchSessionId": sid,
        "indexRouting": "INDEX_ROUTING_UNSPECIFIED",
        "searchCondition": cond,
        "withAuction": True,
        "defaultDatasets": ["DATASET_TYPE_MERCARI", "DATASET_TYPE_BEYOND"],
    }
    return _m.fetch(SEARCH_URL, payload, _parse_search)


def _norm_search_item(raw: dict[str, Any]) -> dict[str, Any]:
    iid = str(raw.get("id") or "")
    thumbs = raw.get("thumbnails") or []
    created = _int(raw.get("created"))
    return {
        "id": iid,
        "name": raw.get("name") or "",
        "price": _int(raw.get("price")),
        "url": ITEM_PAGE + iid,
        "image": thumbs[0] if thumbs else None,
        "status": raw.get("status") or None,
        "created_at": _iso(created),
        "listed_days_ago": _age_days(created),
        "auction": bool(raw.get("auction")),
    }


def search_items(
    keyword: str,
    *,
    exclude_keywords: str = "",
    min_price: int | None = None,
    max_price: int | None = None,
    limit: int = 20,
    sort: str = "score",
    order: str = "desc",
    status: str = "on_sale",
    exclude_accessories: bool = False,
    strict_match: bool = True,
    max_pages: int | None = None,
) -> dict[str, Any]:
    """Search active/sold listings; stops as soon as ``limit`` items matched.

    Returns ``{"items": [...], "pages_fetched": n, "query": {...}}``.
    Raises MercariError on bad arguments; API/network errors bubble up.
    """
    keyword = (keyword or "").strip()
    if not keyword:
        raise MercariError("keyword wajib diisi")
    if min_price is not None and min_price < 0:
        raise MercariError("min_price tidak boleh negatif")
    if max_price is not None and max_price < 0:
        raise MercariError("max_price tidak boleh negatif")
    if min_price is not None and max_price is not None and min_price > max_price:
        raise MercariError("min_price > max_price")
    limit = max(1, min(int(limit), 500))

    sort_key = _choice_name(sort, SORT_MAP, "sort")
    order_key = _choice_name(order, ORDER_MAP, "order")
    status_key = _choice_name(status, STATUS_MAP, "status")

    excludes = build_excludes(keyword, exclude_keywords, exclude_accessories)
    # Send the same excludes to the API (it matches excludeKeyword natively);
    # the local post-filter below is the actual guarantee.
    exclude_api = " ".join(excludes)

    if max_pages is None:
        max_pages = min(10, max(2, ceil(limit / 120) + 2))
    max_pages = max(1, min(int(max_pages), 10))

    cache_key = _cache_key(
        {
            "fn": "search",
            "keyword": keyword,
            "excludes": excludes,
            "strict": strict_match,
            "min_price": min_price,
            "max_price": max_price,
            "limit": limit,
            "sort": sort_key,
            "order": order_key,
            "status": status_key,
            "max_pages": max_pages,
        }
    )
    hit = _cache_get(cache_key)
    if hit is not None:
        return hit

    items_out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    page_token: str | None = "v1:0"
    pages = 0

    while page_token and pages < max_pages and len(items_out) < limit:
        raw_items, next_token = _search_page(
            keyword=keyword,
            exclude_api=exclude_api,
            min_price=min_price,
            max_price=max_price,
            sort_api=SORT_MAP[sort_key],
            order_api=ORDER_MAP[order_key],
            status_api=STATUS_MAP[status_key],
            page_token=page_token,
        )
        pages += 1
        if not raw_items:
            break
        for raw in raw_items:
            item = _norm_search_item(raw)
            iid = item["id"]
            if not iid or iid in seen_ids:
                continue
            if not item_matches(item["name"], keyword, excludes, strict=strict_match):
                continue
            seen_ids.add(iid)
            items_out.append(item)
            if len(items_out) >= limit:
                break
        page_token = next_token

    result = {
        "query": {
            "keyword": keyword,
            "exclude_keywords": excludes,
            "min_price": min_price,
            "max_price": max_price,
            "sort": sort_key,
            "order": order_key,
            "status": status_key,
            "strict_match": strict_match,
        },
        "count": len(items_out),
        "pages_fetched": pages,
        "items": items_out,
    }
    _cache_set(cache_key, result, cache_ttl())
    return result


# --------------------------------------------------------------------------
# item detail
# --------------------------------------------------------------------------

_DETAIL_FLAGS = {
    "include_item_attributes": True,
    "include_product_page_component": True,
    "include_non_ui_item_attributes": True,
    "include_donation": True,
    "include_offer_like_coupon_display": True,
    "include_offer_coupon_display": True,
    "include_item_attributes_sections": True,
    "include_auction": True,
}


def _parse_detail(resp: dict[str, Any]) -> dict[str, Any]:
    return resp.get("data") or {}


def _seller_block(s: dict[str, Any]) -> dict[str, Any]:
    ratings = s.get("ratings") or {}
    good = _int(ratings.get("good")) or 0
    normal = _int(ratings.get("normal")) or 0
    bad = _int(ratings.get("bad")) or 0
    total = good + normal + bad
    return {
        "id": str(s.get("id")) if s.get("id") is not None else None,
        "name": s.get("name"),
        "ratings": {"good": good, "normal": normal, "bad": bad, "total": total},
        "bad_ratio_pct": round(bad / total * 100, 2) if total else None,
        "num_sell_items": _int(s.get("num_sell_items")),
        "num_ratings": _int(s.get("num_ratings")),
        "score": _int(s.get("score")),
        "star_rating_score": s.get("star_rating_score"),
        "quick_shipper": bool(s.get("quick_shipper")),
        "is_official": bool(s.get("is_official")),
        "is_inactive": bool(s.get("is_inactive")),
        "is_blocked": bool(s.get("is_blocked")),
        "member_since": _iso(s.get("created")),
    }


def _attributes_block(attrs: Any) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not isinstance(attrs, list):
        return out
    for attr in attrs:
        if not isinstance(attr, dict):
            continue
        label = (attr.get("text") or "").strip()
        if not label or label in ("photo_description",):
            continue
        vals = [
            (v.get("text") or "").strip()
            for v in (attr.get("values") or [])
            if isinstance(v, dict) and (v.get("text") or "").strip()
        ]
        if vals:
            out[label] = vals
    return out


def normalize_detail(d: dict[str, Any]) -> dict[str, Any]:
    """Turn the raw /items/get ``data`` object into a compact, safe dict."""
    iid = str(d.get("id") or "")
    cond = d.get("item_condition") or {}
    brand = d.get("item_brand") or {}
    cat = d.get("item_category") or {}
    parents = [
        (p.get("name") or "")
        for p in (d.get("parent_categories_ntiers") or [])
        if isinstance(p, dict)
    ]
    cat_path = " > ".join([x for x in parents if x] + [cat.get("name") or ""]).strip(" >")
    ship_payer = d.get("shipping_payer") or {}
    ship_method = d.get("shipping_method") or {}
    ship_from = d.get("shipping_from_area") or {}
    ship_duration = d.get("shipping_duration") or {}
    ship_class = d.get("shipping_class") or {}
    photos = d.get("photos") or []
    desc = (d.get("description") or "").strip()
    if len(desc) > 2000:
        desc = desc[:2000] + "…"
    created = _int(d.get("created"))

    out: dict[str, Any] = {
        "id": iid,
        "name": d.get("name") or "",
        "price": _int(d.get("price")),
        "url": ITEM_PAGE + iid,
        "status": d.get("status") or None,
        "condition": (cond.get("name") or None),
        "condition_note": (cond.get("subname") or None),
        "brand": (brand.get("name") or None),
        "category": cat_path or None,
        "description": desc,
        "seller": _seller_block(d.get("seller") or {}),
        "shipping": {
            "payer": ship_payer.get("name") or None,
            "method": ship_method.get("name") or None,
            "from_area": ship_from.get("name") or None,
            "duration": ship_duration.get("name") or None,
            "fee_jpy": _int(ship_class.get("total_fee")),
        },
        "likes": _int(d.get("num_likes")) or 0,
        "comments": _int(d.get("num_comments")) or 0,
        "offerable": bool(d.get("is_offerable")),
        "shop_item": str(d.get("is_shop_item") or "no"),
        "photos": photos[:5],
        "attributes": _attributes_block(d.get("item_attributes")),
        "created_at": _iso(created),
        "listed_days_ago": _age_days(created),
        "updated_at": _iso(d.get("updated")),
        "auction": d.get("auction_info") or None,
    }
    return out


def get_item_detail(item: str) -> dict[str, Any]:
    """Fetch one item's full detail (accepts item id or product URL)."""
    iid = parse_item_id(item)
    key = _cache_key({"fn": "detail", "id": iid})
    hit = _cache_get(key)
    if hit is not None:
        return hit

    data = {"id": iid, "country_code": "US", **_DETAIL_FLAGS}
    raw = _m.fetch(DETAIL_URL, data, _parse_detail, method="GET")
    if not raw:
        raise MercariError(f"item {iid} tidak ditemukan")
    out = normalize_detail(raw)
    _cache_set(key, out, cache_ttl() * 3)
    return out


def _detail_or_none(item_id: str) -> dict[str, Any] | None:
    try:
        return get_item_detail(item_id)
    except Exception:
        return None


# --------------------------------------------------------------------------
# seller check
# --------------------------------------------------------------------------


def assess_seller(seller: dict[str, Any]) -> dict[str, Any]:
    """Risk read of a seller block produced by ``_seller_block``."""
    ratings = seller.get("ratings") or {}
    total = ratings.get("total") or 0
    bad = ratings.get("bad") or 0
    bad_ratio = (bad / total) if total else 0.0
    flags: list[str] = []

    if seller.get("is_blocked"):
        flags.append("akun diblokir Mercari")
    if seller.get("is_inactive"):
        flags.append("akun tidak aktif")
    if total == 0:
        level = "unknown"
        flags.append("belum ada rating")
    elif bad_ratio >= 0.10 or bad >= 5:
        level = "high"
        flags.append(f"{bad} rating buruk ({bad_ratio * 100:.1f}% dari {total})")
    elif bad_ratio >= 0.03 or (bad >= 1 and total < 10):
        level = "medium"
        flags.append(f"{bad} rating buruk ({bad_ratio * 100:.1f}% dari {total})")
    elif total < 5:
        level = "low"
        flags.append(f"baru {total} rating — data terbatas")
    else:
        level = "low"

    if seller.get("quick_shipper"):
        flags.append("quick shipper")
    if seller.get("is_official"):
        flags.append("akun official")

    return {
        "level": level,
        "bad_ratio_pct": round(bad_ratio * 100, 2) if total else None,
        "total_ratings": total,
        "flags": flags,
    }


def seller_check(item: str) -> dict[str, Any]:
    """Seller profile + risk read for the seller of a given item."""
    detail = get_item_detail(item)
    seller = detail["seller"]
    return {
        "item": {
            "id": detail["id"],
            "name": detail["name"],
            "price": detail["price"],
            "condition": detail["condition"],
            "url": detail["url"],
        },
        "seller": seller,
        "assessment": assess_seller(seller),
    }


# --------------------------------------------------------------------------
# price check (sold comps)
# --------------------------------------------------------------------------


def price_check(
    keyword: str,
    *,
    exclude_keywords: str = "",
    min_price: int | None = None,
    max_price: int | None = None,
    sample_size: int = 240,
    compare_price: int | None = None,
    exclude_accessories: bool = False,
    strict_match: bool = True,
    max_age_days: int | None = 365,
) -> dict[str, Any]:
    """Market-price read from SOLD_OUT listings.

    Pulls up to ``sample_size`` sold listings (newest-first) and reports price
    stats, optionally judging ``compare_price`` against them.
    """
    sample_size = max(30, min(int(sample_size), 480))
    res = search_items(
        keyword,
        exclude_keywords=exclude_keywords,
        min_price=min_price,
        max_price=max_price,
        limit=sample_size,
        sort="created",
        order="desc",
        status="sold_out",
        exclude_accessories=exclude_accessories,
        strict_match=strict_match,
        max_pages=ceil(sample_size / 120),
    )
    items = res["items"]
    prices_all = [it["price"] for it in items if it["price"] is not None]

    used_window = None
    prices_used = prices_all
    if max_age_days is not None:
        recent = [
            it["price"]
            for it in items
            if it["price"] is not None
            and it["listed_days_ago"] is not None
            and it["listed_days_ago"] <= max_age_days
        ]
        if len(recent) >= 15:
            prices_used = recent
            used_window = max_age_days
        elif prices_all:
            used_window = None

    stats = price_stats(prices_used)
    out: dict[str, Any] = {
        "query": {
            "keyword": keyword,
            "exclude_keywords": res["query"]["exclude_keywords"],
            "min_price": min_price,
            "max_price": max_price,
            "strict_match": strict_match,
        },
        "status": "sold_out",
        "sample": {
            "fetched": len(items),
            "prices_used": len(prices_used),
            "window_days": used_window,
            "pages_fetched": res["pages_fetched"],
        },
        "stats": stats,
    }

    if compare_price is not None and stats and prices_used:
        below = sum(1 for p in prices_used if p < compare_price)
        out["assessment"] = {
            "compare_price": int(compare_price),
            "percentile": round(below / len(prices_used) * 100, 1),
            "cheaper_than_pct": round(below / len(prices_used) * 100, 1),
            "vs_median_pct": round(
                (compare_price - stats["median"]) / stats["median"] * 100, 1
            )
            if stats["median"]
            else None,
            "verdict": _price_verdict(compare_price, stats),
        }

    examples = sorted(
        [it for it in items if it["price"] is not None], key=lambda x: x["price"]
    )[:5]
    out["examples"] = [
        {
            "name": it["name"],
            "price": it["price"],
            "url": it["url"],
            "created_at": it["created_at"],
        }
        for it in examples
    ]
    return out


def _price_verdict(compare_price: int, stats: dict[str, Any]) -> str:
    med = stats.get("median")
    if not med:
        return "tidak cukup data"
    vs = (compare_price - med) / med * 100
    if vs <= -20:
        return "di bawah pasar (murah)"
    if vs <= -7:
        return "agak di bawah median"
    if vs < 7:
        return "wajar (sekitar median)"
    if vs < 20:
        return "agak di atas median"
    return "di atas pasar (mahal)"


# --------------------------------------------------------------------------
# search summary (enriched)
# --------------------------------------------------------------------------


def search_summary(
    keyword: str,
    *,
    exclude_keywords: str = "",
    min_price: int | None = None,
    max_price: int | None = None,
    limit: int = 60,
    exclude_accessories: bool = False,
    strict_match: bool = True,
    enrich_top: int = 10,
) -> dict[str, Any]:
    """Search + price stats + cheapest listings, enriched with item condition."""
    limit = max(1, min(int(limit), 300))
    enrich_top = max(0, min(int(enrich_top), 30))
    res = search_items(
        keyword,
        exclude_keywords=exclude_keywords,
        min_price=min_price,
        max_price=max_price,
        limit=limit,
        sort="price",
        order="asc",
        status="on_sale",
        exclude_accessories=exclude_accessories,
        strict_match=strict_match,
        max_pages=min(10, max(2, ceil(limit / 120) + 2)),
    )
    items = res["items"]
    stats = price_stats(it["price"] for it in items if it["price"] is not None)
    cheapest = sorted(
        [it for it in items if it["price"] is not None], key=lambda x: x["price"]
    )[:5]

    by_condition: list[dict[str, Any]] | None = None
    if enrich_top and items:
        cand = sorted(
            [it for it in items if it["price"] is not None], key=lambda x: x["price"]
        )[:enrich_top]
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(cand)))) as pool:
            details = list(pool.map(lambda it: _detail_or_none(it["id"]), cand))
        groups: dict[str, dict[str, Any]] = {}
        for it, det in zip(cand, details):
            cond = (det or {}).get("condition") or "unknown"
            g = groups.setdefault(cond, {"condition": cond, "prices": [], "cheapest": it})
            g["prices"].append(it["price"])
            if it["price"] < (g["cheapest"]["price"] or 10**12):
                g["cheapest"] = it
        by_condition = []
        for g in groups.values():
            st = price_stats(g["prices"]) or {}
            by_condition.append(
                {
                    "condition": g["condition"],
                    "items_in_sample": st.get("count"),
                    "min": st.get("min"),
                    "median": st.get("median"),
                    "cheapest": {
                        "id": g["cheapest"]["id"],
                        "name": g["cheapest"]["name"],
                        "price": g["cheapest"]["price"],
                        "url": g["cheapest"]["url"],
                    },
                }
            )
        by_condition.sort(key=lambda g: g["min"] if g["min"] is not None else 10**12)

    return {
        "query": res["query"],
        "sample_size": len(items),
        "stats": stats,
        "cheapest": [
            {
                "id": it["id"],
                "name": it["name"],
                "price": it["price"],
                "url": it["url"],
                "created_at": it["created_at"],
            }
            for it in cheapest
        ],
        "by_condition": by_condition,
    }

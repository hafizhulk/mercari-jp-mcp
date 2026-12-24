"""Unit tests for the Mercari MCP helpers (no network)."""

from __future__ import annotations

import os
import time

import pytest

import mercari_client as mc
import watchlist as wl


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def test_canon_ignores_case_and_spaces():
    assert mc.canon("iPhone 15 Pro") == mc.canon("iphone15pro") == "iphone15pro"
    assert mc.canon("ｉＰｈｏｎｅ　１５") == "iphone15"  # full-width NFKC
    assert mc.canon("") == ""


def test_build_excludes_maps_english_and_dedupes():
    ex = mc.build_excludes("iPhone15 Pro 256GB", "junk case ジャンク")
    assert "ジャンク" in ex and "ケース" in ex
    # dedupe: junk + ジャンク collapse
    assert ex.count("ジャンク") == 1
    # every original token is still excluded
    assert "junk" in ex and "case" in ex


def test_build_excludes_never_excludes_keyword_terms():
    ex = mc.build_excludes("iPhone ケース", "ケース")
    assert ex == []  # excluding the keyword itself would kill every result


def test_build_excludes_accessories():
    ex = mc.build_excludes("iPhone15 Pro 256GB", "", exclude_accessories=True)
    for term in ("ケース", "カバー", "フィルム", "ジャンク"):
        assert term in ex
    assert "256GB" not in ex


def test_item_matches_strict_and_exclude():
    assert mc.item_matches("iPhone 15 Pro 256GB 美品", "iPhone15 Pro 256GB", [])
    assert not mc.item_matches("iPhone 14 Pro 256GB", "iPhone15 Pro 256GB", [])
    assert not mc.item_matches("iPhone 15 Pro 256GB ケース付", "iPhone15 Pro 256GB", ["ケース"])
    # strict=False trusts the API relevance
    assert mc.item_matches("iPhone 15 Pro 本体", "iPhone15 Pro 256GB", [], strict=False)


def test_parse_item_id():
    assert mc.parse_item_id("m62744854996") == "m62744854996"
    assert mc.parse_item_id("https://jp.mercari.com/item/m62744854996?ref=foo") == "m62744854996"
    assert mc.parse_item_id("  https://jp.mercari.com/item/m123/  ") == "m123"
    with pytest.raises(mc.MercariError):
        mc.parse_item_id("")
    with pytest.raises(mc.MercariError):
        mc.parse_item_id("https://example.com/nothing")


def test_price_stats():
    prices = [100, 200, 300, 400, 500, 600, 700, 800, 900, 1000]
    st = mc.price_stats(prices)
    assert st["count"] == 10
    assert st["min"] == 100 and st["max"] == 1000
    assert st["median"] == 550
    assert st["p25"] == 325 and st["p75"] == 775
    assert st["mean"] == 550
    assert mc.price_stats([]) is None


def test_price_verdict():
    stats = {"median": 100000}
    assert "murah" in mc._price_verdict(70000, stats)
    assert "wajar" in mc._price_verdict(101000, stats)
    assert "mahal" in mc._price_verdict(150000, stats)


# --------------------------------------------------------------------------
# detail parsing
# --------------------------------------------------------------------------

RAW_DETAIL = {
    "id": "m123",
    "name": "iPhone 15 Pro 256GB",
    "price": "88000",
    "status": "on_sale",
    "description": "desc",
    "item_condition": {"id": 3, "name": "目立った傷や汚れなし", "subname": "sub"},
    "item_brand": {"id": 1, "name": "Apple"},
    "item_category": {"id": 859, "name": "スマートフォン本体"},
    "parent_categories_ntiers": [{"id": 7, "name": "スマホ・タブレット・パソコン"}],
    "shipping_payer": {"name": "送料込み(出品者負担)"},
    "shipping_method": {"name": "ゆうゆうメルカリ便"},
    "shipping_from_area": {"name": "東京都"},
    "shipping_duration": {"name": "4~7日で発送"},
    "shipping_class": {"total_fee": 600},
    "seller": {
        "id": 286487765,
        "name": "mitakatekano",
        "ratings": {"good": 268, "normal": 2, "bad": 0},
        "num_sell_items": 174,
        "num_ratings": 270,
        "score": 100,
        "quick_shipper": True,
        "is_official": False,
        "created": 1500000000,
    },
    "num_likes": "52",
    "num_comments": "0",
    "is_offerable": False,
    "photos": ["https://img/1.jpg", "https://img/2.jpg"],
    "item_attributes": [
        {"text": "色", "values": [{"text": "グレイ系"}]},
        {"text": "photo_description", "values": [{"text": ""}]},
    ],
    "created": 1797778385,
    "updated": 1798094697,
    "auction_info": None,
}


def test_normalize_detail():
    d = mc.normalize_detail(RAW_DETAIL)
    assert d["id"] == "m123"
    assert d["price"] == 88000
    assert d["url"].endswith("/item/m123")
    assert d["condition"] == "目立った傷や汚れなし"
    assert d["brand"] == "Apple"
    assert d["category"] == "スマホ・タブレット・パソコン > スマートフォン本体"
    assert d["shipping"]["method"] == "ゆうゆうメルカリ便"
    assert d["shipping"]["fee_jpy"] == 600
    assert d["seller"]["name"] == "mitakatekano"
    assert d["seller"]["ratings"]["total"] == 270
    assert d["seller"]["bad_ratio_pct"] == 0.0
    assert d["likes"] == 52
    assert d["attributes"] == {"色": ["グレイ系"]}
    assert d["created_at"] and d["created_at"].endswith("JST")
    assert d["description"] == "desc"


def test_seller_assessment_levels():
    base = {
        "ratings": {"good": 50, "normal": 1, "bad": 0, "total": 51},
        "quick_shipper": False,
        "is_official": False,
        "is_inactive": False,
        "is_blocked": False,
    }
    assert mc.assess_seller(base)["level"] == "low"

    bad = dict(base, ratings={"good": 40, "normal": 1, "bad": 10, "total": 51})
    assert mc.assess_seller(bad)["level"] == "high"

    mid = dict(base, ratings={"good": 48, "normal": 0, "bad": 2, "total": 50})
    assert mc.assess_seller(mid)["level"] == "medium"

    fresh = dict(base, ratings={"good": 0, "normal": 0, "bad": 0, "total": 0})
    assert mc.assess_seller(fresh)["level"] == "unknown"


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------


def test_cache_ttl(monkeypatch):
    monkeypatch.setenv("MERCARI_CACHE_TTL", "60")
    mc.clear_cache()
    mc._cache_set("k", {"v": 1}, 60)
    assert mc._cache_get("k") == {"v": 1}
    mc._cache_set("k2", {"v": 2}, 0.05)
    time.sleep(0.12)
    assert mc._cache_get("k2") is None
    assert mc.clear_cache() >= 1


def test_cache_disabled_when_ttl_zero(monkeypatch):
    monkeypatch.setenv("MERCARI_CACHE_TTL", "0")
    mc._cache_set("k0", {"v": 1}, mc.cache_ttl())
    assert mc._cache_get("k0") is None


# --------------------------------------------------------------------------
# watchlist
# --------------------------------------------------------------------------


def _fake_search(results):
    """Build a fake search_items returning given item lists per call."""
    calls = {"n": 0}

    def fake(keyword, **kwargs):
        items = results[min(calls["n"], len(results) - 1)]
        calls["n"] += 1
        return {
            "query": {"keyword": keyword},
            "count": len(items),
            "pages_fetched": 1,
            "items": items,
        }

    return fake


ITEM_A = {"id": "m1", "name": "iPhone15 Pro 256GB A", "price": 100000, "url": "u1"}
ITEM_B = {"id": "m2", "name": "iPhone15 Pro 256GB B", "price": 120000, "url": "u2"}
ITEM_C = {"id": "m3", "name": "iPhone15 Pro 256GB C", "price": 130000, "url": "u3"}


def test_watchlist_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("MERCARI_MCP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(mc, "search_items", _fake_search([[ITEM_A, ITEM_B], [ITEM_A, ITEM_C]]))

    w = wl.add_watch("iPhone15 Pro 256GB", max_price=150000, name="test watch")
    assert w["id"].startswith("w_")
    assert wl.list_watches()[0]["id"] == w["id"]
    assert wl.list_watches()[0]["tracked_items"] == 0

    # first check = baseline
    r1 = wl.check_watches()[0]
    assert r1["baseline"] is True
    assert r1["new_count"] == 0

    # second check: m3 is new, m2 gone, m1 same
    r2 = wl.check_watches()[0]
    assert r2["baseline"] is False
    assert [it["id"] for it in r2["new_items"]] == ["m3"]

    # third check: m2 back with a lower price -> new item + price drop on m3? (m3 absent)
    monkeypatch.setattr(
        mc, "search_items", _fake_search([[ITEM_A, {"id": "m2", "name": "x", "price": 100000, "url": "u2"}]])
    )
    r3 = wl.check_watches()[0]
    assert r3["baseline"] is False
    ids = [it["id"] for it in r3["new_items"]]
    assert ids == []  # m2 was seen before (still in seen map) -> not new
    drops = {d["id"]: d for d in r3["price_drops"]}
    assert drops["m2"]["old_price"] == 120000 and drops["m2"]["new_price"] == 100000

    assert wl.remove_watch(w["id"]) is True
    assert wl.remove_watch(w["id"]) is False
    assert wl.list_watches() == []


def test_watch_check_unknown_id(tmp_path, monkeypatch):
    monkeypatch.setenv("MERCARI_MCP_DATA_DIR", str(tmp_path))
    with pytest.raises(mc.MercariError):
        wl.check_watches("w_nope")


def test_watch_add_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("MERCARI_MCP_DATA_DIR", str(tmp_path))
    with pytest.raises(mc.MercariError):
        wl.add_watch("   ")
    with pytest.raises(mc.MercariError):
        wl.add_watch("x", min_price=5000, max_price=1000)

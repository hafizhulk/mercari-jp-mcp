"""Persistent watchlist for the Mercari MCP server.

Watches live in ``$MERCARI_MCP_DATA_DIR/watchlist.json`` (default
``~/.local/share/mercari-mcp``).  A watch is a saved search; ``check`` compares
the current top listings with what was seen on the previous run and reports
new listings and price drops.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import mercari_client as mc

JST = timezone(timedelta(hours=9))
_LOCK = threading.Lock()
_PRUNE_AFTER_DAYS = 30
_SEEN_CAP = 2000


def _data_dir() -> str:
    return os.environ.get("MERCARI_MCP_DATA_DIR") or os.path.expanduser(
        "~/.local/share/mercari-mcp"
    )


def _watch_file() -> str:
    return os.path.join(_data_dir(), "watchlist.json")


def _iso(ts: Any) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=JST).strftime("%Y-%m-%d %H:%M JST")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _load() -> dict[str, Any]:
    try:
        with open(_watch_file(), encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        data = {}
    except (json.JSONDecodeError, OSError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("watches"), list):
        data["watches"] = []
    return data


def _save(data: dict[str, Any]) -> None:
    d = _data_dir()
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".watchlist.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, _watch_file())
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _public(w: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": w.get("id"),
        "name": w.get("name") or w.get("keyword"),
        "keyword": w.get("keyword"),
        "exclude_keywords": w.get("exclude_keywords", ""),
        "min_price": w.get("min_price"),
        "max_price": w.get("max_price"),
        "exclude_accessories": bool(w.get("exclude_accessories")),
        "tracked_items": len(w.get("seen") or {}),
        "created_at": _iso(w.get("created_at")),
        "last_checked": _iso(w.get("last_checked")),
        "note": w.get("note", ""),
    }


def add_watch(
    keyword: str,
    *,
    exclude_keywords: str = "",
    min_price: int | None = None,
    max_price: int | None = None,
    exclude_accessories: bool = False,
    name: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    keyword = (keyword or "").strip()
    if not keyword:
        raise mc.MercariError("keyword wajib diisi")
    if min_price is not None and min_price < 0:
        raise mc.MercariError("min_price tidak boleh negatif")
    if max_price is not None and max_price < 0:
        raise mc.MercariError("max_price tidak boleh negatif")
    if min_price is not None and max_price is not None and min_price > max_price:
        raise mc.MercariError("min_price > max_price")

    with _LOCK:
        data = _load()
        watch = {
            "id": "w_" + secrets.token_hex(4),
            "name": (name or keyword).strip(),
            "keyword": keyword,
            "exclude_keywords": (exclude_keywords or "").strip(),
            "min_price": int(min_price) if min_price is not None else None,
            "max_price": int(max_price) if max_price is not None else None,
            "exclude_accessories": bool(exclude_accessories),
            "note": note or "",
            "created_at": int(time.time()),
            "last_checked": None,
            "seen": {},
        }
        data["watches"].append(watch)
        _save(data)
        return _public(watch)


def list_watches() -> list[dict[str, Any]]:
    with _LOCK:
        data = _load()
        return [_public(w) for w in data["watches"]]


def remove_watch(watch_id: str) -> bool:
    watch_id = (watch_id or "").strip()
    with _LOCK:
        data = _load()
        before = len(data["watches"])
        data["watches"] = [w for w in data["watches"] if w.get("id") != watch_id]
        if len(data["watches"]) == before:
            return False
        _save(data)
        return True


def check_watches(
    watch_id: str | None = None,
    *,
    limit: int = 60,
) -> list[dict[str, Any]]:
    """Run the saved searches and report new listings / price drops."""
    limit = max(1, min(int(limit), 200))
    with _LOCK:
        data = _load()

    targets = data["watches"]
    if watch_id:
        targets = [w for w in targets if w.get("id") == watch_id]
        if not targets:
            raise mc.MercariError(f"watch {watch_id!r} tidak ditemukan")

    results: list[dict[str, Any]] = []
    now = int(time.time())

    with _LOCK:
        for w in targets:
            res: dict[str, Any] = {
                "watch_id": w.get("id"),
                "name": w.get("name") or w.get("keyword"),
                "keyword": w.get("keyword"),
                "baseline": False,
                "items_checked": 0,
                "new_count": 0,
                "new_items": [],
                "price_drops": [],
                "error": None,
            }
            try:
                search = mc.search_items(
                    w["keyword"],
                    exclude_keywords=w.get("exclude_keywords", ""),
                    min_price=w.get("min_price"),
                    max_price=w.get("max_price"),
                    limit=limit,
                    sort="created",
                    order="desc",
                    status="on_sale",
                    exclude_accessories=bool(w.get("exclude_accessories")),
                    strict_match=True,
                )
            except Exception as exc:  # keep other watches running
                res["error"] = f"{type(exc).__name__}: {exc}"
                results.append(res)
                continue

            items = search["items"]
            seen: dict[str, Any] = w.setdefault("seen", {})
            first_run = len(seen) == 0
            res["baseline"] = first_run
            res["items_checked"] = len(items)

            for it in items:
                iid = it["id"]
                price = it.get("price")
                rec = seen.get(iid)
                if rec is None:
                    seen[iid] = {"price": price, "first_seen": now, "last_seen": now}
                    if not first_run:
                        res["new_items"].append(it)
                else:
                    old = rec.get("price")
                    if price is not None and old is not None and price < old:
                        res["price_drops"].append(
                            {
                                "id": iid,
                                "name": it["name"],
                                "url": it["url"],
                                "old_price": old,
                                "new_price": price,
                                "drop_pct": round((old - price) / old * 100, 1)
                                if old
                                else None,
                            }
                        )
                    rec["price"] = price if price is not None else old
                    rec["last_seen"] = now

            res["new_count"] = len(res["new_items"])
            res["new_items"] = res["new_items"][:25]

            # prune stale ids and cap the map size
            cutoff = now - _PRUNE_AFTER_DAYS * 86400
            for iid in [k for k, v in seen.items() if (v.get("last_seen") or 0) < cutoff]:
                seen.pop(iid, None)
            if len(seen) > _SEEN_CAP:
                keep = sorted(seen.items(), key=lambda kv: kv[1].get("last_seen") or 0)[
                    -_SEEN_CAP:
                ]
                w["seen"] = dict(keep)

            w["last_checked"] = now
            results.append(res)

        _save(data)

    return results

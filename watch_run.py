#!/usr/bin/env python3
"""Run the Mercari watchlist check from the command line (for cron).

Usage:
    .venv/bin/python watch_run.py [--watch-id w_xxxxxxxx] [--limit 60] [--text]

Prints JSON by default ({"checked_at": ..., "results": [...]}); with --text
prints a compact human-readable report instead.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

import watchlist as wl

JST = timezone(timedelta(hours=9))


def _text_report(payload: dict) -> str:
    lines = [f"Mercari watch check — {payload['checked_at']}"]
    if not payload["results"]:
        lines.append("(belum ada watch)")
        return "\n".join(lines)
    for r in payload["results"]:
        status = "BASELINE" if r.get("baseline") else f"{r.get('new_count', 0)} baru / {len(r.get('price_drops') or [])} turun"
        lines.append(f"- {r.get('name')} [{r.get('watch_id')}] — {r.get('items_checked', 0)} aktif, {status}")
        if r.get("error"):
            lines.append(f"  ERROR: {r['error']}")
        for it in r.get("new_items") or []:
            lines.append(f"  NEW {it.get('price')} JPY — {it.get('name')} — {it.get('url')}")
        for d in r.get("price_drops") or []:
            lines.append(
                f"  DROP {d.get('old_price')} -> {d.get('new_price')} JPY ({d.get('drop_pct')}%) — {d.get('name')} — {d.get('url')}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run Mercari watchlist check")
    ap.add_argument("--watch-id", default=None)
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--text", action="store_true", help="human-readable report instead of JSON")
    args = ap.parse_args(argv)

    results = wl.check_watches(args.watch_id, limit=args.limit)
    payload = {
        "checked_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M JST"),
        "results": results,
    }
    if args.text:
        print(_text_report(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

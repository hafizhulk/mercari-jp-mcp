# mercari-jp-mcp

MCP server for Mercari Japan (jp.mercari.com): search listings, fetch item details,
check market prices from sold listings, vet sellers and monitor saved searches.

Based on [moikdev/mercari-jp-mcp](https://github.com/moikdev/mercari-jp-mcp) (MIT),
extended with native filters, early-stop pagination, item detail, price checks,
seller checks, a watchlist and caching.

## Requirements

- Python 3.11+ (3.10 is the declared minimum; developed/tested on 3.11)
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Network access to `api.mercari.jp`

## Setup

```bash
git clone https://github.com/hafizhulk/mercari-jp-mcp.git
cd mercari-jp-mcp
uv venv
uv pip install -e ".[dev]"
```

> Do **not** use `uv run server.py` unless `uv.lock` is in sync (it is regenerated
> in this repo). `fastmcp>=3` does not work here — the project pins `fastmcp>=2.14,<3`.

## Tools

| tool | what it does |
|---|---|
| `search_mercari_jp` | search listings; params: `keyword`, `exclude_keywords`, `exclude_accessories`, `min_price`, `max_price`, `limit`, `sort` (`score`/`price`/`created`/`likes`/`default`), `order` (`asc`/`desc`), `status` (`on_sale`/`sold_out`/`all`), `strict_match`. Returns `{query, count, pages_fetched, stats, items:[{id, name, price, url, image, status, created_at, listed_days_ago, auction}]}` |
| `search_summary` | search + price stats + 5 cheapest listings + cheapest item per condition (`enrich_top`) |
| `get_item_detail` | full detail for an item id or URL: condition, description, seller (ratings), shipping, likes, photos, attributes |
| `seller_check` | seller profile for the seller of an item + risk assessment (`low`/`medium`/`high`/`unknown`) |
| `price_check` | market price stats from **sold** listings (`p10`–`p90`, median) + optional `compare_price` verdict |
| `watch_add` / `watch_list` / `watch_remove` / `watch_check` | saved-search monitor: first check stores a baseline, later checks report new listings and price drops |

Keyword handling: token matching is case- and space-insensitive (`iPhone15` ==
`iPhone 15`). English exclude words are mapped to Japanese (`junk` -> `ジャンク`,
`case` -> `ケース`, …). `exclude_accessories=true` also drops common accessory /
junk terms (`ケース カバー フィルム ストラップ 充電器 ケーブル ジャンク 訳あり 難あり 空箱 箱のみ`).

### API facts worth knowing

- Search API natively honours: `keyword`, `sort`, `order`, `status`, `priceMin`,
  `priceMax`, `excludeKeyword`. Filters such as `categoryIds`, `itemConditions`,
  `shippingPayerIds`, `brandIds`, `sellerIds`, `colorIds` are **ignored** by the API.
- `mercari.search()` walks *every* page; this server pages manually and stops as
  soon as `limit` matching items are collected (`pages_fetched` reports how many pages
  were fetched, max 10).
- Search results only carry the fields listed above; condition/seller/shipping need
  `get_item_detail`.

## Watchlist data & cron

Watches live in `$MERCARI_MCP_DATA_DIR/watchlist.json`
(default `~/.local/share/mercari-mcp/watchlist.json`).

`watch_check` (or the CLI) compares the current newest listings with what was seen
before and reports `new_items` and `price_drops`. CLI for cron:

```bash
.venv/bin/python watch_run.py            # JSON
.venv/bin/python watch_run.py --text     # human-readable
.venv/bin/python watch_run.py --watch-id w_xxxxxxxx --limit 60
```

`MERCARI_CACHE_TTL` (seconds, default 300, `0` disables) controls the in-memory
result cache; retries on 401/429/5xx/timeout are built into `patches.py`
(honours `Retry-After`, fresh DPoP token per attempt).

## Development

```bash
.venv/bin/python -m pytest -q          # unit tests (no network)
.venv/bin/python check_server.py       # live smoke test over MCP stdio (network)
```

## Integration (Claude Desktop / Hermes)

```json
{
  "mcpServers": {
    "mercari": {
      "command": "/ABS/PATH/mercari-jp-mcp/.venv/bin/python",
      "args": ["/ABS/PATH/mercari-jp-mcp/server.py"]
    }
  }
}
```

Hermes CLI: `hermes mcp add mercari -- /ABS/PATH/.venv/bin/python /ABS/PATH/server.py`

## Thanks

- [jlowin/fastmcp](https://github.com/jlowin/fastmcp)
- [marvinody/mercari](https://github.com/marvinody/mercari)

MIT license.

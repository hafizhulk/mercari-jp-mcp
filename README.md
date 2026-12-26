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
uv sync --locked --extra dev --no-install-project
```

> Use the checked-in uv lockfile: it overrides obsolete network/crypto pins in
> mercari 2.2.1. FastMCP is locked to 2.14.x; the 3.x API differs.
> Deployment uses Python 3.12. Local stdio behavior is unchanged.

## Remote MCP for ChatGPT (Railway)

The Dockerfile runs a **private, single-owner** MCP server over Streamable HTTP
at `/mcp`. All nine tools require GitHub OAuth. The server refuses to start
without the required configuration. The default local mode remains stdio.

### 1. Create the Railway service
- Sign into [Railway](https://railway.com/) and select a Free project (check
  [current limits](https://docs.railway.com/pricing/free-plan)).
- Add a GitHub service from this repository and select the branch containing
  this deployment setup. Railway auto-detects the root Dockerfile; do not
  override its start command.
- Attach a single persistent volume mounted at **`/data`**. Keep one replica;
  the volume contains both watchlist data and encrypted OAuth state.
- In **Settings → Networking → Public Networking**, generate a Railway domain.
  Call the resulting HTTPS origin `BASE_URL` (without `/mcp`).
- In the service's Deploy settings configure **Healthcheck Path** `/healthz`
  and a timeout of 120 seconds. The first deployment may fail until the OAuth
  variables and volume are configured; that is expected.

### 2. Create a GitHub OAuth App
Go to [GitHub Developer Settings → OAuth Apps](https://github.com/settings/developers),
then register a new OAuth App:
- Application name: MercariJP MCP
- Homepage URL: `BASE_URL`
- Authorization callback URL: `BASE_URL/auth/callback`

Generate a client secret. This is a GitHub **OAuth App**, not a PAT or a
GitHub App. Find your stable numeric user ID via
`https://api.github.com/users/YOUR_LOGIN` (the `id` field).

### 3. Set Railway service Variables
| Variable | Value |
|---|---|
| `MERCARI_PUBLIC_BASE_URL` | Your generated HTTPS origin, no trailing `/mcp` |
| `MERCARI_GITHUB_CLIENT_ID` | OAuth App client ID |
| `MERCARI_GITHUB_CLIENT_SECRET` | OAuth App client secret |
| `MERCARI_GITHUB_ALLOWED_USER_ID` | Your numeric GitHub account ID |
| `MERCARI_OAUTH_SIGNING_KEY` | Random secret, at least 32 characters |

Generate a strong signing key locally (do not commit or share it):

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

The Dockerfile sets `MERCARI_MCP_TRANSPORT=http`,
`MERCARI_MCP_DATA_DIR=/data/watchlist`, and `FASTMCP_HOME=/data/fastmcp`.
Railway injects `PORT` and `RAILWAY_VOLUME_MOUNT_PATH` automatically.
Do not put secrets in GitHub, URLs or the Dockerfile; enter them in Railway's
Variables UI. Keep the signing key stable across sleep/redeploy; rotating it
invalidates old tokens and encrypted OAuth state.

Deploy (or redeploy) and check:
```bash
curl -i https://YOUR_DOMAIN/healthz
# Expected HTTP 200, {"status":"ok"}
curl -i -X POST https://YOUR_DOMAIN/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
# Expected HTTP 401 without credentials (not 200).
```

### 4. Connect to ChatGPT
From ChatGPT on the web, visit [Plugins](https://chatgpt.com/plugins),
select **+ → Add custom MCP server**, then enter:
- Name: MercariJP
- Server URL: `BASE_URL/mcp`
- Authentication: OAuth (dynamic client registration, if requested).
  The GitHub OAuth credentials belong in Railway, not ChatGPT.

Create privately, review the tools and sign into GitHub as the allowed
account. Verify all nine tools are discovered; try a search and
`watch_list`. The GitHub OAuth app's callback is the server callback above;
FastMCP restricts the downstream OAuth redirects to ChatGPT's supported
callback paths.

### Operational notes
Railway Free has a monthly usage cap and may sleep when idle. The first
request can be slow while it wakes. Keep persistent storage attached to
preserve both the watchlist and OAuth sessions. Monitoring requires an
explicit `watch_check` call or separately configured scheduler; this deploy
does not create one. Confirm outbound access to `api.mercari.jp` with a
real search after deployment; provider connectivity and quotas may vary.
Do not publish this single-account server to other users.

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

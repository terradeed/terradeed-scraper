# Terradeed Scrape API

Pay-per-use web scraping, UK public data, and deterministic trading utilities for AI agents. Pay per call with x402 USDC, or use a monthly API key.

**Base mainnet · x402 · USDC · monthly API keys**

---

## Endpoints

| Endpoint | Price | Output |
|----------|-------|--------|
| `POST /scrape` | $0.01 USDC | Clean LLM-ready markdown from any URL |
| `POST /v1/scrape` | $0.01 USDC | Same scrape contract, plus optional background network capture |
| `POST /extract` | $0.05 USDC | Schema-driven structured JSON: pass fields, receive typed values |
| `GET /v1/uk/tenders` | $0.02 USDC | UK public tender notices (Find a Tender + Contracts Finder), up to 25 results |
| `GET /v1/uk/company` | $0.01 USDC | UK company profile from Companies House: status, overdue flags, SIC codes, recent filings |
| `GET /v1/uk/company/search` | $0.01 USDC | Find UK companies by name on the Companies House register, up to 20 results |
| `GET /v1/uk/rns` | $0.02 USDC | UK listed company regulatory announcements from the National Storage Mechanism, up to 25 results |
| `GET /v1/uk/grants` | free | UK grant and funding schemes from GOV.UK (OGL v3.0), filter by keyword, region and type |
| `POST /v1/trading/risk-score` | $0.01 USDC | Deterministic options risk math and a PASS or SKIP rules check. Not financial advice or a trade signal |
| `GET /v1/trading/catalysts` | $0.01 USDC | Upcoming US FOMC and CPI dates, plus recent UK RNS filings when requested |
| `POST /v1/trading/position-risk` | $0.01 USDC | Deterministic position-sizing and trade-rule math. Not financial advice or a trade signal |
| `GET /v1/trading/macro-catalysts` | $0.01 USDC | Upcoming FOMC, CPI, NFP, BoE and ticker earnings dates. Missing sources are reported honestly |
| `GET /v1/plans` | free | Monthly API-key plans and pay-per-call x402 prices |

`/scrape`, `/v1/scrape`, and `/extract` support static scraping and JS rendering via Playwright for SPAs and dynamic sites. `/v1/scrape` accepts the same body as `/scrape`. Optional `network.urls` captures matching background JSON or text responses from the rendered page.

### GET /v1/uk/tenders

$0.02 USDC per search, maximum 25 notices. Data is the public Find a Tender and Contracts Finder OCDS feeds under the Open Government Licence v3.0. The JSON body includes `licence`, `attribution`, and `sources`. Contact names, emails, and telephone numbers are removed before the response is returned.

| Query | Description |
|-------|-------------|
| `q` | Words matched against title, buyer, and description. Description text is not returned. |
| `region` | `uk` (default), `england`, `scotland`, `wales`, `northern-ireland`, or an English region such as `north-west`. Hints are approximate. |
| `updated_from` | `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SS`. Defaults to the last 30 days. |
| `stage` | `planning`, `tender`, or `award`. |
| `limit` | 1 to 25. Default 25. |
| `cursor` | `next_cursor` from the previous page. Repeat the same `q`, `region`, `updated_from`, and `stage`. |

### GET /v1/uk/rns

$0.02 USDC per search, maximum 25 announcements. Data is read from the public National Storage Mechanism search, which stores regulated filings disseminated by Primary Information Providers including RNS. The JSON body includes `licence`, `attribution`, and `sources`. The archive can lag publication by up to 48 hours. Missing fields are returned as null.

| Query | Description |
|-------|-------------|
| `ticker` | London listing symbol, for example `AZN`, `RR.` or `BARC`. |
| `q` | Words matched against headline and company name. |
| `category` | `trading_update`, `results`, `director_dealing`, `contract`, `ma` or `other`. |
| `from_date` / `since` | ISO date, for example `2026-12-01`. |
| `limit` | 1 to 25. Default 20. |

### GET /v1/uk/grants

Free. UK grant and funding schemes listed on GOV.UK ("Find business finance and support"), read through the public GOV.UK Search API under the Open Government Licence v3.0. Results are short summaries with a link to the GOV.UK page, cached in process for an hour. If GOV.UK cannot be reached, the last cached result is returned with `stale` set to true.

| Query | Description |
|-------|-------------|
| `q` | Keywords, for example `energy efficiency` |
| `region` | `north-west`, `north-east`, `yorkshire-and-the-humber`, `east-midlands`, `west-midlands`, `eastern`, `london`, `south-east`, `south-west`, `scotland`, `wales`, `northern-ireland` |
| `type` | `grant` (default), `loan`, `equity`, `finance`, `expertise-and-advice`, `recognition-award`, or `all` |
| `limit` | 1 to 50. Default 25. |
| `offset` | 0 to 1000. Default 0. |

Innovate UK competition pages and The Chest are not part of this feed.

### POST /v1/trading/risk-score

$0.01 USDC per call, or one monthly API-key call. Deterministic options risk math only. The response is not financial advice and not a trade signal.

Send a JSON body with `strategy` (`bull_put_spread`, `bear_call_spread`, `cash_secured_put`, `covered_call`, `long_call`, `long_put`, `iron_condor`), `underlying_price`, `strikes`, `credit` or `debit`, `contracts`, `dte`, `iv`, and `account_balance`. Optional fields: `hv_20`, `hv_30`, `risk_caps`, `positions` with `spy_price`, `event` (`earnings`, `cpi`, `fomc`) with `override_reason`, and `historical` (`win_rate`, `avg_win`, `avg_loss`). Payload limit 32768 bytes.

The response includes `verdict`, `score`, `reasons`, `max_profit`, `max_loss`, `breakeven`, `credit_to_width`, `risk_pct_of_account`, `implied_daily_move` (`IV / 16`), and the disclaimer `Deterministic risk math only; not financial advice or a trade signal.` Short-premium setups across earnings, CPI, or FOMC return `SKIP` unless a written `override_reason` is supplied.

### GET /v1/trading/catalysts

$0.01 USDC per call, or one monthly API-key call. Query: `ticker` (optional), `days` (default 14, max 90), `type` (`all`, `macro`, or `uk_rns`). Returns upcoming US FOMC and CPI dates for 2026-2027. When a UK ticker or `type=uk_rns` is requested, recent National Storage Mechanism filings are included from the same archive as `/v1/uk/rns`.

### POST /v1/trading/position-risk

$0.01 USDC per call, or one monthly API-key call. Deterministic software and user-defined rules math only. The response is not financial advice, not a buy or sell signal, not a price prediction, and not an instruction to execute a trade.

Send a JSON body with `account_equity`, `entry_price`, `stop_loss_price`, and `side` (`long` or `short`). Optional fields: `risk_per_trade_pct` (default 1.0, validated 0.05 to 10), `target_price`, `open_positions`, `current_portfolio_heat_pct`, `recent_daily_drawdown_pct`, `recent_weekly_drawdown_pct`, `consecutive_losses`, and `rule_limits` (`max_daily_loss_pct`, `max_heat_pct`, `min_rr_ratio`, `max_consecutive_losses_before_cooldown`). Payload limit 32768 bytes.

The response includes dollar and unit risk, suggested max position size (units and notional), stop distance percent, reward-to-risk when a target is given, post-trade portfolio heat, a `rule_checks` array, `overall_status` (`pass`, `caution`, or `block`), a 0-100 `risk_score` with a component breakdown, and a `disclaimer`.

### GET /v1/trading/macro-catalysts

$0.01 USDC per call, or one monthly API-key call. Query: optional `symbols` (comma-separated tickers, max 10), `days` (1 to 30, default 7), `include_macro` (default true). Returns upcoming FOMC, CPI, NFP and Bank of England dates from published schedules, plus ticker earnings dates from free public sources with in-memory TTL caching. If a live source is unavailable, `source_status` reports that honestly and the list stays empty or partial. Dates are never invented.

### GET /v1/plans

Free. Lists monthly API-key plans and pay-per-call x402 prices.

| Plan | Price | Monthly calls |
|------|-------|----------------|
| Starter | £29 | 5,000 |
| Quant/Pro | £79 | 25,000 |
| Scale | £199 | 100,000 |

`POST /v1/keys/checkout` creates a Stripe Checkout session when `STRIPE_SECRET_KEY` and the plan price IDs are set. `POST /v1/keys/webhook` verifies `STRIPE_WEBHOOK_SECRET` and provisions hashed `td_live_` keys. `GET /v1/keys/usage` returns plan, calls used, and remaining quota for a Bearer API key.

### GET /v1/uk/company

$0.01 USDC per lookup. UK company profile from the Companies House public register, with no Companies House API key or account needed. Built for KYB, supplier and customer checks, lead enrichment, and credit control agents.

| Query | Description |
|-------|-------------|
| `number` | Companies House company number, for example `00445790` or `SC540749`. Required. |
| `filings` | Recent filings to include, 0 to 25. Default 10. |

Returns `company` (name, status and status detail, type, incorporation and dissolution dates, registered office, SIC codes, previous names, accounts and confirmation statement dates with `overdue` flags) and `filings` (date, type, category, description, PDF link). Company-level data only: officer and PSC filings keep their date and type, but the name is replaced with a neutral label and no document link is returned. An unknown number returns 404 and is not charged.

### GET /v1/uk/company/search

$0.01 USDC per search. `q` (company name, 2 to 160 characters) and `limit` (1 to 20, default 10). Each result has `company_number`, `name`, `date_of_creation`, `date_of_cessation`, `dissolved`, `registered_office_address`, and `url`.

---

## Payment

This API uses the [x402 protocol](https://x402.org) for autonomous micropayments. Your client sends a standard HTTP request, receives a `402 Payment Required` response with payment details, pays $0.01 to $0.10 USDC on Base mainnet, and retries. The x402 SDK handles this automatically.

A monthly API key can be sent instead: `Authorization: Bearer td_live_...` or `X-API-Key`. A valid key within quota bypasses the 402 challenge. Requests with no key still receive the standard x402 402 response. Prepaid `td_sk_` credit keys continue to work.

- **Network:** Base mainnet (`eip155:8453`)
- **Asset:** USDC (`0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`)
- **Facilitators:** Coinbase CDP (`https://api.cdp.coinbase.com/platform/v2/x402`) and `https://facilitator.xpay.sh`
- **Payment wallet:** `0x4E024e356bd01853654b7B5196F2B85F67Cc39EC`

---

## Quick Start: Python

Install the x402 SDK:

```bash
pip install "x402[evm]"
pip install eth-account
```

Make a paid scrape call:

```python
import asyncio
from eth_account import Account
from x402 import x402Client
from x402.http.clients import x402HttpxClient
from x402.mechanisms.evm import EthAccountSigner
from x402.mechanisms.evm.exact.register import register_exact_evm_client

PRIVATE_KEY = "your_wallet_private_key"  # Wallet funded with USDC on Base mainnet

async def main():
    account = Account.from_key(PRIVATE_KEY)
    client = x402Client()
    register_exact_evm_client(client, EthAccountSigner(account))

    async with x402HttpxClient(client) as http:
        # Scrape: returns LLM-ready markdown
        response = await http.post(
            "https://api.terradeed.co.uk/scrape",
            json={"url": "https://example.com", "js_render": False}
        )
        print(response.json())

asyncio.run(main())
```

Example response:

```json
{
  "content": "## Example Domain\n\nThis domain is for use in documentation examples...",
  "url": "https://example.com",
  "status": "success",
  "word_count": 17,
  "title": "Example Domain",
  "js_rendered": false
}
```

---

## Structured Extraction

Extract specific fields from any URL as clean JSON:

```python
async with x402HttpxClient(client) as http:
    response = await http.post(
        "https://api.terradeed.co.uk/extract",
        json={
            "url": "https://example.com/product",
            "fields": ["price", "title", "availability", "description"],
            "js_render": False
        }
    )
    print(response.json())
```

Example response:

```json
{
  "url": "https://example.com/product",
  "status": "success",
  "data": {
    "price": "$29.99",
    "title": "Example Product",
    "availability": "In stock",
    "description": "A great product for everyday use."
  },
  "fields_requested": ["price", "title", "availability", "description"],
  "fields_extracted": ["price", "title", "availability", "description"],
  "js_rendered": false,
  "model": "claude-sonnet-4-20250514"
}
```

---

## Request Reference

### POST /scrape

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `url` | string | ✓ | URL to scrape |
| `js_render` | boolean | | Use Playwright for JS-rendered sites. Default: `false` |
| `network` | object | | Optional capture of matching background responses. See `POST /v1/scrape`. |

### POST /v1/scrape

$0.01 USDC per call, same price as `/scrape`. Accepts `url`, optional `js_render`, and optional `network`.

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `url` | string | ✓ | URL to scrape |
| `js_render` | boolean | | Use Playwright for JS-rendered sites. Default: `false`. Network capture always renders with Playwright. |
| `network.urls` | string[] | | 1 to 10 full-URL glob patterns, for example `https://api.example.com/v1/products*`. Patterns must be public `http` or `https` URLs. Private, loopback, and internal hosts are rejected. Host matching is case-insensitive. `*` matches any character sequence, including slashes and query strings. |

When `network` is present, the response includes `network.responses` and `network.truncated`. Each captured entry has `url`, `method`, `status`, `contentType`, and either parsed `json` or text `body`. Binary bodies are omitted. Caps: 20 matched responses, 2 MiB per body, 8 MiB total. Request headers, cookies, and credentials are never returned. Network capture always runs live.

Example request:

```json
{
  "url": "https://example.com/products",
  "network": {
    "urls": ["https://api.example.com/v1/products*"]
  }
}
```

Example captured entry:

```json
{
  "url": "https://api.example.com/v1/products?page=1",
  "method": "GET",
  "status": 200,
  "contentType": "application/json",
  "json": {"items": [{"id": 1, "name": "Widget"}]}
}
```

### POST /extract

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `url` | string | ✓ | URL to extract from |
| `fields` | list[string] | ✓ | Field names to extract. Max 20. |
| `js_render` | boolean | | Use Playwright for JS-rendered sites. Default: `false` |

---

## JS Rendering

Set `js_render: true` for:
- Single-page applications (React, Vue, Svelte, Angular)
- Sites with lazy-loaded content or infinite scroll
- AJAX-driven feeds and dynamic grids
- Web3 interfaces with wallet detection

The API automatically falls back to Playwright if static extraction returns empty content.

---

## Discovery

```
GET https://api.terradeed.co.uk/openapi.json                    # Canonical discovery document
GET https://api.terradeed.co.uk/.well-known/x402                # x402 v2 capability manifest
GET https://api.terradeed.co.uk/.well-known/agent-card.json     # Agent card
GET https://api.terradeed.co.uk/llms.txt                        # Agent readable catalogue
GET https://api.terradeed.co.uk/health                          # Health and capabilities
GET https://api.terradeed.co.uk/docs                            # Interactive API docs
```

`/openapi.json` and `/.well-known/x402` list the same paid routes and prices. Listed in the Coinbase CDP x402 Bazaar and on [x402scan](https://www.x402scan.com).

---

## Validation

- Strict-v2 spec-valid (verified by [mapper-mcp](https://github.com/TomSmart-ai))
- 402 response includes full `accepts` array per x402 v2 spec

---

## Stack

- Python 3.11 / FastAPI
- x402 SDK 2.9.0
- Playwright / Chromium (JS rendering)
- trafilatura (content extraction)
- Claude Sonnet (structured extraction)
- Hosted on Railway, Base mainnet

---

## Links

- **API:** https://api.terradeed.co.uk
- **Docs:** https://api.terradeed.co.uk/docs
- **Website:** https://terradeed.co.uk
- **X:** [@TerraDeed](https://x.com/TerraDeed)
- **Contact:** contact@terradeed.co.uk
# Force rebuild

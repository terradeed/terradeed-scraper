"""
TerraDeed Labs - Web Scraping API
Dual Authentication: x402 USDC + API Keys
Version 0.13.0 - trading risk math, catalyst calendar, position-risk, macro-catalysts, and monthly Stripe API keys
"""

import asyncio
import base64
import json
import os
import sqlite3
import secrets
import hashlib
import logging
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional
from contextlib import contextmanager

import httpx
import trafilatura
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, Field, field_validator

# x402 imports
from x402.server import x402ResourceServer
from x402.http import HTTPFacilitatorClient, FacilitatorConfig
from x402.mechanisms.evm.exact import ExactEvmServerScheme
from x402.http.facilitator_client_base import AuthProvider, AuthHeaders
from x402.schemas import SupportedResponse, SupportedKind
from x402.extensions.bazaar import (
    bazaar_resource_server_extension,
)

from enrichment import enrich_property
from network_capture import (
    NetworkCollector,
    NetworkPatternError,
    validate_network_patterns,
)
from uk_tenders import TenderQueryError, TenderService, TenderUpstreamError
from uk_grants import GrantsQueryError, GrantsService, GrantsUpstreamError
from uk_rns import RnsQueryError, RnsService, RnsUpstreamError
from uk_companies import (
    CompanyNotFound,
    CompanyQueryError,
    CompanyService,
    CompanyUpstreamError,
)
from trading_risk import DISCLAIMER as RISK_DISCLAIMER
from trading_risk import MAX_PAYLOAD_BYTES, RiskQueryError, score_setup
from trading_catalysts import CatalystQueryError, build_calendar
from trading_position_risk import DISCLAIMER as POSITION_RISK_DISCLAIMER
from trading_position_risk import PositionRiskQueryError
from trading_position_risk import score_setup as score_position_risk
from trading_macro_catalysts import MacroCatalystQueryError, MacroCatalystService
import stripe_billing
from stripe_billing import BillingError

# Config
PAY_TO = "0x4E024e356bd01853654b7B5196F2B85F67Cc39EC"
SCRAPE_PRICE = "$0.01"
EXTRACT_PRICE = "$0.05"
SCRAPE_CREDITS = 1
EXTRACT_CREDITS = 5
PROPERTY_PRICE = "$0.10"
PROPERTY_CREDITS = 10
TENDER_PRICE = "$0.02"
TENDER_CREDITS = 2
RNS_PRICE = "$0.02"
RNS_CREDITS = 2
COMPANY_PRICE = "$0.01"
COMPANY_CREDITS = 1
RISK_PRICE = "$0.01"
RISK_CREDITS = 1
CATALYST_PRICE = "$0.01"
CATALYST_CREDITS = 1
POSITION_RISK_PRICE = "$0.01"
POSITION_RISK_CREDITS = 1
MACRO_CATALYST_PRICE = "$0.01"
MACRO_CATALYST_CREDITS = 1
APP_VERSION = "0.13.0"
API_TITLE = "Terradeed Scrape API"
USDC_DECIMALS = 6
NETWORK_CLIENT = "base"
BASE_URL = "https://api.terradeed.co.uk"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
EXTRACT_MODEL = "claude-sonnet-4-6"
# Sonnet 4.6 accepts this and rejects "between_tools". Omitting the field
# also leaves thinking off on 4.6. Sending "disabled" keeps a later model
# that thinks by default from turning it on with no other code change.
# Sonnet 5.5 rejects "disabled" (HTTP 400) and uses "between_tools" instead.
EXTRACT_THINKING = {"type": "disabled"}

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ADMIN_SECRET = os.environ.get("ADMIN_SECRET", "")
if len(ADMIN_SECRET) < 32:
    raise RuntimeError("ADMIN_SECRET must be set to a 32+ character value")
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./terradeed.db")
DB_PATH = DATABASE_URL.replace("sqlite:///", "") if DATABASE_URL.startswith("sqlite://") else "./terradeed.db"
logging.warning("Database path: %s. Data will be lost on every redeploy unless a persistent volume is mounted at this path.", DB_PATH)
stripe_billing.configure(DB_PATH)
CDP_API_KEY_ID = os.environ.get("CDP_API_KEY_ID", "")
CDP_API_KEY_SECRET = os.environ.get("CDP_API_KEY_SECRET", "")

# Database
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key_hash TEXT UNIQUE NOT NULL,
                key_prefix TEXT NOT NULL,
                credits_remaining INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                last_used_at TEXT,
                total_calls INTEGER DEFAULT 0,
                is_active BOOLEAN DEFAULT 1
            )
        """)
        conn.commit()
        stripe_billing.init_tables(conn)

init_db()

# API Key Functions
def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()

def get_key_prefix(key: str) -> str:
    return key[:12] + "..." if len(key) > 12 else key

def validate_api_key(key: str) -> Optional[dict]:
    monthly = stripe_billing.monthly_key_info(key)
    if monthly is not None:
        return monthly
    key_hash = hash_key(key)
    with get_db() as conn:
        cursor = conn.execute(
            "SELECT key_prefix, credits_remaining, is_active FROM api_keys WHERE key_hash = ?",
            (key_hash,)
        )
        row = cursor.fetchone()
        
        if not row:
            return None
        if not row["is_active"]:
            return {"error": "API key revoked"}
        if row["credits_remaining"] <= 0:
            return {"error": "Insufficient credits"}
        
        return {
            "key_prefix": row["key_prefix"],
            "credits_remaining": row["credits_remaining"],
            "billing": "credits",
            "valid": True
        }


def _raise_key_error(key_info: dict) -> None:
    status = int(key_info.get("status") or 401)
    detail: Any = key_info["error"]
    if status == 429:
        detail = {
            "error": key_info["error"],
            "plan": key_info.get("plan"),
            "quota": key_info.get("quota"),
            "calls_used": key_info.get("calls_used"),
            "remaining": key_info.get("remaining", 0),
        }
    raise HTTPException(status_code=status, detail=detail)


def _charge_units(key_info: dict, credits: int) -> int:
    return 1 if key_info.get("billing") == "monthly" else credits

def deduct_credits(key: str, credits: int, endpoint: str) -> bool:
    key_hash = hash_key(key)
    timestamp = datetime.now(timezone.utc).isoformat()
    key_prefix = get_key_prefix(key)
    
    with get_db() as conn:
        cursor = conn.execute(
            """UPDATE api_keys 
               SET credits_remaining = credits_remaining - ?,
                   total_calls = total_calls + 1,
                   last_used_at = ?
               WHERE key_hash = ? AND credits_remaining >= ?""",
            (credits, timestamp, key_hash, credits)
        )
        if cursor.rowcount == 0:
            return False
        conn.commit()
    return True

# ============================================================================
# CDP facilitator configuration — drop-in replacement for the existing section
# ============================================================================
# What changed vs your current code, and why:
#
#   1. request_host is now hostname-only ("api.cdp.coinbase.com").
#      NOT the bug — the cdp-sdk normalises the scheme away via urlparse —
#      but hostname-only is what the SDK documents, so this removes the
#      ambiguity permanently.
#
#   2. Logging: the x402 library ALREADY decodes and logs CDP's
#      EXTENSION-RESPONSES header on every verify/settle at INFO level on
#      the "x402" logger. Your Railway logs have been discarding it. The
#      logging block below surfaces it — this header is CDP telling you
#      whether it accepted or rejected your bazaar extension data on each
#      settlement, which is the exact diagnostic you need for indexing.
#
#   3. DEBUG_SETTLE now also logs client.identifier so every settlement
#      line names which facilitator handled it (no more inference).
#
#   Everything else — CDPFacilitatorWrapper, facilitator ordering, the
#   xpay.sh fallback — is unchanged. The routing was never broken.


# --- Surface x402's built-in EXTENSION-RESPONSES diagnostics ---------------
logging.basicConfig(level=logging.INFO)          # no-op if already configured
logging.getLogger("x402").setLevel(logging.INFO)

class CDPFacilitatorWrapper:
    """Wraps HTTPFacilitatorClient for CDP, hardcoding get_supported() since CDP has no /supported endpoint."""
    def __init__(self, http_client: HTTPFacilitatorClient):
        self._client = http_client

    def get_supported(self) -> SupportedResponse:
        return SupportedResponse(
            kinds=[
                SupportedKind(x402_version=1, scheme="exact", network="base", extra=None),
                SupportedKind(x402_version=2, scheme="exact", network="eip155:8453", extra=None),
            ],
            extensions=[],
            signers={},
        )

    async def verify(self, payload, requirements):
        return await self._client.verify(payload, requirements)

    async def settle(self, payload, requirements):
        return await self._client.settle(payload, requirements)

    async def verify_from_bytes(self, payload_bytes, requirements_bytes):
        return await self._client.verify_from_bytes(payload_bytes, requirements_bytes)

    async def settle_from_bytes(self, payload_bytes, requirements_bytes):
        return await self._client.settle_from_bytes(payload_bytes, requirements_bytes)

    async def aclose(self):
        await self._client.aclose()

    @property
    def identifier(self):
        return self._client.identifier

    @property
    def url(self):
        return self._client.url

class CDPAuthProvider(AuthProvider):
    """Auth provider for CDP facilitator using JWT Bearer tokens.

    Generates a fresh JWT per request (the x402 HTTP client calls
    get_auth_headers() on every verify/settle, and CDP JWTs expire in
    ~2 minutes, so tokens must never be cached).
    """

    CDP_HOST = "api.cdp.coinbase.com"  # hostname only — no scheme

    def __init__(self, api_key_id: str, api_key_secret: str):
        self.api_key_id = api_key_id
        self.api_key_secret = api_key_secret

    def _make_headers(self, method: str, path: str) -> dict[str, str]:
        from cdp.auth import generate_jwt
        from cdp.auth.utils.jwt import JwtOptions

        token = generate_jwt(JwtOptions(
            api_key_id=self.api_key_id,
            api_key_secret=self.api_key_secret,
            request_method=method,
            request_host=self.CDP_HOST,
            request_path=path,
        ))
        return {"Authorization": f"Bearer {token}"}

    def get_auth_headers(self):
        return AuthHeaders(
            verify=self._make_headers("POST", "/platform/v2/x402/verify"),
            settle=self._make_headers("POST", "/platform/v2/x402/settle"),
            supported=self._make_headers("GET", "/platform/v2/x402/supported"),
        )


# --- Facilitator wiring (unchanged logic, plus identifiers) ----------------
XPAY_FACILITATOR = "https://facilitator.xpay.sh"
CDP_FACILITATOR = "https://api.cdp.coinbase.com/platform/v2/x402"

facilitator_clients = []

# CDP facilitator FIRST. Note: because the x402 server maps exactly ONE
# facilitator per (network, scheme) at initialize() time — first registrant
# wins, with no runtime fallback — CDP being first means it handles ALL
# "base" / "eip155:8453" settlements. xpay.sh below is only ever used for
# networks/schemes CDP does not claim.
if CDP_API_KEY_ID and CDP_API_KEY_SECRET and len(CDP_API_KEY_ID) > 10:
    try:
        cdp_auth = CDPAuthProvider(CDP_API_KEY_ID, CDP_API_KEY_SECRET)
        cdp_http = HTTPFacilitatorClient(FacilitatorConfig(
            url=CDP_FACILITATOR,
            auth_provider=cdp_auth,
            identifier="cdp",
        ))
        facilitator_clients.append(CDPFacilitatorWrapper(cdp_http))
        print("CDP facilitator configured")
    except Exception as e:
        print(f"Warning: Could not configure CDP facilitator: {e}")
else:
    print("CDP facilitator not configured - missing credentials")

facilitator_clients.append(HTTPFacilitatorClient(FacilitatorConfig(
    url=XPAY_FACILITATOR,
    identifier="xpay",
)))

ALL_FACILITATOR_CLIENTS = list(facilitator_clients)
X402_REINIT_INTERVAL_SECONDS = 60.0
_x402_last_init_attempt = 0.0


def _healthy_facilitators(clients: list) -> list:
    """Facilitators whose /supported answers now. One outage must not stop the API."""
    healthy = []
    for client in clients:
        try:
            client.get_supported()
            healthy.append(client)
        except Exception as exc:
            print(f"Warning: facilitator {getattr(client, 'identifier', client)} unavailable: {exc}")
    return healthy


def _initialise_x402(server) -> bool:
    """Initialise with the facilitators that are up. Returns True when ready."""
    global _x402_last_init_attempt
    import time as _time
    _x402_last_init_attempt = _time.monotonic()
    healthy = _healthy_facilitators(ALL_FACILITATOR_CLIENTS)
    if not healthy:
        print("✗ x402 server initialization FAILED: no facilitator is reachable. Paid routes retry on demand.")
        return False
    server._facilitator_clients = healthy
    try:
        server.initialize()
    except Exception as exc:
        print(f"✗ x402 server initialization FAILED: {exc}. Paid routes retry on demand.")
        return False
    print(f"✓ x402 server initialized with {len(healthy)} facilitators")
    # Log the routing map once so there is never any doubt about
    # which facilitator owns which network/scheme:
    for network, schemes in server._facilitator_clients_map.items():
        for scheme, client in schemes.items():
            print(f"  route: {network}/{scheme} -> {getattr(client, 'identifier', client)}")
    return True


def _ensure_x402_ready() -> None:
    """Retry initialisation at most once a minute while no facilitator is loaded."""
    if getattr(x402_server, "_initialized", False):
        return
    import time as _time
    if _time.monotonic() - _x402_last_init_attempt < X402_REINIT_INTERVAL_SECONDS:
        return
    _initialise_x402(x402_server)


x402_server = x402ResourceServer(facilitator_clients=facilitator_clients)
x402_server.register("eip155:8453", ExactEvmServerScheme())
x402_server.register("base", ExactEvmServerScheme())
x402_server.register_extension(bazaar_resource_server_extension)
_initialise_x402(x402_server)

def api_description() -> str:
    """Public description. Prices come from the constants used by the paid routes."""
    return (
        "Pay-per-call web data for AI agents, settled in USDC on Base mainnet. "
        f"POST /scrape and POST /v1/scrape return clean markdown ({SCRAPE_PRICE}). "
        f"POST /extract returns named JSON fields ({EXTRACT_PRICE}). "
        f"POST /extract/property returns UK commercial property data ({PROPERTY_PRICE}). "
        f"GET /v1/uk/tenders returns UK public tender notices from Find a Tender and "
        f"Contracts Finder, up to 25 results ({TENDER_PRICE}). "
        f"GET /v1/uk/company returns a UK company profile with status, overdue flags, "
        f"SIC codes and recent filings from Companies House ({COMPANY_PRICE}). "
        f"GET /v1/uk/company/search finds UK companies by name ({COMPANY_PRICE}). "
        f"GET /v1/uk/rns returns UK listed company regulatory announcements ({RNS_PRICE}). "
        f"POST /v1/trading/risk-score returns deterministic options risk math ({RISK_PRICE}). "
        f"GET /v1/trading/catalysts returns the FOMC, CPI and UK RNS calendar ({CATALYST_PRICE}). "
        f"POST /v1/trading/position-risk returns deterministic position-sizing and trade-rule math ({POSITION_RISK_PRICE}). "
        f"GET /v1/trading/macro-catalysts returns upcoming FOMC, CPI, NFP, BoE and earnings dates ({MACRO_CATALYST_PRICE}). "
        "GET /v1/uk/grants is free and lists UK government grant and funding schemes from GOV.UK. "
        "GET /v1/plans lists monthly API-key plans and pay-per-call prices. "
        "A call without payment returns HTTP 402. "
        "A monthly Bearer API key can be used instead of x402 while quota remains. "
        "Failed calls are not settled and credits are not deducted."
    )


def api_guidance() -> str:
    """Agent guidance for OpenAPI info.x-guidance."""
    return (
        "Send the request with no payment first. Read the PAYMENT-REQUIRED header "
        "on the HTTP 402 response, sign an x402 v2 USDC transfer on Base (eip155:8453), "
        "and retry with the PAYMENT-SIGNATURE header. "
        f"POST /scrape and POST /v1/scrape ({SCRAPE_PRICE}) take url, optional js_render, and optional network.urls glob patterns and return markdown. "
        f"POST /extract ({EXTRACT_PRICE}) takes url and fields and returns JSON. "
        f"POST /extract/property ({PROPERTY_PRICE}) takes a UK listing url. "
        f"GET /v1/uk/tenders ({TENDER_PRICE}) takes q, region, updated_from, stage, "
        "limit (1 to 25), and cursor. "
        f"GET /v1/uk/company ({COMPANY_PRICE}) takes number (Companies House company "
        "number, for example 00445790) and optional filings (0 to 25, default 10). "
        f"GET /v1/uk/company/search ({COMPANY_PRICE}) takes q and optional limit (1 to 20). "
        f"GET /v1/uk/rns ({RNS_PRICE}) takes optional ticker, q, category, from_date or since, "
        "and limit (1 to 25, default 20). "
        f"POST /v1/trading/risk-score ({RISK_PRICE}) takes a JSON options setup and returns "
        "deterministic max profit, max loss, breakeven and a PASS or SKIP rules check. "
        f"GET /v1/trading/catalysts ({CATALYST_PRICE}) takes optional ticker, days and type. "
        f"POST /v1/trading/position-risk ({POSITION_RISK_PRICE}) takes account equity, risk percent, entry, stop, "
        "and side, and returns position size, rule checks, and a 0-100 risk score. Not financial advice. "
        f"GET /v1/trading/macro-catalysts ({MACRO_CATALYST_PRICE}) takes optional symbols, days and include_macro. "
        "GET /v1/plans lists monthly Stripe API-key plans. "
        "An API key in Authorization: Bearer or X-API-Key is accepted instead of x402. "
        "Payment is taken only when the response is successful and contains usable content."
    )


# FastAPI App
app = FastAPI(
    title=API_TITLE,
    description=api_description(),
    version=APP_VERSION,
    contact={
        "name": "Terradeed",
        "email": "contact@terradeed.co.uk",
        "url": "https://terradeed.co.uk",
    },
)

# Resource configurations for x402
SCRAPE_RESOURCE = {
    "url": f"{BASE_URL}/scrape",
    "description": "Clean, LLM-ready markdown from any URL. JavaScript rendering included. Feed web content directly into agent context without parsing HTML.",
    "mimeType": "application/json",
}

SCRAPE_V1_RESOURCE = {
    "url": f"{BASE_URL}/v1/scrape",
    "description": "Clean, LLM-ready markdown from any URL. Optional network capture returns matching background JSON without LLM extraction.",
    "mimeType": "application/json",
}

EXTRACT_RESOURCE = {
    "url": f"{BASE_URL}/extract",
    "description": "Structured JSON from any webpage. Name the fields you want \u2014 company data, job listings, product specs, contact details, financial figures \u2014 and get them back. No scraper configuration needed.",
    "mimeType": "application/json",
}

PROPERTY_RESOURCE = {
    "url": f"{BASE_URL}/extract/property",
    "description": "UK commercial property and land intelligence from any listing URL. Structured data: address, price, site area, use class, tenure, frontage, coordinates. Attempts enrichment from Environment Agency flood risk, Historic England listed buildings, and DLUHC EPC data. Each source reports its own status; enrichment is not guaranteed.",
    "mimeType": "application/json",
}

# Payment requirements
SCRAPE_REQUIREMENTS = {
    "scheme": "exact",
    "network": "eip155:8453",
    "asset": USDC_BASE,
    "amount": "10000",  # $0.01 in atomic units
    "payTo": PAY_TO,
    "maxTimeoutSeconds": 300,
    "extra": {"name": "USD Coin", "version": "2"},
}

EXTRACT_REQUIREMENTS = {
    "scheme": "exact",
    "network": "eip155:8453",
    "asset": USDC_BASE,
    "amount": "50000",  # $0.05 in atomic units
    "payTo": PAY_TO,
    "maxTimeoutSeconds": 300,
    "extra": {"name": "USD Coin", "version": "2"},
}

PROPERTY_REQUIREMENTS = {
    "scheme": "exact",
    "network": "eip155:8453",
    "asset": USDC_BASE,
    "amount": "100000",  # $0.10 in atomic units (6 decimals)
    "payTo": PAY_TO,
    "maxTimeoutSeconds": 300,
    "extra": {"name": "USD Coin", "version": "2"},
}

# Bazaar discovery extensions — manual declaration with method: POST
# The declare_discovery_extension() helper has NO method parameter by design.
# Runtime enrichment injects it from transport_context.method, but that path
# doesn't fire in our custom FastAPI integration. Baking "method": "POST"
# manually is safe (BodyInput declares method as optional with extra="allow").

SCRAPE_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "POST",
                "bodyType": "json",
                "body": {
                    "url": "https://example.com",
                    "js_render": False,
                },
            },
            "output": {
                "type": "json",
                "example": {
                    "content": "# Senior Frontend Engineer \u2014 FinTech Start-up\n\n**Location:** London, UK (Hybrid \u2014 2 days in office)\n\n**Salary:** \u00a365,000 \u2013 \u00a380,000 + equity\n\n## About the Role\n\nWe're looking for a Senior Frontend Engineer to lead our customer dashboard rebuild. You'll work with React, TypeScript, and Next.js to deliver a best-in-class trading interface used by 50,000+ monthly active users.\n\n## Requirements\n\n- 4+ years production React experience\n- Strong TypeScript skills\n- Experience with real-time data (WebSockets, SSE)\n- Familiarity with financial data visualization (D3, Recharts)\n\n## Benefits\n\n- 25 days holiday + bank holidays\n- Private health insurance\n- Annual learning budget (\u00a32,000)\n- Flexible working hours",
                    "url": "https://example-jobsite.com/listing/senior-frontend-engineer-fintech",
                    "status": "success",
                    "word_count": 142,
                    "title": "Senior Frontend Engineer \u2014 FinTech Start-up",
                    "js_rendered": True,
                    "auth_method": "x402",
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                        "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                        "body": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "format": "uri"},
                                "js_render": {"type": "boolean", "default": False},
                                "network": {
                                    "type": "object",
                                    "properties": {
                                        "urls": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                            "minItems": 1,
                                            "maxItems": 10,
                                        }
                                    },
                                    "required": ["urls"],
                                },
                            },
                            "required": ["url"],
                        },
                    },
                    "required": ["type", "method", "bodyType", "body"],
                    "additionalProperties": False,
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": {
                            "type": "object",
                            "properties": {
                                "content": {"type": "string"},
                                "url": {"type": "string", "format": "uri"},
                                "status": {"type": "string", "enum": ["success"]},
                                "word_count": {"type": "integer"},
                                "title": {"type": ["string", "null"]},
                                "js_rendered": {"type": "boolean"},
                                "auth_method": {"type": "string", "enum": ["x402", "api_key"]},
                            },
                            "required": ["content", "url", "status"],
                        },
                    },
                    "required": ["type"],
                },
            },
            "required": ["input"],
        },
    }
}

EXTRACT_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "POST",
                "bodyType": "json",
                "body": {
                    "url": "https://example.com/product",
                    "fields": ["title", "price", "availability"],
                },
            },
            "output": {
                "type": "json",
                "example": {
                    "url": "https://savills.co.uk/commercial-property-for-sale/unit-5-bristol-road-bs1-4na",
                    "status": "success",
                    "data": {
                        "company_name": "Savills (UK) Ltd",
                        "services": ["Commercial property sales", "Investment advisory", "Development consultancy", "Valuation"],
                        "team_size": "250+",
                        "location": "33 Margaret Street, London W1G 0JD",
                        "phone": "+44 (0)20 7016 3600",
                        "website": "https://www.savills.co.uk",
                        "specialisms": ["Office", "Retail", "Industrial", "Residential development"],
                    },
                    "fields_requested": ["company_name", "services", "team_size", "location", "phone", "website", "specialisms"],
                    "fields_extracted": ["company_name", "services", "team_size", "location", "phone", "website", "specialisms"],
                    "auth_method": "x402",
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                        "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                        "body": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "format": "uri"},
                                "fields": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "minItems": 1,
                                },
                            },
                            "required": ["url", "fields"],
                        },
                    },
                    "required": ["type", "method", "bodyType", "body"],
                    "additionalProperties": False,
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": {"type": "object"},
                    },
                    "required": ["type"],
                },
            },
            "required": ["input"],
        },
    }
}

PROPERTY_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "POST",
                "bodyType": "json",
                "body": {
                    "url": "https://www.rightmove.co.uk/commercial-property-for-sale/property-12345.html",
                },
            },
            "output": {
                "type": "json",
                "example": {
                    "url": "https://savills.co.uk/commercial-property-for-sale/unit-5-bristol-road-bs1-4na",
                    "status": "success",
                    "listing_type": "sale",
                    "property": {
                        "address": "259 Bristol Road, Selly Oak, Birmingham B29 6NA",
                        "coordinates": {"lat": 52.4401, "lng": -1.9357},
                        "asking_price": 850000,
                        "price_qualifier": "offers_over",
                        "currency": "GBP",
                        "site_area_sqft": 5200,
                        "site_area_acres": 0.12,
                        "use_class": "E",
                        "current_use": "Former bank branch with ATM recess and strong room",
                        "tenure": "freehold",
                        "lease_years_remaining": None,
                        "epc_rating": "C",
                        "frontage_road": "Bristol Road (A38)",
                        "description_summary": "Prominent corner unit on busy arterial route. 120 ft frontage. Former banking premises with vault, ATM housing, and disabled access. Suitable for retail, restaurant, or mixed-use redevelopment subject to planning.",
                        "constraints": {
                            "flood_zone": "3",
                            "conservation_area": False,
                            "listed_building": "Grade II",
                            "green_belt": False,
                        },
                        "planning": {
                            "existing_consent": None,
                            "pending_applications": None,
                            "permitted_development_potential": "Class E to residential (PDR 2021) may apply subject to prior approval",
                        },
                    },
                    "vendor": {
                        "agent_name": "Christie & Co",
                        "agent_branch": "Birmingham",
                        "contact_phone": "0121 643 5555",
                        "listing_ref": "BIR250184",
                    },
                    "source": "rightmove_commercial",
                    "confidence": {
                        "address": 1.0,
                        "asking_price": 1.0,
                        "site_area": 0.75,
                        "use_class": 0.9,
                        "tenure": 1.0,
                        "epc_rating": 0.85,
                        "constraints": 0.95,
                        "planning": 0.6,
                    },
                    "auth_method": "x402",
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["POST"]},
                        "bodyType": {"type": "string", "enum": ["json"]},
                        "body": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "format": "uri"},
                            },
                            "required": ["url"],
                        },
                    },
                    "required": ["type", "method", "bodyType", "body"],
                    "additionalProperties": False,
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": {"type": "object"},
                    },
                    "required": ["type"],
                },
            },
            "required": ["input"],
        },
    }
}

TENDER_RESOURCE = {
    "url": f"{BASE_URL}/v1/uk/tenders",
    "description": "UK public tender notices from Find a Tender and Contracts Finder. Search by keyword, region, stage, and update time. Up to 25 notices per call. Open Government Licence v3.0. Contact names, emails, and phone numbers are omitted.",
    "mimeType": "application/json",
}

TENDER_REQUIREMENTS = {
    "scheme": "exact",
    "network": "eip155:8453",
    "asset": USDC_BASE,
    "amount": "20000",  # $0.02 in atomic units
    "payTo": PAY_TO,
    "maxTimeoutSeconds": 300,
    "extra": {"name": "USD Coin", "version": "2"},
}

TENDER_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "GET",
                "queryParams": {
                    "q": "AI training",
                    "region": "north-west",
                    "updated_from": "2026-11-01",
                    "stage": "tender",
                    "limit": 25,
                },
            },
            "output": {
                "type": "json",
                "example": {
                    "licence": "OGL-UK-3.0",
                    "attribution": "Contains public sector information licensed under the Open Government Licence v3.0.",
                    "licence_url": "https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
                    "sources": ["find-tender", "contracts-finder"],
                    "results": [
                        {
                            "ocid": "ocds-h6vhtk-000000",
                            "title": "AI training services",
                            "buyer": "Example Council",
                            "value_gbp": 100000,
                            "published": "2026-11-03T12:00:00Z",
                            "deadline": "2026-12-01T12:00:00Z",
                            "stage": "tender",
                            "region_hints": ["north-west"],
                            "url": "https://www.find-tender.service.gov.uk/Notice/000001-2026",
                            "source": "find-tender",
                        }
                    ],
                    "next_cursor": None,
                    "auth_method": "x402",
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["GET", "HEAD", "DELETE"]},
                        "queryParams": {
                            "type": "object",
                            "properties": {
                                "q": {"type": "string"},
                                "region": {"type": "string"},
                                "updated_from": {"type": "string"},
                                "stage": {"type": "string", "enum": ["tender", "award", "planning"]},
                                "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                                "cursor": {"type": "string"},
                            },
                        },
                    },
                    "required": ["type", "method"],
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": {"type": "object"},
                    },
                },
            },
            "required": ["input"],
        },
    }
}

COMPANY_RESOURCE = {
    "url": f"{BASE_URL}/v1/uk/company",
    "description": "UK company profile from the Companies House public register: name, status, type, incorporation and dissolution dates, registered office, SIC codes, previous names, accounts and confirmation statement due dates with overdue flags, and recent filings. Company-level data only: officer and PSC names are omitted.",
    "mimeType": "application/json",
}

COMPANY_REQUIREMENTS = {
    "scheme": "exact",
    "network": "eip155:8453",
    "asset": USDC_BASE,
    "amount": "10000",  # $0.01 in atomic units
    "payTo": PAY_TO,
    "maxTimeoutSeconds": 300,
    "extra": {"name": "USD Coin", "version": "2"},
}

_COMPANY_EXAMPLE = {
    "source": "companies-house",
    "licence": "Companies-House-public-register",
    "attribution": "Source: Companies House public register.",
    "company": {
        "company_number": "00445790",
        "name": "TESCO PLC",
        "status": "active",
        "status_detail": None,
        "type": "Public limited Company",
        "date_of_creation": "1947-11-27",
        "date_of_cessation": None,
        "registered_office_address": "Tesco House, Shire Park, Kestrel Way, Welwyn Garden City, United Kingdom, AL7 1GA",
        "sic_codes": [{"code": "47110", "description": "Retail sale in non-specialised stores with food, beverages or tobacco predominating"}],
        "accounts": {"next_made_up_to": "2027-02-26", "next_due": "2027-08-26", "last_made_up_to": "2026-02-28", "overdue": False},
        "confirmation_statement": {"next_made_up_to": "2027-06-18", "next_due": "2027-07-02", "last_made_up_to": "2026-06-18", "overdue": False},
    },
    "filings": [
        {"date": "2026-11-24", "type": "SH06", "category": "capital", "description": "Cancellation of shares. Statement of capital on 23 November 2026", "document_url": "https://find-and-update.company-information.service.gov.uk/company/00445790/filing-history/..."},
        {"date": "2026-11-09", "type": "AP01", "category": "officers", "description": "Officer filing (name omitted)", "document_url": None},
    ],
    "source_url": "https://find-and-update.company-information.service.gov.uk/company/00445790",
    "auth_method": "x402",
}

COMPANY_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "GET",
                "queryParams": {"number": "00445790", "filings": 10},
            },
            "output": {"type": "json", "example": _COMPANY_EXAMPLE},
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["GET", "HEAD", "DELETE"]},
                        "queryParams": {
                            "type": "object",
                            "properties": {
                                "number": {"type": "string", "description": "Companies House company number, for example 00445790 or SC540749"},
                                "filings": {"type": "integer", "minimum": 0, "maximum": 25},
                            },
                            "required": ["number"],
                        },
                    },
                    "required": ["type", "method"],
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": {"type": "object"},
                    },
                },
            },
            "required": ["input"],
        },
    }
}

COMPANY_SEARCH_RESOURCE = {
    "url": f"{BASE_URL}/v1/uk/company/search",
    "description": "Find UK companies by name on the Companies House public register. Up to 20 matches with company number, incorporation or dissolution date, and registered office. Use the number with /v1/uk/company for the full profile.",
    "mimeType": "application/json",
}

COMPANY_SEARCH_REQUIREMENTS = dict(COMPANY_REQUIREMENTS)

COMPANY_SEARCH_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "GET",
                "queryParams": {"q": "tesco", "limit": 10},
            },
            "output": {
                "type": "json",
                "example": {
                    "source": "companies-house",
                    "licence": "Companies-House-public-register",
                    "attribution": "Source: Companies House public register.",
                    "query": {"q": "tesco", "limit": 10},
                    "results": [
                        {
                            "company_number": "00445790",
                            "name": "TESCO PLC",
                            "date_of_creation": "1947-11-27",
                            "date_of_cessation": None,
                            "dissolved": False,
                            "registered_office_address": "Tesco House, Shire Park, Kestrel Way, Welwyn Garden City, United Kingdom, AL7 1GA",
                            "url": "https://find-and-update.company-information.service.gov.uk/company/00445790",
                        }
                    ],
                    "auth_method": "x402",
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["GET", "HEAD", "DELETE"]},
                        "queryParams": {
                            "type": "object",
                            "properties": {
                                "q": {"type": "string", "minLength": 2},
                                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                            },
                            "required": ["q"],
                        },
                    },
                    "required": ["type", "method"],
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": {"type": "object"},
                    },
                },
            },
            "required": ["input"],
        },
    }
}

RNS_RESOURCE = {
    "url": f"{BASE_URL}/v1/uk/rns",
    "description": "UK listed company regulatory announcements from the National Storage Mechanism, including RNS filings. Filter by ticker, keyword, category and date. Up to 25 announcements per call.",
    "mimeType": "application/json",
}

RNS_REQUIREMENTS = {
    "scheme": "exact",
    "network": "eip155:8453",
    "asset": USDC_BASE,
    "amount": "20000",  # $0.02 in atomic units
    "payTo": PAY_TO,
    "maxTimeoutSeconds": 300,
    "extra": {"name": "USD Coin", "version": "2"},
}

def _usd_requirements(amount: str) -> dict:
    return {
        "scheme": "exact",
        "network": "eip155:8453",
        "asset": USDC_BASE,
        "amount": amount,
        "payTo": PAY_TO,
        "maxTimeoutSeconds": 300,
        "extra": {"name": "USD Coin", "version": "2"},
    }


RISK_RESOURCE = {
    "url": f"{BASE_URL}/v1/trading/risk-score",
    "description": "Deterministic pre-trade options risk math: max profit, max loss, breakeven, credit to width, account risk percent, implied daily move, optional portfolio stress, and a PASS or SKIP rules check. Not financial advice or a trade signal.",
    "mimeType": "application/json",
}

RISK_REQUIREMENTS = _usd_requirements("10000")

RISK_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "POST",
                "bodyType": "json",
                "body": {
                    "strategy": "bull_put_spread",
                    "underlying_price": 100,
                    "strikes": {"short": 95, "long": 90},
                    "credit": 1.5,
                    "contracts": 1,
                    "dte": 30,
                    "iv": 0.25,
                    "account_balance": 50000,
                },
            },
            "output": {
                "type": "json",
                "example": {
                    "verdict": "PASS",
                    "score": 84,
                    "max_profit": 150,
                    "max_loss": 350,
                    "disclaimer": RISK_DISCLAIMER,
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {"type": "object"},
                "output": {"type": "object"},
            },
        },
    }
}

CATALYST_RESOURCE = {
    "url": f"{BASE_URL}/v1/trading/catalysts",
    "description": "Upcoming US FOMC and CPI dates for 2026-2027, plus recent UK National Storage Mechanism filings when a UK ticker or type=uk_rns is requested.",
    "mimeType": "application/json",
}

CATALYST_REQUIREMENTS = _usd_requirements("10000")

CATALYST_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "GET",
                "queryParams": {"ticker": "AZN", "days": 14, "type": "all"},
            },
            "output": {
                "type": "json",
                "example": {
                    "days": 14,
                    "events": [{"type": "cpi", "date": "2027-01-13"}],
                    "disclaimer": RISK_DISCLAIMER,
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {"type": "object"},
                "output": {"type": "object"},
            },
        },
    }
}

POSITION_RISK_RESOURCE = {
    "url": f"{BASE_URL}/v1/trading/position-risk",
    "description": "Deterministic trade-rule and position-sizing math from account equity, risk percent, entry, stop, and side. Returns unit risk, suggested size, portfolio heat, rule checks, and a 0-100 risk score. Not financial advice or a trade signal.",
    "mimeType": "application/json",
}

POSITION_RISK_REQUIREMENTS = _usd_requirements("10000")

POSITION_RISK_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "POST",
                "bodyType": "json",
                "body": {
                    "account_equity": 50000,
                    "risk_per_trade_pct": 1.0,
                    "entry_price": 100,
                    "stop_loss_price": 95,
                    "target_price": 110,
                    "side": "long",
                },
            },
            "output": {
                "type": "json",
                "example": {
                    "overall_status": "pass",
                    "risk_score": 28,
                    "suggested_max_units": 100,
                    "dollar_risk": 500,
                    "disclaimer": POSITION_RISK_DISCLAIMER,
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {"type": "object"},
                "output": {"type": "object"},
            },
        },
    }
}

MACRO_CATALYST_RESOURCE = {
    "url": f"{BASE_URL}/v1/trading/macro-catalysts",
    "description": "Upcoming FOMC, CPI, NFP and Bank of England dates, plus ticker earnings dates from public sources. Missing live sources are reported honestly; dates are never invented.",
    "mimeType": "application/json",
}

MACRO_CATALYST_REQUIREMENTS = _usd_requirements("10000")

MACRO_CATALYST_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "GET",
                "queryParams": {"symbols": "AAPL,NVDA", "days": 7, "include_macro": True},
            },
            "output": {
                "type": "json",
                "example": {
                    "days": 7,
                    "events": [{"type": "nfp", "date": "2027-01-08"}],
                    "disclaimer": "Public calendar dates and published earnings schedules only.",
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {"type": "object"},
                "output": {"type": "object"},
            },
        },
    }
}

RNS_BAZAAR_EXT = {
    "bazaar": {
        "info": {
            "input": {
                "type": "http",
                "method": "GET",
                "queryParams": {
                    "ticker": "AZN",
                    "q": "results",
                    "category": "results",
                    "from_date": "2026-12-01",
                    "limit": 20,
                },
            },
            "output": {
                "type": "json",
                "example": {
                    "licence": "NSM-Terms-of-Use",
                    "attribution": "Announcement metadata from the National Storage Mechanism. Documents remain the property of the submitting issuer. This feed is not endorsed by the site operator.",
                    "sources": [
                        {
                            "name": "National Storage Mechanism",
                            "url": "https://data.fca.org.uk/#/nsm/nationalstoragemechanism",
                        }
                    ],
                    "results": [
                        {
                            "id": "e78f2026-4c88-4370-93ff-62d7303ab74a",
                            "ticker": "AZN",
                            "company": "ASTRAZENECA PLC",
                            "headline": "AstraZeneca to acquire Rhythm Pharmaceuticals",
                            "category": "ma",
                            "published_at": "2026-12-15T07:00:03Z",
                            "summary": "AstraZeneca PLC announced an acquisition.",
                            "url": "https://data.fca.org.uk/artefacts/NSM/RNS/e78f2026-4c88-4370-93ff-62d7303ab74a.html",
                            "source": "RNS",
                        }
                    ],
                    "auth_method": "x402",
                },
            },
        },
        "schema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {
                "input": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string", "const": "http"},
                        "method": {"type": "string", "enum": ["GET", "HEAD", "DELETE"]},
                        "queryParams": {
                            "type": "object",
                            "properties": {
                                "ticker": {"type": "string"},
                                "q": {"type": "string"},
                                "category": {
                                    "type": "string",
                                    "enum": [
                                        "trading_update",
                                        "results",
                                        "director_dealing",
                                        "contract",
                                        "ma",
                                        "other",
                                    ],
                                },
                                "from_date": {"type": "string"},
                                "since": {"type": "string"},
                                "limit": {"type": "integer", "minimum": 1, "maximum": 25},
                            },
                        },
                    },
                    "required": ["type", "method"],
                },
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": {"type": "object"},
                    },
                },
            },
            "required": ["input"],
        },
    }
}

tender_service = TenderService()
company_service = CompanyService()
grants_service = GrantsService()
rns_service = RnsService()
macro_catalyst_service = MacroCatalystService()

# Models
class NetworkCaptureRequest(BaseModel):
    urls: list[str] = Field(
        ...,
        min_length=1,
        max_length=10,
        description="Full-URL glob patterns for background responses to capture. 1 to 10 public http or https patterns.",
    )

    @field_validator("urls")
    @classmethod
    def _validate_urls(cls, urls: list[str]) -> list[str]:
        try:
            return validate_network_patterns(urls)
        except NetworkPatternError as exc:
            raise ValueError(str(exc)) from exc


class ScrapeRequest(BaseModel):
    url: str
    js_render: bool = False
    network: Optional[NetworkCaptureRequest] = None

class ExtractRequest(BaseModel):
    url: str
    fields: list[str]
    js_render: bool = False

class PropertyExtractRequest(BaseModel):
    url: str
    js_render: bool = True  # Default True — property portals need JS

class CreateKeyRequest(BaseModel):
    credits: int = 100
    rate_limit: int = 60

# Scraping Functions
def _fetch_static(url: str) -> tuple[str, None]:
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
    try:
        response = httpx.get(url, headers=headers, follow_redirects=True, timeout=15)
        response.raise_for_status()
        return response.text, None
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail=f"Timeout fetching {url}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch {url}: {str(e)}")

# One attempt plus one retry. Each attempt is capped so a hung Chromium
# cannot hold the worker until the platform proxy returns an empty 500.
RENDER_ATTEMPTS = 2
RENDER_ATTEMPT_TIMEOUT_SECONDS = 20
# Analytics and chat widgets often never go idle. Wait briefly, then use the DOM.
RENDER_IDLE_TIMEOUT_MS = 3000
# Railway/Docker ships a 64MB /dev/shm. Chromium crashes without this flag,
# and that crash is what surfaces as an empty 500 on heavier pages.
CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--disable-extensions",
]


class RenderError(Exception):
    """Playwright could not render a page after its retries."""


def _short_error(exc: BaseException) -> str:
    message = f"{type(exc).__name__}: {exc}".replace("\n", " ").strip()
    return message[:300]


async def _render_page(url: str) -> str:
    """One Playwright attempt. Caller applies the timeout and retry policy."""
    html, _capture = await _render_page_with_network(url, None)
    return html


async def _render_page_with_network(url: str, network_patterns: Optional[list[str]]):
    """One Playwright attempt, optionally capturing matching responses."""
    from playwright.async_api import async_playwright
    from playwright_stealth import Stealth

    stealth = Stealth()
    timeout_ms = int(RENDER_ATTEMPT_TIMEOUT_SECONDS * 1000)
    navigation_timeout_ms = max(1000, timeout_ms - 5000)
    playwright = await async_playwright().start()
    browser = None
    collector = NetworkCollector(network_patterns) if network_patterns else None
    try:
        browser = await playwright.chromium.launch(
            headless=True,
            args=CHROMIUM_ARGS,
            timeout=timeout_ms,
        )
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1366, "height": 768},
        )
        # Apply stealth to the context so init scripts run before site JS.
        await stealth.apply_stealth_async(context)
        page = await context.new_page()
        if collector is not None:
            # Listen before goto so the first document and XHR responses are kept.
            page.on("response", collector.on_response)
        # domcontentloaded returns even when third parties keep the network busy.
        # networkidle is best-effort only. Waiting on it outright was timing out,
        # and the unhandled TimeoutError became an empty HTTP 500.
        await page.goto(url, wait_until="domcontentloaded", timeout=navigation_timeout_ms)
        try:
            await page.wait_for_load_state("networkidle", timeout=RENDER_IDLE_TIMEOUT_MS)
        except Exception:
            logging.info("networkidle not reached for %s; continuing with current DOM", url)
        html = await page.content()
        capture = await collector.finish() if collector is not None else None
        return html, capture
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                logging.warning("Playwright browser.close failed for %s", url, exc_info=True)
        try:
            await playwright.stop()
        except Exception:
            logging.warning("Playwright stop failed for %s", url, exc_info=True)


async def _fetch_with_playwright(url: str) -> str:
    """Render url, retrying once. Raises RenderError if both attempts fail."""
    last_error: Exception | None = None
    for attempt in range(1, RENDER_ATTEMPTS + 1):
        try:
            return await asyncio.wait_for(
                _render_page(url),
                timeout=RENDER_ATTEMPT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            last_error = exc
            logging.warning(
                "Playwright render failed for %s (attempt %s/%s): %s",
                url,
                attempt,
                RENDER_ATTEMPTS,
                _short_error(exc),
            )
    raise RenderError(
        f"Playwright render failed after {RENDER_ATTEMPTS} attempts: {_short_error(last_error)}"
    ) from last_error


async def _fetch_with_playwright_network(url: str, network_patterns: list[str]):
    """Render url and capture matching responses, retrying once."""
    last_error: Exception | None = None
    for attempt in range(1, RENDER_ATTEMPTS + 1):
        try:
            return await asyncio.wait_for(
                _render_page_with_network(url, network_patterns),
                timeout=RENDER_ATTEMPT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            last_error = exc
            logging.warning(
                "Playwright network capture failed for %s (attempt %s/%s): %s",
                url,
                attempt,
                RENDER_ATTEMPTS,
                _short_error(exc),
            )
    reason = _short_error(last_error) if last_error is not None else "unknown error"
    raise RenderError(
        f"Playwright render failed after {RENDER_ATTEMPTS} attempts: {reason}"
    ) from last_error

def _extract_content(html: str) -> tuple[str, str]:
    content = trafilatura.extract(html, output_format="markdown", include_links=False, include_images=False, include_tables=True)
    meta = trafilatura.extract_metadata(html)
    return content, (meta.title if meta else None)


class _HeadMetaParser(HTMLParser):
    """Read the document title and description tags trafilatura leaves out of the body."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._title_done = False
        self._title_parts: list[str] = []
        self.meta_description: str | None = None
        self.og_title: str | None = None
        self.og_description: str | None = None

    def handle_starttag(self, tag, attrs):
        name = tag.lower()
        attr = {key.lower(): (value or "") for key, value in attrs if key}
        if name == "title" and not self._title_done:
            self._in_title = True
            self._title_parts = []
        if name != "meta":
            return
        content = attr.get("content", "").strip()
        if not content:
            return
        meta_name = attr.get("name", "").strip().lower()
        prop = attr.get("property", "").strip().lower()
        if meta_name == "description" and self.meta_description is None:
            self.meta_description = content
        if "og:title" in (meta_name, prop) and self.og_title is None:
            self.og_title = content
        if "og:description" in (meta_name, prop) and self.og_description is None:
            self.og_description = content

    def handle_endtag(self, tag):
        if tag.lower() == "title" and self._in_title:
            self._in_title = False
            self._title_done = True

    def handle_data(self, data):
        if self._in_title:
            self._title_parts.append(data)

    @property
    def title(self) -> str:
        return " ".join("".join(self._title_parts).split())


def _page_context(html: str) -> str:
    """Labelled title and descriptions for the extractor.

    Trafilatura's markdown omits ``<title>`` and meta descriptions, so a
    field named title or description would otherwise come back null.
    """
    if not html:
        return ""
    parser = _HeadMetaParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        logging.warning("Could not read page title or description", exc_info=True)
        return ""
    lines = []
    if parser.title:
        lines.append(f"Page title: {parser.title}")
    if parser.meta_description:
        lines.append(f"Meta description: {parser.meta_description}")
    if parser.og_title:
        lines.append(f"Open Graph title: {parser.og_title}")
    if parser.og_description:
        lines.append(f"Open Graph description: {parser.og_description}")
    return "\n".join(lines)


def _model_input(markdown: str, page_context: str, limit: int) -> str:
    """Body text for the model, with page metadata first so the limit keeps it."""
    body = markdown or ""
    context = (page_context or "").strip()
    if not context:
        return body[:limit]
    labelled = (
        "Page metadata (not always repeated in the body text):\n"
        f"{context}\n\n"
        "Page content:\n"
        f"{body}"
    )
    return labelled[:limit]


def _hide_page_context(result: dict) -> dict:
    """Drop extractor-only metadata before a scrape response is returned."""
    result.pop("page_context", None)
    return result

def _with_render_meta(result: dict, scraped: dict) -> dict:
    """Copy render outcome onto an extract response, including fallback."""
    result["js_rendered"] = bool(scraped.get("js_rendered"))
    result["js_render_fallback"] = bool(scraped.get("js_render_fallback"))
    if scraped.get("fallback_reason"):
        result["fallback_reason"] = scraped["fallback_reason"]
    return result

def _empty_network_capture() -> dict:
    return {"responses": [], "truncated": False}


async def _scrape(url: str, js_render: bool = False, network: Optional[list[str]] = None):
    js_rendered = False
    js_render_fallback = False
    fallback_reason = None
    capture = None
    # Network capture needs a live Playwright render. There is no scrape cache
    # to bypass; a network request always renders instead of using a static fetch.
    if network:
        js_render = True
    if js_render:
        try:
            if network:
                html, capture = await _fetch_with_playwright_network(url, network)
            else:
                html = await _fetch_with_playwright(url)
            js_rendered = True
        except Exception as exc:
            # A renderer crash must not escape the request. BaseHTTPMiddleware
            # turns that into an HTTP 500, and the platform proxy often drops
            # the body. Serve the static page instead and say so.
            fallback_reason = _short_error(exc)
            logging.warning(
                "JS render failed for %s; falling back to static scrape: %s",
                url,
                fallback_reason,
            )
            try:
                html, _ = _fetch_static(url)
            except HTTPException as static_exc:
                detail = static_exc.detail
                if isinstance(detail, str):
                    detail = (
                        f"{detail}. JS render failed ({fallback_reason}) "
                        "and no static page could be used."
                    )
                raise HTTPException(status_code=static_exc.status_code, detail=detail) from exc
            js_render_fallback = True
            if network:
                capture = _empty_network_capture()
    else:
        html, _ = _fetch_static(url)

    content, title = _extract_content(html)
    page_context = _page_context(html)

    if not content and not js_render:
        try:
            html = await _fetch_with_playwright(url)
            content, title = _extract_content(html)
            page_context = _page_context(html)
            js_rendered = True
        except Exception:
            logging.warning("Optional JS render failed for %s", url, exc_info=True)

    if not content:
        detail = f"Could not extract content from {url}"
        if js_render_fallback and fallback_reason:
            detail = (
                f"{detail}. JS render failed ({fallback_reason}) "
                "and the static page had no extractable content."
            )
        raise HTTPException(status_code=422, detail=detail)

    result = {
        "content": content,
        "url": url,
        "status": "success",
        "word_count": len(content.split()),
        "title": title,
        "js_rendered": js_rendered,
        "js_render_fallback": js_render_fallback,
        "page_context": page_context,
    }
    if fallback_reason:
        result["fallback_reason"] = fallback_reason
    if network is not None:
        result["network"] = capture if capture is not None else _empty_network_capture()
    return result

# Sonnet 5.5 thinks before it answers when the request omits `thinking`.
# That leading block has no "text" key, so content[0]["text"] raises KeyError.
MODEL_NO_TEXT_DETAIL = "Model response contained no usable text"


def _anthropic_message_text(response) -> str:
    """Join the text blocks from an Anthropic Messages response.

    Adaptive thinking is the default on Claude Sonnet 5.5, so a reply can
    start with a thinking block (or another non-text block) and put the
    answer in a later block. Blocks whose type is not ``text`` are skipped.
    A block with no type and a string ``text`` field is kept so a plain
    single-block reply still parses.
    """
    try:
        payload = response.json()
    except Exception:
        logging.warning("Anthropic response body was not JSON", exc_info=True)
        raise HTTPException(status_code=502, detail=MODEL_NO_TEXT_DETAIL)

    content = payload.get("content") if isinstance(payload, dict) else None
    parts: list[str] = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") not in (None, "text"):
                continue
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)

    raw_text = "".join(parts).strip()
    if raw_text:
        return raw_text

    kinds: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                kinds.append(str(block.get("type") or "untyped"))
            else:
                kinds.append(type(block).__name__)
    logging.warning("Anthropic response contained no text blocks: %s", kinds)
    raise HTTPException(status_code=502, detail=MODEL_NO_TEXT_DETAIL)


async def _extract_structured(
    markdown: str,
    url: str,
    fields: list[str],
    js_rendered: bool,
    *,
    model: str | None = None,
    page_context: str = "",
):
    """Extract named fields. ``model`` defaults to EXTRACT_MODEL and does not change it."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip() or ANTHROPIC_API_KEY
    if not api_key:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY missing")

    model_id = model or EXTRACT_MODEL
    fields_str = ", ".join(f'"{f}"' for f in fields)
    prompt = f"""Extract these fields: [{fields_str}]

Return ONLY valid JSON. Set missing fields to null.

URL: {url}

Content:
{_model_input(markdown, page_context, 8000)}"""

    async with httpx.AsyncClient() as client:
        response = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
                "anthropic-beta": "prompt-caching-2024-07-31",
            },
            json={
                "model": model_id,
                "max_tokens": 1024,
                "thinking": EXTRACT_THINKING,
                "system": [
                    {
                        "type": "text",
                        "text": "Extract exactly the requested fields from the provided content. Return ONLY valid JSON. Set missing fields to null. Do not wrap output in markdown code fences.",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=30,
        )

    if response.status_code != 200:
        raise HTTPException(status_code=502, detail=f"Anthropic error: {response.status_code} - {response.text}")

    raw_text = _anthropic_message_text(response)
    try:
        # Claude sometimes wraps JSON in markdown code fences — strip them
        if raw_text.startswith("```"):
            raw_text = raw_text.split("\n", 1)[1] if "\n" in raw_text else raw_text[3:]
            if raw_text.endswith("```"):
                raw_text = raw_text[:-3].strip()
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Malformed JSON from model")

    return {"url": url, "status": "success", "data": data, "fields_requested": fields, "fields_extracted": [k for k, v in data.items() if v is not None], "js_rendered": js_rendered, "model": model_id}

PROPERTY_SYSTEM_PROMPT = """You are a commercial property data extraction specialist. Extract structured property listing data from the provided page content.

Return ONLY valid JSON matching this exact schema. Set any field to null if the information is not present or cannot be reliably determined.

For confidence scores: use 0.95-1.0 when the value is explicitly stated on the page, 0.7-0.9 when inferred from context (e.g. use class derived from description), 0.3-0.6 when it's a best guess.

Schema:
{
  "listing_type": "sale | lease | auction | development",
  "property": {
    "address": "Full address as shown on listing",
    "coordinates": {"lat": number, "lng": number} or null,
    "asking_price": number (in minor currency unit, e.g. 450000 not "£450,000"),
    "price_qualifier": "guide_price | offers_invited | offers_over | POA | auction_guide | rent_pa | rent_pcm",
    "price_per_sqft": number or null,
    "currency": "GBP",
    "site_area_sqft": number or null,
    "site_area_acres": number or null,
    "use_class": "E | B2 | B8 | C3 | F1 | Sui Generis | mixed" or null (use current England/Wales use class system),
    "current_use": "Brief description of what the site is currently used for",
    "tenure": "freehold | leasehold | both | unknown",
    "lease_years_remaining": number or null,
    "epc_rating": "A | B | C | D | E | F | G" or null,
    "frontage_road": "Name of the main road the property fronts onto" or null,
    "description_summary": "2-3 sentence summary of the listing description",
    "bedrooms": number or null (for mixed-use or residential),
    "bathrooms": number or null,
    "floors": number or null,
    "parking": true | false | null,
    "constraints": {
      "flood_zone": "1 | 2 | 3" or null,
      "conservation_area": true | false | null,
      "listed_building": "Grade I | Grade II | Grade II*" or null | false,
      "green_belt": true | false | null
    },
    "planning": {
      "existing_consent": "Description of current planning consent" or null,
      "pending_applications": "Description of any pending applications" or null,
      "permitted_development_potential": "Any PD rights mentioned" or null
    }
  },
  "vendor": {
    "agent_name": "Name of the selling/letting agent",
    "agent_branch": "Branch/office location" or null,
    "contact_phone": "Phone number" or null,
    "listing_ref": "Agent's reference number" or null
  },
  "source": "rightmove_commercial | zoopla_commercial | onthemarket | christie | costar | loopnet | auction_house | agent_direct | other",
  "confidence": {
    "address": 0.0-1.0,
    "asking_price": 0.0-1.0,
    "site_area": 0.0-1.0,
    "use_class": 0.0-1.0,
    "tenure": 0.0-1.0,
    "epc_rating": 0.0-1.0,
    "constraints": 0.0-1.0,
    "planning": 0.0-1.0
  }
}

Rules:
- Extract ONLY from the provided content. Never fabricate data.
- Normalise prices to numeric values (450000 not "£450,000")
- Normalise areas: if given in m², convert to sqft (1 m² = 10.764 sqft). Always provide sqft. Also provide acres if site is large enough (1 acre = 43,560 sqft).
- Detect the source platform from the URL domain.
- For use_class: map to current England/Wales classes. If the listing says "retail" without specifying, use "E". If it says "industrial", use "B2". If "warehouse/distribution", use "B8".
- For listing_type: "auction" if auction guide price or auction house. "lease" if rent quoted. "sale" if capital price quoted. "development" if development opportunity.
- Keep description_summary to 2-3 sentences max — focus on key commercial features.
- Return ONLY the JSON object. No markdown fences, no commentary."""

async def _extract_property(
    markdown: str,
    url: str,
    js_rendered: bool,
    *,
    page_context: str = "",
):
    """Extract structured property data using a fixed commercial property schema."""
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=503, detail="ANTHROPIC_API_KEY missing")

    user_prompt = f"""Extract property listing data from this page.

URL: {url}

Content:
{_model_input(markdown, page_context, 12000)}"""

    async with httpx.AsyncClient() as client:
        response = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
                "anthropic-beta": "prompt-caching-2024-07-31",
            },
            json={
                "model": EXTRACT_MODEL,
                "max_tokens": 2048,
                "thinking": EXTRACT_THINKING,
                "system": [
                    {
                        "type": "text",
                        "text": PROPERTY_SYSTEM_PROMPT,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                "messages": [{"role": "user", "content": user_prompt}],
            },
            timeout=45,
        )

    if response.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=f"Anthropic error: {response.status_code} - {response.text}",
        )

    raw_text = _anthropic_message_text(response)

    # Strip markdown fences if Claude wraps them despite instructions
    if raw_text.startswith("```"):
        raw_text = raw_text.split("\n", 1)[-1]
    if raw_text.endswith("```"):
        raw_text = raw_text.rsplit("```", 1)[0]
    raw_text = raw_text.strip()

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Malformed JSON from model")

    # Build base result
    result = {
        "url": url,
        "status": "success",
        "listing_type": data.get("listing_type"),
        "property": data.get("property", {}),
        "vendor": data.get("vendor", {}),
        "source": data.get("source", "other"),
        "confidence": data.get("confidence", {}),
        "extracted_at": datetime.now(timezone.utc).isoformat(),
        "js_rendered": js_rendered,
        "model": EXTRACT_MODEL,
    }

    # Auto-enrich from UK government data sources
    try:
        property_data = result.get("property", {})
        address = property_data.get("address", "")
        coords = property_data.get("coordinates", {})
        lat = coords.get("lat") if coords else None
        lng = coords.get("lng") if coords else None

        enrichment_data = await enrich_property(
            address=address,
            lat=lat,
            lng=lng
        )
        result["enrichment"] = enrichment_data
        result["data_complete"] = enrichment_data.get("data_complete", False)
        result["failed_sources"] = enrichment_data.get("failed_sources", [])
    except Exception as e:
        result["enrichment"] = {
            "enrichment_status": "error",
            "data_complete": False,
            "failed_sources": ["enrichment_orchestrator"],
            "error": str(e)
        }
        result["data_complete"] = False
        result["failed_sources"] = ["enrichment_orchestrator"]

    return result

# Auth Helper
async def get_auth_method(request: Request) -> tuple[str, Optional[str]]:
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return ("api_key", token)
    header_key = (request.headers.get("x-api-key") or "").strip()
    if header_key:
        return ("api_key", header_key)
    if request.headers.get("payment-signature") or request.headers.get("PAYMENT-SIGNATURE"):
        return ("x402", None)
    return ("none", None)

# EIP-712 domain for USDC on Base mainnet (0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913)
USDC_BASE_EIP712_EXTRA = {"name": "USD Coin", "version": "2"}

# x402 Payment Required Response Helper
def payment_required_response(requirements: dict, resource: dict, bazaar_ext: dict):
    """Return x402 v2 compliant 402 response with PAYMENT-REQUIRED header and bazaar extension."""
    accepts = [{
        "scheme": requirements["scheme"],
        "network": requirements["network"],
        "asset": requirements["asset"],
        "amount": requirements["amount"],
        "payTo": requirements["payTo"],
        "maxTimeoutSeconds": requirements["maxTimeoutSeconds"],
        "extra": USDC_BASE_EIP712_EXTRA,
    }]

    payload = {
        "x402Version": 2,
        "error": "Payment required",
        "resource": resource,
        "accepts": accepts,
        "extensions": bazaar_ext,
    }

    return JSONResponse(
        status_code=402,
        headers={"PAYMENT-REQUIRED": base64.b64encode(json.dumps(payload).encode()).decode()},
        content={"error": "Payment required"},
    )

def _payment_for(path: str):
    """x402 price, resource, and bazaar metadata for a paid path."""
    if path == "/scrape":
        return SCRAPE_REQUIREMENTS, SCRAPE_RESOURCE, SCRAPE_BAZAAR_EXT
    if path == "/v1/scrape":
        return SCRAPE_REQUIREMENTS, SCRAPE_V1_RESOURCE, SCRAPE_BAZAAR_EXT
    if path == "/extract/property":
        return PROPERTY_REQUIREMENTS, PROPERTY_RESOURCE, PROPERTY_BAZAAR_EXT
    if path == "/extract":
        return EXTRACT_REQUIREMENTS, EXTRACT_RESOURCE, EXTRACT_BAZAAR_EXT
    if path == "/v1/uk/tenders":
        return TENDER_REQUIREMENTS, TENDER_RESOURCE, TENDER_BAZAAR_EXT
    if path == "/v1/uk/company":
        return COMPANY_REQUIREMENTS, COMPANY_RESOURCE, COMPANY_BAZAAR_EXT
    if path == "/v1/uk/company/search":
        return COMPANY_SEARCH_REQUIREMENTS, COMPANY_SEARCH_RESOURCE, COMPANY_SEARCH_BAZAAR_EXT
    if path == "/v1/uk/rns":
        return RNS_REQUIREMENTS, RNS_RESOURCE, RNS_BAZAAR_EXT
    if path == "/v1/trading/risk-score":
        return RISK_REQUIREMENTS, RISK_RESOURCE, RISK_BAZAAR_EXT
    if path == "/v1/trading/catalysts":
        return CATALYST_REQUIREMENTS, CATALYST_RESOURCE, CATALYST_BAZAAR_EXT
    if path == "/v1/trading/position-risk":
        return POSITION_RISK_REQUIREMENTS, POSITION_RISK_RESOURCE, POSITION_RISK_BAZAAR_EXT
    if path == "/v1/trading/macro-catalysts":
        return MACRO_CATALYST_REQUIREMENTS, MACRO_CATALYST_RESOURCE, MACRO_CATALYST_BAZAAR_EXT
    return None


PAID_ROUTES = {
    ("POST", "/scrape"),
    ("POST", "/v1/scrape"),
    ("POST", "/extract"),
    ("POST", "/extract/property"),
    ("GET", "/v1/uk/tenders"),
    ("GET", "/v1/uk/company"),
    ("GET", "/v1/uk/company/search"),
    ("GET", "/v1/uk/rns"),
    ("POST", "/v1/trading/risk-score"),
    ("GET", "/v1/trading/catalysts"),
    ("POST", "/v1/trading/position-risk"),
    ("GET", "/v1/trading/macro-catalysts"),
}

# Returned when a handler produces 2xx without content worth paying for.
# Upstream 4xx/5xx responses are passed through unchanged.
EMPTY_EXTRACTION_DETAIL = (
    "Empty extraction: no usable content was returned, so this call was not charged."
)


def _arm_credit_charge(request: Request, api_key: str, key_info: dict, credits: int) -> None:
    """Record an API-key charge. It is applied only after a usable 2xx response."""
    request.state.bill_api_key = api_key
    request.state.bill_credits = _charge_units(key_info, credits)
    request.state.credits_before = key_info["credits_remaining"]
    request.state.bill_mode = key_info.get("billing") or "credits"
    request.state.bill_plan = key_info.get("plan")


def _authorize_paid_key(request: Request, api_key: str, credits: int) -> dict:
    """Validate a prepaid or monthly key and arm the post-success charge."""
    key_info = validate_api_key(api_key)
    if not key_info:
        raise HTTPException(status_code=401, detail="Invalid API key")
    if "error" in key_info:
        _raise_key_error(key_info)
    needed = _charge_units(key_info, credits)
    if key_info["credits_remaining"] < needed:
        if key_info.get("billing") == "monthly":
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "Monthly quota exceeded",
                    "remaining": key_info["credits_remaining"],
                },
            )
        raise HTTPException(
            status_code=402,
            detail={
                "error": "Insufficient credits",
                "credits_remaining": key_info["credits_remaining"],
                "credits_required": credits,
            },
        )
    _arm_credit_charge(request, api_key, key_info, credits)
    return key_info


def _value_is_usable(value: Any) -> bool:
    """True when a value is present. False, zero, and nested data all count."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_value_is_usable(item) for item in value.values())
    if isinstance(value, list):
        return any(_value_is_usable(item) for item in value)
    return True


def _payload_is_usable(path: str, payload: Any) -> bool:
    """Whether a paid response is complete enough to settle or deduct for.

    A tender search with an empty result list is usable: the search ran.
    A scrape or extraction with no content is not.
    """
    if not isinstance(payload, dict):
        return False
    if path in {"/scrape", "/v1/scrape"}:
        content = payload.get("content")
        return (
            payload.get("status") == "success"
            and isinstance(content, str)
            and bool(content.strip())
        )
    if path == "/extract":
        data = payload.get("data")
        return (
            payload.get("status") == "success"
            and isinstance(data, dict)
            and any(_value_is_usable(item) for item in data.values())
        )
    if path == "/extract/property":
        prop = payload.get("property")
        return (
            payload.get("status") == "success"
            and isinstance(prop, dict)
            and _value_is_usable(prop)
        )
    if path == "/v1/uk/tenders":
        licence = payload.get("licence")
        return isinstance(payload.get("results"), list) and isinstance(licence, str) and bool(licence.strip())
    if path == "/v1/uk/company":
        company = payload.get("company")
        return (
            isinstance(company, dict)
            and _value_is_usable(company.get("company_number"))
            and _value_is_usable(company.get("name"))
        )
    if path == "/v1/uk/company/search":
        licence = payload.get("licence")
        return isinstance(payload.get("results"), list) and isinstance(licence, str) and bool(licence.strip())
    if path == "/v1/uk/rns":
        licence = payload.get("licence")
        return isinstance(payload.get("results"), list) and isinstance(licence, str) and bool(licence.strip())
    if path == "/v1/trading/risk-score":
        return (
            payload.get("verdict") in {"PASS", "SKIP"}
            and isinstance(payload.get("score"), int)
            and payload.get("disclaimer") == RISK_DISCLAIMER
        )
    if path == "/v1/trading/catalysts":
        return isinstance(payload.get("events"), list) and isinstance(payload.get("as_of"), str)
    if path == "/v1/trading/position-risk":
        return (
            payload.get("overall_status") in {"pass", "caution", "block"}
            and isinstance(payload.get("risk_score"), int)
            and payload.get("disclaimer") == POSITION_RISK_DISCLAIMER
        )
    if path == "/v1/trading/macro-catalysts":
        return (
            isinstance(payload.get("events"), list)
            and isinstance(payload.get("as_of"), str)
            and isinstance(payload.get("source_status"), dict)
        )
    return False


async def _read_response_body(response: Response) -> bytes:
    """Read a handler response.

    BaseHTTPMiddleware hands back a stream with no ``body`` attribute.
    A normal Response already has ``body`` and must not be iterated as well.
    """
    body = getattr(response, "body", None)
    if isinstance(body, memoryview):
        return body.tobytes()
    if isinstance(body, str):
        return body.encode()
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    chunks: list[bytes] = []
    iterator = getattr(response, "body_iterator", None)
    if iterator is None:
        return b""
    async for chunk in iterator:
        if isinstance(chunk, dict):
            continue
        chunks.append(chunk if isinstance(chunk, bytes) else bytes(chunk))
    return b"".join(chunks)


async def _response_payload(response: Response) -> Any:
    raw = await _read_response_body(response)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return None


async def _settle_x402(request: Request, path: str) -> Optional[str]:
    """Settle a verified payment. Returns the PAYMENT-RESPONSE header, or None.

    The settle call, receipt encoding, and failure logging match the previous
    per-route blocks. A settlement exception does not fail the request.
    """
    payload = getattr(request.state, "x402_payload", None)
    requirements = getattr(request.state, "x402_requirements", None)
    if not payload or not requirements:
        return None
    try:
        settle_result = await x402_server.settle_payment(
            payload=payload,
            requirements=requirements,
        )
        if os.environ.get("DEBUG_SETTLE"):
            print(
                f"[DEBUG_SETTLE] {path} settle_result: "
                f"{json.dumps(settle_result, default=str, indent=2)}"
            )
        return base64.b64encode(
            json.dumps(settle_result, default=str).encode()
        ).decode()
    except Exception as exc:
        print(f"Payment settlement warning: {exc}")
        if os.environ.get("DEBUG_SETTLE"):
            import traceback
            traceback.print_exc()
        return None


def _apply_credit_charge(request: Request, payload: dict, status_code: int) -> JSONResponse:
    """Deduct credits after a usable success. A lost race returns 402 and no body."""
    api_key = request.state.bill_api_key
    credits = request.state.bill_credits
    monthly = getattr(request.state, "bill_mode", "credits") == "monthly"
    charged = (
        stripe_billing.consume_monthly_call(api_key)
        if monthly
        else deduct_credits(api_key, credits, request.url.path)
    )
    if not charged:
        if monthly:
            return JSONResponse(
                status_code=429,
                content={
                    "detail": {
                        "error": "Monthly quota exceeded",
                        "remaining": 0,
                    }
                },
            )
        return JSONResponse(
            status_code=402,
            content={
                "detail": {
                    "error": "Insufficient credits",
                    "credits_remaining": request.state.credits_before,
                    "credits_required": credits,
                }
            },
        )
    body = dict(payload)
    body["auth_method"] = "api_key"
    if monthly:
        body["plan"] = getattr(request.state, "bill_plan", None)
        body["quota_remaining"] = request.state.credits_before - 1
    else:
        body["credits_remaining"] = request.state.credits_before - credits
    return JSONResponse(status_code=status_code, content=body)


async def _commit_payment(request: Request, response: Response) -> Response:
    """Settle x402 or deduct credits only when the handler returned usable 2xx content."""
    path = request.url.path
    x402_ok = bool(getattr(request.state, "x402_payment_valid", False))
    api_key = getattr(request.state, "bill_api_key", None)
    if not x402_ok and not api_key:
        return response

    if response.status_code < 200 or response.status_code >= 300:
        logging.info(
            "Not charging %s %s: handler status %s",
            request.method,
            path,
            response.status_code,
        )
        return response

    payload = await _response_payload(response)
    if not _payload_is_usable(path, payload):
        logging.info(
            "Not charging %s %s: response had no usable content",
            request.method,
            path,
        )
        return JSONResponse(status_code=422, content={"detail": EMPTY_EXTRACTION_DETAIL})

    if x402_ok:
        header = await _settle_x402(request, path)
        headers = {"PAYMENT-RESPONSE": header} if header else {}
        return JSONResponse(
            status_code=response.status_code,
            content=payload,
            headers=headers,
        )

    return _apply_credit_charge(request, payload, response.status_code)


# Middleware: x402 auth check BEFORE Pydantic validation
@app.middleware("http")
async def x402_auth_middleware(request: Request, call_next):
    """
    Intercept paid routes to check auth before Pydantic validation.
    Returns 402 immediately if no valid auth present, avoiding 422 validation errors.
    Verified x402 payments are settled, and API-key credits are deducted, only
    after the handler returns a 2xx response with usable content.
    """
    if request.method == "POST" and request.url.path in {
        "/v1/trading/risk-score",
        "/v1/trading/position-risk",
    }:
        length = request.headers.get("content-length")
        if length is not None:
            try:
                if int(length) > MAX_PAYLOAD_BYTES:
                    return JSONResponse(
                        status_code=413,
                        content={"detail": f"Payload exceeds {MAX_PAYLOAD_BYTES} bytes"},
                    )
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length"})

    if (request.method, request.url.path) in PAID_ROUTES:
        requirements_dict, resource, bazaar_ext = _payment_for(request.url.path)
        auth_method, api_key = await get_auth_method(request)

        # If no auth provided, return 402 before validation runs
        if auth_method == "none":
            return payment_required_response(requirements_dict, resource, bazaar_ext)

        # If x402 payment signature present, verify it using x402ResourceServer
        if auth_method == "x402":
            payment_sig = request.headers.get("payment-signature") or request.headers.get("PAYMENT-SIGNATURE")
            if payment_sig:
                try:
                    import base64
                    from x402 import parse_payment_payload, PaymentRequirements

                    # Decode base64 header, then parse into PaymentPayload
                    decoded_bytes = base64.b64decode(payment_sig)
                    payload = parse_payment_payload(decoded_bytes)

                    # Build proper PaymentRequirements with EIP-712 domain info
                    req_dict = requirements_dict
                    requirements = PaymentRequirements(
                        scheme=req_dict["scheme"],
                        network=req_dict["network"],
                        asset=req_dict["asset"],
                        amount=req_dict["amount"],
                        pay_to=req_dict["payTo"],
                        max_timeout_seconds=req_dict["maxTimeoutSeconds"],
                        extra={
                            "name": "USD Coin",  # EIP-712 domain name
                            "version": "2",       # EIP-712 domain version
                        }
                    )
                    
                    # Verify payment (async server)
                    await asyncio.to_thread(_ensure_x402_ready)
                    result = await x402_server.verify_payment(payload, requirements)
                    
                    print(f"Payment verification result: {result}")
                    print(f"is_valid: {result.is_valid if result else None}")
                    print(f"invalid_reason: {result.invalid_reason if result else None}")
                    print(f"invalid_message: {result.invalid_message if result else None}")
                    
                    if not result or not result.is_valid:
                        error_msg = result.invalid_message or result.invalid_reason or 'Unknown error' if result else 'No result'
                        return JSONResponse(
                            status_code=402,
                            content={"error": f"Payment verification failed: {error_msg}"}
                        )
                    
                    # Payment valid - add marker to request state
                    request.state.x402_payment_valid = True
                    request.state.x402_payment_sig = payment_sig
                    request.state.x402_payload = payload
                    request.state.x402_requirements = requirements
                except Exception as e:
                    print(f"Payment verification error: {e}")
                    return JSONResponse(
                        status_code=402,
                        content={"error": f"Payment verification error: {str(e)}"}
                    )

    response = await call_next(request)
    if (request.method, request.url.path) in PAID_ROUTES:
        return await _commit_payment(request, response)
    return response

def _scrape_network_patterns(body: ScrapeRequest) -> Optional[list[str]]:
    if body.network is None:
        return None
    return list(body.network.urls)


async def _handle_scrape(body: ScrapeRequest, request: Request, resource: dict):
    patterns = _scrape_network_patterns(body)
    auth_method, api_key = await get_auth_method(request)

    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, SCRAPE_CREDITS)
        result = _hide_page_context(await _scrape(body.url, body.js_render, network=patterns))
        result["auth_method"] = "api_key"
        return result

    # x402 payment was verified in middleware. Settlement happens after this
    # returns, and only when the response is a usable success.
    if getattr(request.state, "x402_payment_valid", False):
        result = _hide_page_context(await _scrape(body.url, body.js_render, network=patterns))
        result["auth_method"] = "x402"
        return result

    return payment_required_response(SCRAPE_REQUIREMENTS, resource, SCRAPE_BAZAAR_EXT)


# Endpoints
@app.post("/scrape")
async def scrape(body: ScrapeRequest, request: Request):
    return await _handle_scrape(body, request, SCRAPE_RESOURCE)


@app.post("/v1/scrape")
async def scrape_v1(body: ScrapeRequest, request: Request):
    """Same scrape contract as POST /scrape, including optional network capture."""
    return await _handle_scrape(body, request, SCRAPE_V1_RESOURCE)

@app.post("/extract/property")
async def extract_property(body: PropertyExtractRequest, request: Request):
    """Extract structured commercial property data from a listing URL.
    Fixed schema. No fields parameter is needed. Returns normalised property
    intelligence with confidence scores per field."""

    # Check for API key auth
    auth_method, api_key = await get_auth_method(request)

    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, PROPERTY_CREDITS)
        scraped = await _scrape(body.url, body.js_render)
        result = await _extract_property(
            scraped["content"],
            body.url,
            scraped["js_rendered"],
            page_context=scraped.get("page_context") or "",
        )
        _with_render_meta(result, scraped)
        result["auth_method"] = "api_key"
        return result

    # x402 payment was verified in middleware and is settled only on success.
    if getattr(request.state, "x402_payment_valid", False):
        scraped = await _scrape(body.url, body.js_render)
        result = await _extract_property(
            scraped["content"],
            body.url,
            scraped["js_rendered"],
            page_context=scraped.get("page_context") or "",
        )
        _with_render_meta(result, scraped)
        result["auth_method"] = "x402"
        return result

    # No valid auth
    return payment_required_response(
        PROPERTY_REQUIREMENTS, PROPERTY_RESOURCE, PROPERTY_BAZAAR_EXT
    )

@app.post("/extract")
async def extract(body: ExtractRequest, request: Request):
    # Check for API key auth
    auth_method, api_key = await get_auth_method(request)

    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, EXTRACT_CREDITS)
        scraped = await _scrape(body.url, body.js_render)
        result = await _extract_structured(
            scraped["content"],
            body.url,
            body.fields,
            scraped["js_rendered"],
            page_context=scraped.get("page_context") or "",
        )
        _with_render_meta(result, scraped)
        result["auth_method"] = "api_key"
        return result

    # x402 payment was verified in middleware and is settled only on success.
    if getattr(request.state, "x402_payment_valid", False):
        scraped = await _scrape(body.url, body.js_render)
        result = await _extract_structured(
            scraped["content"],
            body.url,
            body.fields,
            scraped["js_rendered"],
            page_context=scraped.get("page_context") or "",
        )
        _with_render_meta(result, scraped)
        result["auth_method"] = "x402"
        return result

    # No valid auth
    return payment_required_response(EXTRACT_REQUIREMENTS, EXTRACT_RESOURCE, EXTRACT_BAZAAR_EXT)

@app.get("/v1/uk/tenders")
async def uk_tenders(
    request: Request,
    q: Optional[str] = None,
    region: Optional[str] = None,
    updated_from: Optional[str] = None,
    stage: Optional[str] = None,
    limit: int = 25,
    cursor: Optional[str] = None,
):
    """Search UK public tender notices from Find a Tender and Contracts Finder.

    $0.02 USDC per search, up to 25 results. Notice data is published under the
    Open Government Licence v3.0. Contact names, emails, and telephone numbers
    are omitted. Pass next_cursor back with the same q, region, updated_from,
    and stage to read the next page of a cached search.
    """
    auth_method, api_key = await get_auth_method(request)
    paid_x402 = getattr(request.state, "x402_payment_valid", False)

    key_info = None
    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, TENDER_CREDITS)
    elif not paid_x402:
        return payment_required_response(
            TENDER_REQUIREMENTS, TENDER_RESOURCE, TENDER_BAZAAR_EXT
        )

    try:
        result = await tender_service.search(
            q=q,
            region=region,
            updated_from=updated_from,
            stage=stage,
            limit=limit,
            cursor=cursor,
        )
    except TenderQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TenderUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if auth_method == "api_key":
        result["auth_method"] = "api_key"
        return result

    result["auth_method"] = "x402"
    return result


def _company_auth(request: Request, auth_method: str, api_key: Optional[str]):
    """Shared auth for the company routes. Returns a 402 response or None."""
    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, COMPANY_CREDITS)
        return None
    if not getattr(request.state, "x402_payment_valid", False):
        requirements, resource, bazaar = _payment_for(request.url.path)
        return payment_required_response(requirements, resource, bazaar)
    return None


@app.get("/v1/uk/company")
async def uk_company(
    request: Request,
    number: Optional[str] = None,
    filings: int = 10,
):
    """UK company profile from the Companies House public register.

    $0.01 USDC per lookup. Returns name, status, type, incorporation and
    dissolution dates, registered office, SIC codes, previous names, accounts
    and confirmation statement due dates with overdue flags, and up to 25
    recent filings. Officer and PSC names are omitted. An unknown company
    number returns 404 and is not charged.
    """
    auth_method, api_key = await get_auth_method(request)
    unpaid = _company_auth(request, auth_method, api_key)
    if unpaid is not None:
        return unpaid
    try:
        result = await company_service.lookup(number=number, filings=filings)
    except CompanyQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CompanyNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CompanyUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    result["auth_method"] = "api_key" if auth_method == "api_key" else "x402"
    return result


@app.get("/v1/uk/company/search")
async def uk_company_search(
    request: Request,
    q: Optional[str] = None,
    limit: int = 10,
):
    """Find UK companies by name on the Companies House public register.

    $0.01 USDC per search, up to 20 matches. Pass a result's company_number
    to GET /v1/uk/company for the full profile and filings.
    """
    auth_method, api_key = await get_auth_method(request)
    unpaid = _company_auth(request, auth_method, api_key)
    if unpaid is not None:
        return unpaid
    try:
        result = await company_service.search(q=q, limit=limit)
    except CompanyQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CompanyUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    result["auth_method"] = "api_key" if auth_method == "api_key" else "x402"
    return result


@app.get("/v1/uk/grants")
async def uk_grants(
    q: Optional[str] = None,
    region: Optional[str] = None,
    type: Optional[str] = None,
    limit: int = 25,
    offset: int = 0,
):
    """Free. UK grant and funding schemes listed on GOV.UK (Open Government Licence v3.0).

    Query: q (keywords), region (for example north-west, scotland, london),
    type (grant by default; also loan, equity, finance, expertise-and-advice,
    recognition-award or all), limit (1 to 50, default 25) and offset.
    Each result links to its GOV.UK page for eligibility and how to apply.
    The query is echoed back, including type=all. If GOV.UK cannot be reached,
    a cached result is returned with stale set to true.
    """
    try:
        return await grants_service.search(
            q=q, region=region, type=type, limit=limit, offset=offset
        )
    except GrantsQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except GrantsUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/v1/uk/rns")
async def uk_rns(
    request: Request,
    ticker: Optional[str] = None,
    q: Optional[str] = None,
    category: Optional[str] = None,
    from_date: Optional[str] = None,
    since: Optional[str] = None,
    limit: int = 20,
):
    """UK listed company regulatory announcements from the National Storage Mechanism.

    $0.02 USDC per search, up to 25 announcements. Covers RNS and other Primary
    Information Provider filings stored in the archive, including trading updates,
    results, director dealings, contract wins, mergers and holdings. The archive
    can lag publication by up to 48 hours. Query: ticker (for example AZN, RR.
    or BARC), q (headline or company), category (trading_update, results,
    director_dealing, contract, ma or other), from_date or since (ISO date),
    and limit (1 to 25, default 20). Missing values are returned as null.
    """
    auth_method, api_key = await get_auth_method(request)
    paid_x402 = getattr(request.state, "x402_payment_valid", False)

    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, RNS_CREDITS)
    elif not paid_x402:
        return payment_required_response(RNS_REQUIREMENTS, RNS_RESOURCE, RNS_BAZAAR_EXT)

    try:
        result = await rns_service.search(
            ticker=ticker,
            q=q,
            category=category,
            from_date=from_date,
            since=since,
            limit=limit,
        )
    except RnsQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RnsUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    result["auth_method"] = "api_key" if auth_method == "api_key" else "x402"
    return result


def _billing_error(exc: BillingError):
    raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@app.post("/v1/trading/risk-score")
async def trading_risk_score(request: Request):
    """Deterministic pre-trade options risk math. Not financial advice or a trade signal."""
    auth_method, api_key = await get_auth_method(request)
    paid_x402 = getattr(request.state, "x402_payment_valid", False)
    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, RISK_CREDITS)
    elif not paid_x402:
        return payment_required_response(RISK_REQUIREMENTS, RISK_RESOURCE, RISK_BAZAAR_EXT)

    raw = await request.body()
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"Payload exceeds {MAX_PAYLOAD_BYTES} bytes")
    try:
        payload = json.loads(raw.decode() or "null")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="JSON object body is required") from exc
    try:
        result = score_setup(payload)
    except RiskQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result["auth_method"] = "api_key" if auth_method == "api_key" else "x402"
    return result


@app.get("/v1/trading/catalysts")
async def trading_catalysts(
    request: Request,
    ticker: Optional[str] = None,
    days: int = 14,
    type: str = "all",
):
    """Upcoming US macro dates and, when requested, recent UK RNS filings."""
    auth_method, api_key = await get_auth_method(request)
    paid_x402 = getattr(request.state, "x402_payment_valid", False)
    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, CATALYST_CREDITS)
    elif not paid_x402:
        return payment_required_response(
            CATALYST_REQUIREMENTS, CATALYST_RESOURCE, CATALYST_BAZAAR_EXT
        )
    try:
        result = await build_calendar(
            rns_service=rns_service,
            ticker=ticker,
            days=days,
            type=type,
        )
    except CatalystQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RnsUpstreamError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    result["auth_method"] = "api_key" if auth_method == "api_key" else "x402"
    return result


@app.post("/v1/trading/position-risk")
async def trading_position_risk(request: Request):
    """Deterministic position-sizing and trade-rule math. Not financial advice or a trade signal."""
    auth_method, api_key = await get_auth_method(request)
    paid_x402 = getattr(request.state, "x402_payment_valid", False)
    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, POSITION_RISK_CREDITS)
    elif not paid_x402:
        return payment_required_response(
            POSITION_RISK_REQUIREMENTS, POSITION_RISK_RESOURCE, POSITION_RISK_BAZAAR_EXT
        )

    raw = await request.body()
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"Payload exceeds {MAX_PAYLOAD_BYTES} bytes")
    try:
        payload = json.loads(raw.decode() or "null")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="JSON object body is required") from exc
    try:
        result = score_position_risk(payload)
    except PositionRiskQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result["auth_method"] = "api_key" if auth_method == "api_key" else "x402"
    return result


@app.get("/v1/trading/macro-catalysts")
async def trading_macro_catalysts(
    request: Request,
    symbols: Optional[str] = None,
    days: int = 7,
    include_macro: bool = True,
):
    """Upcoming macro dates and, when requested, ticker earnings dates."""
    auth_method, api_key = await get_auth_method(request)
    paid_x402 = getattr(request.state, "x402_payment_valid", False)
    if auth_method == "api_key":
        _authorize_paid_key(request, api_key, MACRO_CATALYST_CREDITS)
    elif not paid_x402:
        return payment_required_response(
            MACRO_CATALYST_REQUIREMENTS, MACRO_CATALYST_RESOURCE, MACRO_CATALYST_BAZAAR_EXT
        )
    try:
        result = await macro_catalyst_service.build_calendar(
            symbols=symbols,
            days=days,
            include_macro=include_macro,
        )
    except MacroCatalystQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result["auth_method"] = "api_key" if auth_method == "api_key" else "x402"
    return result


@app.get("/v1/plans")
async def list_plans():
    """Public monthly API-key plans and pay-per-call x402 prices."""
    return stripe_billing.plans_document()


class CheckoutRequest(BaseModel):
    plan: str
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None
    customer_email: Optional[str] = None


class ClaimRequest(BaseModel):
    session_id: str
    claim_token: str


@app.post("/v1/keys/checkout")
async def keys_checkout(body: CheckoutRequest):
    """Create a Stripe Checkout session for a monthly API-key plan."""
    try:
        return stripe_billing.create_checkout_session(
            plan_id=body.plan,
            success_url=body.success_url,
            cancel_url=body.cancel_url,
            customer_email=body.customer_email,
        )
    except BillingError as exc:
        _billing_error(exc)


@app.post("/v1/keys/webhook")
async def keys_webhook(request: Request):
    """Verify a Stripe webhook and provision, renew, or revoke monthly API keys."""
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    try:
        event = stripe_billing.verify_webhook_signature(payload, signature)
        return stripe_billing.handle_stripe_event(event)
    except BillingError as exc:
        _billing_error(exc)


@app.post("/v1/keys/claim")
async def keys_claim(body: ClaimRequest):
    """Return a newly provisioned monthly API key once, after Checkout payment."""
    try:
        return stripe_billing.claim_key(session_id=body.session_id, claim_token=body.claim_token)
    except BillingError as exc:
        _billing_error(exc)


@app.get("/v1/keys/usage")
async def keys_usage(request: Request):
    """Return the current monthly plan, calls used, and remaining quota."""
    auth_method, api_key = await get_auth_method(request)
    if auth_method != "api_key" or not api_key:
        raise HTTPException(status_code=401, detail="API key required")
    try:
        return stripe_billing.usage_for_key(api_key)
    except BillingError as exc:
        _billing_error(exc)


@app.get("/health")
async def health():
    """Health check endpoint"""
    facilitators = [XPAY_FACILITATOR]
    if CDP_API_KEY_ID and CDP_API_KEY_SECRET:
        facilitators.append(CDP_FACILITATOR)

    return {
        "status": "ok",
        "version": APP_VERSION,
        "facilitators": facilitators,
        "auth_methods": ["x402", "api_key"]
    }

@app.get("/")
async def root():
    """Root endpoint - redirects to docs"""
    return {
        "service": "TerraDeed Scrape API",
        "version": APP_VERSION,
        "documentation": "https://www.terradeed.co.uk/api",
        "endpoints": {
            "scrape": {"path": "/scrape", "method": "POST", "price": SCRAPE_PRICE, "auth": ["x402", "api_key"]},
            "scrape_v1": {"path": "/v1/scrape", "method": "POST", "price": SCRAPE_PRICE, "auth": ["x402", "api_key"], "description": "Same scrape contract as POST /scrape. Optional network.urls captures matching background JSON responses."},
            "extract": {"path": "/extract", "method": "POST", "price": EXTRACT_PRICE, "auth": ["x402", "api_key"]},
            "extract_property": {"path": "/extract/property", "method": "POST", "price": PROPERTY_PRICE, "auth": ["x402", "api_key"], "description": "UK commercial property intelligence. Attempts enrichment from government open data where available."},
            "uk_tenders": {"path": "/v1/uk/tenders", "method": "GET", "price": TENDER_PRICE, "auth": ["x402", "api_key"], "description": "UK public tender notices from Find a Tender and Contracts Finder. OGL v3.0. Up to 25 results."},
            "uk_company": {"path": "/v1/uk/company", "method": "GET", "price": COMPANY_PRICE, "auth": ["x402", "api_key"], "description": "UK company profile from Companies House: status, overdue flags, SIC codes, recent filings. Officer names omitted."},
            "uk_company_search": {"path": "/v1/uk/company/search", "method": "GET", "price": COMPANY_PRICE, "auth": ["x402", "api_key"], "description": "Find UK companies by name on the Companies House register. Up to 20 matches."},
            "uk_grants": {"path": "/v1/uk/grants", "method": "GET", "price": "free", "auth": [], "description": "UK grant and funding schemes from GOV.UK (OGL v3.0). Filter by q, region, type. Up to 50 results."},
            "uk_rns": {"path": "/v1/uk/rns", "method": "GET", "price": RNS_PRICE, "auth": ["x402", "api_key"], "description": "UK listed company regulatory announcements from the National Storage Mechanism. Filter by ticker, keyword, category and date. Up to 25 results."},
            "trading_risk_score": {"path": "/v1/trading/risk-score", "method": "POST", "price": RISK_PRICE, "auth": ["x402", "api_key"], "description": "Deterministic options risk math and a PASS or SKIP rules check. Not financial advice or a trade signal."},
            "trading_catalysts": {"path": "/v1/trading/catalysts", "method": "GET", "price": CATALYST_PRICE, "auth": ["x402", "api_key"], "description": "US FOMC and CPI dates plus recent UK RNS filings when requested."},
            "trading_position_risk": {"path": "/v1/trading/position-risk", "method": "POST", "price": POSITION_RISK_PRICE, "auth": ["x402", "api_key"], "description": "Deterministic position-sizing and trade-rule math. Not financial advice or a trade signal."},
            "trading_macro_catalysts": {"path": "/v1/trading/macro-catalysts", "method": "GET", "price": MACRO_CATALYST_PRICE, "auth": ["x402", "api_key"], "description": "Upcoming FOMC, CPI, NFP, BoE and ticker earnings dates. Missing sources are reported honestly."},
            "plans": {"path": "/v1/plans", "method": "GET", "price": "free", "auth": [], "description": "Monthly API-key plans and pay-per-call x402 prices."},
            "health": {"path": "/health", "method": "GET"}
        }
    }

# llms.txt — agent discovery (served at both /llms.txt and /.well-known/llms.txt)
LLMS_TXT = """# TerraDeed Scrape API

> x402-powered web data and UK public data for AI agents. Pay per call, no account:
> 
> • `/scrape` and `/v1/scrape`: Clean, LLM-ready markdown from any URL. JavaScript rendering included. Optional network.urls captures matching background JSON or text responses. Feed web content directly into agent context without parsing HTML. $0.01 USDC.
> • `/extract` — Structured JSON from any webpage. Name the fields you want — company data, job listings, product specs, contact details, financial figures — and get them back. No scraper configuration needed. $0.05 USDC.
> • `/extract/property` — UK commercial property and land intelligence from any listing URL. Structured data: address, price, site area, use class, tenure, frontage, coordinates. Attempts enrichment from Environment Agency flood risk, Historic England listed buildings, and DLUHC EPC data where available. $0.10 USDC.
> • `/v1/uk/tenders` — UK public tender notices from the Find a Tender and Contracts Finder OCDS APIs. Keyword, region, stage, and updated-from filters. Up to 25 results. Open Government Licence v3.0. Contact names, emails, and phone numbers are omitted. $0.02 USDC.
> • `/v1/uk/company`: UK company profile from the Companies House public register: status, type, incorporation date, registered office, SIC codes, accounts and confirmation statement due dates with overdue flags, and recent filings. No Companies House API key needed. Officer names omitted. $0.01 USDC.
> • `/v1/uk/company/search`: Find UK companies by name on the Companies House register. Up to 20 matches. $0.01 USDC.
> • `/v1/uk/rns`: UK listed company regulatory announcements from the National Storage Mechanism, including RNS filings. Filter by ticker, keyword, category and date. Up to 25 results. $0.02 USDC.
> • `/v1/trading/risk-score`: Deterministic options risk math for a described setup. Returns max profit, max loss, breakeven, credit to width, account risk percent, implied daily move, optional portfolio stress, and a PASS or SKIP rules check. Not financial advice or a trade signal. $0.01 USDC.
> • `/v1/trading/catalysts`: Upcoming US FOMC and CPI dates for 2026-2027, plus recent UK National Storage Mechanism filings when a UK ticker or type=uk_rns is requested. $0.01 USDC.
> • `/v1/trading/position-risk`: Deterministic position-sizing and trade-rule math. Returns unit risk, suggested max size, stop distance, reward-to-risk, portfolio heat, rule checks, overall_status, and a 0-100 risk score. Not financial advice or a trade signal. $0.01 USDC.
> • `/v1/trading/macro-catalysts`: Upcoming FOMC, CPI, NFP and Bank of England dates, plus ticker earnings dates from public sources. Missing live sources are reported in source_status; dates are never invented. $0.01 USDC.
> • `/v1/uk/grants`: Free UK grant and funding schemes from GOV.UK. Filter by keyword, region and type. Open Government Licence v3.0.
> • `/v1/plans`: Free listing of monthly API-key plans (Starter £29 / 5,000 calls, Quant/Pro £79 / 25,000 calls, Scale £199 / 100,000 calls) and pay-per-call x402 prices.
> 
> Pay per request via the x402 protocol (HTTP 402) with USDC on Base mainnet, or send a monthly API key in Authorization: Bearer or X-API-Key. First byte to paid response in one retry cycle.

## What this API does

- **Scrape** (`POST /scrape` or `POST /v1/scrape`, $0.01 USDC): Clean, LLM-ready markdown from any URL. JavaScript rendering included. Optional `network.urls` captures matching background JSON without LLM extraction.
- **Extract** (`POST /extract`, $0.05 USDC) — Structured JSON from any webpage. Name the fields you want — company data, job listings, product specs, contact details, financial figures — and get them back. No scraper configuration needed.
- **Extract Property** (`POST /extract/property`, $0.10 USDC) — UK commercial property and land intelligence from any listing URL. Attempts enrichment from Environment Agency flood risk, Historic England listed buildings, and DLUHC EPC data where available. Site acquisition teams use this for initial screening.

- You need the readable content of a web page as markdown for summarisation, RAG ingestion, or analysis → `POST /scrape` or `POST /v1/scrape` ($0.01)
- You need raw background JSON that a JS-heavy page loads, without LLM extraction → `POST /v1/scrape` with `network.urls` glob patterns ($0.01)
- You need specific named fields from a page as machine-usable JSON (prices, titles, contact details, specs, team structures) → `POST /extract` ($0.05)
- You need structured UK commercial property intelligence with government data enrichment (flood risk, listed buildings, EPC) from any listing → `POST /extract/property` ($0.10)
- You need to check a UK company (KYB, supplier or customer checks, lead enrichment, credit control): status, overdue accounts or confirmation statement, SIC codes, recent filings → `GET /v1/uk/company?number=...` ($0.01). Find the number first with `GET /v1/uk/company/search?q=...` ($0.01)
- You need UK listed company regulatory announcements (trading updates, results, director dealings, contracts, mergers, holdings) → `GET /v1/uk/rns` ($0.02). Optional filters: ticker, q, category, from_date or since, limit.
- You need UK government grant and funding schemes → `GET /v1/uk/grants` (free). Optional filters: q, region, type, limit, offset.
- You need deterministic options risk math for a described setup (max profit, max loss, breakeven, risk percent, event block, optional portfolio stress) → `POST /v1/trading/risk-score` ($0.01). This is not financial advice or a trade signal.
- You need upcoming FOMC or CPI dates, or recent UK RNS filings for a ticker → `GET /v1/trading/catalysts` ($0.01). Optional filters: ticker, days (1 to 90, default 14), type (`all`, `macro`, `uk_rns`).
- You need deterministic position-sizing and trade-rule math (unit risk, suggested size, heat, rule checks, risk score) → `POST /v1/trading/position-risk` ($0.01). This is not financial advice or a trade signal.
- You need upcoming FOMC, CPI, NFP, BoE or earnings dates → `GET /v1/trading/macro-catalysts` ($0.01). Optional filters: symbols (comma-separated, max 10), days (1 to 30, default 7), include_macro (default true).
- You want a monthly API key instead of paying per call → `GET /v1/plans`, then `POST /v1/keys/checkout`.
- The page requires JavaScript rendering → add `"js_render": true` to any endpoint. If rendering fails, the API retries once and then falls back to a static fetch. The response sets `js_render_fallback` to true and includes `fallback_reason` instead of returning an empty HTTP 500.
- You do NOT need this API for: pages you can fetch directly without markup cleanup, or sites that prohibit automated access in their terms

## Endpoints

### POST /scrape and POST /v1/scrape

Clean, LLM-ready markdown from any URL. JavaScript rendering included. Optional `network.urls` (1 to 10 full-URL glob patterns) captures matching background fetch and XHR responses. Network capture always renders live, stays at the scrape price, and never returns request headers, cookies, or credentials.

Request body (JSON):

    {"url": "https://example-jobsite.com/listing/senior-frontend-engineer-fintech", "js_render": true}

Network capture example:

    {"url": "https://example.com/products", "network": {"urls": ["https://api.example.com/v1/products*"]}}

**Returns:**
```json
{
  "content": "# Page Title

Clean markdown...",
  "url": "https://example.com",
  "status": "success",
  "word_count": 142,
  "title": "Page Title",
  "js_rendered": false,
  "auth_method": "x402"
}
```

    {
      "content": "# Senior Frontend Engineer — FinTech Start-up\\n\\n**Location:** London, UK (Hybrid — 2 days in office)\\n\\n**Salary:** £65,000 – £80,000 + equity\\n\\n## About the Role\\n\\nWe're looking for a Senior Frontend Engineer to lead our customer dashboard rebuild...",
      "url": "https://example-jobsite.com/listing/senior-frontend-engineer-fintech",
      "status": "success",
      "word_count": 142,
      "title": "Senior Frontend Engineer — FinTech Start-up",
      "js_rendered": true,
      "auth_method": "x402"
    }
  },
  "vendor": {
    "agent_name": "Savills (UK) Ltd",
    "agent_branch": "Bristol",
    "contact_phone": "+44 (0)117 902 7000",
    "listing_ref": "SAV-BRS-2026-0542"
  },
  "source": "savills_commercial",
  "confidence": {
    "address": 0.98,
    "asking_price": 0.95,
    "site_area": 0.72,
    "use_class": 0.85,
    "tenure": 0.97,
    "epc_rating": 0.91,
    "constraints": 0.88,
    "planning": 0.65
  },
  "auth_method": "x402"
}
```

## Contact

### POST /extract — $0.05 USDC

Structured JSON from any webpage. Name the fields you want — company data, job listings, product specs, contact details, financial figures — and get them back. No scraper configuration needed.

Request body (JSON):

    {"url": "https://savills.co.uk/commercial-property-for-sale/unit-5-bristol-road-bs1-4na", "fields": ["company_name", "services", "team_size", "location", "phone", "website", "specialisms"]}

- `url` (string, required): public URL to extract from
- `fields` (array of strings, required, min 1): field names to extract. Use descriptive names — "price_per_month" beats "p1"
- `js_render` (boolean, default false). On renderer failure the call still returns 200 from the static page, with `js_render_fallback: true` and a short `fallback_reason`.

Response (JSON):

    {
      "url": "https://savills.co.uk/commercial-property-for-sale/unit-5-bristol-road-bs1-4na",
      "status": "success",
      "data": {
        "company_name": "Savills (UK) Ltd",
        "services": ["Commercial property sales", "Investment advisory", "Development consultancy", "Valuation"],
        "team_size": "250+",
        "location": "33 Margaret Street, London W1G 0JD",
        "phone": "+44 (0)20 7016 3600",
        "website": "https://www.savills.co.uk",
        "specialisms": ["Office", "Retail", "Industrial", "Residential development"]
      },
      "fields_requested": ["company_name", "services", "team_size", "location", "phone", "website", "specialisms"],
      "fields_extracted": ["company_name", "services", "team_size", "location", "phone", "website", "specialisms"],
      "auth_method": "x402"
    }

Fields not present on the page are returned as null rather than hallucinated.

### POST /extract/property — $0.10 USDC

UK commercial property and land intelligence from any listing URL. Structured data: address, price, site area, use class, tenure, frontage, coordinates. Attempts enrichment from Environment Agency flood risk, Historic England listed buildings, and DLUHC EPC data where available.

Request body (JSON):

    {"url": "https://www.rightmove.co.uk/commercial-property-for-sale/property-12345.html"}

- `url` (string, required): public URL of a UK commercial property listing
- `js_render` (boolean, default true): property portals require JavaScript. Renderer failure falls back to a static fetch and sets `js_render_fallback: true`.

Response (JSON):

    {
      "url": "https://www.rightmove.co.uk/commercial-property-for-sale/property-12345.html",
      "status": "success",
      "listing_type": "sale",
      "property": {
        "address": "259 Bristol Road, Selly Oak, Birmingham B29 6NA",
        "coordinates": {"lat": 52.4401, "lng": -1.9357},
        "asking_price": 850000,
        "price_qualifier": "offers_over",
        "currency": "GBP",
        "site_area_sqft": 5200,
        "site_area_acres": 0.12,
        "use_class": "E",
        "current_use": "Former bank branch with ATM recess and strong room",
        "tenure": "freehold",
        "lease_years_remaining": null,
        "epc_rating": "C",
        "frontage_road": "Bristol Road (A38)",
        "description_summary": "Prominent corner unit on busy arterial route. 120 ft frontage. Former banking premises with vault, ATM housing, and disabled access. Suitable for retail, restaurant, or mixed-use redevelopment subject to planning.",
        "constraints": {
          "flood_zone": "3",
          "conservation_area": false,
          "listed_building": "Grade II",
          "green_belt": false
        },
        "planning": {
          "existing_consent": null,
          "pending_applications": null,
          "permitted_development_potential": "Class E to residential (PDR 2021) may apply subject to prior approval"
        }
      },
      "vendor": {
        "agent_name": "Christie & Co",
        "agent_branch": "Birmingham",
        "contact_phone": "0121 643 5555",
        "listing_ref": "BIR250184"
      },
      "source": "rightmove_commercial",
      "confidence": {
        "address": 1.0,
        "asking_price": 1.0,
        "site_area": 0.75,
        "use_class": 0.9,
        "tenure": 1.0,
        "epc_rating": 0.85,
        "constraints": 0.95,
        "planning": 0.6
      },
      "auth_method": "x402"
    }

### GET /v1/uk/tenders — $0.02 USDC

UK public tender notices from Find a Tender and Contracts Finder. One search returns up to 25 notices.

Query parameters:

- `q` (string): case-insensitive words matched against title, buyer, and description. The description itself is not returned.
- `region` (string, default `uk`): `uk`, `england`, `scotland`, `wales`, `northern-ireland`, `north-west`, `north-east`, `yorkshire-and-the-humber`, `east-midlands`, `west-midlands`, `east-of-england`, `london`, `south-east`, `south-west`. Region hints are approximate (NUTS code, region name, or postcode area).
- `updated_from` (string): `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM:SS`. Defaults to 30 days before the search.
- `stage` (string): `planning`, `tender`, or `award`.
- `limit` (integer, default 25, max 25).
- `cursor` (string): `next_cursor` from the previous response. Repeat the same `q`, `region`, `updated_from`, and `stage`.

The response includes `licence` `OGL-UK-3.0` and the attribution line required for Open Government Licence reuse. Contact names, emails, and telephone numbers are removed.

### GET /v1/uk/company: $0.01 USDC

UK company profile from the Companies House public register. No Companies House API key or account is needed.

Query parameters:

- `number` (string, required): Companies House company number, for example `00445790`, `SC540749`, or `OC123456`. Short numeric numbers are zero-padded.
- `filings` (integer, default 10, 0 to 25): how many recent filings to include.

Returns `company` (company_number, name, status, status_detail, type, date_of_creation, date_of_cessation, registered_office_address, sic_codes, previous_names, accounts and confirmation_statement with next_made_up_to, next_due, last_made_up_to, overdue) and `filings` (date, type, category, description, document_url). Company-level data only: officer and PSC filings keep their date and type, but the name is replaced with a neutral label and no document link is given. An unknown number returns 404 and is not charged.

### GET /v1/uk/company/search: $0.01 USDC

Find UK companies by name. Query parameters: `q` (string, required, 2 to 160 characters) and `limit` (integer, default 10, max 20). Each result has company_number, name, date_of_creation, date_of_cessation, dissolved, registered_office_address, matched_previous_name, and url. A search with no matches is still a completed search and is charged.

### GET /v1/uk/rns: $0.02 USDC

UK listed company regulatory announcements from the National Storage Mechanism, including RNS filings. One search returns up to 25 announcements. The archive can lag publication by up to 48 hours.

Query parameters:

- `ticker` (string): London listing symbol, for example `AZN`, `RR.` or `BARC`.
- `q` (string): words matched against headline and company name.
- `category` (string): `trading_update`, `results`, `director_dealing`, `contract`, `ma` or `other`.
- `from_date` or `since` (string): ISO date, for example `2026-12-01`.
- `limit` (integer, default 20, max 25).

Each result has id, ticker, company, headline, category, published_at, summary, url and source. Missing values are null. The response includes `licence`, `attribution` and `sources`.

### POST /v1/trading/risk-score: $0.01 USDC

Deterministic options risk math for one described setup. Strategies: bull_put_spread, bear_call_spread, cash_secured_put, covered_call, long_call, long_put, iron_condor. Required fields include strategy, underlying_price, strikes, credit or debit, dte, iv, and account_balance. Optional fields include hv_20, hv_30, risk_caps, positions with spy_price, event (earnings, cpi, fomc) with override_reason, and historical win_rate, avg_win, avg_loss. The response includes verdict, score, reasons, max_profit, max_loss, breakeven, credit_to_width, risk_pct_of_account, implied_daily_move, and the disclaimer "Deterministic risk math only; not financial advice or a trade signal." Short-premium setups across earnings, CPI, or FOMC return SKIP unless a written override_reason is supplied. Payload limit 32768 bytes.

### GET /v1/trading/catalysts: $0.01 USDC

Upcoming US FOMC and CPI dates for 2026-2027. Query parameters: ticker (optional), days (default 14, max 90), type (`all`, `macro`, or `uk_rns`). When a UK ticker or type=uk_rns is requested, recent National Storage Mechanism filings are included from the same archive as `/v1/uk/rns`.

### POST /v1/trading/position-risk: $0.01 USDC

Deterministic trade-rule and position-sizing math. Required fields: account_equity, entry_price, stop_loss_price, side (`long` or `short`). Optional fields: risk_per_trade_pct (default 1.0, range 0.05 to 10), target_price, open_positions, current_portfolio_heat_pct, recent_daily_drawdown_pct, recent_weekly_drawdown_pct, consecutive_losses, and rule_limits (max_daily_loss_pct, max_heat_pct, min_rr_ratio, max_consecutive_losses_before_cooldown). The response includes dollar and unit risk, suggested max units and notional, stop distance percent, reward-to-risk when a target is given, post-trade portfolio heat, rule_checks, overall_status (`pass`, `caution`, or `block`), a 0-100 risk_score with component breakdown, and a disclaimer that this is software and rules math only, not financial advice. Payload limit 32768 bytes.

### GET /v1/trading/macro-catalysts: $0.01 USDC

Upcoming FOMC, CPI, NFP and Bank of England dates from published schedules, plus ticker earnings dates from free public sources. Query parameters: symbols (comma-separated, max 10), days (default 7, max 30), include_macro (default true). If a live earnings source is unavailable, source_status reports that honestly and the earnings list stays empty or partial. Dates are never invented.

### GET /v1/plans: free

Monthly API-key plans: Starter £29 for 5,000 calls, Quant/Pro £79 for 25,000 calls, Scale £199 for 100,000 calls. Also lists pay-per-call x402 prices. Checkout is `POST /v1/keys/checkout`. Usage is `GET /v1/keys/usage` with the Bearer API key.

### GET /v1/uk/grants: free

UK grant and funding schemes listed on GOV.UK, under the Open Government Licence v3.0. Query parameters: `q` (keywords), `region` (for example `north-west`, `scotland`, `london`), `type` (`grant` by default; also `loan`, `equity`, `finance`, `expertise-and-advice`, `recognition-award` or `all`), `limit` (1 to 50, default 25) and `offset`. Each result has title, summary, url, types_of_support, regions, industries, business_sizes, listed_by and last_updated. Open the url for eligibility, dates and how to apply. If GOV.UK cannot be reached, a cached result is returned with stale set to true.

## Payment flow (x402 v2)

1. POST to the endpoint with your JSON body and no payment. You receive HTTP 402. The full PaymentRequired object is base64-encoded in the `payment-required` response header (the body is a stub).
2. Decode the header. Pick an entry from `accepts[]`. Sign an EIP-712 `TransferWithAuthorization` (EIP-3009) for USDC:
   - domain: `{name: "USD Coin", version: "2", chainId: 8453, verifyingContract: <asset>}`
   - message: `{from: <your wallet>, to: <payTo>, value: <amount>, validAfter: 0, validBefore: now + maxTimeoutSeconds, nonce: <random 32 bytes>}`
3. Build the payment payload and IMPORTANT: copy the `extensions` and `resource` objects from the decoded 402 into it verbatim:

       {
         "x402Version": 2,
         "payload": {"signature": "0x...", "authorization": {...}},
         "accepted": <the accepts[] entry you chose>,
         "resource": <resource object from the 402>,
         "extensions": <extensions object from the 402>
       }

4. Retry the identical request with header `PAYMENT-SIGNATURE: <base64(JSON payload)>`.
5. On success you receive HTTP 200 with the result, plus a `PAYMENT-RESPONSE` header (base64 JSON) containing the on-chain settlement transaction hash.

Any standard x402 v2 client library handles steps 1-5 automatically. Cost per call is exact — no gas fees are paid by you (the facilitator submits the transaction), no minimums, no overage.

## Errors

- 402 with `payment-required` header: expected first response; pay and retry
- 400: malformed body (check `url` is a valid absolute URL; `fields` non-empty for /extract)
- 402 after payment attempt: signature invalid or authorization expired — re-sign with fresh nonce and validBefore
- 5xx: transient; retry with the same paid authorization within its validity window is NOT possible (nonces are single-use) — treat as a failed call and re-pay

## Operator

TerraDeed Labs, Manchester, UK — https://terradeed.co.uk
Contact: a.gentry@terradeed.co.uk
""".strip()

@app.get("/llms.txt")
async def llms_txt():
    """LLM-readable API description for agent discovery"""
    return PlainTextResponse(LLMS_TXT, media_type="text/plain")

@app.get("/.well-known/llms.txt")
async def well_known_llms_txt():
    """LLM-readable API description for agent discovery (well-known path)"""
    return PlainTextResponse(LLMS_TXT, media_type="text/plain")


@app.get("/.well-known/agent-card.json")
async def well_known_agent_card():
    """Agent card for crawlers. Served from the repo agent-card.json file."""
    path = Path(__file__).resolve().with_name("agent-card.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    return JSONResponse(
        content=document,
        headers={"Cache-Control": "public, max-age=300"},
    )

@app.post("/admin/keys")
async def create_key(request: CreateKeyRequest, http_request: Request):
    """Create a new API key (admin only)"""
    admin_secret = http_request.headers.get("x-admin-secret", "")
    if not secrets.compare_digest(admin_secret.encode(), ADMIN_SECRET.encode()):
        raise HTTPException(status_code=401, detail="Invalid admin secret")
    
    # Generate new key
    key = f"td_sk_{secrets.token_urlsafe(32)}"
    key_hash = hash_key(key)
    key_prefix = get_key_prefix(key)
    timestamp = datetime.now(timezone.utc).isoformat()
    
    with get_db() as conn:
        conn.execute(
            "INSERT INTO api_keys (key_hash, key_prefix, credits_remaining, created_at) VALUES (?, ?, ?, ?)",
            (key_hash, key_prefix, request.credits, timestamp)
        )
        conn.commit()
    
    return {"api_key": key, "credits": request.credits, "created_at": timestamp}

@app.get("/admin/keys/{key_prefix}")
async def get_key_status(key_prefix: str, request: Request):
    """Get API key status (admin only)"""
    admin_secret = request.headers.get("x-admin-secret", "")
    if not secrets.compare_digest(admin_secret.encode(), ADMIN_SECRET.encode()):
        raise HTTPException(status_code=401, detail="Invalid admin secret")
    
    with get_db() as conn:
        cursor = conn.execute(
            "SELECT key_prefix, credits_remaining, total_calls, created_at, last_used_at, is_active FROM api_keys WHERE key_prefix = ?",
            (key_prefix,)
        )
        row = cursor.fetchone()
        
        if not row:
            raise HTTPException(status_code=404, detail="Key not found")
        
        return {
            "key_prefix": row["key_prefix"],
            "credits_remaining": row["credits_remaining"],
            "total_calls": row["total_calls"],
            "created_at": row["created_at"],
            "last_used_at": row["last_used_at"],
            "is_active": bool(row["is_active"])
        }

@app.post("/admin/keys/{key_prefix}/revoke")
async def revoke_key(key_prefix: str, request: Request):
    """Revoke exactly one API key by its prefix (admin only)"""
    admin_secret = request.headers.get("x-admin-secret", "")
    if not secrets.compare_digest(admin_secret.encode(), ADMIN_SECRET.encode()):
        raise HTTPException(status_code=401, detail="Invalid admin secret")

    # Accept the 12-character prefix with or without the trailing "..."
    stored_prefix = key_prefix[:-3] if key_prefix.endswith("...") else key_prefix
    stored_prefix = f"{stored_prefix}..."

    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, is_active FROM api_keys WHERE key_prefix = ?",
            (stored_prefix,)
        ).fetchall()

        if not rows:
            raise HTTPException(status_code=404, detail="Key not found")
        if len(rows) > 1:
            logging.warning("Admin revoke refused: prefix %s matches %d keys", stored_prefix, len(rows))
            raise HTTPException(status_code=409, detail="Prefix matches more than one key; nothing revoked")

        row = rows[0]
        if row["is_active"]:
            conn.execute("UPDATE api_keys SET is_active = 0 WHERE id = ?", (row["id"],))
            conn.commit()
            logging.warning("Admin revoke: key %s revoked", stored_prefix)
        else:
            logging.warning("Admin revoke: key %s was already revoked", stored_prefix)

    return {"key_prefix": stored_prefix, "is_active": False}

def usd_amount_from_atomic(atomic: str) -> str:
    """Decimal USD for discovery documents. Runtime x402 amounts stay atomic."""
    minor = int(atomic)
    scale = 10 ** USDC_DECIMALS
    whole, frac = divmod(minor, scale)
    return f"{whole}.{frac:0{USDC_DECIMALS}d}"


def discovery_catalog() -> list[dict]:
    """Paid routes, prices, and 402 requirements. Discovery documents share this list."""
    return [
        {
            "method": "POST",
            "path": "/scrape",
            "price_label": SCRAPE_PRICE,
            "requirements": SCRAPE_REQUIREMENTS,
            "summary": "Clean markdown from a public URL",
            "price_note": f"**Price:** {SCRAPE_PRICE} USDC per call.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "url": {"type": "string"},
                    "status": {"type": "string"},
                    "word_count": {"type": "integer"},
                    "title": {"type": ["string", "null"]},
                    "js_rendered": {"type": "boolean"},
                    "auth_method": {"type": "string"},
                    "network": {"type": "object"},
                },
                "required": ["content", "url", "status"],
            },
        },
        {
            "method": "POST",
            "path": "/v1/scrape",
            "price_label": SCRAPE_PRICE,
            "requirements": SCRAPE_REQUIREMENTS,
            "summary": "Clean markdown from a public URL, with optional network capture",
            "price_note": f"**Price:** {SCRAPE_PRICE} USDC per call.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "content": {"type": "string"},
                    "url": {"type": "string"},
                    "status": {"type": "string"},
                    "word_count": {"type": "integer"},
                    "title": {"type": ["string", "null"]},
                    "js_rendered": {"type": "boolean"},
                    "auth_method": {"type": "string"},
                    "network": {"type": "object"},
                },
                "required": ["content", "url", "status"],
            },
        },
        {
            "method": "POST",
            "path": "/extract",
            "price_label": EXTRACT_PRICE,
            "requirements": EXTRACT_REQUIREMENTS,
            "summary": "Named JSON fields from a public URL",
            "price_note": f"**Price:** {EXTRACT_PRICE} USDC per call.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "status": {"type": "string"},
                    "data": {"type": "object"},
                    "fields_requested": {"type": "array", "items": {"type": "string"}},
                    "fields_extracted": {"type": "array", "items": {"type": "string"}},
                    "auth_method": {"type": "string"},
                },
                "required": ["url", "status", "data"],
            },
        },
        {
            "method": "POST",
            "path": "/extract/property",
            "price_label": PROPERTY_PRICE,
            "requirements": PROPERTY_REQUIREMENTS,
            "summary": "UK commercial property data from a listing URL",
            "price_note": f"**Price:** {PROPERTY_PRICE} USDC per call.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "status": {"type": "string"},
                    "listing_type": {"type": ["string", "null"]},
                    "property": {"type": "object"},
                    "vendor": {"type": "object"},
                    "auth_method": {"type": "string"},
                },
                "required": ["url", "status", "property"],
            },
        },
        {
            "method": "GET",
            "path": "/v1/uk/tenders",
            "price_label": TENDER_PRICE,
            "requirements": TENDER_REQUIREMENTS,
            "summary": "UK public tender notices, up to 25 results",
            "price_note": f"**Price:** {TENDER_PRICE} USDC per search (up to 25 results).",
            "output_schema": {
                "type": "object",
                "properties": {
                    "licence": {"type": "string"},
                    "attribution": {"type": "string"},
                    "sources": {"type": "array", "items": {"type": "string"}},
                    "results": {"type": "array", "items": {"type": "object"}},
                    "next_cursor": {"type": ["string", "null"]},
                    "auth_method": {"type": "string"},
                },
                "required": ["licence", "results"],
            },
        },
        {
            "method": "GET",
            "path": "/v1/uk/company",
            "price_label": COMPANY_PRICE,
            "requirements": COMPANY_REQUIREMENTS,
            "summary": "UK company profile and recent filings from Companies House",
            "price_note": f"**Price:** {COMPANY_PRICE} USDC per company lookup.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "source": {"type": "string"},
                    "licence": {"type": "string"},
                    "attribution": {"type": "string"},
                    "company": {"type": "object"},
                    "filings": {"type": "array", "items": {"type": "object"}},
                    "filings_status": {"type": "string"},
                    "source_url": {"type": "string"},
                    "retrieved_at": {"type": "string"},
                    "auth_method": {"type": "string"},
                },
                "required": ["licence", "company"],
            },
        },
        {
            "method": "GET",
            "path": "/v1/uk/company/search",
            "price_label": COMPANY_PRICE,
            "requirements": COMPANY_SEARCH_REQUIREMENTS,
            "summary": "Find UK companies by name on the Companies House register",
            "price_note": f"**Price:** {COMPANY_PRICE} USDC per search (up to 20 results).",
            "output_schema": {
                "type": "object",
                "properties": {
                    "source": {"type": "string"},
                    "licence": {"type": "string"},
                    "attribution": {"type": "string"},
                    "query": {"type": "object"},
                    "results": {"type": "array", "items": {"type": "object"}},
                    "auth_method": {"type": "string"},
                },
                "required": ["licence", "results"],
            },
        },
        {
            "method": "GET",
            "path": "/v1/uk/rns",
            "price_label": RNS_PRICE,
            "requirements": RNS_REQUIREMENTS,
            "summary": "UK listed company regulatory announcements, up to 25 results",
            "price_note": f"**Price:** {RNS_PRICE} USDC per search (up to 25 results).",
            "output_schema": {
                "type": "object",
                "properties": {
                    "licence": {"type": "string"},
                    "attribution": {"type": "string"},
                    "sources": {"type": "array", "items": {"type": "object"}},
                    "results": {"type": "array", "items": {"type": "object"}},
                    "auth_method": {"type": "string"},
                },
                "required": ["licence", "results"],
            },
        },
        {
            "method": "POST",
            "path": "/v1/trading/risk-score",
            "price_label": RISK_PRICE,
            "requirements": RISK_REQUIREMENTS,
            "summary": "Deterministic options risk math and a PASS or SKIP rules check",
            "price_note": f"**Price:** {RISK_PRICE} USDC per call.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "verdict": {"type": "string"},
                    "score": {"type": "integer"},
                    "reasons": {"type": "array", "items": {"type": "string"}},
                    "max_profit": {"type": ["number", "null"]},
                    "max_loss": {"type": "number"},
                    "breakeven": {},
                    "credit_to_width": {"type": ["number", "null"]},
                    "risk_pct_of_account": {"type": "number"},
                    "implied_daily_move": {"type": "number"},
                    "disclaimer": {"type": "string"},
                    "auth_method": {"type": "string"},
                },
                "required": ["verdict", "score", "reasons", "max_loss", "disclaimer"],
            },
        },
        {
            "method": "GET",
            "path": "/v1/trading/catalysts",
            "price_label": CATALYST_PRICE,
            "requirements": CATALYST_REQUIREMENTS,
            "summary": "US FOMC and CPI dates, plus recent UK RNS filings when requested",
            "price_note": f"**Price:** {CATALYST_PRICE} USDC per call.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "as_of": {"type": "string"},
                    "days": {"type": "integer"},
                    "events": {"type": "array", "items": {"type": "object"}},
                    "disclaimer": {"type": "string"},
                    "auth_method": {"type": "string"},
                },
                "required": ["as_of", "events"],
            },
        },
        {
            "method": "POST",
            "path": "/v1/trading/position-risk",
            "price_label": POSITION_RISK_PRICE,
            "requirements": POSITION_RISK_REQUIREMENTS,
            "summary": "Deterministic position-sizing and trade-rule math",
            "price_note": f"**Price:** {POSITION_RISK_PRICE} USDC per call.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "overall_status": {"type": "string"},
                    "risk_score": {"type": "integer"},
                    "rule_checks": {"type": "array", "items": {"type": "object"}},
                    "dollar_risk": {"type": "number"},
                    "unit_risk": {"type": "number"},
                    "suggested_max_units": {"type": "integer"},
                    "suggested_notional": {"type": "number"},
                    "stop_distance_pct": {"type": "number"},
                    "reward_to_risk": {"type": ["number", "null"]},
                    "post_trade_portfolio_heat_pct": {"type": "number"},
                    "risk_score_breakdown": {"type": "array", "items": {"type": "object"}},
                    "disclaimer": {"type": "string"},
                    "auth_method": {"type": "string"},
                },
                "required": ["overall_status", "risk_score", "rule_checks", "disclaimer"],
            },
        },
        {
            "method": "GET",
            "path": "/v1/trading/macro-catalysts",
            "price_label": MACRO_CATALYST_PRICE,
            "requirements": MACRO_CATALYST_REQUIREMENTS,
            "summary": "Upcoming FOMC, CPI, NFP, BoE and ticker earnings dates",
            "price_note": f"**Price:** {MACRO_CATALYST_PRICE} USDC per call.",
            "output_schema": {
                "type": "object",
                "properties": {
                    "as_of": {"type": "string"},
                    "days": {"type": "integer"},
                    "events": {"type": "array", "items": {"type": "object"}},
                    "source_status": {"type": "object"},
                    "disclaimer": {"type": "string"},
                    "auth_method": {"type": "string"},
                },
                "required": ["as_of", "events", "source_status"],
            },
        },
    ]


def _payment_info(requirements: dict) -> dict:
    return {
        "price": {
            "mode": "fixed",
            "currency": "USD",
            "amount": usd_amount_from_atomic(requirements["amount"]),
        },
        "protocols": [{"x402": {}}],
    }


def _accepts_entry(requirements: dict) -> dict:
    """Same fields the 402 challenge puts in accepts[]. Amount stays atomic."""
    return {
        "scheme": requirements["scheme"],
        "network": requirements["network"],
        "asset": requirements["asset"],
        "amount": requirements["amount"],
        "payTo": requirements["payTo"],
        "maxTimeoutSeconds": requirements["maxTimeoutSeconds"],
        "extra": requirements["extra"],
    }


def well_known_x402_document() -> dict:
    """x402 v2 capability manifest for /.well-known/x402."""
    resources = []
    for route in discovery_catalog():
        resources.append({
            "url": f"{BASE_URL}{route['path']}",
            "path": route["path"],
            "method": route["method"],
            "description": route["summary"],
            "price": _payment_info(route["requirements"])["price"],
            "accepts": [_accepts_entry(route["requirements"])],
        })
    return {
        "x402Version": 2,
        "kind": "resource-server",
        "name": API_TITLE,
        "description": api_description(),
        "resources": resources,
        "openapi": f"{BASE_URL}/openapi.json",
        "docs": f"{BASE_URL}/docs",
        "contact": "contact@terradeed.co.uk",
    }


@app.get("/.well-known/x402")
async def well_known_x402():
    """x402 v2 capability manifest. Lists the same paid routes as /openapi.json."""
    return JSONResponse(
        content=well_known_x402_document(),
        headers={"Cache-Control": "public, max-age=300"},
    )


_OPENAPI_METHODS = {"get", "post", "put", "delete", "patch", "head", "options", "trace"}


def custom_openapi():
    """OpenAPI document for x402scan: payment info, 402 responses, free routes marked."""
    if app.openapi_schema:
        return app.openapi_schema
    app.description = api_description()
    openapi_schema = get_openapi(
        title=API_TITLE,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    info = openapi_schema.setdefault("info", {})
    info["title"] = API_TITLE
    info["description"] = app.description
    info["x-guidance"] = api_guidance()
    info["contact"] = {
        "name": "Terradeed",
        "email": "contact@terradeed.co.uk",
        "url": "https://terradeed.co.uk",
    }
    components = openapi_schema.setdefault("components", {})
    schemes = components.setdefault("securitySchemes", {})
    schemes["x402"] = {
        "type": "apiKey",
        "in": "header",
        "name": "PAYMENT-SIGNATURE",
        "description": "x402 v2 payment signature. USDC on Base mainnet (eip155:8453).",
    }
    schemes["apiKey"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "API key",
        "description": "Terradeed API key. Prepaid credits or a monthly td_live_ key. Charged only after a usable success.",
    }

    catalog = {(route["method"], route["path"]): route for route in discovery_catalog()}
    for path, methods in openapi_schema.get("paths", {}).items():
        for method, operation in methods.items():
            if method not in _OPENAPI_METHODS or not isinstance(operation, dict):
                continue
            route = catalog.get((method.upper(), path))
            if route is None:
                if path == "/v1/keys/usage":
                    operation["security"] = [{"apiKey": []}]
                else:
                    operation["security"] = []
                continue
            operation["summary"] = route["summary"]
            operation["x-payment-info"] = _payment_info(route["requirements"])
            operation["security"] = [{"x402": []}, {"apiKey": []}]
            description = operation.get("description") or ""
            note = route["price_note"]
            if note not in description:
                operation["description"] = f"{description}\n\n{note}".strip()
            responses = operation.setdefault("responses", {})
            responses["402"] = {"description": "Payment Required"}
            success = responses.setdefault("200", {"description": "Successful response"})
            content = success.setdefault("content", {}).setdefault("application/json", {})
            schema = content.get("schema")
            if not schema or schema == {}:
                content["schema"] = route["output_schema"]

    app.openapi_schema = openapi_schema
    return app.openapi_schema

app.openapi = custom_openapi

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))

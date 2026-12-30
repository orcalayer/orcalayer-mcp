"""OrcaLayer MCP server.

A thin Model Context Protocol wrapper over the ``orcalayer`` Python SDK. It
does not reimplement any API logic — every tool delegates to the SDK and
shapes the result for an LLM agent.

Public tools (``leaderboard``, ``wallet_overview``, ``wallet_positions``,
``markets``, ``market_consensus``) work anonymously. ``whale_alerts``,
``pnl_leaderboard`` and ``resolution_events`` (0.5.11) are Premium and need an
API key.

Two transports (0.4.0):

* stdio (default): ``orcalayer-mcp`` or ``python -m orcalayer_mcp``, for
  Claude Desktop and other local clients. The Premium key comes from the
  ``ORCALAYER_API_KEY`` environment variable.
* Streamable HTTP: ``orcalayer-mcp --http [--host H] [--port P] [--path /mcp]``,
  for the hosted server (https://orcalayer.com/mcp) and self-hosting behind a
  reverse proxy. The Premium key is read per request from the
  ``Authorization: Bearer <key>`` or ``X-API-Key`` header, so one process
  serves many users and never holds a key of its own. Requests without a
  header are anonymous (public tools only).
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import threading
import time
import urllib.parse
from contextvars import ContextVar
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.datastructures import Headers

from orcalayer import (
    AuthenticationError,
    OrcaLayer as _SdkClient,
    OrcaLayerError,
    WalletComputingError,
)

_NOT_IN_A_REFERENCE = re.compile(r"[/\\\\?#\x00-\x1f\x7f]")


def _is_plain(path: str) -> bool:
    """True when every part of a request path is one plain name: nothing in it can point to another address of the API."""
    parts = [urllib.parse.unquote(p) for p in path.split("/")]
    return not any(p.strip() in ("", ".", "..") or _NOT_IN_A_REFERENCE.search(p) for p in parts)


class OrcaLayer(_SdkClient):
    """The SDK client; what a caller typed (a name, a slug, a city) stays one part of the request path (0.5.64)."""

    def _get(self, path: str, *args: Any, **kwargs: Any) -> Any:
        if not _is_plain(path):
            raise ToolError("Not a valid reference: a wallet, market or city name has no slashes, question marks or # signs.")
        return super()._get(path, *args, **kwargs)

    def _premium_write(self, method: str, path: str, *args: Any, **kwargs: Any) -> Any:
        if not _is_plain(path):
            raise ToolError("Not a valid reference.")
        return super()._premium_write(method, path, *args, **kwargs)

# 0.5.48: Claude Code loads only the tool names and this text at the start of a session (cut at 2,048 characters before v2.1.296), so it says
# first when to use the server and which questions the free tools answer. Keep it under 2,048.
# 0.5.51 (25.12.2026, ChatGPT directory rules): a connection without a key is told only about the tools it can call; the Premium part is
# added when the connection carries a key (_initialization_options below).
_ABOUT = (
    "Polymarket analytics from OrcaLayer: traders' past results, what they hold, and how Smart Money wallets are positioned next to a market's "
    "price. Smart Money is OrcaLayer's label for wallets that pass a test on their past results. "
    "Read-only, from public blockchain trades.\n\n"
    "Use it when a question is about Polymarket or prediction-market odds, a Polymarket trader or wallet (0x address or nickname), "
    "what Smart Money thinks about an event, Ukraine territory markets, or daily temperature markets.\n\n"
)
_QUESTIONS = (
    "- \"Who are the most profitable Polymarket traders in politics?\" leaderboard\n"
    "- \"How good is this trader, and what do they hold now?\" wallet_overview, then wallet_positions\n"
    "- \"How did this trader do in 2026?\" wallet_year\n"
    "- \"What does Smart Money think about a Fed rate cut?\" markets finds the market by topic, market_consensus compares the wallets with its price\n"
    "- \"Which markets have the most Smart Money wallets?\" markets\n"
    "- \"Which Ukrainian cities are closest to the front line?\" isw_frontline\n"
    "- \"How warm is it in New York today, and how is that market priced?\" weather_markets\n"
    "These also suit a user who asks what OrcaLayer can do.\n\n"
)
_WITH_KEY = (
    "With an OrcaLayer Premium API key:\n"
    "- wallets and markets: wallet_verdict (is a wallet worth copying), backtest_wallets (up to 10 wallets), copy_calculator (a budget copying a wallet), smart_history (on which days a wallet was Smart Money), market_brief (one market in one call), smart_money_vs_price, "
    "whale_alerts, pnl_leaderboard (7 or 30 days), resolution_events\n"
    "- Bitcoin and Ethereum: price_levels, level_hits, target_vs_stop, price_chance; updown_rounds, updown_round, updown_participants\n"
    "- temperature: weather_today, weather_forecast, kalshi_weather_forecast\n"
    "- the user's own trade journal: track_trade (only when the user asks), my_trades, trade_stats\n"
    "- api_usage: what is left of the API limit, why requests fail\n\n"
)
_CLOSING = (
    "Prompts hold ready-made analyses; resources hold the classification methodology, a glossary and the REST API reference. "
    "It cannot place orders or move funds, and the results are not financial advice."
)
_INSTRUCTIONS = _ABOUT + "Questions it answers, and the tool for each:\n" + _QUESTIONS + _CLOSING
_INSTRUCTIONS_WITH_KEY = _ABOUT + "Works without an account:\n" + _QUESTIONS + _WITH_KEY + _CLOSING

mcp = FastMCP("orcalayer", instructions=_INSTRUCTIONS)

try:
    _MCP_VERSION = _pkg_version("orcalayer-mcp")
except PackageNotFoundError:  # running from a source checkout without install
    _MCP_VERSION = "dev"

# serverInfo.version in the MCP initialize handshake. FastMCP does not take a
# version argument and the low-level Server falls back to the SDK's own
# package version, so clients and directories saw "1.29.0" (the mcp SDK) next
# to package 0.3.1 (seen in Glama's instance logs, 21.08.2026). Report ours.
mcp._mcp_server.version = _MCP_VERSION

# Every tool is a read-only lookup against the OrcaLayer API: nothing is
# created, changed or deleted, calls are safe to repeat, and the data comes
# from outside the client (openWorldHint). The directory review requires a
# title and a readOnlyHint on each tool, and Claude uses readOnlyHint to run
# the tool without a per-call confirmation.
def _read_only(title: str) -> ToolAnnotations:
    """Annotations for a read-only tool. 0.5.4: the title goes inside the
    annotations as well (annotations.title): the Anthropic directory portal reads
    it from there and flagged all six tools while only the tool-level title was set."""
    return ToolAnnotations(
        title=title, readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
    )

# ── API clients ──────────────────────────────────────────────────────────────
# 0.4.0: the key is resolved per call, not per process. Over stdio it is the
# ORCALAYER_API_KEY environment variable, as before. Over HTTP it is the
# calling request's Authorization / X-API-Key header, so one hosted process
# serves many users with their own keys (or none). The SDK constructor is
# cheap — no network call, no key validation — so clients are built lazily
# and cached per key; a wrong key only surfaces when a Premium tool is called.
_ENV_API_KEY = os.environ.get("ORCALAYER_API_KEY") or None
_UA_SUFFIX = f"orcalayer-mcp/{_MCP_VERSION}"
_clients: dict[tuple[str | None, float | None], OrcaLayer] = {}
_clients_lock = threading.Lock()
_CLIENT_CACHE_MAX = 256

# 0.4.1: where ANONYMOUS calls go. Unset (every local install): the SDK's
# default, https://orcalayer.com. On the hosted server it is the backend on
# the same machine (http://127.0.0.1:8000), so the anonymous traffic of every
# connector user does not share one public-IP rate-limit bucket at the API;
# the per-client limits live in the reverse proxy in front of /mcp instead.
# Calls that carry a key are unaffected and keep going through the public
# host, where the key's own limit and usage journal apply. The backend treats
# localhost as a trusted caller, so the public tools must keep calling public
# endpoints only, never Premium ones; whale_alerts goes out with its key.
_ANON_BASE_URL = os.environ.get("ORCALAYER_MCP_ANON_BASE_URL") or None


def _key_from(headers: Any) -> str | None:
    """The key a request carries: ``Authorization: Bearer <key>`` or ``X-API-Key: <key>``."""
    auth = (headers.get("authorization") or "").strip()
    if auth[:7].lower() == "bearer " and auth[7:].strip():
        return auth[7:].strip()
    return (headers.get("x-api-key") or "").strip() or None


def _request_api_key() -> str | None:
    """The Premium key for the current tool call, or None for anonymous.

    HTTP transport: ``Authorization: Bearer <key>`` or ``X-API-Key: <key>`` on
    the request that carried this call. Never read from the query string.
    Otherwise (stdio, or an HTTP request without a header) the environment
    variable, which the hosted server simply does not set.
    """
    request = None
    try:
        request = mcp.get_context().request_context.request
    except (ValueError, LookupError, AttributeError):
        request = None  # no active MCP request (stdio handshake, tests)
    if request is not None:
        key = _key_from(getattr(request, "headers", None) or {})
        if key:
            return key
    return _ENV_API_KEY


# 0.5.51: the instructions are part of the initialize answer, which the SDK writes before any request context exists, so the HTTP app notes
# here whether the request being served carries a key (_KeyNote, added in main()). None = stdio: the environment variable decides.
_request_has_key: ContextVar[bool | None] = ContextVar("orcalayer_request_has_key", default=None)


class _KeyNote:
    """ASGI middleware: does this request carry a key?"""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            _request_has_key.set(_key_from(Headers(scope=scope)) is not None or _ENV_API_KEY is not None)
        await self.app(scope, receive, send)


_sdk_initialization_options = mcp._mcp_server.create_initialization_options


def _initialization_options(*args: Any, **kwargs: Any) -> Any:
    options = _sdk_initialization_options(*args, **kwargs)
    has_key = _request_has_key.get()
    if has_key is None:
        has_key = _ENV_API_KEY is not None
    options.instructions = _INSTRUCTIONS_WITH_KEY if has_key else _INSTRUCTIONS
    return options


mcp._mcp_server.create_initialization_options = _initialization_options  # type: ignore[method-assign]


# 13.12.2026 (Viktor «так» on UTM tags): a link to a page of the site in a tool result carries UTM tags, so GA4 shows the
# visits, sign-ups and purchases that start in an AI assistant. utm_source is the client when its user agent tells (behind
# Anthropic's connector proxy the hosted server sees "Claude-User"), utm_campaign the tool. Pages of the site only: API,
# MCP and Polymarket links are left as they are. Tool descriptions (tools/list) do not change.
_SITE = "https://orcalayer.com"
_UA_SOURCES = (("claude", "claude"), ("chatgpt", "chatgpt"), ("openai", "chatgpt"), ("codex", "codex"), ("cursor", "cursor"),
               # 0.5.59 (28.12.2026): the others that name themselves
               ("gemini", "gemini"), ("perplexity", "perplexity"), ("antigravity", "antigravity"))


def _utm_source() -> str:
    request = None
    try:
        request = mcp.get_context().request_context.request
    except (ValueError, LookupError, AttributeError):
        request = None  # stdio or no active request
    ua = ""
    if request is not None:
        ua = ((getattr(request, "headers", None) or {}).get("user-agent") or "").strip().lower()
    if ua == "google":  # a custom connector of gemini.google.com sends exactly this word (Googlebot and the rest say more)
        return "gemini"
    for needle, source in _UA_SOURCES:
        if needle in ua:
            return source
    return "mcp"


def _site_url(path: str, campaign: str, source: str | None = None) -> str:
    """https://orcalayer.com<path> with utm_source / utm_medium=mcp / utm_campaign."""
    q = urllib.parse.urlencode({"utm_source": source or _utm_source(), "utm_medium": "mcp", "utm_campaign": campaign})
    return f"{_SITE}{path}?{q}"


def _wallet_url(wallet: Any, campaign: str, source: str | None = None) -> str | None:
    """The wallet's page on the site (0x address or nickname, lower-cased as the site's canonical URL), or None."""
    w = str(wallet or "").strip().lower()
    if not w or (w[:2] == "0x" and not _ADDRESS_RE.fullmatch(w)):
        return None
    return _site_url("/wallet/" + urllib.parse.quote(w, safe=""), campaign, source)


def _market_url(market_id: Any, campaign: str, source: str | None = None) -> str | None:
    """The market's page on the site for a numeric market id, or None."""
    m = str(market_id or "").strip()
    return _site_url(f"/market/{m}", campaign, source) if m.isdigit() else None


def _client_for(key: str | None, timeout: float | None = None) -> OrcaLayer:
    """SDK client for a key (None = anonymous); ``timeout`` overrides the SDK's
    30 s default for lookups that must fail fast (0.5.6, market_consensus)."""
    cache_key = (key, timeout)
    with _clients_lock:
        client = _clients.get(cache_key)
        if client is None:
            if len(_clients) >= _CLIENT_CACHE_MAX:
                # Keys in flight are few; a rare full reset beats an LRU here.
                _clients.clear()
            kwargs: dict[str, Any] = {"api_key": key, "user_agent_suffix": _UA_SUFFIX}
            if key is None and _ANON_BASE_URL:
                kwargs["base_url"] = _ANON_BASE_URL
            if timeout is not None:
                kwargs["timeout"] = timeout
            client = OrcaLayer(**kwargs)
            if key is None and _ANON_BASE_URL:
                # 0.5.65: the hosted server asks from its own machine; this tells the API that nobody showed a key, so a Premium address stays closed
                client._client.headers["X-Usage-Surface"] = "mcp_anon"
            _clients[cache_key] = client
        return client


def _client() -> OrcaLayer:
    """The SDK client for the current call (anonymous or keyed)."""
    return _client_for(_request_api_key())


# ── field shaping (0.5.0) ────────────────────────────────────────────────────
# The REST API used to serve several bases under one name: the leaderboard's
# `win_rate` / `profit_factor` and the wallet overview's were computed
# differently (checked on 18 wallets 06.10.2026: they never matched). Since
# 11.12.2026 (0.5.33) there is ONE win rate: market_win_rate = win_rate, the
# share of resolved markets in profit after exchange fees (orcalayer-main).
# Since 24f3bf5 (same day) profit_factor is one ratio too; the leaderboard caps it at 99.99. A model comparing two
# tools must not meet two different numbers under the same label, so the tools
# expose one explicitly named field per concept and a short `notes` block.

_SMART_SET = (
    "OrcaLayer's Smart Money set: wallets that pass the quality test in the orcalayer://methodology "
    "resource{counts}. It is a quality filter, not a size filter"
)

# 0.5.66: how many wallets are scored and how many are Smart Money changes every night, so the API says it; a typed number was a month old
_COUNTS_TTL_S, _COUNTS_RETRY_S = 6 * 3600, 300
_counts: dict[str, Any] = {"next": 0.0, "now": None}


def _wallet_counts() -> dict | None:
    """{"smart", "scored", "day"} from the API, asked at most once in six hours; None when it does not answer: then the texts carry no number."""
    if time.monotonic() >= _counts["next"]:
        _counts["next"] = time.monotonic() + _COUNTS_RETRY_S          # set first: other calls do not ask at the same time
        try:
            d = _client_for(None, timeout=2)._get("site-stats")
            smart, scored = int(d["smart_whales"]), int(d["farmers"]["ranked"])
            if 0 < smart < scored:
                _counts.update(now={"smart": smart, "scored": scored, "day": str(d.get("as_of") or "")[:10]}, next=time.monotonic() + _COUNTS_TTL_S)
        except Exception:  # noqa: BLE001 - a note must not break the answer it explains
            pass
    return _counts["now"]


def _with_counts(value: Any) -> Any:
    """Notes with the {counts} of _SMART_SET filled in."""
    if isinstance(value, dict):
        return {k: _with_counts(v) for k, v in value.items()}
    if not isinstance(value, str) or "{counts}" not in value:
        return value
    c = _wallet_counts()
    return value.replace("{counts}", f" ({c['smart']:,} of {c['scored']:,} scored wallets" + (f" on {c['day']}" if c["day"] else "") + ")" if c else "")


def _num(value: Any) -> Any:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _iso_utc(ts: Any) -> str | None:
    """ISO time (UTC, seconds) of a unix timestamp; None when missing."""
    try:
        t = int(ts)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc(value: Any) -> str | None:
    """An API time (ISO text or unix seconds) as ISO 8601 UTC to the second; None when there is none."""
    if isinstance(value, str) and not value.replace(".", "", 1).isdigit():
        try:
            t = datetime.fromisoformat(re.sub(r"\.\d+", "", value.strip()).replace(" ", "T").replace("Z", "+00:00"))  # 3.10 reads no odd fractions
        except ValueError:
            return None
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return _iso_utc(float(value) if isinstance(value, str) else value)


def _oldest(values: Any) -> str | None:
    """The earliest of several API times: what a group of numbers is at least as fresh as."""
    return min((t for t in map(_utc, values) if t), default=None)


# 0.5.65 (r/mcp: without a time an agent tells every number as "right now"). Only the time of the data; null = not known, and the note says so.
_NOTE_DATA_AS_OF = (
    "data_as_of (UTC), when the data was read or built, not when you asked: record = the nightly build behind win rate, wins, losses, profit factor and rankings; "
    "total_pnl = when Polymarket's figure was read; activity = trades and volume; realized_pnl_closed_7d_through = its last full day. null = not known."
)


def _trade_date(ts: Any) -> str | None:
    """ISO date (UTC) of a trade timestamp."""
    try:
        t = int(ts)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")


def _resolved(wins: Any, losses: Any) -> int | None:
    w, lo = _num(wins), _num(losses)
    return int(w) + int(lo) if w is not None and lo is not None else None


_NOTE_MARKET_WIN_RATE = (
    "market_win_rate: same value as win_rate (the share of resolved markets that ended in profit after exchange fees; "
    "one market counts once, whichever sides the wallet traded; market_wins / market_losses over resolved_markets); "
    "kept under this name for compatibility. It is the win rate the Smart Money test checks (55%+), the same in every tool."
)
_NOTE_PNL = (
    "total_pnl: the wallet's realized profit and loss over its whole history in USD, after fees. Every settled market counts, claimed or not, "
    "plus the sold part of open positions; open positions are not included. It starts from the figure on the wallet's Polymarket profile and "
    "adds settled markets that figure leaves for later, so the two numbers can differ."
)
_NOTE_VOLUME = (
    "indexed_volume_usd / indexed_trades: the wallet's fills in OrcaLayer's on-chain index. Not Polymarket's volume "
    "figure: winning shares redeem at $1 without a trade, so P&L can exceed this volume, and fills before "
    "October 2025 are only partly indexed, so for older wallets it can be well below Polymarket's number."
)
_NOTE_TRADE_DATES = (
    "last_trade / first_trade: UTC dates of the wallet's fills in OrcaLayer's index. Fills before October 2025 are "
    "only partly indexed, so for older wallets first_trade can be later than their real first Polymarket trade."
)


# ── error handling ───────────────────────────────────────────────────────────

def _scrub(message: str) -> str:
    """Defensively strip the caller's API key from any text before it leaves
    the server.

    The SDK's own exception messages never carry the key, but this guarantees
    it can never leak through an error string even if that changes upstream.
    """
    key = _request_api_key()
    if key:
        return message.replace(key, "***")
    return message


def _real_failure(exc: OrcaLayerError) -> ToolError:
    """Map a genuine SDK failure (429/5xx/bad address/...) to a tool error.

    Raising the returned ``ToolError`` makes FastMCP return an ``isError``
    tool result carrying this text, so the agent sees a real failure it can
    retry or report (e.g. a 429 with its Retry-After hint) — not a masked
    "internal error". The API key is never included in the text, and on the
    hosted server the internal API address is shown as the public one (0.5.6).
    """
    message = _scrub(str(exc))
    if _ANON_BASE_URL:
        message = message.replace(_ANON_BASE_URL.rstrip("/"), "https://orcalayer.com")
    return ToolError(message)


# ── input checks (0.5.6) ─────────────────────────────────────────────────────
# The directory review asks for actionable errors on invalid input instead of
# silently accepted values. Found on 07.10.2026: an unknown category was
# dropped by the leaderboard (all wallets came back) and matched nothing in
# markets / whale_alerts; "Tech/AI", the name these docstrings use, reached the
# leaderboard and the alerts as "TECH/AI", which they do not know (they use
# "TECH"); "0x123" and empty addresses returned empty profiles or a bare 404.

# November 2026: market categories come from Polymarket's own tags; Esports, Culture and Weather were added and Sports
# no longer includes esports.
_CATEGORY_CODES = {
    "crypto": "CRYPTO",
    "politics": "POLITICS",
    "sports": "SPORTS",
    "esports": "ESPORTS",
    "geopolitics": "GEOPOLITICS",
    "economics": "ECONOMICS",
    "tech/ai": "TECH",
    "tech": "TECH",
    "ai": "TECH",
    "culture": "CULTURE",
    "weather": "WEATHER",
}
_CATEGORY_NAMES = '"Crypto", "Politics", "Sports", "Esports", "Geopolitics", "Economics", "Tech/AI", "Culture", "Weather"'
# Argument description in the tools' input schema (mcptry 16.11.2026: clients read properties.<arg>.description)
_CATEGORY_ARG = ('Restrict to one market category: "Crypto", "Politics", "Sports", "Esports", "Geopolitics", "Economics", '
                 '"Tech/AI", "Culture" or "Weather" (case-insensitive; "tech" and "ai" also work). Omit for all categories.')


def _category(value: str | None) -> str | None:
    """API category code for a category name (case-insensitive); None = all."""
    if value is None:
        return None
    v = str(value).strip().lower()
    if v in ("", "all"):
        return None
    code = _CATEGORY_CODES.get(v)
    if code is None:
        raise ToolError(f"Unknown category {value!r}. Accepted categories: {_CATEGORY_NAMES}; none = all.")
    return code


_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")


def _wallet_ref(address: str | int) -> str:
    """A 0x address (format-checked) or a username, stripped."""
    a = str(address).strip()
    if not a:
        raise ToolError(
            "address is empty. Accepted: a wallet address (0x followed by 40 hexadecimal characters) "
            "or a Polymarket username."
        )
    if a[:2].lower() == "0x" and not _ADDRESS_RE.fullmatch(a):
        raise ToolError(
            f"{a!r} is not a valid wallet address: a Polygon address is 0x followed by 40 hexadecimal characters."
        )
    if not _is_plain(a):
        raise ToolError("Not a wallet address or a Polymarket username. Accepted: 0x followed by 40 hexadecimal characters, or a username.")
    return a


_MARKET_ID_RE = re.compile(r"\d+|0x[0-9a-fA-F]{64}")
_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]*[a-z0-9]")
# A known market resolves in ~1 s even cold; an unknown one sends the API into
# a slow fallback (30-60 s, 07.10.2026), so a reference that search did not
# resolve gets a short deadline and a plain "not found".
_MARKET_LOOKUP_TIMEOUT = 10.0
_MARKET_ACCEPTED = (
    "Accepted: a market id (e.g. 559652), a Polymarket market or event slug, a polymarket.com URL, "
    "or a 0x condition id. The markets tool searches markets by topic."
)


def _market_ref(market: str | int) -> str:
    """The id / slug / condition id inside a market reference or a polymarket.com URL."""
    m = str(market).strip()
    low = m.lower()
    if low.startswith(("http://", "https://")) or low.startswith(("polymarket.com/", "www.polymarket.com/")):
        parsed = urllib.parse.urlparse(m if "://" in m else "https://" + m)
        parts = [p for p in parsed.path.split("/") if p]
        # polymarket.com/event/<event>[/<market>] and /market/<slug>: the last segment.
        m = parts[-1] if parts else ""
    if m[:2].lower() == "0x" or m.isdigit():
        return m
    return m.lower()


# ── public tools ─────────────────────────────────────────────────────────────

@mcp.tool(title="Smart-money leaderboard", annotations=_read_only("Smart-money leaderboard"))
def leaderboard(
    sort: Annotated[Literal["pnl", "win_rate", "volume", "trades"], Field(description=(
        'Ranking key: "pnl" (lifetime profit, default), "win_rate", "volume" or "trades". "win_rate" orders by '
        "market_win_rate, the win rate shown."))] = "pnl",
    category: Annotated[str | None, Field(description=(
        'Restrict to wallets mainly trading one category: "Crypto", "Politics", "Sports", "Esports", "Geopolitics", '
        '"Economics", "Tech/AI", "Culture" or "Weather" (case-insensitive). Omit for all categories.'))] = None,
    filter: Annotated[Literal["smart", "all"], Field(description=(
        '"smart" = OrcaLayer\'s Smart Money set, wallets that pass a test on their past results (default); "all" = every '
        'ranked wallet.'))] = "smart",
    limit: Annotated[int, Field(description="How many wallets to return, 1 to 50 (larger values return 50).")] = 20,
    under_radar: Annotated[bool, Field(description=(
        "True = only wallets with this label: over the last 90 days they are in the top 10% by how often they won compared with "
        "the prices they paid, and they are not in Smart Money (and not bots). Replaces `filter`."))] = False,
    liquidity_provider: Annotated[bool, Field(description=(
        "True = only Liquidity providers: wallets Polymarket paid $100+ in liquidity rewards over the last 30 days, "
        "on 10+ days. Combines with `filter` and `under_radar`."))] = False,
    habit: Annotated[Literal["favorites", "holds", "exits"] | None, Field(description=(
        'Only wallets with one trading habit over the last 90 days (recounted daily): "favorites" = half or more of the money '
        'went into outcomes priced at 90 cents or more, "holds" = 95%+ of what it bought was held until the market resolved, '
        '"exits" = 30% or less was held. Combines with the other filters. '
        "Omit for no habit filter."))] = None,
) -> dict:
    """Statistics of Polymarket wallets, sorted by lifetime profit, win rate, volume or trade count.

    Covers OrcaLayer's Smart Money set or all ranked wallets, optionally
    within one market category. The figures describe past trades. Per wallet:
    name, total_pnl (Polymarket's lifetime P&L), market_win_rate with
    market_wins / market_losses / resolved_markets, profit_factor (capped at
    99.99, with profit_factor_capped), indexed_volume_usd, indexed_trades,
    main category, average entry price, open positions and the last trade date.
    `total` is how many wallets match the filter. A `notes` block defines each
    field.
    """
    limit = max(1, min(limit, 50))
    try:
        if under_radar or liquidity_provider or habit:
            # The orcalayer SDK (0.2.x) has no under_radar / lp / habit arguments yet; the endpoint takes them as plain query parameters.
            q = {"sort": sort, "category": _category(category), "filter": "all" if under_radar else filter, "limit": limit}
            if under_radar:
                q["under_radar"] = 1
            if liquidity_provider:
                q["lp"] = 1
            if habit:
                q["habit"] = habit
            data = _client()._get("whales/leaderboard", q)
        else:
            data = _client().leaderboard(
                sort=sort, category=_category(category), filter=filter, limit=limit
            )
    except OrcaLayerError as exc:
        raise _real_failure(exc)

    rows = []
    src = _utm_source()
    for w in data.get("whales", []) or []:
        pf = _num(w.get("profit_factor"))
        rows.append({
            "wallet": w.get("wallet"),
            "name": w.get("name"),
            "url": _wallet_url(w.get("wallet"), "leaderboard", src),
            "total_pnl": w.get("total_pnl"),
            "market_win_rate": w.get("market_win_rate"),
            "market_wins": w.get("market_wins"),
            "market_losses": w.get("market_losses"),
            "resolved_markets": _resolved(w.get("market_wins"), w.get("market_losses")),
            "profit_factor": pf,
            "profit_factor_capped": bool(pf is not None and pf >= 99.99),
            "indexed_volume_usd": w.get("total_volume"),
            "indexed_trades": w.get("total_trades"),
            "main_category": w.get("main_category"),
            "avg_entry_price": w.get("avg_entry_price"),
            "open_positions": w.get("active_count"),
            "last_trade": _trade_date(w.get("last_trade_ts")),
            "skill_badge": w.get("skill_badge"),
            "under_radar": w.get("under_radar"),
            "liquidity_provider": w.get("liquidity_provider"),
            "liquidity_rewards_30d": w.get("liquidity_rewards_30d"),
            "habits": w.get("habits") or [],
        })
    return {
        "total": data.get("total"),
        "as_of": _utc(data.get("as_of")),
        "sort": data.get("sort", sort),
        "filter": "+".join(x for x in (("under_radar" if under_radar else filter), ("liquidity_provider" if liquidity_provider else ""),
                                       (f"habit:{habit}" if habit else "")) if x),
        "wallets": rows,
        "notes": {
            "as_of": "as_of: the last nightly build of the ranking (UTC). Win rates, trades and labels are of that moment; total_pnl is read again during the day.",
            "total": (
                "How many wallets match the filter. filter='smart' means " + _with_counts(_SMART_SET) + "."
            ),
            "market_win_rate": _NOTE_MARKET_WIN_RATE,
            "profit_factor": (
                "profit_factor: profits on the wallet's winning resolved markets divided by losses on its losing ones "
                "(OrcaLayer's P&L after exchange fees), capped at 99.99 here; profit_factor_capped = true means almost no "
                "recorded losses. wallet_overview reports the same ratio uncapped."
            ),
            "total_pnl": _NOTE_PNL,
            "indexed_volume_usd": _NOTE_VOLUME,
            "last_trade": _NOTE_TRADE_DATES,
            "skill_badge": "skill_badge: stricter weekly mark inside Smart Money (orcalayer.com/methodology#skill-badge).",
            "under_radar": _NOTE_UNDER_RADAR,
            "liquidity_provider": _NOTE_LIQUIDITY.replace("liquidity_rewards: ", "liquidity_provider / liquidity_rewards_30d: ", 1),
            "habits": "habits: the wallet's trading-habit labels (favorites, holds, exits); [] = none. " + _NOTE_HABITS,
        },
    }


_NOTE_FORM_VS_PRICE = (
    "form_vs_price: how much more often the wallet won than its entry price implied, in cents per position, over markets "
    "resolved in the last window_days days (only wallets with 20+ such positions; otherwise null). Adjusted for the "
    "favourite / long-shot bias (each position is compared with all traders at the same entry price) and pulled towards "
    "zero for small samples. percentile: rank among wallets with the label, 100 = best. by_entry_price: raw positions, "
    "share won and average entry price per price band. sports_in_play_share: share of sports positions bought after the "
    "game started. under_radar: true when the wallet is in the top 10% for this form but is not in Smart Money (and is "
    "not a bot), so Smart Money lists leave it out (orcalayer.com/methodology#under-the-radar). Past form is not a guarantee."
)

_NOTE_UNDER_RADAR = (
    "under_radar: the wallet is in the top 10% for form against the price over the last 90 days but is not in Smart Money "
    "(and is not a bot), so Smart Money lists leave it out. Most such wallets miss the Smart Money win-rate bar (55%): "
    "they buy at mid prices and win more often than the price implied. Tested before release: marked as of 1 Oct "
    "2026, they beat the price over the next six weeks (about +1.8 cents per position; a typical wallet by less) and few "
    "moved into Smart Money, so it is not a 'rising' mark. Past trades, not a forecast "
    "(orcalayer.com/methodology#under-the-radar)."
)


_NOTE_LIQUIDITY = (
    "liquidity_rewards: Polymarket liquidity rewards paid to the wallet over the last window_days (30) accrual days, read on-chain "
    "and recounted daily (rewards_usd, reward_days). liquidity_provider = true when it was paid $100+ on 10+ different days. "
    "Polymarket pays these for keeping limit orders on the book; they come on top of trading profit, and copying the wallet's "
    "trades does not earn them. The label held month to month in a pre-registered test and is not the Maker style under "
    "another name. It describes how a wallet earns, not how well it trades (orcalayer.com/methodology#liquidity-provider)."
)


def _liquidity(lr):
    """Compact liquidity-rewards block; None when the data is unavailable."""
    if not isinstance(lr, dict) or not lr.get("available"):
        return None
    return {
        "liquidity_provider": lr.get("liquidity_provider"),
        "rewards_usd": lr.get("rewards_usd"),
        "reward_days": lr.get("reward_days"),
        "window_days": lr.get("window_days"),
        "window_end": lr.get("window_end"),
    }


_NOTE_HABITS = (
    "Trading habits over the last window_days (90) days, recounted daily, from the wallet's own trades. favorites (Buys "
    "favorites): half or more of the money it put into positions (fav_share) went into outcomes bought at an average of 90 "
    "cents or more, with 20+ positions and $1,000+ of buys; farmers excluded. It wins often because it buys what is nearly "
    "decided; a win at 90 cents or more pays 10 cents or less per dollar, so its win rate says little about skill. holds "
    "(Holds to resolution): it kept 95% or more of what it bought until the market resolved (hold_share; a sale at an average "
    "of 95 cents or more counts as holding); to repeat its result, repeating its entries is enough. exits (Exits early): "
    "hold_share of 30% or less; its result depends on its exits, so copying only the entries gives a different result. Holds "
    "and exits need 20+ positions resolved in the window and $1,000+ of buys; market makers excluded. Each habit held between "
    "two 11-week windows in a pre-registered test. It describes how a wallet trades, not how well "
    "(orcalayer.com/methodology#habits)."
)


def _habits(h):
    """Compact trading-habits block; None when the data is unavailable. Numbers are null under 10 positions in the window."""
    if not isinstance(h, dict) or not h.get("available"):
        return None
    return {
        "habits": h.get("habits") or [],
        "fav_share": h.get("fav_share"),
        "fav_positions": h.get("fav_positions"),
        "fav_buy_usd": h.get("fav_buy_usd"),
        "hold_share": h.get("hold_share"),
        "hold_positions": h.get("hold_positions"),
        "hold_buy_usd": h.get("hold_buy_usd"),
        "window_days": h.get("window_days"),
        "computed_at": h.get("computed_at"),
    }


def _form_vs_price(f):
    """Compact form-vs-price block from the overview payload; None when the wallet has no label."""
    if not isinstance(f, dict) or not f.get("available"):
        return None
    return {
        "edge_cents": f.get("edge_cents"),
        "percentile": f.get("percentile"),
        "positions": f.get("positions"),
        "window_days": f.get("window_days"),
        "by_entry_price": f.get("by_entry_price"),
        "sports_in_play_share": f.get("sports_in_play_share"),
        "under_radar": f.get("under_radar"),
        "as_of": f.get("as_of"),
    }


_NOTE_STYLE = (
    "style: how the wallet trades over the last window_days (30) days, recounted weekly; only for wallets with 30+ own fills "
    "and $1,000+ volume in the window, otherwise null. styles is a subset of maker (60%+ of volume from its own limit orders "
    "that others filled), inplay (30%+ of buys on sports and half or more of those after the game started) and fast (half or "
    "more of the money it put in sold again within 2 hours); the shares behind them are given. It describes how a wallet "
    "trades, not how well: each style held month to month in a pre-registered test, and no reliable evidence was found that "
    "these wallets are harder to copy (orcalayer.com/methodology#style)."
)


def _style(st):
    """Compact trading-style block from the overview payload; None when the wallet has no style row."""
    if not isinstance(st, dict) or not st.get("available"):
        return None
    return {
        "styles": st.get("styles") or [],
        "maker_share": st.get("maker_share"),
        "sports_buy_share": st.get("sports_buy_share"),
        "in_play_share": st.get("in_play_share"),
        "fast_share": st.get("fast_share"),
        "fills": st.get("fills"),
        "window_days": st.get("window_days"),
        "as_of": st.get("as_of"),
    }


@mcp.tool(title="Wallet overview", annotations=_read_only("Wallet overview"))
def wallet_overview(
    address: Annotated[str | int, Field(description="0x wallet address (proxy or signer) or OrcaLayer nickname.")],
) -> dict:
    """Summarize one wallet's trading profile and performance.

    Wallet profit tracking for any Polymarket address: lifetime P&L
    (Polymarket's figure), market_win_rate over resolved markets, a net
    profit factor, indexed volume and activity, category mix and leaderboard
    rankings. Accepts a 0x wallet address or an OrcaLayer nickname. Returns a
    compact summary rather than the full raw record, so it stays readable for
    heavy wallets. A `notes` block defines each field; market_win_rate has
    the same basis and value as in the leaderboard tool.

    While the wallet's stats are still being computed server-side, the result
    is a ``{"status": "computing", "retry_after_seconds": N}`` notice instead of
    data; N is the number of seconds after which the stats are expected to be
    ready.
    """
    ref = _wallet_ref(address)
    try:
        # poll=False keeps the call non-blocking: a cold heavy wallet raises
        # WalletComputingError at once (no ~60s SDK sleep) so we can surface a
        # "computing, retry later" notice instead of hitting the client timeout.
        data = _client().wallet_overview(ref, poll=False)
    except WalletComputingError as exc:
        # Cache miss on a heavy wallet: stats are not ready yet. Surface an
        # actionable "try again" notice — this is not a failure, so we return
        # rather than raise.
        return {
            "status": "computing",
            "retry_after_seconds": round(exc.retry_after),
            "message": (
                f"This wallet's stats are still being computed. "
                f"Call wallet_overview again in about {round(exc.retry_after)}s."
            ),
        }
    except OrcaLayerError as exc:
        raise _real_failure(exc)

    profile = data.get("profile", {}) or {}
    overview = data.get("overview", {}) or {}
    stats = data.get("stats", {}) or {}
    if not (profile.get("address") or profile.get("proxy_wallet")):
        # 0.5.6: an unknown username comes back as an all-null record.
        raise ToolError(
            f"No Polymarket wallet found for {ref!r}. Accepted: a wallet address (0x followed by 40 hexadecimal "
            "characters) or a Polymarket username."
        )

    # Rankings left the overview payload in a backend performance split
    # (12.05.2026: the overview always carries rankings = null). They live on
    # /wallet/{address}/rankings now, so fetch them here; a failure there must
    # not cost the caller the overview.
    rankings = None
    wallet_ref = profile.get("proxy_wallet") or profile.get("address") or ref
    try:
        raw = _client()._get(f"wallet/{urllib.parse.quote(str(wallet_ref))}/rankings", poll=False)
        r = (raw or {}).get("rankings") or None
        if r:
            rankings = {
                "rank_pnl": r.get("rank_pnl"),
                "rank_win_rate": r.get("rank_winrate"),
                "rank_volume": r.get("rank_volume"),
                "rank_trades": r.get("rank_trades"),
                "rank_profit_factor": r.get("rank_profit_factor"),
                "out_of": r.get("total_traders"),
            }
    except Exception:  # noqa: BLE001 — rankings are optional context
        rankings = None

    # 0.5.10 (28.10.2026): the overview's stats.pnl_7d is realized P&L of the positions that CLOSED in the past 7 days,
    # including what they earned before the window: 2-3x Polymarket's week on wallets that closed long-held winners.
    # pnl_7d is now the change over the 1W hourly series, the number the wallet page and Polymarket's 1W chart show;
    # the realized sum stays under its own name (27.12.2026: of the 7 full UTC days up to stats.pnl_day). A failure here must not cost the caller the overview.
    pnl_7d = None
    try:
        hist = _client()._get(f"wallet/{urllib.parse.quote(str(wallet_ref))}/pnl-history", {"period": "1W"}, poll=False)
        points = (hist or {}).get("points") or []
        if len(points) >= 2:
            pnl_7d = round(float(points[-1]["p"]) - float(points[0]["p"]), 2)
    except Exception:  # noqa: BLE001 — optional context, like rankings
        pnl_7d = None

    first_ts = overview.get("first_trade")
    last_ts = overview.get("last_trade")
    return {
        "profile": {
            "name": profile.get("name"),
            "pseudonym": profile.get("pseudonym"),
            "address": profile.get("address"),
            "proxy_wallet": profile.get("proxy_wallet"),
            "url": _wallet_url(profile.get("proxy_wallet") or profile.get("address") or ref, "wallet_overview"),
        },
        "data_as_of": {
            "record": _utc(data.get("rankings_as_of")),
            "total_pnl": _utc(stats.get("total_pnl_as_of")),
            "activity": _utc(data.get("as_of")),
            "realized_pnl_closed_7d_through": stats.get("pnl_day"),
        },
        # True when heavy side-stats timed out: core stats are still
        # valid, some derived fields may be missing.
        "degraded": data.get("degraded", False),
        "performance": {
            "total_pnl": stats.get("total_pnl"),
            # 0.5.32: the overview now carries the real figure (orcalayer-main 10.12, backend 801e868): cashPnl of the wallet's live
            # open positions from Polymarket, read from the open-positions walk cache; pending while the first walk runs.
            "unrealized_pnl": stats.get("unrealized_pnl"),
            "unrealized_pnl_pending": stats.get("unrealized_pnl_pending"),
            "unrealized_pnl_complete": stats.get("unrealized_pnl_complete"),
            "unrealized_pnl_as_of": _iso_utc(stats.get("unrealized_pnl_as_of")),
            "pnl_24h": stats.get("pnl_24h"),
            "pnl_7d": pnl_7d,
            "realized_pnl_closed_7d": stats.get("pnl_7d"),
            "market_win_rate": stats.get("market_win_rate"),
            "market_wins": stats.get("market_wins"),
            "market_losses": stats.get("market_losses"),
            "resolved_markets": _resolved(stats.get("market_wins"), stats.get("market_losses")),
            "profit_factor": stats.get("profit_factor"),
            "is_smart": stats.get("is_smart"),
        },
        "activity": {
            "markets_traded": overview.get("total_markets"),
            "indexed_trades": overview.get("total_trades"),
            "indexed_volume_usd": overview.get("total_volume"),
            "open_positions": overview.get("active_count"),
            "closed_positions": overview.get("closed_count"),
            "median_hold_days": overview.get("median_hold_days"),
            "first_trade": _trade_date(first_ts),
            "last_trade": _trade_date(last_ts),
        },
        # Share of the wallet's RESOLVED POSITIONS per market category, by count, not dollars (e.g. {"CRYPTO": 86.1, ...}; OTHER =
        # the rest of 100). 0.5.31: this comment said «volume share», and a reader took 12.3% SPORTS for money (by $ it was ~1%).
        "categories": data.get("categories"),
        "rankings": rankings,
        "form_vs_price": _form_vs_price(data.get("form_vs_price")),
        "style": _style(data.get("style")),
        "liquidity_rewards": _liquidity(data.get("liquidity_rewards")),
        "habits": _habits(data.get("habits")),
        "as_of": data.get("as_of"),
        "notes": {
            # first: the one note that can say something about THIS wallet
            "profit_factor": (
                "profit_factor: profits on the wallet's winning resolved markets divided by losses on its losing ones "
                "(OrcaLayer's P&L after exchange fees), not capped. The leaderboard tool shows the same ratio capped at 99.99."
                + (" For THIS wallet OrcaLayer's reconstruction and Polymarket's total differ in sign, so profit_factor and "
                   "market_win_rate are less certain." if stats.get("v5_low_confidence") else "")
            ),
            "data_as_of": _NOTE_DATA_AS_OF,
            "total_pnl": _NOTE_PNL,
            "pnl_7d": (
                "pnl_7d: change in the wallet's Polymarket P&L over the past 7 days, open positions included, from the "
                "hourly series behind Polymarket's 1W profile chart; null when unavailable. Polymarket's weekly "
                "leaderboard can differ for fast-moving wallets. realized_pnl_closed_7d: realized P&L after "
                "fees of the last 7 full days (UTC)" + (f", the last of them {stats['pnl_day']}" if stats.get("pnl_day") else "") +
                "; open positions are not in it, so it differs from pnl_7d; null when not collected yet."
            ),
            "market_win_rate": _NOTE_MARKET_WIN_RATE,
            "is_smart": (
                "is_smart: the wallet is in " + _with_counts(_SMART_SET) + ". Its win-rate condition is market_win_rate of 55% "
                "or more."
            ),
            "indexed_volume_usd": _NOTE_VOLUME,
            "closed_positions": (
                "closed_positions counts positions, open_positions currently held ones; one market can hold "
                "several positions, so closed_positions can exceed resolved_markets."
            ),
            "median_hold_days": (
                "median_hold_days: median days a position was held, over positions closed in the last 90 days; "
                "null when the wallet closed none in that window."
            ),
            "trade_dates": _NOTE_TRADE_DATES,
            "rankings": "rankings: position among `out_of` tracked wallets, 1 = best; null when the wallet is not ranked.",
            "form_vs_price": _NOTE_FORM_VS_PRICE,
            "style": _NOTE_STYLE,
            "liquidity_rewards": _NOTE_LIQUIDITY,
            "habits": "habits: " + _NOTE_HABITS + " null when unavailable.",
            "unrealized_pnl": (
                "unrealized_pnl: unrealized P&L of all the wallet's live open positions, from Polymarket (current value minus "
                "cost), as of unrealized_pnl_as_of. It is null with unrealized_pnl_pending=true while it is fetched for the first "
                "time; a few seconds later the same call returns the number. unrealized_pnl_complete=false: the walk over the "
                "positions was cut short and the figure is partial. Per-position detail is in wallet_positions."
            ),
            "categories": (
                "categories: share of the wallet's resolved positions in each market category, by count (not dollars), in "
                "percent; OTHER = the rest of 100."
            ),
        },
    }


def _took_side(net: dict | None) -> dict | None:
    """head_count.took_side from the API's whales.net: wallets that took a side, the YES share of them and of their dollars."""
    if not isinstance(net, dict) or net.get("yes") is None:
        return None
    y, n = int(net.get("yes") or 0), int(net.get("no") or 0)
    return {
        "yes": y,
        "no": n,
        "no_side": net.get("no_side"),
        "dust": net.get("dust"),   # 0.5.21: wallets with under $10 on their side, not counted in yes / no
        "yes_pct": round(100.0 * y / (y + n), 1) if (y + n) > 0 else None,
        "yes_usd_pct": net.get("yes_pct_usd"),
    }


def _market_makers(mm):
    """0.5.22: market makers among the market's holders, per side, for all holders and for Smart Money ones (the API's
    market_makers, OrcaLayer backend 21.11.2026); None when the market has no Polymarket position snapshot."""
    if not isinstance(mm, dict):
        return None

    def _side(b):
        b = b if isinstance(b, dict) else {}
        return {
            "yes_wallets": int(b.get("yes_wallets") or 0),
            "no_wallets": int(b.get("no_wallets") or 0),
            "yes_invested_usd": round(float(b.get("yes_invested") or 0), 2),
            "no_invested_usd": round(float(b.get("no_invested") or 0), 2),
        }

    rule = mm.get("rule") if isinstance(mm.get("rule"), dict) else {}
    return {
        "rule": {
            "maker_share_min": rule.get("maker_share_min"),
            "fills_30d_min": rule.get("fills_30d_min"),
        },
        "all_holders": _side(mm.get("all")),
        "smart_money": _side(mm.get("smart")),
    }


def _in_form(f):
    """In-form wallets block from the market payload (top 10% by Form vs price, per side); None when absent."""
    if not isinstance(f, dict):
        return None
    return {
        "shown": bool(f.get("show")),
        "reason_hidden": f.get("reason"),
        "yes": f.get("yes"),
        "no": f.get("no"),
        "total": f.get("total"),
        "lean": f.get("lean"),
        "positions_synced_at": f.get("positions_synced_at"),
    }


@mcp.tool(title="Wallet open positions", annotations=_read_only("Wallet open positions"))
def wallet_positions(
    address: Annotated[str | int, Field(description="0x wallet address (proxy or signer) or OrcaLayer nickname.")],
    limit: Annotated[int, Field(description=(
        "How many open positions to return, 1 to 50. The wallet may hold more; the response reports how many were "
        "left out."))] = 15,
) -> dict:
    """List a wallet's largest open positions by current value.

    Accepts a 0x wallet address or an OrcaLayer nickname. Returns the
    positions with the largest current value first, in a compact form, plus a
    count of how many more are not shown.
    """
    capped = max(1, min(limit, 50))
    ref = _wallet_ref(address)
    try:
        # The API ignores the page limit and returns the wallet's full set
        # unordered, so we fetch all of them and do the top-N selection here.
        data = _client().wallet_positions(ref, limit=500)
    except OrcaLayerError as exc:
        raise _real_failure(exc)

    rows = data.get("positions", []) or []
    # The API does not guarantee ordering — sort by current value before
    # taking the top-N, otherwise "top" positions would be arbitrary.
    rows.sort(key=lambda p: p.get("current_value") or 0, reverse=True)
    top = rows[:capped]
    # `count` is the wallet's full open-position total and is independent of
    # the page size, so "more not shown" is honest.
    total = data.get("count")
    if not isinstance(total, int):
        total = len(rows)
    shown = [
        {
            "question": p.get("question"),
            "outcome": p.get("outcome"),
            "side": p.get("side"),
            "current_value": p.get("current_value"),
            "pnl": p.get("pnl"),
            "pnl_pct": p.get("pnl_pct"),
            "avg_entry": p.get("avg_entry"),
            "current_price": p.get("current_price"),
            "category": p.get("category"),
        }
        for p in top
    ]
    return {
        "as_of": _utc(data.get("as_of")),
        "shown": len(shown),
        "total_open": total,
        "more_not_shown": max(0, total - len(shown)),
        "url": _wallet_url(ref, "wallet_positions"),
        "notes": {"as_of": "as_of: when the positions and prices were read from Polymarket (UTC). null = Polymarket did not answer and this is OrcaLayer's own "
                           "estimate from its trade index, which can lag."},
        "positions": shown,
    }


@mcp.tool(title="Market search", annotations=_read_only("Market search"))
def markets(
    q: Annotated[str | int, Field(description=(
        'Free-text query; also accepts a Polymarket URL or slug. "" browses. Open markets only.'))] = "",
    category: Annotated[str | None, Field(description=_CATEGORY_ARG)] = None,
    min_volume: Annotated[float | None, Field(description="Minimum market volume in USD. Omit for no minimum.")] = None,
    min_whales: Annotated[int | None, Field(description=(
        "Minimum number of Smart Money wallets holding a position in the market (either side). Omit for no "
        "minimum."))] = None,
    limit: Annotated[int, Field(description="How many markets to return, 1 to 50 (larger values return 50).")] = 20,
) -> dict:
    """Search Polymarket markets, optionally where Smart Money wallets cluster.

    Finds markets by topic, slug or URL and shows how many wallets from
    OrcaLayer's Smart Money set hold each side right now. Returns each
    market's id, question, YES price, smart_wallets_yes / smart_wallets_no,
    volume, end date and days left. The counts are wallets, whatever their
    position size; the busiest markets count hundreds, a handful over a
    thousand. The dollar split on one market is in the market_consensus tool.
    """
    limit = max(1, min(limit, 50))
    category_code = _category(category)
    try:
        # 0.5.2: q, address and market accept numbers too (a numeric market id,
        # a nickname or search term made of digits): MCP Inspector and some
        # models send them as JSON numbers, which a str-only parameter rejected.
        data = _client().markets(
            str(q),
            category=category_code,
            min_volume=min_volume,
            min_whales=min_whales,
            limit=limit,
        )
    except OrcaLayerError as exc:
        raise _real_failure(exc)

    src = _utm_source()
    shown = [
        {
            "id": m.get("id"),
            "question": m.get("question"),
            "url": _market_url(m.get("id"), "markets", src),
            "slug": m.get("slug"),
            "event_slug": m.get("event_slug"),
            "category": m.get("category"),
            "price_yes": m.get("price_yes"),
            "price_as_of": _utc(m.get("price_as_of")),
            "smart_wallets_yes": m.get("whales_yes"),
            "smart_wallets_no": m.get("whales_no"),
            "volume_usd": m.get("volume"),
            "end_date": m.get("end_date"),
            "days_left": m.get("days_left"),
        }
        for m in (data.get("markets", []) or [])
    ]
    return {
        "total": data.get("total"),
        "smart_wallets_as_of": _utc(data.get("whales_as_of")),
        "searched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notes": {
            "price_as_of": (
                "price_as_of: when price_yes and volume_usd were read from Polymarket (UTC). Markets that end more than 30 days from now are read about every 6 hours, "
                "so say the time with the price; market_consensus reads the price of its one market again. smart_wallets_as_of: the nightly count of holders. "
                "searched_at: when the list of open markets was searched, also for an empty answer."
            ),
            "smart_wallets_yes": _with_counts(_NOTE_SMART_WALLETS),
            "volume_usd": _NOTE_MARKET_VOLUME,
        },
        "markets": shown,
    }


_NOTE_SMART_WALLETS = (
    "smart_wallets_yes / smart_wallets_no: how many wallets from " + _SMART_SET
    + " hold YES / NO in this market, counted regardless of position size (a $5 holder counts like a "
    "$500K one). market_consensus gives the capital-weighted split."
)
_NOTE_MARKET_VOLUME = "volume_usd: the market's total traded volume in USD as Polymarket reports it."
_EVENT_MARKETS_SHOWN = 15


def _event_markets(event_slug: str, rows: list[dict]) -> dict:
    """market_consensus answer for an event reference: the event's markets (0.5.6)."""
    rows = sorted(rows, key=lambda r: _num(r.get("volume")) or 0, reverse=True)
    src = _utm_source()
    return {
        "event": event_slug,
        "markets_in_event": len(rows),
        "notes": {
            "event": (
                f"{event_slug!r} is a Polymarket event that groups {len(rows)} open markets; the consensus is "
                f"computed per market, and each market's id here is a valid market reference for market_consensus. "
                f"Listed: up to {_EVENT_MARKETS_SHOWN} markets with the largest volume."
            ),
            "smart_wallets_yes": _with_counts(_NOTE_SMART_WALLETS),
            "volume_usd": _NOTE_MARKET_VOLUME,
        },
        "markets": [
            {
                "id": r.get("id"),
                "question": r.get("question"),
                "url": _market_url(r.get("id"), "market_consensus", src),
                "price_yes": r.get("price_yes"),
                "smart_wallets_yes": r.get("whales_yes"),
                "smart_wallets_no": r.get("whales_no"),
                "volume_usd": r.get("volume"),
                "end_date": r.get("end_date"),
            }
            for r in rows[:_EVENT_MARKETS_SHOWN]
        ],
    }


def _resolve_market(market: str | int, key: str | None) -> tuple[str, dict | None]:
    """(market id / condition id / slug, None), or (event slug, the event's markets) for an event that groups several."""
    ref = _market_ref(market)
    if not ref:
        raise ToolError("market is empty. " + _MARKET_ACCEPTED)
    if not (_MARKET_ID_RE.fullmatch(ref) or _SLUG_RE.fullmatch(ref)):
        raise ToolError(f"{str(market).strip()!r} is not a market reference. " + _MARKET_ACCEPTED)

    if not _MARKET_ID_RE.fullmatch(ref):
        # 0.5.6: slugs go through market search first (~1 s). It knows open
        # markets by their own slug and by their event's slug; a miss (closed
        # market or unknown slug) falls through to the direct lookup below.
        try:
            found = (_client_for(key).markets(ref, limit=100) or {}).get("markets") or []
        except OrcaLayerError:
            found = []
        exact = [r for r in found if (r.get("slug") or "").lower() == ref]
        event = [r for r in found if (r.get("event_slug") or "").lower() == ref]
        if exact:
            ref = str(exact[0].get("id"))
        elif len(event) == 1:
            ref = str(event[0].get("id"))
        elif event:
            return ref, _event_markets(ref, event)
    return ref, None


# 0.5.67 (r/mcp feedback): caveats and notes were 58 % of every answer, and a text that never changes is not read. Now the warning comes when the two reads
# point to different sides, a cheap YES has a line of its own, and the full definitions are in the methodology resource.
_CONSENSUS_BASE = "Neither read is evidence that the market is mispriced."
_CONSENSUS_DISAGREE = ("Wallets and dollars point to different sides: rely on the dollars (capital_weighted); a few large positions may be behind them.")
# 0.5.68: the same side can still be another picture. The market of the r/mcp post had 66.8 % of the wallets and 53.0 % of the dollars on YES: two to one against almost
# even. A plain gap does not separate it: on 2,095 open markets with YES at 15-85c a gap of 13 points or more comes in 61 %, of 30 or more in 34 %. «One clear, the
# other near even» plus «different sides» comes in 32 % (19 % sides, 13 % this) and has that market in it.
_CONSENSUS_AMOUNTS = ("Wallets and dollars lean by different amounts, one clearly and the other barely: rely on the dollars (capital_weighted).")
_CLEAR_PP, _EVEN_PP = 15, 5          # points from 50: a clear lean is 65 % or more on a side, near even is 45-55 %
# 29.12.2026, 1,493 open markets with YES at 1-15c: more dollars on NO in 83 %, more wallets on YES in 30 % (78 % of those over $1M traded). There is no such line for
# a cheap NO: of 267 markets with YES at 85-99c more dollars were on YES in 92 %, but more wallets on NO only in 11 %.
_CONSENSUS_CHEAP_YES = ("YES is under 15c: more wallets on YES and more dollars on NO are common here and are not a signal; compare smart_yes_pct with the price.")
_CHEAP_YES = 0.15
_CONSENSUS_NOTES = {
    "head_count": "Smart Money wallets, whatever their size; a wallet on both sides is in both counts, took_side counts it once ($10+).",
    "capital_weighted": "Dollars those wallets paid for the side; all_whales_* = every holder, not only large ones.",
    "data_as_of": "Each part has its own time (UTC); positions = the last full read of the holders. null = not known.",
    "reads_disagree": "true = a warning: wallets and dollars are on different sides, or one is clear (65%+ on a side) and the other near even (45-55%). "
                      "reads_gap_pp = head_count.yes_pct minus smart_yes_pct, in points.",
    "in_form_wallets": "Top 10% by Form vs price; positions, not a forecast.",
    "market_makers": "Inventory they trade around, not a view; still in the counts above.",
    "more": "Definitions: resource orcalayer://methodology or https://orcalayer.com/methodology",
}


def _reads_differ(head_yes_pct: float | None, cap_yes_pct: float | None) -> str | None:
    """How wallets and dollars differ: "sides", "amounts" (one leans clearly, the other is near even), "" = no warning, None = one of the two is missing."""
    if head_yes_pct is None or cap_yes_pct is None:
        return None
    head, cap = head_yes_pct - 50, cap_yes_pct - 50
    if head * cap < 0:
        return "sides"
    less, more = sorted((abs(head), abs(cap)))
    return "amounts" if more >= _CLEAR_PP and less <= _EVEN_PP else ""


def _consensus_caveats(differ: str | None, price_yes: float | None) -> str:
    """One text, always there: what matters for this market first, then the sentence that is true for all of them. A cheap YES comes before both warnings."""
    cheap = price_yes is not None and price_yes < _CHEAP_YES
    first = _CONSENSUS_CHEAP_YES if cheap else {"sides": _CONSENSUS_DISAGREE, "amounts": _CONSENSUS_AMOUNTS}.get(differ or "", "")
    return f"{first} {_CONSENSUS_BASE}".strip()


@mcp.tool(title="Smart-money consensus on a market", annotations=_read_only("Smart-money consensus on a market"))
def market_consensus(
    market: Annotated[str | int, Field(description=(
        "Market id, Polymarket market or event slug, polymarket.com URL, or 0x condition id."))],
) -> dict:
    """Smart-money consensus on one Polymarket market versus its current price.

    Returns how Smart Money wallets are positioned on one market: how many
    hold YES and NO, how much capital each side has invested, the current
    market price, and the gap between that positioning and the price.

    Two consensus reads are returned side by side and can disagree:
    ``head_count`` (one Smart Money wallet = one vote; wallets from
    OrcaLayer's Smart Money set; the busiest markets count hundreds, a handful
    over a thousand; a wallet holding both sides is in both counts, while
    ``head_count.took_side`` counts each wallet once, on the side holding more
    of its dollars and only with $10 or more on that side, as the OrcaLayer
    market page does; ``dust`` is how many were left out under $10) and
    ``capital_weighted`` (dollars invested per side). In head_count a $5
    wallet weighs the same as a $500K one, so it is the weaker of the two
    reads; the capital split reflects the money at stake. On cheap longshots
    (YES under ~15 cents) head_count leans YES structurally. The divergence
    fields measure positioning against the price; they are not evidence that
    the price is wrong.

    ``market_makers`` counts the market makers among the holders on each
    side, for all holders and for the Smart Money ones (a market maker: 90%+
    of its last 30 days of volume came from its own resting orders that others
    filled, over 5,000+ fills, the Market maker label of the OrcaLayer market
    page). A market maker's position is inventory it trades around, not a view
    on the outcome. These wallets are still counted in head_count and
    capital_weighted; null when the market has no position snapshot.

    An event slug or event URL (a Polymarket event groups several markets)
    returns the event's markets with their ids and Smart Money wallet counts
    instead, since the consensus is per market.
    """
    key = _request_api_key()
    ref, several = _resolve_market(market, key)
    if several:
        return several

    try:
        # 0.5.66: fresh_price = a price older than 5 minutes is read from Polymarket again for this one market
        data = _client_for(key, timeout=_MARKET_LOOKUP_TIMEOUT)._get(f"market/{ref}", {"fresh_price": "true"})
    except OrcaLayerError as exc:
        if isinstance(exc.__cause__, httpx.TimeoutException):
            raise ToolError(f"No Polymarket market found for {ref!r} (lookup timed out). " + _MARKET_ACCEPTED)
        raise _real_failure(exc)
    if not isinstance(data, dict) or data.get("error") or not (data.get("market") or {}).get("id"):
        raise ToolError(f"No Polymarket market found for {ref!r}. " + _MARKET_ACCEPTED)

    mkt = data.get("market", {}) or {}
    whales = data.get("whales", {}) or {}
    price_yes = mkt.get("price_yes")

    smart_yes = float(data.get("yes_team_total_invested") or 0)
    smart_no = float(data.get("no_team_total_invested") or 0)
    all_yes = float(data.get("yes_team_size_total_invested") or 0)
    all_no = float(data.get("no_team_size_total_invested") or 0)

    def _pct(a: float, b: float) -> float | None:
        return round(100.0 * a / (a + b), 1) if (a + b) > 0 else None

    head_yes_pct = whales.get("yes_pct")
    cap_yes_pct = _pct(smart_yes, smart_no)
    price_pct = round(price_yes * 100, 1) if price_yes is not None else None
    differ = _reads_differ(head_yes_pct, cap_yes_pct)

    return {
        "market": {
            "id": mkt.get("id"),
            "question": mkt.get("question"),
            "url": _market_url(mkt.get("id"), "market_consensus"),
            "slug": mkt.get("slug"),
            "condition_id": mkt.get("condition_id"),
            "price_yes": price_yes,
            "price_no": mkt.get("price_no"),
            "volume": mkt.get("volume"),
            "end_date": mkt.get("end_date"),
            "closed": bool(mkt.get("closed")),
        },
        # 0.5.69: some clients cut a long answer at its end, so what changes the reading of the numbers stands before them
        "reads_disagree": None if differ is None else bool(differ),
        "reads_gap_pp": None if differ is None else round(head_yes_pct - cap_yes_pct, 1),
        "caveats": _consensus_caveats(differ, price_yes),
        "head_count": {
            # 0.5.61: the names the markets tool uses; yes_whales / no_whales are the same numbers under their old names
            "smart_wallets_yes": whales.get("yes"),
            "smart_wallets_no": whales.get("no"),
            "yes_whales": whales.get("yes"),
            "no_whales": whales.get("no"),
            "total": whales.get("total"),
            "yes_pct": head_yes_pct,
            # distinct Smart Money wallets holding the market; both_sides of them are in both counts above
            "wallets": whales.get("wallets"),
            "both_sides": whales.get("both_sides"),
            # each wallet once, on the side holding more of its dollars (the headline read of the OrcaLayer market page);
            # no_side = wallets the market page sets apart, holding both sides
            "took_side": _took_side(whales.get("net")),
        },
        "capital_weighted": {
            "smart_yes_invested_usd": round(smart_yes, 2),
            "smart_no_invested_usd": round(smart_no, 2),
            "smart_yes_pct": cap_yes_pct,
            "all_whales_yes_invested_usd": round(all_yes, 2),
            "all_whales_no_invested_usd": round(all_no, 2),
            "all_whales_yes_pct": _pct(all_yes, all_no),
        },
        "data_as_of": {
            "price": _utc(mkt.get("price_as_of")),
            "volume": _utc(mkt.get("volume_as_of")),
            "positions": _utc((data.get("as_of") or {}).get("positions")),
            "last_24h": _utc((data.get("as_of") or {}).get("flow_24h")),
        },
        "divergence_pp": {
            "head_count_vs_price": (
                round(head_yes_pct - price_pct, 1)
                if head_yes_pct is not None and price_pct is not None
                else None
            ),
            "capital_vs_price": (
                round(cap_yes_pct - price_pct, 1)
                if cap_yes_pct is not None and price_pct is not None
                else None
            ),
        },
        "last_24h": data.get("smart_money_24h"),
        "in_form_wallets": _in_form(data.get("in_form")),
        "market_makers": _market_makers(data.get("market_makers")),
        "notes": _CONSENSUS_NOTES,
    }


# ── premium tool ─────────────────────────────────────────────────────────────

# ── free data tools 0.5.36 (Viktor 15.12.2026: «додати в MCP безкоштовний інструмент… і то, і то») ──────────────────
# ISW frontline (backend a1dfd98) and weather markets, both free on the REST API. They always call the API anonymously:
# with a key the SDK routes through the Premium surface /api/public/v1, which does not carry these routes.

def _anon_get(path: str, params: dict | None = None) -> Any:
    try:
        return _client_for(None)._get(path, params or {})
    except OrcaLayerError as exc:
        raise _real_failure(exc)


def _not_found(exc: OrcaLayerError) -> bool:
    return getattr(exc, "status_code", None) == 404


_ISW_NOTE = (
    "A reading of ISW's (Institute for the Study of War) daily frontline map against the area each Polymarket market names — "
    "not a market resolution; each market resolves by its own rules. threat: CRITICAL = the market's condition is met on the map "
    "(captured / entered), HIGH / MEDIUM / LOW = Russian-held ground is near (closest_distance_m), SAFE = far. coverage = share of "
    "the market's area under Russian control or advance."
)


@mcp.tool(title="Ukraine frontline vs Polymarket territory markets (ISW)",
          annotations=_read_only("Ukraine frontline vs Polymarket territory markets (ISW)"))
def isw_frontline(
    city: Annotated[str | None, Field(description=(
        "A tracked city, e.g. \"Kostyantynivka\" (case, spaces and hyphens are ignored). Omit to list every tracked city, "
        "worst threat first."))] = None,
    days: Annotated[int, Field(description="With a city: how many days of its events to return, 1 to 400.")] = 30,
    limit: Annotated[int, Field(description="Without a city: how many cities to return, 1 to 60.")] = 30,
) -> dict:
    """Polymarket «Will Russia capture / enter <city>» markets read against the ISW frontline map.

    Without a city: every tracked Ukrainian city, worst threat first — threat level, how many of its markets are already
    met on the map, Russian advance and 24-hour gains, coverage and the distance to Russian-held ground. With a city: its
    markets (threat, control, coverage, distance, price), and its frontline events of the last `days`.
    """
    if not city:
        rows = (_anon_get("isw/cities").get("cities") or [])[:max(1, min(limit, 60))]
        counts: dict[str, int] = {}
        for r in rows:
            counts[r.get("worst_threat") or "?"] = counts.get(r.get("worst_threat") or "?", 0) + 1
        return {"as_of": _oldest(r.get("last_check") for r in rows), "shown": len(rows), "by_worst_threat": counts,
                "page": _site_url("/territory", "isw_frontline"), "notes": {"isw": _ISW_NOTE}, "cities": rows}
    name = str(city).strip()
    try:
        d = _client_for(None)._get(f"isw/city/{urllib.parse.quote(name, safe='')}", {"days": max(1, min(days, 400))})
    except OrcaLayerError as exc:
        if not _not_found(exc):
            raise _real_failure(exc)
        tracked = sorted(r.get("city") for r in (_anon_get("isw/cities").get("cities") or []) if r.get("city"))
        raise ToolError(f"{name!r} is not a tracked city. Tracked: {', '.join(tracked)}.")
    src = _utm_source()
    subs = []
    for sub in d.get("subscriptions") or []:
        m = sub.get("market") or {}
        subs.append({k: sub.get(k) for k in ("label", "check_type", "threat", "russian_control", "russian_advance", "gains_24h",
                                            "coverage", "closest_distance_m")}
                    | {"market": {"id": m.get("id"), "question": m.get("question"), "price_yes": m.get("price_yes"),
                                  "price_as_of": _utc(m.get("price_as_of")), "volume": m.get("volume"), "end_date": m.get("end_date"),
                                  "url": _market_url(m.get("id"), "isw_frontline", src)}})
    events = [{k: e.get(k) for k in ("timestamp", "event_type", "severity", "details", "subscription_label")}
              for e in (d.get("events") or [])[:30]]
    return {"city": d.get("city"), "worst_threat": d.get("worst_threat"), "coordinates": d.get("coordinates"),
            "as_of": _utc(d.get("last_check")), "last_check": _iso_utc(d.get("last_check")) or d.get("last_check"), "stale": d.get("stale"),
            "page": _site_url("/territory", "isw_frontline", src), "notes": {"isw": _ISW_NOTE},
            "markets": subs, "events_days": d.get("events_days"), "events": events}


_WEATHER_NOTE = (
    "Daily highest / lowest temperature markets on Polymarket. observed_* = the resolution station's readings so far today "
    "(local date); buckets = the market's outcome ranges with their YES price (≈ the market's chance). forecast = OrcaLayer's "
    "forecast (ECMWF and GEFS ensembles corrected at the station, today updated by its reports): the most likely bucket with its chance, and the 80% range. The market is usually "
    "more accurate, so a difference is a question, not a signal. Temperatures in °C unless a bucket names °F."
)


_KALSHI_CITIES = ("nyc", "chicago", "los-angeles", "miami", "austin", "denver", "houston", "dallas", "atlanta", "san-francisco", "seattle",
                  "philadelphia", "boston", "washington-dc", "las-vegas", "phoenix", "minneapolis", "new-orleans", "oklahoma-city", "san-antonio", "san-diego", "louisville", "newark", "trenton", "orlando")
_CITY_ALIAS = {"new york": "nyc", "new york city": "nyc", "new-york": "nyc", "ny": "nyc", "la": "los-angeles", "sf": "san-francisco", "hk": "hong-kong",
               "washington": "washington-dc", "dc": "washington-dc", "vegas": "las-vegas", "philly": "philadelphia", "nola": "new-orleans", "okc": "oklahoma-city"}


def _weather_slug(city: str) -> str:
    q = str(city).strip().lower()
    q = _CITY_ALIAS.get(q, q)
    rows = _anon_get("weather/cities").get("cities") or []
    for r in rows:
        if q in ((r.get("slug") or "").lower(), (r.get("name") or "").lower()):
            return r["slug"]
    q2 = re.sub(r"[^a-z0-9]+", "-", q).strip("-")
    for r in rows:
        if q2 == (r.get("slug") or "") or q2.replace("-", "") == re.sub(r"[^a-z0-9]", "", (r.get("name") or "").lower()):
            return r["slug"]
    raise ToolError(f"{str(city).strip()!r} has no temperature markets. Cities: {', '.join(sorted(r.get('slug') for r in rows if r.get('slug')))}.")


@mcp.tool(title="Weather temperature markets", annotations=_read_only("Weather temperature markets"))
def weather_markets(
    city: Annotated[str | None, Field(description=(
        "A city slug or name, e.g. \"nyc\", \"London\", \"hong-kong\". Omit to list every city with open temperature markets, "
        "by volume."))] = None,
    limit: Annotated[int, Field(description="Without a city: how many cities to return, 1 to 60.")] = 20,
) -> dict:
    """Daily temperature markets on Polymarket with readings from the weather stations that settle them.

    Without a city: every city with open highest / lowest temperature markets: local time, current and today's highest
    reading, the temperature range with the highest price and that price, volume. With a city: today's readings and
    conditions at the station, yesterday's extremes, when the daily high usually happens, this month's climate normals,
    the ranges of each open market with prices, the range to which the forecast gives the highest chance, and the largest
    open positions.
    """
    src = _utm_source()
    if not city:
        d = _anon_get("weather/cities")
        built = _utc(d.get("_built_at"))
        rows = sorted(d.get("cities") or [], key=lambda r: -(_num(r.get("event_volume")) or 0))[:max(1, min(limit, 60))]
        out = [{"slug": r.get("slug"), "name": r.get("name"), "country": r.get("country"), "local_time": r.get("local_time"),
                "curr_temp_c": _num(r.get("curr_temp_c")), "max_temp_c_today": _num(r.get("max_temp_c")),
                "observed_at": _utc(r.get("observed_at")),
                "favourite_bucket": r.get("lead_bucket"), "favourite_price": _num(r.get("lead_yes")), "price_as_of": _utc(r.get("lead_as_of")),
                "open_volume_usd": _num(r.get("event_volume")), "open_markets": r.get("n_events"),
                "url": _site_url(f"/weather/{r.get('slug')}", "weather_markets", src)} for r in rows]
        t = d.get("totals") or {}
        return {"as_of": built, "shown": len(out),
                "totals": {k: t.get(k) for k in ("n_cities", "live_events", "open_volume", "vol_24h")},
                "notes": {"as_of": "as_of: when this list was built (UTC); observed_at: the station's last reading; price_as_of: when the price was read.",
                          "weather": _WEATHER_NOTE},
                "cities": out}
    slug = _weather_slug(city)
    d = _anon_get(f"weather/city/{slug}")
    c, truth = d.get("city") or {}, d.get("truth") or {}
    today = next(iter(truth.values()), {}) if isinstance(truth, dict) else {}
    markets = []
    for e in d.get("events") or []:
        bs = sorted(e.get("buckets") or [], key=lambda b: -(_num(b.get("yes")) or 0))
        sp, fav = e.get("ensemble_spread") or {}, max((b for b in e.get("buckets") or [] if b.get("model") is not None), key=lambda b: b["model"], default=None)
        markets.append({"title": e.get("title"), "date": e.get("date_local"), "kind": e.get("kind"),
                        "volume_usd": _num(e.get("volume")), "prices_as_of": _oldest(b.get("price_as_of") for b in bs[:6]),
                        "buckets": [{"bucket": b.get("bucket"), "price_yes": _num(b.get("yes")), "volume_usd": _num(b.get("volume")),
                                     "url": _market_url(b.get("market_id"), "weather_markets", src)} for b in bs[:6]],
                        "buckets_total": len(bs),
                        "forecast": {"most_likely_bucket": fav.get("bucket"), "chance": _num(fav.get("model")),
                                     "range_80_c": [round(sp[k], 1) for k in ("p10", "p90")] if sp.get("p10") is not None and sp.get("p90") is not None else None} if fav else None})
    try:
        smart = (_client_for(None)._get(f"weather/city/{slug}/smart", {}).get("traders") or [])
    except OrcaLayerError:
        smart = []
    top = sorted(smart, key=lambda x: -(_num(x.get("size_usd")) or 0))[:8]
    return {
        "city": {k: c.get(k) for k in ("slug", "name", "country", "tz", "local_time", "local_date", "icao", "resolution_url")},
        "observed_today": {"max_c": _num(today.get("max")), "min_c": _num(today.get("min")), "readings": today.get("obs"),
                           "updated_at": today.get("updated_at")},
        "latest_reading": d.get("latest_metar"), "conditions": d.get("conditions"),
        "yesterday": d.get("truth_yesterday"), "daily_high_window": d.get("peak_window"), "climate_normals": d.get("climo"),
        "page": _site_url(f"/weather/{slug}", "weather_markets", src),
        "notes": {"weather": _WEATHER_NOTE},
        "markets": markets,
        "largest_positions": [{k: x.get(k) for k in ("name", "wallet", "smart", "position", "bucket", "price", "size_usd")}
                              | {"url": _wallet_url(x.get("wallet"), "weather_markets", src)} for x in top],
    }


@mcp.tool(title="Whale trade alerts (Premium)", annotations=_read_only("Whale trade alerts (Premium)"))
def whale_alerts(
    minutes: Annotated[int, Field(description=(
        "Look-back window in minutes, 1 to 1440 (24 hours); values outside the range are clamped to it."))] = 60,
    min_usd: Annotated[float, Field(description="Minimum trade size in USD.")] = 1000,
    category: Annotated[str | None, Field(description=_CATEGORY_ARG)] = None,
    limit: Annotated[int, Field(description="How many alerts to return, 1 to 50 (larger values return 50).")] = 25,
) -> Any:
    """Recent trades by Smart Money wallets: real-time alerts on profitable
    wallets (Premium).

    Returns trades by Smart Money wallets in the last ``minutes`` over
    ``min_usd`` in size: who traded, buy or sell, side, amount, price, the
    wallet's position after the trade, and the market. Covers profitable
    Polymarket wallets opening, adding to or closing positions.

    Needs an OrcaLayer Premium API key: on the hosted server it is the
    ``Authorization: Bearer <key>`` request header (the hosted server lists
    this tool only for requests that carry one), on the local stdio server the
    ORCALAYER_API_KEY environment variable. Without a key the result is a
    short notice on how to get one (no API call is made and it is not an
    error).
    """
    # Pre-check the key so the "needs Premium" path is an actionable message,
    # never a failure and never an API round-trip.
    key = _request_api_key()
    if not key:
        return _premium_notice("whale_alerts")

    limit = max(1, min(limit, 50))
    minutes = max(1, min(minutes, 1440))
    min_usd = max(0.0, min_usd)
    category_code = _category(category)
    try:
        data = _client_for(key).whale_alerts(
            minutes=minutes, min_usd=min_usd, category=category_code, limit=limit
        )
    except AuthenticationError as exc:
        # Distinguish a rejected key (401) from a valid key on a non-Premium
        # plan (403). Both are real failures the agent should report.
        raise _key_error(exc)
    except OrcaLayerError as exc:
        raise _real_failure(exc)

    # 0.5.3: same naming rules as the other tools. The whale's `win_rate` here is
    # renamed leaderboard_win_rate (0.5.33: kept for compatibility, though since
    # 11.12.2026 it is the same value as market_win_rate);
    # each alert gets an ISO time next to its unix timestamp (live data, the
    # history-table date issue does not apply).
    if not isinstance(data, dict) or not isinstance(data.get("alerts"), list):
        return data
    alerts = []
    for a in data["alerts"]:
        if not isinstance(a, dict):
            alerts.append(a)
            continue
        a = dict(a)
        whale = a.get("whale")
        if isinstance(whale, dict) and "win_rate" in whale:
            whale = dict(whale)
            whale["leaderboard_win_rate"] = whale.pop("win_rate")
            a["whale"] = whale
        ts = _num(a.get("timestamp"))
        if ts:
            a["time_utc"] = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        alerts.append(a)
    return _lists_last({
        "alerts": alerts,
        "count": data.get("count", len(alerts)),
        "params": data.get("params"),
        "notes": {
            "whale": (
                "whale.leaderboard_win_rate is the wallet's win rate, the same value as market_win_rate in the "
                "leaderboard and wallet_overview tools (share of resolved markets in profit after exchange fees); "
                "whale.total_pnl is the lifetime "
                "P&L as Polymarket reports it; whale.is_smart: the wallet is in " + _with_counts(_SMART_SET) + "."
            ),
            "trade": (
                "trade.action BUY/SELL and side YES/NO of the fill, price per share (0-1), usd_amount; "
                "trade.position_now is the wallet's position on that market after the trade."
            ),
        },
    }, "alerts")


# ── Premium: window PnL and market resolution events (0.5.11) ────────────────
# Viktor's Premium plan, 03.11.2026 (backend c8fc488): both moved into Premium; the SDK has no methods for them yet, so
# they go through its generic Premium GET (the site proxy forwards /api/public/v1/<path> to /api/v2/<path>).

# 0.5.62 (r/mcp feedback): what a tool that needs a key says without one. An agent reads it and tells the person, so it names what the tool
# gives, what can be had free right now and what that lacks, then where the key comes from. Facts only: no selling, no telling the agent to buy.
# Every tool of _PREMIUM_TOOLS has a row (tests/test_key_notice.py); None = no free tool covers any of it.
# 0.5.65: the price stands next to the link; our daily check compares it with the live pricing page.
PREMIUM_PRICE = "$19.99 a month"
_KEY_NOTES: dict[str, tuple[str, str | None]] = {
    "whale_alerts": (
        "It lists recent single trades of Smart Money wallets across all markets, above a size you set, with the position after each.",
        "market_consensus shows the last 24 hours of one market as totals per side, not single trades"),
    "pnl_leaderboard": (
        "It ranks wallets by realized profit inside a 7- or 30-day window.",
        "leaderboard ranks wallets by lifetime profit, win rate, volume or trades, without a time window"),
    "resolution_events": (
        "It lists markets that were just proposed, disputed, resolved or reopened, within about 10 minutes.",
        "market_consensus says whether one market is closed, without proposals or disputes"),
    "price_levels": (
        "It sets Polymarket's Bitcoin and Ethereum price-level markets against the chance implied by options, with the fill at your size.",
        'markets (q "Bitcoin" or "Ethereum") lists them with the YES price only'),
    "level_hits": (
        "It lists the Bitcoin and Ethereum price levels Binance just touched and how Polymarket resolved them.", None),
    "price_chance": (
        "It gives OrcaLayer's own chance for one Bitcoin or Ethereum price question, by Kalshi's or Polymarket's settlement rules.",
        "markets shows the YES price if Polymarket lists such a question, not a calculated chance"),
    "target_vs_stop": (
        "It gives the chance that a Bitcoin or Ethereum trade reaches its target first, its stop first, or neither within 1-24 hours.", None),
    "track_trade": (
        "It records a Bitcoin or Ethereum trade in your journal at the live price, with the market odds of that moment.", None),
    "my_trades": (
        "It lists the trades you recorded with track_trade, with the odds at entry and the result.", None),
    "trade_stats": (
        "It compares your closed tracked trades with what the market odds expected.", None),
    "updown_rounds": (
        "It shows the live crypto Up/Down round (BTC, ETH, SOL, XRP), recent results and the record of Smart Money's lean.",
        'markets (q "Bitcoin Up or Down") lists the open rounds with the YES price, without the price to beat or results'),
    "updown_round": (
        "It shows one crypto Up/Down round: price to beat, result, Smart Money winners and losers, and who made the volume.",
        "market_consensus shows the Smart Money split of that round's market, without who won or lost"),
    "updown_participants": (
        "It shows which groups trade crypto Up/Down (market makers, bots, Smart Money, others) and how each does after fees.", None),
    "wallet_verdict": (
        "It gives one label on whether a wallet is worth copying, with reasons for and against.",
        "wallet_overview shows the same wallet's P&L, win rate and profit factor, without the label"),
    "backtest_wallets": (
        "It shows what the same stake on every resolved position of up to 10 wallets would have made.",
        "wallet_overview and wallet_year show each wallet's own results, not a copy at an equal stake"),
    "smart_history": (
        "It shows on which days a wallet was on the Smart Money list, since 27 September 2026.",
        "wallet_overview says whether a wallet is on the list now (is_smart), without past days"),
    "copy_calculator": (
        "It counts what a budget with a fixed bet would have become copying one wallet, at the prices a follower would have paid.",
        "wallet_overview and wallet_year show the wallet's own results, not a follower's"),
    "api_usage": (
        "It shows today's requests against the limit, 30 days by address, and recent errors with what to do.", None),
    "smart_money_vs_price": (
        "It ranks open markets by the gap between where Smart Money's dollars lean and the price.",
        "markets (min_whales) finds markets many Smart Money wallets hold, and market_consensus shows that gap one market at a time"),
    "market_brief": (
        "It puts one market into one answer: live order book, what a $100, $1,000 or $10,000 order would pay, Smart Money on each side, "
        "settlement status.",
        "market_consensus shows the price and the Smart Money split, without the order book, average entries or disputes"),
    "weather_today": (
        "It shows today's highest-temperature markets: the maximum so far, the buckets already out and the chance that the maximum stays.",
        "weather_markets (with a city) shows today's readings and prices, without that chance"),
    "weather_forecast": (
        "It gives the chance of every temperature bucket today and the next days, next to the live bid and ask.",
        "weather_markets (with a city) shows prices and only the most likely bucket with its chance"),
    "kalshi_weather_forecast": (
        "It gives the chance of every degree of the daily high or low for Kalshi's markets in 25 US cities.",
        "weather_markets covers Polymarket's temperature markets only"),
}
# A pass bought over x402 is a Premium key for its time, so it opens every Premium tool. Not named where it is of little use: the trade
# journal belongs to an account (a pass would open an empty one), and api_usage works with any key, also after a plan has ended.
_NO_PASS_NOTE = frozenset({"track_trade", "my_trades", "trade_stats", "api_usage"})


def _premium_notice(tool: str) -> str:
    gives, free = _KEY_NOTES[tool]
    any_key = tool == "api_usage"
    return "\n".join(filter(None, (
        f"{tool} needs an OrcaLayer API key" + ("; any key works, also one whose plan has ended." if any_key else " (Premium)."),
        gives,
        f"Free now: {free}." if free else "No free tool covers this.",
        f"Key: {_site_url('/settings/developer', tool)}" if any_key else
        f"Free for 3 days, no card: {_SITE}/developers#trial",
        None if any_key else f"Premium, {PREMIUM_PRICE}: {_site_url('/pricing', tool)}",
        None if tool in _NO_PASS_NOTE else f"Or an x402 pass ($1 for 24 hours, $5 for 7 days): {_SITE}/docs/api#x402-pass",
        "Set ORCALAYER_API_KEY for the local server, or send Authorization: Bearer <key> to https://orcalayer.com/mcp.",
    )))


def _key_error(exc: AuthenticationError) -> ToolError:
    """A refused key in words. 0.5.55: a pass bought with x402 that has ended is extended by paying again, not on the pricing page."""
    if exc.status_code != 403:
        return ToolError("Your API key was rejected (invalid or expired). Check it at https://orcalayer.com/settings.")
    if "x402 pass" in str(exc):
        return ToolError("The x402 pass behind this key has ended. Pay https://orcalayer.com/api/public/v1/pass/day ($1, 24 hours) or "
                         "/api/public/v1/pass/week ($5, 7 days) from the same wallet: the same key works again.")
    return ToolError(f"Your API key is valid but your plan does not include Premium access. Upgrade at {_site_url('/pricing', 'premium_upgrade')}.")


def _lists_last(data: Any, *names: str) -> Any:
    """The same answer with its long parts at the end: some clients cut a long answer there, so the notes stand before them (0.5.70)."""
    if not isinstance(data, dict):
        return data
    return {k: v for k, v in data.items() if k not in names} | {k: data[k] for k in names if k in data}


def _premium_get(key: str, path: str, params: dict) -> Any:
    try:
        return _client_for(key)._get(path, params, premium_only=True)
    except AuthenticationError as exc:
        raise _key_error(exc)
    except OrcaLayerError as exc:
        raise _real_failure(exc)


_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


@mcp.tool(title="Realized PnL leaderboard for 7 / 30 days (Premium)",
          annotations=_read_only("Realized PnL leaderboard for 7 / 30 days (Premium)"))
def pnl_leaderboard(
    window: Annotated[int, Field(description="7 or 30: Polymarket days in the window, ending on `as_of`.",
                                 json_schema_extra={"enum": [7, 30]})] = 7,
    order: Annotated[str, Field(description='"desc" = biggest realized profit first (default), "asc" = biggest loss first.',
                                json_schema_extra={"enum": ["desc", "asc"]})] = "desc",
    as_of: Annotated[str | None, Field(description=(
        "YYYY-MM-DD, the last day of the window (7-day windows from 2026-06-07, 30-day from 2026-06-30). Omit for the "
        "latest ranked day."))] = None,
    min_resolved: Annotated[int, Field(description=(
        "0, 1, 5 or 20: only wallets that held a position in at least that many markets resolved inside the window."),
        json_schema_extra={"enum": [0, 1, 5, 20]})] = 0,
    limit: Annotated[int, Field(description="How many wallets, 1 to 100 (larger values return 100).")] = 20,
) -> Any:
    """Polymarket wallets ranked by realized PnL inside a 7- or 30-day window
    (Premium).

    Who made (or lost) the most over the last week or month, not over all
    time. Realized PnL: a position counts when its market resolves (claimed
    or not) or when it is sold, after fees. Rankings are rebuilt
    every night; every response carries the exact UTC window and whether the
    latest days are still provisional. Methodology:
    https://orcalayer.com/docs#window-pnl

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("pnl_leaderboard")
    if window not in (7, 30):
        raise ToolError("window must be 7 or 30.")
    order = str(order or "desc").strip().lower()
    if order not in ("desc", "asc"):
        raise ToolError('order must be "desc" (biggest profit first) or "asc" (biggest loss first).')
    if as_of is not None and not _DAY_RE.fullmatch(str(as_of).strip()):
        raise ToolError("as_of must be a date YYYY-MM-DD, or None for the latest ranked day.")
    if min_resolved not in (0, 1, 5, 20):
        raise ToolError("min_resolved must be 0, 1, 5 or 20.")
    limit = max(1, min(int(limit), 100))
    data = _premium_get(key, "business/pnl-leaderboard", {
        "window": window, "order": order, "as_of": as_of.strip() if as_of else None,
        "min_resolved": min_resolved, "limit": limit,
    })
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        return data
    return _lists_last({
        "window": {k: data.get(k) for k in ("as_of", "window", "window_start_utc", "window_end_utc",
                                            "provisional", "settled_through", "ranked_count")},
        "order": data.get("order"),
        "rows": [
            {k: r.get(k) for k in ("rank", "wallet", "pnl_usd", "pnl_polymarket_usd", "volume_usd", "trades", "resolved_markets",
                                   "resolved_won", "win_rate", "pm_data_gap")}
            for r in data["rows"] if isinstance(r, dict)
        ],
        "notes": {
            "pnl_usd": "Realized PnL inside the window, after fees, from every settled market, claimed or not; not lifetime P&L.",
            "pnl_polymarket_usd": "The same window from Polymarket's own daily series; it counts some settled markets differently.",
            "win_rate": "resolved_won / resolved_markets inside the window, %; not the wallet's lifetime win rate. null = nothing resolved in it. A market that paid both sides in part, such as a cancelled 50/50, is not counted.",
            "provisional": "true = the latest days can still gain wallets; final once as_of <= settled_through.",
            "pm_data_gap": "Non-null = Polymarket's own daily data has a gap for this wallet (missing volume, USD).",
            "wallet_pages": "https://orcalayer.com/wallet/<wallet> for the full profile.",
        },
    }, "rows")


_RESOLUTION_TYPES = ("proposed", "disputed", "resolved", "reopened")


@mcp.tool(title="Market resolution events (Premium)", annotations=_read_only("Market resolution events (Premium)"))
def resolution_events(
    minutes: Annotated[int, Field(description="Look-back window in minutes, 1 to 20160 (14 days).")] = 60,
    types: Annotated[list[str] | None, Field(description=(
        'Any of "proposed", "disputed", "resolved", "reopened". Omit for all four.'))] = None,
    category: Annotated[str | None, Field(description=_CATEGORY_ARG)] = None,
    min_volume: Annotated[float, Field(description="Only markets with at least this traded volume, in USD.")] = 0,
    limit: Annotated[int, Field(description="How many events, 1 to 200 (larger values return 200).")] = 50,
) -> Any:
    """Markets that were just proposed, disputed, resolved or reopened on
    Polymarket (Premium).

    Each event is one step of a market's settlement: ``proposed`` (an outcome
    was proposed to the UMA oracle), ``disputed``, ``resolved`` (settled, with
    ``outcome.winner``) and ``reopened`` (a closed market is trading again).
    Polymarket itself does not notify about these. Events are detected within
    about 10 minutes and kept for 14 days.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("resolution_events")
    t = sorted({str(x).strip().lower() for x in (types or []) if str(x).strip()})
    bad = [x for x in t if x not in _RESOLUTION_TYPES]
    if bad:
        raise ToolError(f"Unknown event type(s): {', '.join(bad)}. Accepted: {', '.join(_RESOLUTION_TYPES)}.")
    minutes = max(1, min(int(minutes), 14 * 1440))
    limit = max(1, min(int(limit), 200))
    data = _premium_get(key, "markets/resolution-events", {
        "minutes": minutes, "types": ",".join(t) or None, "categories": _category(category),
        "min_volume": max(0.0, float(min_volume)), "limit": limit,
    })
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        return data
    return _lists_last({
        "events": data["events"],
        "count": len(data["events"]),
        "has_more": data.get("has_more"),
        "notes": {
            "order": "Oldest first from `minutes` ago; has_more = there are more events in the window (raise limit or narrow it).",
            "outcome": ("outcome.winner is set only on resolved events: \"Yes\" / \"No\", the outcome name, or \"50-50\"; "
                        "outcome.prices are the market prices when the event was read."),
            "detected_at": "When OrcaLayer saw the change (within ~10 min of it on Polymarket).",
            "market": "market.id opens at https://orcalayer.com/market/<id>; market.volume is lifetime volume as Polymarket counts it: shares traded, every trade once.",
        },
    }, "events")


_PP_LADDERS = ("weekly", "monthly", "year", "quarterly", "daily", "daily_touch")   # 0.5.26: + daily_touch («reach / dip to $X on <day>»)


def _pp_level(x: dict) -> dict:
    """The fields an agent needs from one /price-prediction/levels row (the API has a few more)."""
    g, f = x.get("gap") or {}, x.get("fill") or {}
    return {
        "market_id": x.get("market_id"), "question": x.get("question"), "ladder": x.get("ladder"),
        "rule": x.get("rule"), "day": x.get("day"), "quarter": x.get("quarter"),       # 0.5.45
        "direction": x.get("direction"), "level": x.get("level"), "deadline": x.get("deadline"),
        "distance_pct": x.get("distance_pct"), "touched": x.get("touched"),
        "polymarket_chance": (x.get("polymarket") or {}).get("chance"),
        "options_chance": (x.get("options") or {}).get("chance"),
        "options_flags": (x.get("options") or {}).get("flags"),
        "options_computed_until": (x.get("options") or {}).get("computed_until"),
        "calibrated_chance": (x.get("calibrated") or {}).get("chance"),              # 0.5.46, daily ladders
        "calibrated_at_least": (x.get("calibrated") or {}).get("at_least"),
        "gap": g.get("value"), "gap_usual_range": [g.get("usual_low"), g.get("usual_high")],
        "gap_outside_usual": g.get("outside_usual"), "gap_note": g.get("note"),
        "fill_yes": (f.get("yes") or {}).get("avg_price"), "fill_yes_thin": (f.get("yes") or {}).get("thin"),
        "fill_no": (f.get("no") or {}).get("avg_price"), "fill_no_thin": (f.get("no") or {}).get("thin"),
        "maker_share_24h": (x.get("volume") or {}).get("maker_share_24h"),
        "smart_money_24h": x.get("smart_money_24h"),
    }


@mcp.tool(title="Bitcoin / Ethereum price levels: Polymarket vs options (Premium)",
          annotations=_read_only("Bitcoin / Ethereum price levels: Polymarket vs options (Premium)"))
def price_levels(
    asset: Annotated[str, Field(description='"BTC" or "ETH".', json_schema_extra={"enum": ["BTC", "ETH"]})] = "BTC",
    ladder: Annotated[list[str] | None, Field(description=(
        'Any of "weekly", "monthly", "year" (by year end), "quarterly" (one level by each quarter end of the coming year), "daily" (daily close), "daily_touch" '
        '(reach / dip to a level on one day). Omit for all.'))] = None,
    direction: Annotated[str | None, Field(description='"up" (reach) or "down" (dip to). Omit for both.')] = None,
    size_usd: Annotated[float, Field(description="Order size for the fill estimate, USD 100 to 25,000.")] = 1000,
    limit: Annotated[int, Field(description="How many levels, 1 to 80 (larger values return 80).")] = 40,
    day: Annotated[str | None, Field(description=(
        'Daily ladders only: a New York day "YYYY-MM-DD", or "all" for the noon closes of the whole week. Omit for the '
        "nearest noon close and today's touch levels."))] = None,
) -> Any:
    """Polymarket Bitcoin or Ethereum price-level markets ("Will Bitcoin dip to
    $55,000 by December 31?") with OrcaLayer's numbers (Premium).

    For every open level: the Polymarket chance next to the chance of the same
    touch implied by listed options, their gap (options − Polymarket) and the
    gap's usual 10–90% range for that market, the average fill price for YES and
    NO at your order size with a thin-book flag, the market-maker share of 24h
    volume and Smart money buying over 24h. Chances are 0–1. When the options
    chance is only an estimate, options_flags / gap_note say why and gap is null.
    When well-quoted options end up to 7 days before a deadline, the chance runs
    to options_computed_until; for later deadlines it is null, not extrapolated.
    On the daily ladders calibrated_chance is OrcaLayer's own estimate, level with
    Polymarket on past daily markets, not better; rule says touch (one minute at the
    price is enough) or close_above (only the price at noon New York time counts).
    Updated every 15 seconds.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("price_levels")
    a = str(asset or "BTC").strip().upper()
    if a not in ("BTC", "ETH"):
        raise ToolError('asset must be "BTC" or "ETH".')
    lad = sorted({str(x).strip().lower() for x in (ladder or []) if str(x).strip()})
    bad = [x for x in lad if x not in _PP_LADDERS]
    if bad:
        raise ToolError(f"Unknown ladder(s): {', '.join(bad)}. Accepted: {', '.join(_PP_LADDERS)}.")
    if direction and direction not in ("up", "down"):
        raise ToolError('direction must be "up" or "down".')
    limit = max(1, min(int(limit), 80))
    data = _premium_get(key, "price-prediction/levels", {
        "asset": a, "ladder": ",".join(lad) or None, "direction": direction or None,
        "size_usd": min(max(float(size_usd), 100.0), 25000.0), "day": (day or "").strip() or None})
    if not isinstance(data, dict) or not isinstance(data.get("levels"), list):
        return data
    rows = [_pp_level(x) for x in data["levels"]]
    return _lists_last({
        "asset": a, "updated": (data.get("assets") or {}).get(a), "count": len(rows), "levels": rows[:limit],
        "truncated": len(rows) > limit,
        "notes": {
            "gap": "options_chance − polymarket_chance; gap_outside_usual = today's gap is outside its usual 10–90% range.",
            "fill": "Average price per share including Polymarket's fee for size_usd; thin = the book can't take it near the best price.",
            "links": "Open a market at https://orcalayer.com/api/v2/pm/<market_id> (Polymarket) or the Trader view at "
                     "https://orcalayer.com/bitcoin-price-prediction/trader.",
            "history": "Hourly gap history for one level: the API /price-prediction/levels/<market_id>/gap-history (30 days).",
        },
    }, "levels")


@mcp.tool(title="Bitcoin / Ethereum price levels touched (Premium)",
          annotations=_read_only("Bitcoin / Ethereum price levels touched (Premium)"))
def level_hits(
    asset: Annotated[str, Field(description='"BTC", "ETH" or "all".', json_schema_extra={"enum": ["BTC", "ETH", "all"]})] = "all",
    since: Annotated[str | None, Field(description="ISO time: only touches after it. Omit for the newest.")] = None,
    limit: Annotated[int, Field(description="How many, 1 to 100 (larger values return 100).")] = 20,
) -> Any:
    """Polymarket Bitcoin / Ethereum price levels that Binance just touched by
    the markets' own rule (the 1-minute high or low inside the market's window),
    newest first, with the touch time, the extreme price and how Polymarket
    resolved the market (Premium). Polymarket usually settles such a market
    about 12 minutes after the touch. Kept 15 days.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("level_hits")
    a = str(asset or "all").strip().upper()
    if a not in ("BTC", "ETH", "ALL"):
        raise ToolError('asset must be "BTC", "ETH" or "all".')
    data = _premium_get(key, "price-prediction/level-hits", {
        "asset": a.lower() if a == "ALL" else a, "since": since or None, "limit": max(1, min(int(limit), 100))})
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        return data
    return {"count": len(data["hits"]), "has_more": data.get("has_more"),
            "notes": {"resolution": "polymarket_resolution: yes / no / pending (not settled yet) / other.",
                      "push": "The same items can be pushed to your server: webhook event level_hit (Premium: up to 20 levels)."},
            "hits": data["hits"]}


@mcp.tool(title="Bitcoin / Ethereum: the chance of one price question (Premium)",
          annotations=_read_only("Bitcoin / Ethereum: the chance of one price question (Premium)"))
def price_chance(
    type: Annotated[str, Field(description=(
        '"at_time" (above / below a price at a moment), "range" (between two prices at a moment), "touch" (how high / how low: reaches a '
        'price by the deadline) or "before" (the lower price is reached before the upper one).'), json_schema_extra={"enum": ["at_time", "range", "touch", "before"]})],
    deadline: Annotated[str, Field(description='A New York day "YYYY-MM-DD" or an ISO time with its zone, e.g. "2026-12-31T22:00:00Z" (5 pm in New York).')],
    asset: Annotated[str, Field(description='"BTC" or "ETH".', json_schema_extra={"enum": ["BTC", "ETH"]})] = "BTC",
    level: Annotated[float | None, Field(description="at_time and touch: the price in dollars.")] = None,
    low: Annotated[float | None, Field(description="range and before: the lower price.")] = None,
    high: Annotated[float | None, Field(description="range and before: the upper price.")] = None,
    side: Annotated[str, Field(description='at_time: "above" or "below".', json_schema_extra={"enum": ["above", "below"]})] = "above",
    rule: Annotated[str, Field(description='Whose settlement rules: "kalshi" or "polymarket".', json_schema_extra={"enum": ["kalshi", "polymarket"]})] = "kalshi",
    opened: Annotated[str | None, Field(description="touch and before: the day the market opened (YYYY-MM-DD), to see whether a price was already reached.")] = None,
) -> Any:
    """OrcaLayer's own chance for one Bitcoin or Ethereum price question, by
    Kalshi's or Polymarket's settlement rules (Premium).

    Kalshi averages a CF Benchmarks index over a minute; Polymarket reads
    Binance 1-minute candles, where one trade at the price is enough. `method`
    says whether the number is our calibrated model or comes from options,
    which usually run a bit high for big moves. For "before", `parts` has the other two
    outcomes; if neither price is reached, the market closes as No. When options do not
    reach the question there is a reason instead of a number: pass it on, do
    not guess. No Kalshi prices: ask the user for theirs, and present a
    difference as something to look into, never as a reason to trade. The rules
    are our summary; the contract terms on Kalshi are the authoritative source:
    give the user the links in `official_rules` (by kind of market); when the
    list is empty, send them to "View full rules" on the market's page.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("price_chance")
    return _premium_get(key, "price-prediction/chance", {
        "asset": str(asset or "BTC").strip().upper(), "type": type, "rule": rule, "level": level, "low": low, "high": high,
        "side": side if type == "at_time" else None, "deadline": deadline, "opened": opened})


@mcp.tool(title="Bitcoin / Ethereum target vs stop: which is hit first (Premium)",
          annotations=_read_only("Bitcoin / Ethereum target vs stop: which is hit first (Premium)"))
def target_vs_stop(
    asset: Annotated[str, Field(description='"BTC" or "ETH".', json_schema_extra={"enum": ["BTC", "ETH"]})],
    side: Annotated[str, Field(description='"long" (target above the current price, stop below) or "short" (target below, stop above).',
                               json_schema_extra={"enum": ["long", "short"]})],
    target: Annotated[float, Field(description="Target price in USD (Binance).")],
    stop: Annotated[float, Field(description="Stop price in USD (Binance).")],
    hours: Annotated[int, Field(description="Window in whole hours, 1 to 24.")] = 3,
) -> Any:
    """For a Bitcoin or Ethereum trade with a target and a stop: the chance that
    the Binance price reaches the target first, the stop first, or neither
    within `hours` (Premium). The three chances add up to 1.

    calibrated = options volatility (Deribit DVOL) adjusted for the hour of
    the day and for calm / busy / jumpy markets, fitted on 12 months of
    Binance 1-minute data; options_view = the options' own view without that
    calibration. A level marked at_least is more than 3 (BTC) or 6 (ETH) typical moves away:
    far levels are reached more often than any of these models says, so
    treat that chance as a lower bound. BTC and ETH only, windows of 1 to 24
    hours. Market-implied odds, not advice. The same numbers as the Target vs
    stop block of the OrcaLayer Trader view in the same minute.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("target_vs_stop")
    a = str(asset or "").strip().upper()
    if a not in ("BTC", "ETH"):
        raise ToolError('asset must be "BTC" or "ETH".')
    sd = str(side or "").strip().lower()
    if sd not in ("long", "short"):
        raise ToolError('side must be "long" or "short".')
    try:
        h = int(hours)
    except (TypeError, ValueError):
        raise ToolError("hours must be a whole number from 1 to 24.")
    if not 1 <= h <= 24:
        raise ToolError("hours must be from 1 to 24: the odds are calibrated on 1-24 hour windows only.")
    data = _premium_get(key, "price-prediction/race", {
        "asset": a, "side": sd, "target": float(target), "stop": float(stop), "hours": h})
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        return data
    d = data["data"]
    return {
        "asset": d.get("asset"), "side": d.get("side"), "hours": d.get("hours"), "as_of": d.get("as_of"), "end": d.get("end"),
        "price_now": d.get("spot"), "target": d.get("target"), "stop": d.get("stop"), "reward_risk": d.get("reward_risk"),
        "calibrated": d.get("calibrated"), "options_view": d.get("options_view"),
        "sigma_window": d.get("sigma_window"), "us_open_in_window": d.get("us_open"), "stale": d.get("stale"),
        "notes": {
            "read": "calibrated is the main answer; options_view is the options' own view for comparison. Chances are 0-1 and add up to 1.",
            "at_least": "target.at_least / stop.at_least = that level is more than 3 (BTC) or 6 (ETH) typical moves (sigma_window) away: its chance is a lower bound.",
            "us_open": "us_open_in_window = the window includes 13:30-16:30 UTC, when the price moves about twice as much as an average hour.",
            "page": "Try other levels on https://orcalayer.com/bitcoin-price-prediction/trader (Target vs stop, free).",
            "disclaimer": "Market-implied odds, not advice.",
        },
    }


def _premium_call(key: str, fn) -> Any:
    """A Premium SDK call that may write (0.5.29, «Track this trade»): the same errors as _premium_get, plus the read-only
    refusal of OAuth / agent connections."""
    try:
        return fn(_client_for(key))
    except AuthenticationError as exc:
        if exc.status_code == 403 and "read-only" in str(exc):
            raise ToolError("This connection is read-only (OAuth / agent token). Recording or cancelling a trade needs an "
                            "OrcaLayer API key from https://orcalayer.com/settings.")
        raise _key_error(exc)
    except OrcaLayerError as exc:
        raise _real_failure(exc)


@mcp.tool(title="Track a Bitcoin / Ethereum trade against the market odds (Premium)",
          annotations=ToolAnnotations(title="Track a Bitcoin / Ethereum trade against the market odds (Premium)", readOnlyHint=False,
                                      destructiveHint=False, idempotentHint=False, openWorldHint=True))
def track_trade(
    asset: Annotated[str, Field(description='"BTC" or "ETH".', json_schema_extra={"enum": ["BTC", "ETH"]})],
    side: Annotated[str, Field(description='"long" (target above the current price, stop below) or "short" (target below, stop above).',
                               json_schema_extra={"enum": ["long", "short"]})],
    target: Annotated[float, Field(description="Target price in USD (Binance).")],
    stop: Annotated[float, Field(description="Stop price in USD (Binance).")],
    hours: Annotated[int, Field(description="Window in whole hours, 1 to 24.")] = 3,
) -> Any:
    """Record a Bitcoin or Ethereum trade in the user's OrcaLayer trade journal
    NOW (Premium). Use it only when the user asks to track / log / record a trade.

    The current Binance price becomes the entry (it cannot be typed in or
    back-dated) and the market odds of this moment are stored with it: the
    chance the target is hit first, the stop first, or neither within `hours`.
    The trade resolves by itself from Binance candles; a target and a stop in
    the same candle count as the stop. It can be cancelled only within 60
    seconds (ask the user before recording if unsure); after that it stays in
    their statistics — losers cannot be deleted. Up to 50 open trades.
    BTC and ETH only, 1-24 hours. Market-implied odds, not advice.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY). OAuth
    connections are read-only and cannot record trades.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("track_trade")
    a = str(asset or "").strip().upper()
    if a not in ("BTC", "ETH"):
        raise ToolError('asset must be "BTC" or "ETH".')
    sd = str(side or "").strip().lower()
    if sd not in ("long", "short"):
        raise ToolError('side must be "long" or "short".')
    try:
        h = int(hours)
    except (TypeError, ValueError):
        raise ToolError("hours must be a whole number from 1 to 24.")
    if not 1 <= h <= 24:
        raise ToolError("hours must be from 1 to 24.")
    data = _premium_call(key, lambda c: c.track_trade(a, sd, float(target), float(stop), hours=h, source="mcp"))
    if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
        return data
    t = data["data"]
    return {"trade": t, "notes": {
        "recorded": f"Recorded at {t.get('entry')} ({t.get('opened_at')}); it resolves by itself by {t.get('ends_at')}.",
        "cancel": f"Can be cancelled only until {t.get('cancellable_until')} (60 s); after that it stays in the statistics.",
        "odds": "market_odds = the chance the target / the stop / neither comes first within the window, at entry.",
        "see": "my_trades for the result, trade_stats for 'do I beat the market?'; https://orcalayer.com/my-trades on the site."}}


@mcp.tool(title="My tracked trades (Premium)", annotations=_read_only("My tracked trades (Premium)"))
def my_trades(
    status: Annotated[str, Field(description='"open", "closed" or "all".', json_schema_extra={"enum": ["open", "closed", "all"]})] = "all",
    limit: Annotated[int, Field(description="How many, 1 to 100 (larger values return 100).")] = 20,
) -> Any:
    """The user's tracked Bitcoin / Ethereum trades, newest first (Premium): the
    setup, the entry price, the market odds at entry, the result (target_first /
    stop_first / neither) and how many minutes it took.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("my_trades")
    st = str(status or "all").strip().lower()
    if st not in ("open", "closed", "all"):
        raise ToolError('status must be "open", "closed" or "all".')
    data = _premium_get(key, "price-prediction/trades", {"status": st, "limit": max(1, min(int(limit), 100))})
    if not isinstance(data, dict) or not isinstance(data.get("trades"), list):
        return data
    return {"count": len(data["trades"]),
            "notes": {"result": "status: open, target (target first), stop (stop first), none (neither in the window).",
                      "same_minute": "true = target and stop in the same candle, counted as the stop."},
            "trades": data["trades"]}


@mcp.tool(title="Do I beat the market? Tracked trade statistics (Premium)",
          annotations=_read_only("Do I beat the market? Tracked trade statistics (Premium)"))
def trade_stats() -> Any:
    """Statistics of the user's closed tracked trades against the market odds
    recorded at entry (Premium): targets / stops / neither vs the counts the
    market expected, the market's 90% range of the target count, edge = actual
    / expected targets, by coin, side and window. With fewer than 30 closed
    trades the verdict is too_few: say there is no conclusion yet.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("trade_stats")
    data = _premium_get(key, "price-prediction/trades/stats", {})
    return _lists_last(data.get("data", data) if isinstance(data, dict) else data, "by_asset", "by_side", "by_window")


# ── Crypto Up/Down (0.5.37, 15.12.2026) ──────────────────────────────────────
# The Premium REST API /crypto-updown/* (backend ef94ba6 + 05be4f2, 15.12) in three tools. No wallet ranking: main decided
# 15.12 not to rank Up/Down wallets (only market makers keep their edge); a round's recap names its Smart winners / losers,
# like the recap page on the site.
_UD_SLUG_RE = re.compile(r"([a-z]+-updown-[0-9a-z]+-\d{9,11})")
_UD_TYPES = {"mm": "market_maker", "dir": "directional_bot", "smart": "smart_money", "whale": "whale", "new": "new_wallet",
             "other": "other"}


def _ud_series_list(key: str) -> list[dict]:
    d = _premium_get(key, "crypto-updown/series", {})
    return d.get("series") or [] if isinstance(d, dict) else []


def _ud_series_arg(series: str | None, known: list[dict]) -> str | None:
    if series is None or not str(series).strip():
        return None
    s = str(series).strip().lower().replace("_", "-").replace(" ", "-")
    names = [x.get("series") for x in known if x.get("series")]
    if s not in names:
        raise ToolError(f"Unknown Up/Down series {series!r}. Series: {', '.join(names)}.")
    return s


@mcp.tool(title="Crypto Up/Down rounds: live round, recent results and the record (Premium)",
          annotations=_read_only("Crypto Up/Down rounds: live round, recent results and the record (Premium)"))
def updown_rounds(
    series: Annotated[str | None, Field(description=(
        'One series, e.g. "btc-5m", "btc-15m", "eth-1h", "sol-15m", "xrp-5m", "btc-daily". '
        "Omit for every series: its live round and its record."))] = None,
    limit: Annotated[int, Field(description="Recent rounds of the series, newest first, 1 to 100 (only with series).")] = 12,
    days: Annotated[int, Field(description="Window of the record, 1 to 60 days.")] = 30,
) -> Any:
    """Polymarket's crypto Up/Down markets (will BTC / ETH / SOL / XRP close
    the 5-minute, 15-minute, hourly or daily round above the price it started
    at?) (Premium).

    Without ``series``: every series with its live round (the price to beat
    once known) and its record over ``days``. With ``series``: the live round,
    the latest rounds (result, price to beat, final price, volume, wallets,
    how Smart Money wallets did and how they leaned before the start) and the
    record. The record is history, not a signal: how often Up won, the average
    round volume, and in rounds where Smart Money leaned one way before the
    start (>= 60 % of its money on one side), how often that side won.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("updown_rounds")
    known = _ud_series_list(key)
    s = _ud_series_arg(series, known)
    days = max(1, min(int(days), 60))
    stats = _premium_get(key, "crypto-updown/stats", {"days": days, "series": s or None})
    rec = {x.get("series"): x for x in (stats.get("series") or [])} if isinstance(stats, dict) else {}
    notes = {
        "price_to_beat": "ptb = the Chainlink price at the round start; the round resolves Up if the final price is at or above it.",
        "record": ("up_share = share of confirmed rounds that resolved Up; smart_lean_hit_rate = in rounds where Smart Money put >= 60 % "
                   "of its pre-start money on one side, how often that side won. A past record, not a signal."),
        "times": "Unix seconds, UTC.",
    }
    if s is None:
        out = []
        for x in known:
            live = x.get("live") or {}
            out.append({"series": x.get("series"), "price_source": x.get("price_source"),
                        "live": {k: live.get(k) for k in ("slug", "start_ts", "end_ts", "ptb", "state")} if live else None,
                        "next": x.get("next"), "record": rec.get(x.get("series")),
                        "url": _site_url(f"/up-down/{x.get('series')}", "updown_rounds")})
        return {"days": days, "count": len(out), "notes": notes, "series": out}
    rounds = _premium_get(key, "crypto-updown/rounds", {"series": s, "limit": max(1, min(int(limit), 100))})
    rows = []
    for r in (rounds.get("rounds") or []) if isinstance(rounds, dict) else []:
        rows.append({k: r.get(k) for k in ("slug", "start_ts", "end_ts", "state", "result", "ptb", "final", "delta",
                                          "volume_usd", "wallets_n", "trades_n", "smart", "lean_before_start", "market_id",
                                          "polymarket_url")}
                    | {"recap_url": _site_url(f"/up-down/recap/{r.get('slug')}", "updown_rounds")})
    cur = next((x for x in known if x.get("series") == s), {})
    notes["rounds"] = ("smart = Smart Money wallets in the round (n, won_n, net_pnl in USD); lean_before_start = their money on "
                       "Up / Down before the start (up_pct). state: live / resolving / confirmed. Details of one round: updown_round.")
    return {"series": s, "live": cur.get("live"), "next": cur.get("next"), "record": rec.get(s), "days": days,
            "count": len(rows), "has_more": rounds.get("has_more") if isinstance(rounds, dict) else None,
            "url": _site_url(f"/up-down/{s}", "updown_rounds"), "notes": notes, "rounds": rows}


@mcp.tool(title="One crypto Up/Down round: result, Smart Money winners and losers, odds path (Premium)",
          annotations=_read_only("One crypto Up/Down round: result, Smart Money winners and losers, odds path (Premium)"))
def updown_round(
    round: Annotated[str, Field(description=(
        'The round slug, e.g. "btc-updown-5m-1797332100", or a Polymarket / OrcaLayer link that contains it. '
        "updown_rounds lists the slugs."))],
) -> Any:
    """One Polymarket crypto Up/Down round (Premium): price to beat, final
    price and result; once confirmed, how Smart Money wallets did (count, won,
    net P&L, the biggest winners and losers by name), how they leaned before
    the start and who made the volume (market makers, directional bots, Smart
    Money, whales, new wallets, others); and Polymarket's Up price through the
    round (at most 40 points, with its open, low, high and close).

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("updown_round")
    m = _UD_SLUG_RE.search(str(round or "").strip().lower())
    if not m:
        raise ToolError('Expected a round slug like "btc-updown-5m-1797332100" (updown_rounds lists them).')
    slug = m.group(1)
    rd = _premium_get(key, f"crypto-updown/round/{slug}", {})
    if not isinstance(rd, dict) or rd.get("error"):
        return rd
    out: dict[str, Any] = {k: rd.get(k) for k in ("slug", "series", "start_ts", "end_ts", "state", "result", "ptb", "ptb_source",
                                                  "final", "final_source", "market_id", "rule", "price_source", "polymarket_url")}
    if rd.get("ptb") is not None and rd.get("final") is not None:
        out["delta"] = float(rd["final"]) - float(rd["ptb"])
    out["recap_url"] = _site_url(f"/up-down/recap/{slug}", "updown_round")
    if rd.get("state") == "confirmed":
        try:
            rc = _premium_get(key, f"crypto-updown/round/{slug}/recap", {})
        except ToolError:
            rc = None
        if isinstance(rc, dict) and not rc.get("error"):
            vt = rc.get("vol_by_type") or {}
            out["smart_money"] = {"n": rc.get("smart_n"), "won_n": rc.get("smart_won_n"), "net_pnl_usd": rc.get("smart_net_pnl"),
                                  "top_winners": rc.get("smart_won"), "top_losers": rc.get("smart_lost"),
                                  "lean_before_start": rc.get("lean_before_start")}
            out["volume_share_pct_by_type"] = {_UD_TYPES.get(k, k): v for k, v in vt.items()}
        else:
            out["smart_money"] = None
            out["recap_note"] = "The recap is built a few minutes after the round is confirmed; try again shortly."
    try:
        od = _premium_get(key, f"crypto-updown/round/{slug}/odds", {})
    except ToolError:
        od = None
    pts = (od or {}).get("odds") or [] if isinstance(od, dict) else []
    if pts:
        step = max(1, -(-len(pts) // 40))
        ps = [p[1] for p in pts]
        out["up_price"] = {"open": ps[0], "low": min(ps), "high": max(ps), "close": ps[-1], "points": len(pts),
                           "resolution_s": od.get("resolution_s"), "path": [[int(p[0]), p[1]] for p in pts[::step]]}
    out["notes"] = {"up_price": "Polymarket's price of Up, 0-1 (= the market's chance of Up); path is [unix seconds, price].",
                    "smart_money": "Smart Money = OrcaLayer's label for wallets profitable over their whole Polymarket record.",
                    "volume_share_pct_by_type": "Share of the round's volume, %."}
    return _lists_last(out, "smart_money", "volume_share_pct_by_type", "up_price")


@mcp.tool(title="Who trades crypto Up/Down and who makes money (Premium)",
          annotations=_read_only("Who trades crypto Up/Down and who makes money (Premium)"))
def updown_participants(
    series: Annotated[str | None, Field(description='One series, e.g. "btc-5m". Omit for every series and all together.')] = None,
    days: Annotated[int, Field(description="Window, 1 to 30 days.")] = 30,
) -> Any:
    """Who trades Polymarket's crypto Up/Down markets and how each group
    does (Premium), without addresses: market makers (bots quoting both sides),
    directional bots, Smart Money wallets and everyone else — wallets, share of
    volume, P&L after fees, P&L per $ traded and the share of wallets in
    profit, per series and for all series together.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("updown_participants")
    s = _ud_series_arg(series, _ud_series_list(key)) if series else None
    data = _premium_get(key, "crypto-updown/participants", {"days": max(1, min(int(days), 30)), "series": s})
    if isinstance(data, dict):
        data["notes"] = {"volume": "Volume counts both sides of every trade, so it is about twice the market volume.",
                         "types": "As of the last nightly classification; Smart Money = OrcaLayer label over the whole Polymarket record.",
                         "url": _site_url("/up-down", "updown_participants")}
    return _lists_last(data, "series")


# ── tool list per caller (0.5.7) ─────────────────────────────────────────────
# Viktor 07.10.2026: on the hosted server a request without a key does not see
# the Premium tool. Claude's directory connectors carry no key header, so for
# them whale_alerts could only ever answer "needs a key"; the directory review
# expects every listed tool to work, and keyed access outside OAuth is not a
# directory auth mode. Clients that send a key (Claude Code, Cursor, MCP
# Inspector, custom connectors with headers) still list all of them. The stdio
# package keeps listing it, with the notice, so local users can find Premium.
# A keyless call by name still returns the notice (the SDK only logs "not
# listed"; FastMCP registers call_tool without input validation).
_PREMIUM_TOOLS = frozenset({"whale_alerts", "pnl_leaderboard", "resolution_events",  # 0.5.11: + the two plan tools
                            "price_levels", "level_hits",  # 0.5.24 (26.11.2026): price prediction
                            "target_vs_stop",  # 0.5.28 (08.12.2026): «Target vs stop»
                            "track_trade", "my_trades", "trade_stats",  # 0.5.29 (08.12.2026): «Track this trade»
                            "backtest_wallets",  # 0.5.53 (25.12.2026): the batch backtest
                            "copy_calculator",  # 0.5.55 (26.12.2026): the copy calculator of the wallet page
                            "smart_history",  # 0.5.60 (28.12.2026): the Smart Money list on a past day
                            "api_usage",  # 0.5.54 (26.12.2026): the account's own usage, any key
                            "wallet_verdict", "smart_money_vs_price", "market_brief", "weather_today", "weather_forecast", "kalshi_weather_forecast", "price_chance",  # 0.5.38 - 0.5.42 (22.12.2026): ready answers
                            "updown_rounds", "updown_round", "updown_participants"})  # 0.5.37 (15.12.2026): crypto Up/Down
# 0.5.50 (25.12.2026, Viktor): wallet_year is listed for everyone, the eighth tool without a key.
_HIDE_PREMIUM_WITHOUT_KEY = False  # main() sets it for --http


async def _list_tools_for_caller():
    tools = await mcp.list_tools()
    if _HIDE_PREMIUM_WITHOUT_KEY and not _request_api_key():
        tools = [t for t in tools if t.name not in _PREMIUM_TOOLS]
    return tools


mcp._mcp_server.list_tools()(_list_tools_for_caller)


# ── ready answers (0.5.38, 22.12.2026) ───────────────────────────────────────

@mcp.tool(title="Should I copy this wallet? Verdict with reasons (Premium)",
          annotations=_read_only("Should I copy this wallet? Verdict with reasons (Premium)"))
def wallet_verdict(
    address: Annotated[str, Field(description="Wallet address (0x...) or Polymarket username.")],
) -> Any:
    """Is a Polymarket wallet worth copying: one label with the reasons for and
    against (Premium).

    The label (strong_record, fair_record, mixed_record, weak_record,
    not_enough_data) comes from how the wallet's resolved positions of the last
    60 days did against the prices it paid. With it: its roles (Smart Money, skill badge, bot, market
    maker, farmer, liquidity provider, under the radar), its record, what a
    follower 1, 5 or 30 minutes behind it would have made per share, and
    `validation`: how wallets with each label did afterwards in an
    out-of-sample test (followers of weak_record wallets lost about 15 cents a
    share; strong_record ones came out around break-even). Quote the reasons
    and the validation next to the label. It describes a record; it is not
    advice to trade.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("wallet_verdict")
    ref = _wallet_ref(address)
    data = _premium_get(key, f"wallet/{urllib.parse.quote(ref, safe='')}/verdict", {})
    if isinstance(data, dict) and data.get("wallet"):
        data = {k: v for k, v in data.items() if not k.startswith("_")}
        data["url"] = _wallet_url(data["wallet"], "wallet_verdict")
    return data


@mcp.tool(title="Backtest of wallets: what copying them at an equal stake would have made (Premium)",
          annotations=_read_only("Backtest of wallets: what copying them at an equal stake would have made (Premium)"))
def backtest_wallets(
    addresses: Annotated[list[str], Field(description="1 to 10 wallet addresses (0x...). Get them from leaderboard, pnl_leaderboard or wallet_overview.", min_length=1, max_length=10)],
    since: Annotated[str | None, Field(description="Only markets the wallet last traded on or after this UTC day, YYYY-MM-DD. Omit for all time.")] = None,
    until: Annotated[str | None, Field(description="Only markets the wallet last traded on or before this UTC day, YYYY-MM-DD.")] = None,
    slug_prefix: Annotated[str | None, Field(description='Only markets whose Polymarket slug starts with this, for example "mlb-", "nba-" or "btc-updown-5m".')] = None,
    stake_usd: Annotated[float, Field(description="copy: the same stake on every position, USD.", ge=1, le=1_000_000)] = 100,
    slippage_cents: Annotated[float, Field(description="copy: cents added to the wallet's average entry price, 0 to 10.", ge=0, le=10)] = 1,
) -> Any:
    """Compare up to 10 Polymarket wallets on their resolved positions (Premium).

    Per wallet: `summary` over the whole selected period (positions held to
    the end, wins, losses, win rate, P&L after exchange fees, by category) and
    `copy`: what the same stake on every one of those positions would have
    made, bought at the wallet's average entry price plus slippage and held
    until the market resolved, with the largest drawdown by day.
    pnl_complete = false or fees_complete = false: total_pnl may miss a part,
    `assumptions` says which. Quote the assumptions next to the numbers: a
    wallet picked because it did well in this period will look good in it, and
    past results are not a promise.

    status = computing: a very large wallet is still being counted; call again
    in half a minute with the same arguments. Each wallet counts as one request
    of the daily API limit.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("backtest_wallets")
    refs = list(dict.fromkeys(str(a).strip().lower() for a in addresses))
    wrong = [a for a in refs if not _ADDRESS_RE.fullmatch(a)]
    if not refs or len(refs) > 10 or wrong:
        raise ToolError("addresses: 1 to 10 wallet addresses, each 0x and 40 hex characters" + (f"; not an address: {wrong[0][:60]}" if wrong else "")
                        + ". wallet_overview gives the address of a nickname.")
    data = _premium_call(key, lambda c: c.backtest_batch(refs, since=since or None, until=until or None, slug_prefix=slug_prefix or None, stake_usd=stake_usd, slippage_cents=slippage_cents))
    for r in data.get("results") or []:
        if r.get("status") == "ok":
            r["url"] = _wallet_url(r["address"], "backtest_wallets")
    return _lists_last({k: v for k, v in data.items() if not k.startswith("_")}, "results")


@mcp.tool(title="Smart Money on a past day: since when, and was it on the list then (Premium)",
          annotations=_read_only("Smart Money on a past day: since when, and was it on the list then (Premium)"))
def smart_history(
    addresses: Annotated[list[str], Field(description="1 to 50 wallet addresses (0x...). Get them from leaderboard, pnl_leaderboard or wallet_overview.", min_length=1, max_length=50)],
    date: Annotated[str | None, Field(description="A day, YYYY-MM-DD, from 2026-09-27 on: every wallet then also gets smart_on_date. Omit for the periods only.")] = None,
) -> Any:
    """On which days up to 50 Polymarket wallets were on OrcaLayer's Smart
    Money list, day by day since 2026-09-27 (Premium).

    Use it for "since when is this wallet Smart Money", "was it on the list on
    November 1", and to choose the wallets of a backtest: today's list is made
    of wallets that have won since, so it should not pick the wallets of a past
    day. Per wallet: `periods` (from and to, both included; to = null means it
    is still on the list, or_earlier = true that it was on it before the first
    day kept) and `days_smart`. No periods: never on the list since first_day.
    A day is the list as it was early that day (UTC), so a wallet added today
    shows from tomorrow on. `big_changes`: the days when the list was
    recalculated and thousands of wallets came or left at once; a period that
    starts or ends on such a day may come from that, not from the wallet's
    trading.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("smart_history")
    refs = list(dict.fromkeys(str(a).strip().lower() for a in addresses))
    wrong = [a for a in refs if not _ADDRESS_RE.fullmatch(a)]
    if not refs or len(refs) > 50 or wrong:
        raise ToolError("addresses: 1 to 50 wallet addresses, each 0x and 40 hex characters" + (f"; not an address: {wrong[0][:60]}" if wrong else "")
                        + ". wallet_overview gives the address of a nickname.")
    if date and not _DAY_RE.fullmatch(date.strip()):
        raise ToolError("date: a day as YYYY-MM-DD, from 2026-09-27 on.")
    data = _premium_call(key, lambda c: c.smart_history(refs, date.strip() if date else None))
    for r in data.get("wallets") or []:
        r["url"] = _wallet_url(r["wallet"], "smart_history")
    return _lists_last({k: v for k, v in data.items() if not k.startswith("_")}, "wallets")


_COPY_WAYS = {"bot": "a bot, 5 seconds behind (10 during a game)", "hand": "by hand, 1 minute later", "later5": "5 minutes later", "later30": "30 minutes later"}
_COPY_WHY = {"few": "Fewer than 10 settled bets after these filters. Try an earlier `since` (2026-06-03 at the earliest) or fewer filters.",
             "maker": "A market maker: it earns from the spread, rewards and speed, so copying its trades at a taker's price says nothing.",
             "many": "This wallet trades too much to count one by one, and nobody can copy it by hand.",
             "too_many": "Over 2,000 bets in this period. Choose a shorter period or a category.",
             "busy": "Still counting. Call again in a minute with the same arguments."}


@mcp.tool(title="Copy trading calculator: what a budget would have become copying a wallet (Premium)",
          annotations=_read_only("Copy trading calculator: what a budget would have become copying a wallet (Premium)"))
def copy_calculator(
    address: Annotated[str, Field(description="Wallet address (0x...) or Polymarket username.")],
    budget: Annotated[float, Field(description="Money at the start, USD.", ge=1, le=10_000_000)] = 1000,
    bet: Annotated[float, Field(description="The same bet in every market, USD.", ge=1, le=1_000_000)] = 50,
    since: Annotated[str | None, Field(description="First day, YYYY-MM-DD UTC, 2026-06-03 at the earliest. Default: 90 days ago.")] = None,
    until: Annotated[str | None, Field(description="Last day, YYYY-MM-DD UTC. Default: today.")] = None,
    way: Annotated[Literal["bot", "hand", "later5", "later30"], Field(description="Which delay `result` is for; all four are compared in `ways`.")] = "bot",
    category: Annotated[str | None, Field(description='Only these categories, for example "ESPORTS" or "SPORTS,CRYPTO".')] = None,
    cap_cents: Annotated[float, Field(description="Not bought when the price is above the wallet's by more than this, cents.", ge=0, le=50)] = 2,
    hold_to_end: Annotated[bool, Field(description="false = sell the same share when the wallet sells; true = ignore its sales and keep every bet to the settlement.")] = False,
    wallet_bet_from: Annotated[float | None, Field(description="Copy only its bigger bets, USD: buy when the wallet's purchases in a market reach this sum, at the price after that purchase.", ge=0)] = None,
    entry_price_min: Annotated[float | None, Field(description="Skip what the wallet bought cheaper than this, cents.", ge=0, le=100)] = None,
    entry_price_max: Annotated[float | None, Field(description="Skip what the wallet bought dearer than this, cents.", ge=0, le=100)] = None,
    bets: Annotated[int, Field(description="Also list the last N bets with what happened to each, 0 to 50.", ge=0, le=50)] = 0,
) -> Any:
    """What a budget would have become copying one Polymarket wallet with a
    fixed bet (Premium): one bet per market on the first side it bought, out
    when it sold the same share or at settlement, exchange fee included. The
    price is what a taker really paid after the delay, not the wallet's price.

    `result` = the user's money, `own` = the same bets at the wallet's own
    price, `ways` = the result for each delay with how many bets could be
    bought. Always give the number of bets bought next to the money, and what
    was not bought and why (too_dear, no_trade, no_money). `swing` is what
    chance alone can add or take away: mention it briefly. status other than ok
    comes with `message` instead of a result. This is the past, not a forecast:
    in a random check over 90 days a bot ended with a profit on 56% of Smart
    Money wallets and 29% of wallets people looked up, of those with at least
    10 settled bets. Never present the result as an expected income, and say
    that trying many settings until one looks good finds luck, not skill.
    `bet_sizes` is what this wallet usually puts into a market.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("copy_calculator")
    if bet > budget:
        raise ToolError("bet is larger than budget")
    cats = ",".join(c for c in (_category(x) for x in (category or "").split(",")) if c) or None
    data = _premium_get(key, f"wallet/{urllib.parse.quote(_wallet_ref(address), safe='')}/copy-calculator",
                        {"budget": budget, "bet": bet, "from": since or None, "to": until or None, "way": way, "category": cats, "cap": cap_cents, "rows": "true" if bets else None,
                         "hold": "true" if hold_to_end else None, "min_usd": wallet_bet_from or None, "price_min": entry_price_min, "price_max": entry_price_max})
    out = {k: v for k, v in data.items() if not k.startswith("_") and k not in ("chart", "rows", "free_days", "counted_at")}
    out["way"] = _COPY_WAYS.get(data.get("way"), data.get("way"))
    if data.get("status") != "ok":
        out["message"] = _COPY_WHY.get(data.get("status"), "")
    if bets and data.get("rows"):
        day = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if t else None  # noqa: E731
        out["bets"] = [{"question": r["question"], "side": "YES" if r["side"] == "token1" else "NO", "time": day(r["time"]), "wallet_price": r["wallet_price"],
                        "your_price": r["your_price"], "status": r["status"], "pnl": r["pnl"], "closed": day(r["closed"])} for r in data["rows"][-bets:][::-1]]
    if data.get("counted_at"):            # 0.5.66: the wallet's bets are read again after an hour
        out["as_of"] = datetime.fromtimestamp(int(data["counted_at"]), timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    out["url"] = _site_url(f"/wallet/{data['wallet']}/copy", "copy_calculator")
    return out


@mcp.tool(title="My API usage: today against the limit, errors and what to do",
          annotations=_read_only("My API usage: today against the limit, errors and what to do"))
def api_usage(
    recent: Annotated[int, Field(description="Also list the last N requests, 0 to 100.", ge=0, le=100)] = 0,
) -> Any:
    """How much of their OrcaLayer API the user has used (needs their API key).

    Requests of the account today against the daily limit and when it starts
    again, 30 days by day and by address, and the errors of the last 7 days,
    each with `what_to_do`. `limit` null = no daily limit. Use it when the user
    asks how much is left, or why their requests fail (429, 403, 400). The call
    itself is free: it is not counted on any limit. Tool calls made with this
    key are part of the numbers.

    The same page for people: https://orcalayer.com/settings/developer
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("api_usage")
    data = _premium_call(key, lambda c: c.usage(recent=recent))
    data["url"] = "https://orcalayer.com/settings/developer"
    return _lists_last(data, "errors", "keys", "days", "endpoints")


@mcp.tool(title="A wallet's 2026 in review", annotations=_read_only("A wallet's 2026 in review"))
def wallet_year(
    address: Annotated[str, Field(description="Wallet address (0x...) or Polymarket username.")],
) -> Any:
    """A wallet's 2026 on Polymarket: the year in review.

    Returns realized P&L after exchange fees, volume in dollars, markets traded
    and won, the best and the worst market, the category with the most markets
    and the busiest month. `realized_pnl_usd` is null when `pnl_complete` is
    false: say that a complete result cannot be confirmed for this wallet and
    do not estimate one. `won_share` needs 10 resolved markets. The best and
    the worst market are whole positions, including trades made before 2026, so
    do not present them as parts of the year's P&L. Until `final` is true, give
    the `as_of` date. Past performance does not guarantee future results.

    A new wallet takes 2 to 5 seconds. For a very active one the result can be
    ``{"status": "counting", "retry_after_seconds": N}``: the count goes on, so
    tell the user and call the tool again in about a minute.
    """
    ref = str(_wallet_ref(address)).strip()
    client = _client_for(_request_api_key(), 60.0)
    if not _ADDRESS_RE.fullmatch(ref.lower()):
        hits = (client._get("wallet-search", {"q": ref}) or {}).get("results") or []
        if not hits:
            return {"status": "not_found", "message": f"No Polymarket wallet found for {ref!r}. Pass the 0x address from the profile page."}
        ref = hits[0]["address"]
    try:
        # wait: the API answers 202 after this many seconds and goes on counting, so a heavy wallet never breaks the call
        data = client._get(f"wallet/{ref.lower()}/year/2026", {"wait": 20}, poll=False)
    except WalletComputingError as exc:
        return {
            "status": "counting",
            "retry_after_seconds": round(exc.retry_after),
            "message": "Still counting this wallet's year. Ask again in a minute.",
        }
    except Exception as exc:
        raise _real_failure(exc)
    if isinstance(data, dict):
        data = {k: v for k, v in data.items() if k not in ("cached", "computed_at")}
    return data


@mcp.tool(title="Smart Money vs price: ranked markets (Premium)",
          annotations=_read_only("Smart Money vs price: ranked markets (Premium)"))
def smart_money_vs_price(
    stance: Annotated[str, Field(description=(
        '"against" (default) = the Smart Money side is priced below 45 cents, "with" = 45 cents or more, "all".'),
        json_schema_extra={"enum": ["against", "with", "all"]})] = "against",
    category: Annotated[str | None, Field(description=(
        "CRYPTO, POLITICS, SPORTS, ESPORTS, GEOPOLITICS, ECONOMICS, TECH, CULTURE or WEATHER; omit for all."))] = None,
    min_usd: Annotated[float, Field(description="Minimum Smart Money dollars in the market.")] = 5000,
    ends_within_hours: Annotated[int | None, Field(description="Only markets that end within this many hours.")] = None,
    limit: Annotated[int, Field(description="How many markets, 1 to 100 (larger values return 100).")] = 15,
) -> Any:
    """Open Polymarket markets where Smart Money dollars lean one way, ranked
    by the gap to the price (Premium).

    Per market: the side with more Smart Money dollars, its share of them, that
    side's price, wallets and dollars on both sides, their average entry and
    the change over 24 hours. `entry_state: under_water` means the side is now
    cheaper than these wallets paid: an older position that went wrong, not a
    fresh view. `track_record` says how often such sides won next to the chance
    their price gave them; quote it whenever you present the list, because so
    far the two are close and a gap is not a signal on its own.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("smart_money_vs_price")
    st = str(stance or "against").strip().lower()
    if st not in ("against", "with", "all"):
        raise ToolError('stance must be "against", "with" or "all".')
    data = _premium_get(key, "markets/smart-money-vs-price", {
        "stance": st, "category": _category(category), "min_usd": max(0, min_usd),
        "ends_within_hours": max(1, int(ends_within_hours)) if ends_within_hours else None,
        "limit": max(1, min(int(limit), 100)),
    })
    if isinstance(data, dict):
        for m in data.get("markets") or []:
            m["url"] = _market_url(m.get("market_id"), "smart_money_vs_price")
    return _lists_last(data, "markets")


@mcp.tool(title="One market in one call: price, fills, Smart Money, settlement (Premium)",
          annotations=_read_only("One market in one call: price, fills, Smart Money, settlement (Premium)"))
def market_brief(
    market: Annotated[str | int, Field(description=(
        "Market id, Polymarket market or event slug, polymarket.com URL, or 0x condition id."))],
) -> dict:
    """Everything about one Polymarket market in one answer (Premium).

    `summary` says it in words; start from it. `price.live` is the order book
    now for both outcomes, with the average price a $100, $1,000 and $10,000
    order would pay before the taker fee. `smart_money` has the wallets and
    dollars on each side, their average entry (`under_water` = that side costs
    less now, an older position that went wrong), the biggest holders, and who
    came in, left or changed sides in 7 days. `status` says whether a result
    was proposed or disputed, with the latest rule clarification. The side
    with more Smart Money dollars has won about as often as its price said
    (`track_record`): describe who is in, do not call it a signal, and leave
    the decision to the user.

    An event with several markets returns the list of its markets instead.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("market_brief")
    ref, several = _resolve_market(market, key)
    if several:
        return several
    try:
        data = _premium_get(key, f"market/{urllib.parse.quote(ref, safe='')}/brief", {})
    except ToolError as exc:
        if "Market not found" in str(exc):
            raise ToolError(f"No market found for {str(market).strip()!r}. " + _MARKET_ACCEPTED) from None
        raise
    if isinstance(data, dict) and isinstance(data.get("market"), dict):
        data["market"]["url"] = _market_url(data["market"].get("id"), "market_brief")
        data["market"].pop("polymarket_url", None)
        for side in ("yes", "no"):
            for w in ((data.get("smart_money") or {}).get(side) or {}).get("top") or []:
                w["url"] = _wallet_url(w.get("wallet"), "market_brief")
        data["notes"] = {"top_holders": _BRIEF_HOLDER_NOTE}
    return _lists_last(data, "smart_money")


# 0.5.63: an agent read a holder's lifetime profit as the profit on the market it asked about
_BRIEF_HOLDER_NOTE = ("In smart_money.yes.top and smart_money.no.top, pnl_usd and win_rate are the wallet's record over its whole history, "
                      "not its result on this market; usd is what it paid for the position here and avg_entry its average price.")


@mcp.tool(title="Highest temperature today: what is already decided (Premium)",
          annotations=_read_only("Highest temperature today: what is already decided (Premium)"))
def weather_today(
    city: Annotated[str | None, Field(description=(
        "City name or slug, e.g. London, nyc, los-angeles: every bucket of that city. Omit for all cities."))] = None,
    status: Annotated[str, Field(description=(
        "All-cities list only: all, decided, almost_decided (0.95+), likely (0.80+), open or too_early."),
        json_schema_extra={"enum": ["all", "decided", "almost_decided", "likely", "open", "too_early"]})] = "all",
    limit: Annotated[int, Field(description="All-cities list only: how many cities, 1 to 60.")] = 20,
) -> Any:
    """Polymarket highest-temperature markets today: the maximum so far at the
    station the market resolves on, the buckets that are already out, the
    chance that the maximum stays in its bucket and live bid / ask (Premium).

    Station facts and the station's own history, not a forecast (that is weather_forecast). `market_view:
    expects_higher` means the market does not believe the maximum will hold:
    trust the market there (in the test the maximum then held about 10% of the
    time), and say so. `track_record` has the checks; quote it with a chance.
    Hong Kong is not covered. For the chance of every bucket and coming days use
    weather_forecast; for holders weather_markets.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("weather_today")
    if city and str(city).strip():
        data = _premium_get(key, f"weather/city/{_weather_slug(city)}/today", {})
        if isinstance(data, dict):
            for b in data.get("buckets") or []:
                b["url"] = _market_url(b.get("market_id"), "weather_today")
        return _lists_last(data, "buckets")
    st = str(status or "all").strip().lower()
    if st not in ("all", "decided", "almost_decided", "likely", "open", "too_early"):
        raise ToolError("status must be all, decided, almost_decided, likely, open or too_early.")
    return _lists_last(_premium_get(key, "weather/today", {"status": st, "limit": max(1, min(int(limit), 60))}), "cities")


@mcp.tool(title="Temperature forecast: the chance of every bucket (Premium)",
          annotations=_read_only("Temperature forecast: the chance of every bucket (Premium)"))
def weather_forecast(
    city: Annotated[str | None, Field(description=(
        "City name or slug, or several separated by commas, e.g. London or nyc, tokyo. Omit for every city."))] = None,
    day: Annotated[str, Field(description="Local day at the station: today, tomorrow, day2 (the day after) or all.",
                              json_schema_extra={"enum": ["today", "tomorrow", "day2", "all"]})] = "today",
    kind: Annotated[str, Field(description="highest or lowest temperature of the day, or all.",
                               json_schema_extra={"enum": ["highest", "lowest", "all"]})] = "highest",
    min_chance: Annotated[float, Field(description="Leave out buckets with a smaller chance, 0 to 1.", ge=0, le=1)] = 0.03,
) -> Any:
    """The chance of every temperature bucket on Polymarket's weather markets,
    today and the next days, next to the live bid and ask (Premium).

    ECMWF and GEFS ensembles corrected at the station the market resolves on;
    today's maximum and minimum are updated by the station's reports. Start from each
    city's `summary`. The chances are calibrated, but the market price is
    usually more accurate (`track_record`): present a gap as something to look
    into, never as a reason to trade, and leave the decision to the user.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("weather_forecast")
    d, k = str(day or "today").strip().lower(), str(kind or "highest").strip().lower()
    if d not in ("today", "tomorrow", "day2", "all") or k not in ("highest", "lowest", "all"):
        raise ToolError("day must be today, tomorrow, day2 or all; kind must be highest, lowest or all.")
    slugs = ",".join(_weather_slug(c) for c in str(city or "").split(",") if c.strip())
    data = _premium_get(key, "weather/forecast", {"day": d, "kind": k, "city": slugs or None, "min_chance": max(0.0, min(float(min_chance), 1.0))})
    if isinstance(data, dict):
        for f in data.get("forecasts") or []:
            for b in f.get("buckets") or []:
                b["url"] = _market_url(b.get("market_id"), "weather_forecast")
                b.pop("polymarket_url", None)
    return _lists_last(data, "forecasts")


@mcp.tool(title="Kalshi temperature markets: the chance of every degree (Premium)",
          annotations=_read_only("Kalshi temperature markets: the chance of every degree (Premium)"))
def kalshi_weather_forecast(
    city: Annotated[str | None, Field(description=(
        "A city slug such as nyc, chicago, los-angeles, miami, boston, philadelphia, washington-dc, phoenix or las-vegas; several separated by commas. Omit for all 25."))] = None,
    day: Annotated[str, Field(description="Local day at the station: today, tomorrow, day2 (the day after) or all.",
                              json_schema_extra={"enum": ["today", "tomorrow", "day2", "all"]})] = "today",
    kind: Annotated[str, Field(description="highest or lowest temperature of the day, or all.",
                               json_schema_extra={"enum": ["highest", "lowest", "all"]})] = "highest",
) -> Any:
    """The chance of every whole degree Fahrenheit of the official daily high or
    low, for Kalshi's temperature markets in 25 US cities (Premium).

    For the station each Kalshi market names, which can differ from
    Polymarket's. Add up `degrees` for the user's range: "58 to 59" is the
    chance of 58 plus 59. Start from each city's `summary`; `track_record`
    says how such chances did. No Kalshi prices: ask the user for theirs. A
    market price is usually more accurate than any single forecast, so present
    a difference as something to look into, never as a reason to trade.
    For Polymarket's temperature markets use weather_forecast.
    How a market settles is our summary; the contract terms on Kalshi are the
    authoritative source. Give the user the `official_rules` link of the row.

    Needs an OrcaLayer Premium API key (hosted server: the
    ``Authorization: Bearer <key>`` header; stdio: ORCALAYER_API_KEY).
    Without a key the result is a short notice, not an error.
    """
    key = _request_api_key()
    if not key:
        return _premium_notice("kalshi_weather_forecast")
    d, k = str(day or "today").strip().lower(), str(kind or "highest").strip().lower()
    if d not in ("today", "tomorrow", "day2", "all") or k not in ("highest", "lowest", "all"):
        raise ToolError("day must be today, tomorrow, day2 or all; kind must be highest, lowest or all.")
    names = [re.sub(r"[^a-z0-9]+", "-", _CITY_ALIAS.get(c.strip().lower(), c.strip().lower())).strip("-") for c in str(city or "").split(",") if c.strip()]
    unknown = [n for n in names if n not in _KALSHI_CITIES]
    if unknown:
        raise ToolError(f"No Kalshi temperature forecast for {', '.join(unknown)}. Cities: {', '.join(_KALSHI_CITIES)}.")
    return _lists_last(_premium_get(key, "weather/kalshi/forecast", {"day": d, "kind": k, "city": ",".join(names) or None}), "forecasts")


# ── prompts ──────────────────────────────────────────────────────────────────
# Ready-made analyses an agent can run. Each returns an instruction template that
# drives the tools above; FastMCP derives the prompt arguments from the signature.

@mcp.prompt(description="Analyze a Polymarket wallet — smart money or farmer?")
def analyze_wallet(address: str) -> str:
    return (
        f"Analyze the Polymarket wallet {address}.\n"
        "1. Call wallet_overview to get its profile and performance.\n"
        "2. Call wallet_positions for its largest open positions.\n"
        "3. Judge whether it is smart money or shows farmer / hedger patterns — "
        "weigh win rate (market_win_rate), average entry price, the is_smart flag and profit "
        "factor.\n"
        "4. Conclude: is this a trustworthy directional signal, or noise?"
    )


@mcp.prompt(description="Find markets where smart money disagrees with the current price")
def find_divergence(category: str = "", min_pp: str = "") -> str:
    cat = f" in the {category} category" if category else ""
    pp = min_pp or "10"
    return (
        f"Find Polymarket markets{cat} where smart-money positioning diverges from "
        f"the current YES price by at least {pp} percentage points.\n"
        "1. Call markets (optionally with category and min_whales) to list markets "
        "with heavy smart-whale interest.\n"
        "2. For each, compare the YES price to the smart-whale YES/NO split.\n"
        "3. Surface the markets where the crowd price and the smart-money lean "
        "disagree most, and explain the disagreement."
    )


@mcp.prompt(description="Check if a wallet's recent profit was real alpha or a hedge structure")
def hedge_check(address: str, market_id: str = "") -> str:
    scope = f", focusing on market {market_id}" if market_id else ""
    return (
        f"Assess whether the recent profit of Polymarket wallet {address} is genuine "
        f"directional alpha or an artifact of hedging / market-making{scope}.\n"
        "1. Call wallet_overview for performance, profit factor and category mix.\n"
        "2. Call wallet_positions and look for paired opposite-side positions in the "
        "same or correlated markets (a hallmark of hedging).\n"
        "3. Consider whether wins come from a few resolved markets or broad "
        "consistency.\n"
        "4. Conclude: real edge, or a hedge / MM structure that won't transfer to "
        "copy-trading?"
    )


@mcp.prompt(description="Review Ukraine territorial markets with ISW frontline overlay")
def territorial_markets_review(threat_level: str = "") -> str:
    lvl = (
        f" Prioritise markets at {threat_level} proximity to the front line."
        if threat_level
        else ""
    )
    return (
        "Review the Polymarket Ukraine territorial-control markets against the ISW "
        "(Institute for the Study of War) frontline picture.\n"
        "1. Call isw_frontline for every tracked city, worst threat first, then again with "
        "city=<name> for the ones that matter: their markets, prices and the map.\n"
        "2. For each, weigh the current YES price against the frontline and the Smart Money "
        "positioning (market_consensus)." + lvl + "\n"
        "3. Flag markets where the price looks mispriced versus the ground truth."
    )


# ── resources ────────────────────────────────────────────────────────────────
# Read-only context an agent can pull without a tool call. Hardcoded so a reader
# never depends on a live fetch; the canonical long-form lives on orcalayer.com.

_METHODOLOGY = """# OrcaLayer classification methodology

OrcaLayer reads every Polymarket trade directly from the Polygon blockchain
(1.5B+ on-chain fills across 5M+ markets, from 3.2M+ wallets) and computes
positions, win rates, rankings and badges from that record with its own
formulas. Polymarket's own figures appear in two named places: a second
opinion on the Smart Money badge, and the lifetime P&L headline on a wallet
page.

## Who is scored
Only wallets with at least 10 resolved markets are scored{scored}.

## Smart money
A wallet is flagged **smart money** only when ALL four hold:
- win rate >= 55%: the share of its resolved markets that ended in profit
  after exchange fees; each market counts once, whichever sides it traded
  (not by individual trades),
- positive total P&L across its resolved markets after exchange fees,
- not flagged as a farmer or bot,
- not losing by Polymarket's own count: if the lifetime profit Polymarket
  reports, no more than three days old, is zero or negative, the badge is
  withheld. This check can only remove a badge, never grant one; it removes
  roughly one candidate in twenty.
{smart}

## Farmer filter
A farmer's fingerprint is an average buy price above 95c: such an average
cannot be accumulated by taking real uncertain positions, and it manufactures
"flawless" 95-100% win rates on near-decided markets. On 27.10.2026 farmers
were 64% of scored wallets with a win rate of 90% or more, and about one in
five profitable ones. Bots (more than 500,000 trades at an average size under
$20) are detected separately; Polymarket's protocol router contracts are
excluded platform-wide.

## P&L after exchange fees
A wallet's P&L on a market is built only from its own trades there (the fills
in which it bought or sold), so every position is counted once and in full.
Each market of a linked multi-outcome (NegRisk) event resolves and is counted
on its own: No bought on ten candidates is ten resolved markets. The fee the
exchange kept on the wallet's own trades in a market comes off once the market
resolves; maker rebates are not added, as on a Polymarket profile. Win rate is
the share of a wallet's resolved markets that ended in profit after fees:
markets, not individual fills.

## P&L method
For every wallet, market and outcome OrcaLayer keeps a running net position:
tokens bought minus tokens sold, dollars paid minus dollars received. When the
market resolves, the result is what the remaining tokens pay out minus the net
dollars put in; a minted and merged full set cancels out at settlement. A
market is a win when that result, after the exchange's fee, is above zero, and
total P&L is the sum over resolved markets only. For a settled market this
gives the same total as first-in, first-out lot accounting: lot order changes
when profit is recognised, not how much.

A market's outcome is read from its on-chain resolution, including what it
actually paid out: a market settled 50/50, or split in any other proportion,
counts at that payout like any other resolved market. Without an on-chain
record the market's final price on Polymarket is used. There is no such record
for markets settled before March 2026, so those settled 50/50 or at a last fair
price stay out of the ranking.

## Reading market_consensus
- head_count: wallets from the Smart Money set, counted whatever the size of
  their position. The busiest markets count hundreds, a handful over a
  thousand. A wallet holding both sides is in both counts; took_side counts
  each wallet once, on its bigger side and only with $10+ there. yes_whales /
  no_whales are the old names of smart_wallets_yes / smart_wallets_no.
- capital_weighted: the dollars those wallets paid for each side.
  all_whales_yes_invested_usd / all_whales_no_invested_usd /
  all_whales_yes_pct: every wallet that holds the side, of any size and
  quality, Smart Money included; not only large wallets.
- reads_disagree: true when there is a warning about wallets against dollars.
  Either they point to different sides, or one leans clearly (65% or more on a
  side) while the other is near even (45-55%): 67% of the wallets on YES with
  53% of the dollars is two to one against almost even. Then rely on the
  dollars; a few large positions may be behind them. null when one of the two
  is missing.
- reads_gap_pp: head_count.yes_pct minus smart_yes_pct, in percentage points.
  A gap by itself is common and is not a warning.
- When YES is under 15c, more dollars on NO is common (a NO share costs more)
  and so are more wallets on YES (many small longshot positions). Neither is a
  signal: compare smart_yes_pct with the price.
- divergence_pp: each read's YES share minus the YES price, in percentage
  points. It is positioning information, not evidence that the market is
  mispriced.
- in_form_wallets: wallets from the top 10% by Form vs price holding each side
  (positions of $10+, each wallet on its bigger side). shown is false on
  crypto, within a day of the end or the game start, with fewer than 3 such
  wallets or a YES price outside 5-95c. In a pre-registered test on closed
  markets the side held by 2/3+ of three or more of them won more often than
  its price implied; it describes positions, not a forecast.
- market_makers: a market maker's position is inventory it trades around, not a
  view on the outcome; those wallets are still in head_count and
  capital_weighted.
- data_as_of: each part has its own time (UTC). price and volume: when they
  were read from Polymarket; older than 5 minutes, they are read again for the
  answer, and if Polymarket does not answer, the last ones are used. positions:
  the last full read of the market's holders; wallets that traded since are
  newer. last_24h: the end of that window.

## Polymarket's numbers, and what OrcaLayer counts beyond them
- The lifetime P&L headline on a wallet page is Polymarket's figure; OrcaLayer
  shows its own computation when Polymarket has none.
- Win rate, wins and losses, and profit factor are OrcaLayer's, per resolved
  market.
- The index also counts what a profile page does not show: a losing position
  its owner never redeemed is still a loss, minted and merged full sets are
  part of what a position cost, and win rate covers every resolved market a
  wallet touched, not only the positions it chose to close.
- NegRisk conversions (No on one outcome turned into Yes on all the others) are
  not yet part of a market's P&L, so for wallets that convert often OrcaLayer's
  total reads lower than their profile's.
- In the win rate a market counts when the wallet traded in it; outcomes
  received only by converting a NegRisk position are not counted as separate
  markets.
- Because the two are counted differently, they can differ. When a fresh
  Polymarket figure and OrcaLayer's computation disagree on whether a wallet
  is up or down and both amounts are above $100, the wallet page marks
  OrcaLayer's derived statistics as low confidence.

## Smart money consensus
A market's consensus is a head count of Smart Money wallets on Yes against No
(one wallet, one vote; a wallet holding both sides counts on both), plus a net
reading: the share of dollars on Yes among wallets that take one side. When
the two disagree, the dollar reading is the stronger one. Consensus describes
positioning against the current price; it is not evidence that the price is
wrong.

## ISW frontline signals
For Ukraine territorial-control markets OrcaLayer compares each market's point
or zone with ISW's daily map: control, advances and 24-hour gains for capture
markets, plus infiltration for markets that resolve on Russian forces entering
a place. CRITICAL means the condition already looks met on the map; below
that, HIGH (about 500 m), MEDIUM (about 1.5 km), LOW (about 3 km), otherwise
SAFE. A level is a reading of ISW's map, not a resolution.

Full version: https://orcalayer.com/methodology
"""

_GLOSSARY = """# Prediction-markets glossary (OrcaLayer)

- **Smart money** — 10+ resolved markets, win rate 55% or higher, positive P&L on
  resolved markets after fees, not a farmer (average entry price above 95c), and
  not in the red on its Polymarket profile; bots are excluded. The signal
  OrcaLayer tracks.
- **Win rate** — the share of a wallet's resolved markets that ended in profit
  after exchange fees; each market counts once, whichever sides the wallet
  traded. One number in every tool (market_win_rate).
- **Farmer** — wallet whose average buy price is above 95c; inflates win rate by
  buying near-decided markets. Excluded from smart-money stats.
- **Hedger** — holds offsetting positions on both sides; apparent "profit" can be
  a structure rather than directional edge.
- **Market maker (MM)** — provides liquidity on both sides; P&L is spread capture,
  not a directional call.
- **NegRisk** — Polymarket's linked multi-outcome markets: one Yes/No market per
  outcome, each resolved and counted on its own.
- **Net-position P&L** — what the remaining tokens pay out at settlement minus the
  net dollars put in, per wallet, market and outcome; resolved markets only.
- **Profit factor** — gross wins divided by gross losses.
- **Alignment / consensus** — how strongly smart money agrees on one side of a
  market.
- **ISW** — Institute for the Study of War; its daily frontline maps are the
  oracle Polymarket uses to resolve Ukraine territorial markets, surfaced in
  OrcaLayer's Territory monitor.
- **Resolved market** — a market that has settled to a final outcome; win rate is
  computed over these.
"""

_API_REFERENCE = """# OrcaLayer public REST API

Base: https://orcalayer.com
- Public read endpoints: /api/v2/* (no key)
- Premium endpoints: /api/public/v1/* (Bearer or x-api-key)
- Hosted MCP server: https://orcalayer.com/mcp (Streamable HTTP; eight tools
  need no authentication, the Premium tools are listed for requests that carry
  a Premium key as the `Authorization: Bearer <key>` header)

## Auth
Send a Premium key as `Authorization: Bearer <key>` or `x-api-key: <key>`. Public
read endpoints (wallet profiles, market search, leaderboard) need no key.

## Rate limits
- Anonymous public: 200 requests/minute per IP (plus Cloudflare throttling).
- Premium API key: 600 requests/minute (sliding 60s window); accounts created after 1 October 2026 also have 25,000 requests/day.
Every response carries X-RateLimit-* headers.

## Real-time feed
Server-Sent Events (SSE) at /api/public/v1/live/trades (Premium) streams every
Polymarket fill as it happens — a long-lived EventSource connection, one JSON
event per filled order (the taker's and each maker's), each naming one wallet.
(It is SSE, not WebSocket.)

A trade reaches you about 2 seconds after it is on-chain. Fills on Polymarket's
Protocol V2 markets, which are most of the trading now and are not in the public
activity feed, come from the chain itself: same event shape plus "source":
"indexer" (the V2 marker), "log_index", "indexer_published_at_ms" and "path"
("fast" = straight from the exchange's events; "indexer" = a late one, up to
about a minute after the block, or a trade from the minute before you
connected). Each fill comes once either way; a late one can arrive after newer
events, so sort by "timestamp" if order matters and check its age before you
act on it. name / pseudonym / bio / profileImage / fee are null in them. Combos
are only in /api/public/v1/live/trades-indexed.

Since 2026-07-22 every event also carries `settlement_type`
("MINT" | "MERGE" | "COMPLEMENTARY" | null) — the settlement mechanics of the
CLOB match, derived live by grouping the fills of one transaction
(shadow-verified: 100.000% accurate on MINT/MERGE, coverage 91.8%). The label describes settlement mechanics, not trader intent: MINT
means the order matched an opposite-side buyer (no seller was in the book),
not that the wallet deliberately split collateral; ~80% of all fills settle as
MINT. The label is tx-level (all fills of one match share it); COMPLEMENTARY
means the tx contains a complementary component; null is an honest refusal
(lone fill at the buffer edge or a complex batch) and does not mean "not a
mint". A second stream, /api/public/v1/live/trades-indexed (Premium), delivers
per-fill `entry_type` from on-chain data, usually within a minute of the trade,
with a server-side ?types=mint,merge filter; it trades speed for per-fill fidelity.

## Selected endpoints
- GET /api/v2/whales/leaderboard — ranked smart whales
- GET /api/v2/wallet/{address} — wallet profile + stats
- GET /api/v2/wallet/{address}/positions — open positions
- GET /api/v2/markets/search — market search
- POST /api/v2/wallets/smart-history — on which days up to 500 wallets were on the Smart Money list, since 2026-09-27 (Premium)
- GET /api/v2/wallet/{address}/copy-calculator — what a budget would have become copying a wallet (last 90 days; Premium: since June 2026)
- GET /api/public/v1/whale-alerts — recent whale trades (Premium)

Full docs: https://orcalayer.com/docs/api
"""

# 0.5.51: what a connection without a key reads.
_API_REFERENCE_PUBLIC = """# OrcaLayer public REST API

Base: https://orcalayer.com
- Public read endpoints: /api/v2/* (GET, JSON, no key)
- Hosted MCP server: https://orcalayer.com/mcp (Streamable HTTP, no authentication)

## Rate limits
200 requests/minute per IP address. Every response carries X-RateLimit-* headers;
a 429 says in Retry-After how long to wait.

## Selected endpoints
- GET /api/v2/whales/leaderboard — ranked Smart Money wallets
- GET /api/v2/wallet/{address} — wallet profile and statistics
- GET /api/v2/wallet/{address}/positions — open positions
- GET /api/v2/wallet/{address}/year/2026 — the wallet's 2026 in review
- GET /api/v2/markets/search — market search

Every endpoint with its parameters: https://orcalayer.com/api/openapi.json
"""


@mcp.resource(
    "orcalayer://methodology",
    name="OrcaLayer Methodology",
    description="How smart money is filtered from farmers, hedgers and market-makers.",
    mime_type="text/markdown",
)
def methodology_resource() -> str:
    c = _wallet_counts()
    day = f", {c['day']}" if c and c["day"] else ""
    return (_METHODOLOGY.replace("{scored}", f"\n({c['scored']:,}{day})" if c else "")
            .replace("{smart}\n", f"{c['smart']:,} wallets qualify{day and ' (' + day[2:] + ')'}.\n" if c else ""))


@mcp.resource(
    "orcalayer://glossary",
    name="Prediction Markets Glossary",
    description="Terms used in Polymarket analytics: hedge, farmer, NegRisk, smart money, ISW.",
    mime_type="text/markdown",
)
def glossary_resource() -> str:
    return _GLOSSARY


@mcp.resource(
    "orcalayer://api-reference",
    name="OrcaLayer REST API Reference",
    description="REST endpoints, authentication and rate limits.",
    mime_type="text/markdown",
)
def api_reference_resource() -> str:
    return _API_REFERENCE if _request_api_key() else _API_REFERENCE_PUBLIC


# ── entry point ──────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> None:
    """Console-script entry point.

    No arguments: serve stdio (Claude Desktop and other local clients).
    ``--http``: serve Streamable HTTP on ``--host``/``--port`` at ``--path``,
    stateless with plain JSON responses, for hosting behind a reverse proxy
    (the hosted server at https://orcalayer.com/mcp runs exactly this).
    """
    parser = argparse.ArgumentParser(
        prog="orcalayer-mcp",
        description="OrcaLayer MCP server: Polymarket smart-money analytics for MCP clients.",
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve Streamable HTTP instead of stdio (env ORCALAYER_MCP_HTTP=1 does the same)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("ORCALAYER_MCP_HOST", "127.0.0.1"),
        help="bind address for --http (default 127.0.0.1: put a reverse proxy in front)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("ORCALAYER_MCP_PORT", "8020")),
        help="port for --http (default 8020)",
    )
    parser.add_argument(
        "--path",
        default=os.environ.get("ORCALAYER_MCP_PATH", "/mcp"),
        help="URL path of the MCP endpoint for --http (default /mcp)",
    )
    args = parser.parse_args(argv)

    if not args.http and os.environ.get("ORCALAYER_MCP_HTTP", "") not in ("1", "true", "yes"):
        mcp.run()
        return

    global _HIDE_PREMIUM_WITHOUT_KEY
    _HIDE_PREMIUM_WITHOUT_KEY = True

    settings = mcp.settings
    settings.host = args.host
    settings.port = args.port
    settings.streamable_http_path = args.path
    # Stateless: every request is self-contained, so there are no sticky
    # sessions to lose on a restart and any number of processes could share
    # the load. JSON responses instead of SSE streams: nothing long-lived to
    # hold open through Cloudflare and nginx; tools answer in well under a
    # second anyway.
    settings.stateless_http = True
    settings.json_response = True
    # The SDK's default for a 127.0.0.1 bind only accepts "Host: localhost",
    # which would reject every request forwarded by the reverse proxy with the
    # public host name. Host and Origin policy is the proxy's job here.
    settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    )
    # Data minimisation: httpx logs every outgoing API URL at INFO, i.e. each
    # tool call's parameters (wallet addresses, search terms) would land in the
    # host's system journal on every request. The API keeps its own request log
    # with a fixed retention; the MCP process does not need a second copy.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    sdk_app = mcp.streamable_http_app

    def app_with_key_note() -> Any:
        app = sdk_app()
        app.add_middleware(_KeyNote)
        return app

    mcp.streamable_http_app = app_with_key_note  # type: ignore[method-assign]
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()

"""Every free tool says what time its numbers are of (0.5.65, r/mcp feedback). No network: the API client is replaced with ready answers.

The times below are far from the present, so a tool that put its own clock into the answer would fail."""
import httpx
import pytest

from orcalayer_mcp import server

W = "0x" + "1" * 40
OLD, NEW = "2026-01-02T03:04:05Z", "2026-01-02T09:00:00Z"
MARKET = {"id": "1", "question": "Will it happen?", "slug": "will-it-happen", "event_slug": "it", "price_yes": 0.4, "price_no": 0.6, "price_as_of": OLD, "volume_as_of": OLD,
          "whales_yes": 1, "whales_no": 2}
API = {
    "whales/leaderboard": {"whales": [{"wallet": W}], "total": 1, "as_of": OLD},
    f"wallet/{W}/overview": {"profile": {"address": W}, "overview": {}, "stats": {"total_pnl": 5.0, "total_pnl_as_of": NEW, "pnl_day": "2026-01-01"}, "rankings_as_of": OLD, "as_of": 1767323045},
    f"wallet/{W}/positions": {"positions": [{"question": "q", "current_value": 1}], "count": 1, "as_of": OLD},
    f"wallet/{W}/year/2026": {"wallet": W, "status": "ok", "as_of": OLD},
    "markets/search": {"markets": [MARKET], "total": 1, "whales_as_of": OLD},
    "market/1": {"market": MARKET, "whales": {"yes": 1, "no": 2, "yes_pct": 33.3}, "as_of": {"positions": OLD, "flow_24h": NEW}},
    "isw/cities": {"cities": [{"city": "A", "worst_threat": "LOW", "last_check": "2026-01-02 09:00:00+00:00"}, {"city": "B", "last_check": "2026-01-02 03:04:05.9+00:00"}]},
    "isw/city/A": {"city": "A", "last_check": "2026-01-02 03:04:05+00:00", "subscriptions": [{"label": "x", "market": MARKET}], "events": [], "events_days": 30},
    "weather/cities": {"_built_at": 1767323045.5, "cities": [{"slug": "nyc", "name": "NYC", "observed_at": OLD, "lead_bucket": "4", "lead_yes": 0.5, "lead_as_of": "2026-01-02T03:04:05+00:00"}]},
    "weather/city/nyc": {"city": {"slug": "nyc"}, "events": [{"title": "t", "buckets": [{"bucket": "4", "yes": 0.5, "price_as_of": NEW}, {"bucket": "5", "yes": 0.4, "price_as_of": OLD}]}]},
}


@pytest.fixture
def api(monkeypatch):
    seen = []

    def answer(request):
        path = request.url.path.split("/api/v2/")[-1]
        seen.append(request)
        return httpx.Response(200, json=answers.get(path, {}))

    answers = {k: v for k, v in API.items()}
    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(*a, **{**k, "transport": httpx.MockTransport(answer)}))
    monkeypatch.setattr(server, "_request_api_key", lambda: None)
    server._clients.clear()
    yield answers, seen
    server._clients.clear()


def run(name, *args, **kw):
    tool = getattr(server, name)
    return getattr(tool, "fn", tool)(*args, **kw)


def test_leaderboard(api):
    out = run("leaderboard")
    assert out["as_of"] == OLD and "as_of" in out["notes"]


def test_wallet_overview(api):
    out = run("wallet_overview", W)
    assert out["data_as_of"] == {"record": OLD, "total_pnl": NEW, "activity": OLD, "realized_pnl_closed_7d_through": "2026-01-01"}
    assert out["as_of"] == 1767323045 and all(k in out["notes"]["data_as_of"] for k in out["data_as_of"])


def test_positions(api):
    out = run("wallet_positions", W)
    assert out["as_of"] == OLD and "as_of" in out["notes"]
    api[0][f"wallet/{W}/positions"] = {"positions": [], "count": 0, "as_of": NEW}
    assert run("wallet_positions", W)["as_of"] == NEW  # nothing open, and as of when
    api[0][f"wallet/{W}/positions"] = {"positions": [], "count": 0, "source": "db"}
    assert run("wallet_positions", W)["as_of"] is None  # not known: never invented


def test_year(api):
    assert run("wallet_year", W)["as_of"] == OLD


def test_markets(api):
    out = run("markets", "x")
    assert out["markets"][0]["price_as_of"] == OLD and out["smart_wallets_as_of"] == OLD
    api[0]["markets/search"] = {"markets": [], "total": 0, "whales_as_of": OLD}
    out = run("markets", "nothing like this")
    assert out["markets"] == [] and out["smart_wallets_as_of"] == OLD and out["searched_at"].endswith("Z")


def test_consensus(api):
    out = run("market_consensus", "1")
    assert out["data_as_of"] == {"price": OLD, "volume": OLD, "positions": OLD, "last_24h": NEW}
    text = server.methodology_resource()          # 0.5.67: the note is one line, each time is explained in the resource
    assert all(k in text[text.index("- data_as_of:"):] for k in out["data_as_of"]) and "own time (UTC)" in out["notes"]["data_as_of"]


def test_frontline(api):
    assert run("isw_frontline")["as_of"] == OLD  # the oldest of the cities listed
    out = run("isw_frontline", "A")
    assert out["as_of"] == OLD and out["markets"][0]["market"]["price_as_of"] == OLD


def test_weather(api):
    out = run("weather_markets")
    row = out["cities"][0]
    assert out["as_of"] == "2026-01-02T03:04:05Z" and row["observed_at"] == OLD and row["price_as_of"] == OLD
    assert run("weather_markets", "nyc")["markets"][0]["prices_as_of"] == OLD  # the oldest price of the ranges listed


@pytest.mark.parametrize("value,want", [(None, None), ("", None), ("soon", None), (0, None), (1767323045, OLD), ("1767323045.9", OLD), ("2026-01-02 03:04:05.99+00:00", OLD), ("2026-01-02T05:04:05+02:00", OLD), ("2026-01-02T03:04:05", OLD)])
def test_one_format(value, want):
    assert server._utc(value) == want


def test_the_hosted_server_says_nobody_showed_a_key(api, monkeypatch):
    monkeypatch.setattr(server, "_ANON_BASE_URL", "http://127.0.0.1:1")
    run("leaderboard")
    assert api[1][-1].headers["x-usage-surface"] == "mcp_anon" and "authorization" not in api[1][-1].headers
    server._clients.clear()
    monkeypatch.setattr(server, "_request_api_key", lambda: "sk_orca_test")
    run("leaderboard")
    assert "x-usage-surface" not in api[1][-1].headers

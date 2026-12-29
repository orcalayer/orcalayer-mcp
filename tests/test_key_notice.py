"""What a tool that needs a key says without one (0.5.62): a text for the person, never an error, and never a tool left out.

No network: the check for a key comes before any call to the API; a client that fails on use proves it."""
import asyncio
import re

import pytest

from orcalayer_mcp import mcp, server

FREE = {"leaderboard", "wallet_overview", "wallet_positions", "wallet_year", "markets", "market_consensus", "isw_frontline", "weather_markets"}
TOOLS = {t.name: t for t in asyncio.run(mcp.list_tools())}
KEYED = sorted(set(TOOLS) - FREE)
# a pass has no account: its trade journal would be an empty one; api_usage works with any key
NO_PASS = {"track_trade", "my_trades", "trade_stats", "api_usage"}
VALUES = {"string": "x", "integer": 1, "number": 1.0, "boolean": False}


def call_without_key(name):
    """Calls the tool with its required arguments only, filled by type."""
    tool = TOOLS[name]
    schema = getattr(tool, "parameters", None) or getattr(tool, "inputSchema", None) or {}
    args = {}
    for field in schema.get("required", []):
        kind = schema["properties"][field]
        kind = next((k for k in kind.get("anyOf", [kind]) if k.get("type") != "null"), kind)
        args[field] = ["0x" + "1" * 40] if kind.get("type") == "array" else VALUES[kind.get("type", "string")]
    fn = getattr(server, name)
    return getattr(fn, "fn", fn)(**args)


@pytest.fixture(autouse=True)
def no_key_no_network(monkeypatch):
    def no_calls(*a, **k):
        raise AssertionError("a call to the API without a key")

    monkeypatch.setattr(server, "_request_api_key", lambda: None)
    monkeypatch.setattr(server, "_client_for", no_calls)


def test_every_tool_is_either_free_or_has_a_notice():
    assert FREE <= set(TOOLS)
    assert set(KEYED) == set(server._PREMIUM_TOOLS) == set(server._KEY_NOTES)


@pytest.mark.parametrize("name", KEYED)
def test_notice(name):
    text = call_without_key(name)
    assert isinstance(text, str) and text.startswith(f"{name} needs an OrcaLayer API key")
    assert len(text) <= 700, len(text)
    gives, free = server._KEY_NOTES[name]
    assert gives in text and gives.endswith(".")
    if free is None:
        assert "No free tool covers this." in text
    else:
        named = {t for t in TOOLS if re.search(rf"\b{t}\b", free)}
        assert named and named <= FREE, f"{name}: the free way must name free tools only, got {named}"
        assert f"Free now: {free}." in text
    if name != "api_usage":  # 0.5.65: how to try it stands before the price, the price next to the link
        assert 0 < text.index("Free for 3 days, no card: https://orcalayer.com/developers#trial") < text.index(f"Premium, {server.PREMIUM_PRICE}: https://orcalayer.com/pricing?")
    page = "settings/developer" if name == "api_usage" else "pricing"
    assert f"https://orcalayer.com/{page}?" in text and f"utm_campaign={name}" in text
    assert "ORCALAYER_API_KEY" in text and "Authorization: Bearer <key>" in text
    for link in re.findall(r"https://orcalayer\.com/(?:pricing|settings|docs)\S*", text):
        assert link[-1].isalnum(), f"a link must not end with punctuation: {link}"


def test_plan_and_pass_are_named_only_where_true():
    assert "Premium" not in call_without_key("api_usage")
    for name in KEYED:
        text = call_without_key(name)
        assert ("x402 pass" in text) == (name not in NO_PASS), name
        assert ("(Premium)" in text) == (name != "api_usage")


@pytest.mark.parametrize("name", KEYED)
def test_no_selling(name):
    text = call_without_key(name).lower()
    for word in ("upgrade", "buy ", "purchase", "subscribe", "guarantee", "best ", "profitable", "recommend", "should"):
        assert word not in text, f"{name}: {word!r}"

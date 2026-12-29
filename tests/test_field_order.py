"""Some clients cut a long answer at its end (r/mcp, 29.12.2026), so what changes the reading of the numbers must stand before them:
the warnings of market_consensus before its counts, the time of the data and the notes of a list before the list.

No network: the API client is replaced with small ready answers."""
import json

import pytest
from test_market_consensus import api_answer

from orcalayer_mcp import server

WALLET = "0x" + "a" * 40
ROWS = {
    "site-stats": {"smart_whales": 7, "farmers": {"ranked": 70}, "as_of": "2026-01-02T03:04:05Z"},
    "market/1": api_answer(0.55, (40, 120), (900_000.0, 150_000.0)),
    "isw/cities": {"cities": [{"city": "Town", "worst_threat": "LOW", "last_check": "2026-01-02T03:04:05Z"}] * 3},
    "isw/city/Town": {"city": "Town", "last_check": "2026-01-02T03:04:05Z", "subscriptions": [{"label": "a", "market": {"id": "1"}}], "events": [{"severity": "LOW"}]},
    "weather/cities": {"cities": [{"slug": "town", "name": "Town", "lead_bucket": "10C", "lead_yes": 0.4}], "totals": {"n_cities": 1}},
    "weather/city/town": {"city": {"slug": "town"}, "events": [{"title": "t", "buckets": [{"bucket": "10C", "yes": 0.4, "market_id": "1"}]}]},
    "weather/city/town/smart": {"traders": [{"name": "n", "wallet": WALLET, "size_usd": 5}]},
}


class Client:
    def _get(self, path, params=None, **kwargs):
        if path not in ROWS:
            raise RuntimeError(path)          # rankings and pnl-history are optional in wallet_overview
        return ROWS[path]

    def leaderboard(self, **kwargs):
        return {"whales": [{"wallet": WALLET, "total_pnl": 1.0}] * 3, "total": 3, "as_of": "2026-01-02T03:04:05Z"}

    def wallet_positions(self, ref, limit):
        return {"as_of": None, "count": 4, "positions": [{"question": "q", "current_value": 1.0}] * 4}

    def wallet_overview(self, ref, **kwargs):
        return {"profile": {"proxy_wallet": WALLET}, "stats": {"v5_low_confidence": True, "profit_factor": 1.5}, "degraded": True}

    def whale_alerts(self, *args, **kwargs):
        return {"alerts": [{"a": 1}], "params": {"n": 1}}

    def markets(self, q, **kwargs):
        return {"markets": [{"id": str(i), "question": "q", "whales_yes": 1, "whales_no": 2} for i in range(3)], "total": 3}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(server, "_request_api_key", lambda: None)
    monkeypatch.setattr(server, "_client_for", lambda *a, **k: Client())
    monkeypatch.setattr(server, "_client", lambda: Client())
    server._counts.update(next=0.0, now=None)


def ask(name, **arguments):
    tool = getattr(server, name)
    return getattr(tool, "fn", tool)(**arguments)


def test_the_warning_of_the_consensus_stands_before_the_counts():
    keys = list(ask("market_consensus", market="1"))
    first = min(keys.index("head_count"), keys.index("capital_weighted"))
    assert keys[0] == "market" and keys[-1] == "notes"
    assert all(keys.index(name) < first for name in ("reads_disagree", "reads_gap_pp", "caveats"))
    assert keys.index("capital_weighted") == keys.index("head_count") + 1


@pytest.mark.parametrize("tool, arguments, lists, before", [
    ("leaderboard", {}, ["wallets"], ["as_of", "filter", "total"]),
    ("wallet_positions", {"address": WALLET}, ["positions"], ["as_of", "more_not_shown", "notes"]),
    ("markets", {}, ["markets"], ["total", "smart_wallets_as_of", "searched_at", "notes"]),
    ("isw_frontline", {}, ["cities"], ["as_of", "by_worst_threat", "notes"]),
    ("isw_frontline", {"city": "Town"}, ["markets", "events"], ["as_of", "stale", "notes"]),
    ("weather_markets", {}, ["cities"], ["as_of", "shown", "notes"]),
    ("weather_markets", {"city": "town"}, ["markets", "largest_positions"], ["observed_today", "notes"]),
], ids=lambda value: value if isinstance(value, str) else None)
def test_a_list_comes_after_what_explains_it(tool, arguments, lists, before):
    out = ask(tool, **arguments)
    keys = list(out)
    assert all(out[name] for name in lists), "the ready answer has no rows, so the test checks nothing"
    first = min(keys.index(name) for name in lists)
    assert [name for name in before if keys.index(name) > first] == []


def test_the_markets_of_an_event_come_after_the_note_that_there_is_no_consensus_here():
    keys = list(server._event_markets("some-event", [{"id": "1", "question": "q", "volume": 5}]))
    assert keys.index("notes") < keys.index("markets")


def test_the_long_definitions_of_the_leaderboard_stay_behind_the_wallets():
    out = ask("leaderboard")
    assert list(out)[-1] == "notes" and len(json.dumps(out["notes"])) > 3000


def test_the_overview_says_early_what_is_wrong_with_this_wallet():
    out = ask("wallet_overview", address=WALLET)
    keys = list(out)
    assert out["degraded"] is True and keys.index("degraded") < keys.index("performance")
    assert "For THIS wallet" in out["notes"][next(iter(out["notes"]))]


# ── premium tools (0.5.70) ───────────────────────────────────────────────────
ROW = [{"a": 1}]
PREMIUM = [      # tool, arguments, what the API answers, the long parts, what must stand before them
    ("whale_alerts", {}, {}, ["alerts"], ["count", "params", "notes"]),
    ("pnl_leaderboard", {}, {"rows": ROW, "order": "best"}, ["rows"], ["window", "order", "notes"]),
    ("resolution_events", {}, {"events": ROW}, ["events"], ["count", "has_more", "notes"]),
    ("price_levels", {}, {"levels": [{"market_id": "1"}]}, ["levels"], ["count", "truncated", "notes"]),
    ("level_hits", {}, {"hits": ROW}, ["hits"], ["count", "has_more", "notes"]),
    ("my_trades", {}, {"trades": ROW}, ["trades"], ["count", "notes"]),
    ("trade_stats", {}, {"overall": 1, "by_asset": ROW, "by_side": ROW, "by_window": ROW, "note": "n"}, ["by_asset", "by_side", "by_window"], ["overall", "note"]),
    ("updown_rounds", {}, {}, ["series"], ["days", "count", "notes"]),
    ("updown_rounds", {"series": "btc-5m"}, {"rounds": [{"slug": "s"}]}, ["rounds"], ["count", "has_more", "notes"]),
    ("updown_round", {"round": "btc-updown-5m-1797332100"}, {"state": "live", "odds": [[1, 0.5], [2, 0.6]]}, ["up_price"], ["result", "notes"]),
    ("updown_participants", {}, {"series": ROW, "as_of": "t", "note": "n"}, ["series"], ["as_of", "note", "notes"]),
    ("backtest_wallets", {"addresses": [WALLET]}, {"results": [{"status": "none"}], "assumptions": ["a"]}, ["results"], ["assumptions"]),
    ("smart_history", {"addresses": [WALLET]}, {"wallets": [{"wallet": WALLET}], "big_changes": ROW}, ["wallets"], ["big_changes"]),
    ("api_usage", {}, {"days": ROW, "endpoints": ROW, "errors": ROW, "how_counted": "h"}, ["errors", "days", "endpoints"], ["how_counted", "url"]),
    ("smart_money_vs_price", {}, {"markets": [{"market_id": "1"}], "rules": {"r": 1}, "note": "n"}, ["markets"], ["rules", "note"]),
    ("market_brief", {"market": "1"}, {"market": {"id": "1"}, "smart_money": {"yes": {"top": ROW}}, "how_to_read": "h"}, ["smart_money"], ["market", "how_to_read", "notes"]),
    ("weather_today", {}, {"cities": ROW, "how_to_read": "h"}, ["cities"], ["how_to_read"]),
    ("weather_today", {"city": "town"}, {"buckets": [{"market_id": "1"}], "how_to_read": "h"}, ["buckets"], ["how_to_read"]),
    ("weather_forecast", {}, {"forecasts": [{"buckets": [{"market_id": "1"}]}], "how_to_read": "h"}, ["forecasts"], ["how_to_read"]),
    ("kalshi_weather_forecast", {}, {"forecasts": ROW, "how_to_read": "h", "official_rules": {"note": "n"}, "note": "n"}, ["forecasts"], ["how_to_read", "official_rules", "note"]),
]


@pytest.mark.parametrize("tool, arguments, answer, lists, before", PREMIUM, ids=[f"{row[0]}-{'-'.join(row[1]) or 'all'}" for row in PREMIUM])
def test_premium_lists_come_after_what_explains_them(monkeypatch, tool, arguments, answer, lists, before):
    fresh = lambda *a, **k: json.loads(json.dumps(answer))          # noqa: E731
    monkeypatch.setattr(server, "_request_api_key", lambda: "k")
    monkeypatch.setattr(server, "_premium_get", fresh)
    monkeypatch.setattr(server, "_premium_call", fresh)
    monkeypatch.setattr(server, "_ud_series_list", lambda key: [{"series": "btc-5m", "live": {"slug": "s"}}])
    monkeypatch.setattr(server, "_resolve_market", lambda market, key: ("1", None))
    out = ask(tool, **arguments)
    keys = list(out)
    assert all(out[name] for name in lists), "the ready answer has no rows, so the test checks nothing"
    first = min(keys.index(name) for name in lists)
    assert [name for name in before if keys.index(name) > first] == []


def test_moving_the_long_parts_loses_nothing():
    data = {"a": [1], "b": 2, "c": [3], "d": None}
    assert list(server._lists_last(data, "c", "a", "missing")) == ["b", "d", "c", "a"] and server._lists_last(data, "a") == data
    assert server._lists_last([1], "a") == [1] and server._lists_last(None, "a") is None

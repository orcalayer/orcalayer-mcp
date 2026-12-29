"""What pnl_usd means where a tool returns it (0.5.63). No network: the API client is replaced with a ready answer."""
import copy

import pytest

from orcalayer_mcp import server

W = "0x" + "1" * 40
RANKING = {
    "as_of": "2026-12-27", "window": 7, "window_start_utc": "a", "window_end_utc": "b", "provisional": True, "settled_through": "2026-12-26",
    "ranked_count": 2, "order": "desc",
    "rows": [{"rank": 1, "wallet": W, "pnl_usd": -234431.38, "pnl_polymarket_usd": 491481.71, "volume_usd": 1.0, "trades": 2, "resolved_markets": 3,
              "resolved_won": 1, "pm_data_gap": None, "synced_at": "x"},
             {"rank": 2, "wallet": W, "pnl_usd": 5.0}],
}
HOLDER = {"wallet": W, "name": "A", "usd": 100.0, "avg_entry": 0.4, "pnl_usd": 9.0, "win_rate": 60.0, "labels": [], "url": "x"}
BRIEF = {"market": {"id": "1", "polymarket_url": "x"}, "summary": "s", "smart_money": {"yes": {"top": [HOLDER]}, "no": {"top": []}}}


def run(monkeypatch, name, answer, *args):
    monkeypatch.setattr(server, "_request_api_key", lambda: "k")
    monkeypatch.setattr(server, "_resolve_market", lambda m, k: ("1", None))
    monkeypatch.setattr(server, "_premium_get", lambda key, path, params=None: copy.deepcopy(answer))
    tool = getattr(server, name)
    return getattr(tool, "fn", tool)(*args)


def test_ranking_carries_both_numbers(monkeypatch):
    out = run(monkeypatch, "pnl_leaderboard", RANKING)
    assert out["rows"][0]["pnl_usd"] == -234431.38 and out["rows"][0]["pnl_polymarket_usd"] == 491481.71
    assert out["rows"][1]["pnl_polymarket_usd"] is None
    notes = out["notes"]
    assert "every settled market" in notes["pnl_usd"] and "not lifetime" in notes["pnl_usd"]
    assert "Polymarket's own daily series" in notes["pnl_polymarket_usd"]
    assert {k for k in out["rows"][0] if k.startswith("pnl")} <= set(notes)


@pytest.mark.parametrize("field", ["pnl_usd", "win_rate", "usd", "avg_entry"])
def test_brief_says_what_a_holder_field_is(monkeypatch, field):
    out = run(monkeypatch, "market_brief", BRIEF, "1")
    top = out["smart_money"]["yes"]["top"][0]
    note = out["notes"]["top_holders"]
    assert field in top and field in note
    assert "whole history" in note and "not its result on this market" in note


def test_brief_without_a_market_is_passed_on(monkeypatch):
    assert run(monkeypatch, "market_brief", {"error": "x"}, "1") == {"error": "x"}

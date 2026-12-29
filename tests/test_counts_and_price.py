"""0.5.66: how many wallets are Smart Money comes from the API, never typed; one market asked about is asked with a fresh price. No network."""
import re

import httpx
import pytest

from orcalayer_mcp import server

W = "0x" + "1" * 40
STATS = {"as_of": "2026-01-02T03:04:05Z", "smart_whales": 1234, "farmers": {"ranked": 56789}}
MARKET = {"market": {"id": "1", "price_yes": 0.4, "price_no": 0.6, "price_as_of": "2026-01-02T09:00:00Z", "volume_as_of": "2026-01-02T09:00:00Z"}, "whales": {"yes": 1, "no": 2, "yes_pct": 33.3}}


@pytest.fixture
def api(monkeypatch):
    answers, seen = {"site-stats": STATS, "market/1": MARKET, "whales/leaderboard": {"whales": [{"wallet": W}], "total": 1}}, []

    def answer(request):
        path = request.url.path.split("/api/v2/")[-1]
        seen.append(str(request.url).split("/api/v2/")[-1])
        got = answers.get(path)
        return httpx.Response(200, json=got) if got is not None else httpx.Response(503, json={"error": "down"})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(*a, **{**k, "transport": httpx.MockTransport(answer)}))
    monkeypatch.setattr(server, "_request_api_key", lambda: None)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    server._clients.clear()
    server._counts.update(next=0.0, now=None)
    yield answers, seen
    server._clients.clear()
    server._counts.update(next=0.0, now=None)


def run(name, *args, **kw):
    tool = getattr(server, name)
    return getattr(tool, "fn", tool)(*args, **kw)


def test_the_number_comes_from_the_api_and_is_asked_once(api):
    _, seen = api
    for _ in range(3):
        notes = run("leaderboard")["notes"]
    assert "(1,234 of 56,789 scored wallets on 2026-01-02)" in notes["total"]
    assert sum(x.startswith("site-stats") for x in seen) == 1
    text = run("methodology_resource")
    assert "(56,789, 2026-01-02)" in text and "1,234 wallets qualify (2026-01-02)." in text and "{" not in text.replace("{}", "")


@pytest.mark.parametrize("bad", [None, {}, {"smart_whales": 0, "farmers": {"ranked": 0}}, {"smart_whales": 99, "farmers": {"ranked": 5}}, {"smart_whales": "x", "farmers": {}}])
def test_without_the_number_the_text_is_whole(api, bad):
    answers, _ = api
    answers["site-stats"] = bad
    out = run("market_consensus", "1")
    text = str(out["notes"]) + run("leaderboard")["notes"]["total"] + run("methodology_resource")
    assert "{counts}" not in text and "{scored}" not in text and "{smart}" not in text
    assert "orcalayer://methodology resource. It is a quality filter" in text and "are scored.\n" in text and "wallets qualify" not in text


def test_a_failed_question_is_not_repeated_at_every_call(api):
    answers, seen = api
    answers["site-stats"] = None
    for _ in range(4):
        run("leaderboard")
    first = sum(x.startswith("site-stats") for x in seen)
    run("leaderboard")
    assert sum(x.startswith("site-stats") for x in seen) == first


def test_no_typed_count_is_left():
    source = open(server.__file__, encoding="utf-8").read()
    assert not re.search(r"190K|1\.66M|\b1[5-9]\dK (?:smart|wallets)", source)


def test_one_market_is_asked_with_a_fresh_price(api):
    _, seen = api
    out = run("market_consensus", "1")
    assert "market/1?fresh_price=true" in seen
    assert out["market"]["price_yes"] == 0.4 and out["data_as_of"]["price"] == "2026-01-02T09:00:00Z"


def test_copy_calculator_and_ranking(monkeypatch):
    monkeypatch.setattr(server, "_request_api_key", lambda: "k")
    monkeypatch.setattr(server, "_premium_get", lambda *a, **k: {"wallet": W, "status": "ok", "way": "bot", "counted_at": 1767323045, "result": {"pnl": 1}})
    out = run("copy_calculator", W)
    assert out["as_of"] == "2026-01-02T03:04:05Z" and "counted_at" not in out
    row = {"rank": 1, "wallet": W, "pnl_usd": 5.0, "resolved_markets": 4, "resolved_won": 3, "win_rate": 75.0}
    monkeypatch.setattr(server, "_premium_get", lambda *a, **k: {"rows": [row]})
    out = run("pnl_leaderboard")
    assert out["rows"][0]["win_rate"] == 75.0 and "not the wallet's lifetime win rate" in out["notes"]["win_rate"]

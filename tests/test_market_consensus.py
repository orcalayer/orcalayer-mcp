"""market_consensus when the wallets and the dollars point to different sides (promised in r/mcp, 28.12.2026).

No network: the API client is replaced with a ready answer. The checks look for the key parts of the texts, not for whole sentences,
and fail when the rule or a field it names is gone."""
import json

import pytest

from orcalayer_mcp import server


def api_answer(price_yes, wallets, dollars):
    """The parts of GET /api/v2/market/{id} the tool reads."""
    (w_yes, w_no), (usd_yes, usd_no) = wallets, dollars
    return {
        "market": {"id": "1", "question": "Will it happen?", "slug": "will-it-happen", "price_yes": price_yes, "price_no": round(1 - price_yes, 3)},
        "whales": {"yes": w_yes, "no": w_no, "total": w_yes + w_no, "wallets": w_yes + w_no, "both_sides": 0,
                   "yes_pct": round(100 * w_yes / (w_yes + w_no), 1) if w_yes + w_no else None},
        "yes_team_total_invested": usd_yes, "no_team_total_invested": usd_no,
        "yes_team_size_total_invested": usd_yes * 3, "no_team_size_total_invested": usd_no * 3,
    }


# A: a cheap longshot, many small wallets on YES, the money on NO.  B: the other way round, at a middle price.
CASES = {
    "wallets_yes_dollars_no_longshot": dict(price_yes=0.06, wallets=(300, 80), dollars=(20_000.0, 410_000.0)),
    "wallets_no_dollars_yes": dict(price_yes=0.55, wallets=(40, 120), dollars=(900_000.0, 150_000.0)),
}


@pytest.fixture(params=CASES, ids=str)
def case(request, monkeypatch):
    spec = CASES[request.param]

    class Client:
        def _get(self, path, params=None):
            if path == "site-stats":
                return {"smart_whales": 7, "farmers": {"ranked": 70}, "as_of": "2026-01-02T03:04:05Z"}
            assert (path, params) == ("market/1", {"fresh_price": "true"})
            return api_answer(**spec)

    monkeypatch.setattr(server, "_request_api_key", lambda: None)
    monkeypatch.setattr(server, "_client_for", lambda *a, **k: Client())
    server._counts.update(next=0.0, now=None)
    tool = getattr(server.market_consensus, "fn", server.market_consensus)
    return request.param, spec, tool("1")


def test_wallets_and_dollars_point_to_different_sides(case):
    name, spec, out = case
    head, money = out["head_count"], out["capital_weighted"]
    wallets_on_yes = head["smart_wallets_yes"] > head["smart_wallets_no"]
    dollars_on_yes = money["smart_yes_invested_usd"] > money["smart_no_invested_usd"]
    assert wallets_on_yes != dollars_on_yes
    assert wallets_on_yes == name.startswith("wallets_yes")
    assert (head["yes_pct"] > 50) == wallets_on_yes and (money["smart_yes_pct"] > 50) == dollars_on_yes
    assert out["market"]["price_yes"] == spec["price_yes"]
    if "longshot" in name:
        assert out["market"]["price_yes"] < 0.15


def test_new_names_equal_the_old_ones(case):
    _, spec, out = case
    head = out["head_count"]
    assert (head["smart_wallets_yes"], head["smart_wallets_no"]) == spec["wallets"]
    assert (head["yes_whales"], head["no_whales"]) == spec["wallets"]


def ask(monkeypatch, price_yes, wallets, dollars):
    class Client:
        def _get(self, path, params=None):
            return api_answer(price_yes, wallets, dollars)

    monkeypatch.setattr(server, "_request_api_key", lambda: None)
    monkeypatch.setattr(server, "_client_for", lambda *a, **k: Client())
    tool = getattr(server.market_consensus, "fn", server.market_consensus)
    return tool("1")


BASE = "Neither read is evidence that the market is mispriced."
SIDES = "Wallets and dollars point to different sides: rely on the dollars"
CHEAP = "YES is under 15c"
AMOUNTS = "Wallets and dollars lean by different amounts"


@pytest.mark.parametrize("price_yes, wallets, dollars, disagree, begins", [
    (0.55, (40, 120), (900_000.0, 150_000.0), True, SIDES),       # wallets NO, dollars YES
    (0.55, (120, 40), (150_000.0, 900_000.0), True, SIDES),       # wallets YES, dollars NO
    (0.55, (120, 40), (900_000.0, 150_000.0), False, BASE),       # the same side: no warning
    (0.55, (40, 120), (150_000.0, 900_000.0), False, BASE),
    (0.3035, (668, 332), (530_000.0, 470_000.0), True, AMOUNTS),  # market 561974 (Vance), the r/mcp post: 66.8 % of the wallets, 53.0 % of the dollars
    (0.55, (332, 668), (470_000.0, 530_000.0), True, AMOUNTS),    # the same on the NO side
    (0.55, (530, 470), (668_000.0, 332_000.0), True, AMOUNTS),    # and with the dollars clear, the wallets near even
    (0.55, (60, 60), (900_000.0, 150_000.0), True, AMOUNTS),      # wallets split in half, dollars not
    (0.55, (60, 60), (500.0, 500.0), False, BASE),                # both split in half
    (0.55, (650, 350), (550.0, 450.0), True, AMOUNTS),            # the edges: 65 % and 55 %
    (0.55, (649, 351), (550.0, 450.0), False, BASE),
    (0.55, (650, 350), (551.0, 449.0), False, BASE),
    (0.55, (560, 440), (950.0, 50.0), False, BASE),               # 39 points apart, but both lean YES beyond near even
    (0.55, (510, 490), (490.0, 510.0), True, SIDES),              # different sides, however near even
    (0.10, (668, 332), (530_000.0, 470_000.0), True, CHEAP),      # a cheap YES comes before both
    (0.55, (0, 0), (500.0, 500.0), None, BASE),                   # no wallets
    (0.55, (120, 40), (0.0, 0.0), None, BASE),                    # no dollars at all
    (0.06, (300, 80), (20_000.0, 410_000.0), True, CHEAP),        # a cheap YES has its own line, and not the general one
    (0.06, (80, 300), (20_000.0, 410_000.0), False, CHEAP),
    (0.149, (300, 80), (20_000.0, 410_000.0), True, CHEAP),       # the line follows the price in this very answer
    (0.15, (300, 80), (20_000.0, 410_000.0), True, SIDES),
    (0.94, (80, 300), (410_000.0, 20_000.0), True, SIDES),        # a cheap NO: no line of its own (more wallets on NO only in 11 % of such markets)
    (0.94, (300, 80), (410_000.0, 20_000.0), False, BASE),
])
def test_the_warning_comes_only_when_it_is_needed(monkeypatch, price_yes, wallets, dollars, disagree, begins):
    out = ask(monkeypatch, price_yes, wallets, dollars)
    assert out["reads_disagree"] is disagree
    text = out["caveats"]
    assert isinstance(text, str) and text.startswith(begins) and text.endswith(BASE)
    assert all((t in text) == (begins == t) for t in (SIDES, CHEAP, AMOUNTS))
    head, cap = out["head_count"]["yes_pct"], out["capital_weighted"]["smart_yes_pct"]
    assert out["reads_gap_pp"] == (None if disagree is None else round(head - cap, 1))


def test_the_gap_of_the_market_in_the_post(monkeypatch):
    out = ask(monkeypatch, 0.3035, (668, 332), (530_000.0, 470_000.0))
    assert out["head_count"]["yes_pct"] == 66.8 and out["capital_weighted"]["smart_yes_pct"] == 53.0 and out["reads_gap_pp"] == 13.8 and out["reads_disagree"] is True


def test_nobody_holds_it(monkeypatch):
    class Client:
        def _get(self, path, params=None):
            return {"market": {"id": "1", "price_yes": None, "price_no": None}, "whales": {}}

    monkeypatch.setattr(server, "_request_api_key", lambda: None)
    monkeypatch.setattr(server, "_client_for", lambda *a, **k: Client())
    out = getattr(server.market_consensus, "fn", server.market_consensus)("1")
    assert out["reads_disagree"] is None and out["reads_gap_pp"] is None and out["caveats"] == BASE


def test_the_texts_name_fields_that_are_in_the_answer(case):
    _, _, out = case
    assert "capital_weighted" in server._CONSENSUS_DISAGREE and "smart_yes_pct" in server._CONSENSUS_CHEAP_YES
    assert out["capital_weighted"]["smart_yes_pct"] is not None
    for key in out["notes"]:
        assert key == "more" or key in out, f"notes explains {key}, which is not in the answer"
    assert "took_side" in out["head_count"] and "all_whales_yes_pct" in out["capital_weighted"]
    assert "not a forecast" in out["notes"]["in_form_wallets"] and "not a view" in out["notes"]["market_makers"]


def test_the_answer_stays_short_and_the_resource_has_the_rest(case):
    _, _, out = case
    size = lambda x: len(json.dumps(x, ensure_ascii=False, separators=(",", ":")).encode())  # noqa: E731
    assert size(out["caveats"]) < 250 and size(out["notes"]) < 850
    text = server.methodology_resource()
    for word in ("reads_disagree", "reads_gap_pp", "near even", "took_side", "divergence_pp", "in_form_wallets", "market_makers", "data_as_of", "all_whales_yes_invested_usd", "under 15c"):
        assert word in text, f"the methodology resource does not explain {word}"
    assert "orcalayer://methodology" in out["notes"]["more"]

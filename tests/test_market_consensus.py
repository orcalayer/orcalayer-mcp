"""market_consensus when the wallets and the dollars point to different sides (promised in r/mcp, 28.12.2026).

No network: the API client is replaced with a ready answer. The checks look for the key parts of the texts, not for whole sentences,
and fail when the rule or a field it names is gone."""
import pytest

from orcalayer_mcp import server


def api_answer(price_yes, wallets, dollars):
    """The parts of GET /api/v2/market/{id} the tool reads."""
    (w_yes, w_no), (usd_yes, usd_no) = wallets, dollars
    return {
        "market": {"id": "1", "question": "Will it happen?", "slug": "will-it-happen", "price_yes": price_yes, "price_no": round(1 - price_yes, 3)},
        "whales": {"yes": w_yes, "no": w_no, "total": w_yes + w_no, "wallets": w_yes + w_no, "both_sides": 0,
                   "yes_pct": round(100 * w_yes / (w_yes + w_no), 1)},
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


def test_the_rule_names_fields_that_are_in_the_answer(case):
    _, _, out = case
    for block, fields in {"head_count": ("smart_wallets_yes", "smart_wallets_no"),
                          "capital_weighted": ("smart_yes_invested_usd", "smart_no_invested_usd", "smart_yes_pct")}.items():
        for field in fields:
            assert field in out["caveats"], f"the rule does not name {field}"
            assert out[block][field] is not None, f"{block}.{field} is not in the answer"


def test_the_rule_says_what_to_do(case):
    _, _, out = case
    rule = out["caveats"]
    assert isinstance(rule, str) and rule.startswith("head_count.smart_wallets_yes")
    assert "When they disagree, rely on the dollars" in rule
    longshot = rule[rule.index("under about 15c"):]
    assert "more wallets on YES is normal" in longshot and "not a signal" in longshot
    assert "mispriced" in rule and "Neither" in rule


def test_the_texts_are_fixed_and_notes_explain_real_fields(case):
    _, _, out = case
    assert out["caveats"] == server._CONSENSUS_RULE and "{counts}" not in str(out["notes"]) and "(7 of 70 scored wallets on 2026-01-02)" in out["notes"]["head_count"]
    fields = set(out) | set(out["head_count"]) | set(out["capital_weighted"])
    for key, text in out["notes"].items():
        assert key in fields, f"notes explains {key}, which is not in the answer"
        assert text.startswith(key)
    assert "not a forecast" in out["notes"]["in_form_wallets"]
    assert "not a view on the outcome" in out["notes"]["market_makers"]

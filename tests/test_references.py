"""What a caller types stays one part of the request path (0.5.64).

No network: the HTTP layer is replaced; every request that would leave is checked to be exactly the path the tool wrote."""
import asyncio
import urllib.parse

import httpx
import pytest

from orcalayer_mcp import mcp, server

ADDR = "0x" + "1" * 40
OTHER = f"whale/{ADDR}/backtest"
EVIL = [f"x/../../{OTHER}#", f"x/../../{OTHER}?", f"../{OTHER}", f"..%2F..%2F{OTHER}", f"x\\..\\..\\{OTHER}", "..", ".", "a?limit=1", "a#b", "a\nb", "a%00b", "%2e%2e",
        f"https://polymarket.com/event/x/../../{OTHER}#", f"https://polymarket.com/event/..%2F..%2F{OTHER}"]
GOOD = ["sinasinner", "john doe", "Ünïcode_name-1", "50%off", "a.b", ADDR]
TOOLS = {t.name: t for t in asyncio.run(mcp.list_tools())}
VALUES = {"integer": 1, "number": 1.0, "boolean": False}


def text_args(tool):
    schema = getattr(tool, "parameters", None) or getattr(tool, "inputSchema", None) or {}
    props, need = schema.get("properties", {}), schema.get("required", [])
    kinds = {k: next((x for x in v.get("anyOf", [v]) if x.get("type") != "null"), v) for k, v in props.items()}
    free = [k for k, v in kinds.items() if v.get("type") in ("string", "array") and "enum" not in v]
    return kinds, need, free


@pytest.fixture
def sent(monkeypatch):
    """Requests that left, with the path the tool asked for."""
    out, asked = [], []

    def answer(request):
        out.append((asked[-1], request))
        return httpx.Response(200, json={"cities": [{"slug": "nyc", "name": "NYC", "city": "Kyiv"}], "results": [], "markets": [], "positions": []})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(*a, **{**k, "transport": httpx.MockTransport(answer)}))
    get = server._SdkClient._get
    monkeypatch.setattr(server._SdkClient, "_get", lambda self, path, *a, **k: (asked.append(path), get(self, path, *a, **k))[1])
    server._clients.clear()
    yield out
    server._clients.clear()


def call(name, field, value):
    kinds, need, _ = text_args(TOOLS[name])
    args = {k: [ADDR] if kinds[k].get("type") == "array" else VALUES.get(kinds[k].get("type"), ADDR) for k in need}
    args[field] = [value] if kinds[field].get("type") == "array" else value
    fn = getattr(server, name)
    try:
        return getattr(fn, "fn", fn)(**args)
    except Exception as exc:  # a refusal is fine; a request to another address is not
        return exc


CASES = [(n, f) for n in sorted(TOOLS) for f in text_args(TOOLS[n])[2]]


@pytest.mark.parametrize("key", [None, "sk_orca_test"])
@pytest.mark.parametrize("name,field", CASES)
def test_no_reference_changes_the_address(monkeypatch, sent, name, field, key):
    if name == "track_trade":
        pytest.skip("writes a trade; its path is fixed")
    monkeypatch.setattr(server, "_request_api_key", lambda: key)
    for value in EVIL:
        call(name, field, value)
    for asked, request in sent:
        path = request.url.path
        assert path.endswith("/" + urllib.parse.unquote(asked)), (asked, path)
        assert ".." not in path.split("/") and not request.url.fragment


@pytest.mark.parametrize("name", GOOD)
def test_ordinary_names_still_work(monkeypatch, sent, name):
    monkeypatch.setattr(server, "_request_api_key", lambda: None)
    assert server._wallet_ref(name) == name
    call("wallet_positions", "address", name)
    assert sent and sent[-1][1].url.path.endswith(f"/wallet/{name}/positions")


@pytest.mark.parametrize("value", EVIL[:6])
def test_a_refused_name_says_what_is_accepted(value):
    with pytest.raises(Exception, match="username"):
        server._wallet_ref(value)

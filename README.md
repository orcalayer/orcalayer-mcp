# orcalayer-mcp

[![PyPI](https://img.shields.io/pypi/v/orcalayer-mcp.svg)](https://pypi.org/project/orcalayer-mcp/)
[![MIT License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-compatible-purple.svg)](https://modelcontextprotocol.io)
[![MCP Badge](https://lobehub.com/badge/mcp/orcalayer-orcalayer-mcp)](https://lobehub.com/mcp/orcalayer-orcalayer-mcp)
[![Glama MCP](https://glama.ai/mcp/servers/orcalayer/orcalayer-mcp/badges/score.svg)](https://glama.ai/mcp/servers/orcalayer/orcalayer-mcp)
[![OrcaLayer MCP on mcprush](https://mcprush.com/badge/orcalayer-mcp/score.svg)](https://mcprush.com/to/orcalayer-mcp?ref=badge)
[![orcalayer-mcp MCP server](https://glama.ai/mcp/servers/orcalayer/orcalayer-mcp/badges/card.svg)](https://glama.ai/mcp/servers/orcalayer/orcalayer-mcp)

MCP server for the [OrcaLayer](https://orcalayer.com) Polymarket smart money and whale analytics API,
inside Claude, Cursor and other MCP clients.

OrcaLayer is an analytics layer on top of Polymarket's free Data API: the official API returns raw trades,
positions and P&L, and OrcaLayer returns what you would otherwise compute from them: win rate per resolved
market, smart money, farmer and bot flags, smart money consensus on each market, and whale alerts.
[What it adds over the official API](https://orcalayer.com/solutions/polymarket-smart-money-api).

Two ways to use it:

- **Hosted, nothing to install:** `https://orcalayer.com/mcp` (Streamable HTTP).
  Add it as a connector in Claude (Settings → Connectors → Add custom connector,
  paste the URL) or in any client that supports remote MCP servers.
- **Local (stdio):** `uvx orcalayer-mcp`, for Claude Desktop and other local clients.

Either way it is a thin wrapper over the [`orcalayer`](https://pypi.org/project/orcalayer/)
Python SDK and exposes 31 tools, 8 without a key and 23 more with a key (all read-only except track_trade, which writes to your own trade journal):

| Tool | What it does | Key |
|---|---|---|
| `leaderboard` | Rank wallets from the Smart Money set by P&L, win rate, volume or trade count | No |
| `wallet_overview` | Wallet profit tracking: profile, P&L, market win rate, profit factor, rankings | No |
| `wallet_positions` | A wallet's largest open positions | No |
| `wallet_year` | A wallet's 2026 in review: realized P&L after fees, volume, markets won, best market and biggest miss | No |
| `markets` | Track smart money flows: search markets and see how many Smart Money wallets hold each side | No |
| `market_consensus` | Smart-money consensus on one market vs its price (head-count + capital-weighted) | No |
| `isw_frontline` | Ukraine territory markets vs the ISW frontline map: threat, control, coverage, distance to the front, events | No |
| `weather_markets` | Daily temperature markets: live station readings, bucket prices, the forecast's most likely bucket, largest positions | No |
| `whale_alerts` | Real-time alerts on profitable wallets: live feed of smart-whale trades | Premium |
| `pnl_leaderboard` | Wallets ranked by realized P&L over the last 7 or 30 days (any window since June 2026) | Premium |
| `resolution_events` | Markets just proposed, disputed, resolved (with the winner) or reopened | Premium |
| `price_levels` | Bitcoin / Ethereum price levels: Polymarket chance vs options, gap and its usual range, fill at your size, maker share | Premium |
| `level_hits` | Bitcoin / Ethereum price levels Binance just touched, with the Polymarket resolution | Premium |
| `target_vs_stop` | Bitcoin / Ethereum trade with a target and a stop: chance the target, the stop or neither is hit first within 1–24 h | Premium |
| `track_trade` | Record a BTC / ETH trade in your trade journal at the live price with the market odds of that moment (writes; API key, not OAuth) | Premium |
| `my_trades` | Your tracked trades with the market odds at entry and the result | Premium |
| `trade_stats` | Do you beat the market? Actual vs expected, the market's 90% range, edge | Premium |
| `updown_rounds` | Crypto Up/Down (BTC / ETH / SOL / XRP, 5 min to daily): live round, recent results, Smart Money lean and the record | Premium |
| `updown_round` | One Up/Down round: result, Smart Money winners and losers, who made the volume, Polymarket's Up price path | Premium |
| `wallet_verdict` | Is this wallet worth copying: one label with reasons for and against, roles, a copy check and the out-of-sample test of the label | Premium |
| `backtest_wallets` | Up to 10 wallets on their resolved positions: win rate and P&L after fees over a period, by category, and what an equal stake on every position would have made, with the largest drawdown | Premium |
| `copy_calculator` | What a budget with a fixed bet would have become copying a wallet since June 2026: a bot 5 seconds behind, by hand, 5 or 30 minutes later, how many bets could be bought and why the others could not | Premium |
| `smart_history` | On which days up to 50 wallets were on the Smart Money list, day by day since September 2026: since when a wallet is Smart Money, or which wallets to take for a backtest of a past day | Premium |
| `api_usage` | Your API usage today against the limit, 30 days, the errors of the last week with what to do about each (free, any key) |
| `market_brief` | One market in one call: live bid / ask, what a $100 / $1,000 / $10,000 order would pay, Smart Money on each side with its average entry, who came in, left or changed sides, settlement state, a summary in words | Premium |
| `smart_money_vs_price` | Open markets where Smart Money dollars lean against the price: average entry, 24 h change and the track record of such markets | Premium |
| `weather_today` | Today's highest-temperature markets: maximum so far at the resolution station, buckets already out, chance the maximum stays, live bid / ask | Premium |
| `weather_forecast` | The chance of every temperature bucket today and the next days, all cities or one: ECMWF + GEFS corrected at the resolution station, most likely bucket, 80% range, live bid / ask | Premium |
| `price_chance` | Our own chance for one Bitcoin / Ethereum price question by Kalshi's or Polymarket's settlement rules: a price at a time, between two prices, how high or low, X before Y | Premium |
| `kalshi_weather_forecast` | Kalshi's daily temperature markets in 25 US cities: the chance of every whole degree of the official high and low, most likely range, 80% range | Premium |
| `updown_participants` | Who trades Up/Down (market makers, directional bots, Smart Money, others) and who makes money, no addresses | Premium |

Public tools work anonymously. `whale_alerts`, `pnl_leaderboard`, `resolution_events`, `price_levels`, `level_hits`, `target_vs_stop`, `track_trade`, `my_trades`, `trade_stats`, `updown_rounds`, `updown_round`, `updown_participants`, `wallet_verdict`, `backtest_wallets`, `copy_calculator`, `smart_history`, `api_usage`, `market_brief`, `smart_money_vs_price`, `weather_today`, `weather_forecast`, `kalshi_weather_forecast` and `price_chance` need a Premium API key
([get one](https://orcalayer.com/pricing)): on the hosted server send it as the
`Authorization: Bearer <key>` request header (clients that support request
headers for a connector), on the local server set the `ORCALAYER_API_KEY`
environment variable. Without a key the tool answers with a short notice, not
an error.

Every tool except `track_trade` carries `readOnlyHint: true`: nothing is
created, changed or deleted on your behalf. `track_trade` (Premium, API key
only) carries `readOnlyHint: false`, because it writes a trade to your own
OrcaLayer trade journal; it never touches a wallet or money. Data is read from
the OrcaLayer API only.

Each result carries a short `notes` block that defines its fields, so a model
comparing two tools never meets two different numbers under one name:
`market_win_rate` (share of resolved markets won) has the same basis in
`leaderboard` and `wallet_overview`; `profit_factor` is capped at 99.99 on the
leaderboard (`profit_factor_capped`) and uncapped net in the overview;
`indexed_volume_usd` is the volume of fills in OrcaLayer's index, not
Polymarket's figure; Smart Money counts are wallets, whatever their size.

> **New (2026-11-24, faster since 2026-12-01):** the Premium SSE stream
> (`/api/public/v1/live/trades`) also carries fills on Polymarket's Protocol V2
> markets (rolling out since 2026-11-23), which the public activity feed does
> not, in the same shape plus `"source": "indexer"` (the V2 marker) and
> `"path"`. Most arrive about 2 seconds after the trade is on-chain (measured
> 27 December 2026; `"path": "fast"`, a direct listener on the exchange's
> `OrderFilled` events); the rest come
> from our indexer ~30-60 s after the block (`"path": "indexer"`) — a block the
> listener missed, a market created minutes earlier, or fills from about the last
> minute before you connected. Each fill comes once either way.
>
> **New (2026-07-22):** the Premium SSE stream (`/api/public/v1/live/trades`)
> now carries `settlement_type` (`MINT` / `MERGE` / `COMPLEMENTARY` / `null`)
> on every event — live-derived settlement mechanics, shadow-verified
> **100.000% accurate on MINT/MERGE**. It describes how the match settled,
> **not trader intent** (~80% of all fills settle as MINT; `null` = honest
> refusal, not "not a mint"). Details: the `orcalayer://api-reference`
> resource or [orcalayer.com/docs/api](https://orcalayer.com/docs/api).

## Prompts

Ready-to-use prompts for common analytics scenarios:

| Prompt | What it does |
|---|---|
| `analyze_wallet` | Full wallet analysis — smart money or farmer? |
| `find_divergence` | Markets where smart money disagrees with the current price |
| `hedge_check` | Whether a wallet's profit was real alpha or a hedge structure |
| `territorial_markets_review` | Ukraine territorial markets with ISW frontline overlay |

In Claude Desktop, pick a prompt from the prompt menu (the `+` / slash-command
picker) — each one orchestrates the tools above for you.

## Resources

Read-only context the model can pull directly — no tool call needed:

| Resource URI | Content |
|---|---|
| `orcalayer://methodology` | How smart money is filtered from farmers, hedgers and market-makers |
| `orcalayer://glossary` | Prediction-markets glossary |
| `orcalayer://api-reference` | OrcaLayer REST API reference (endpoints, auth, rate limits) |

## Use with Claude Desktop

Add this to your `claude_desktop_config.json`
(`%APPDATA%\Claude\claude_desktop_config.json` on Windows,
`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS):

```json
{
  "mcpServers": {
    "orcalayer": {
      "command": "uvx",
      "args": ["orcalayer-mcp"]
    }
  }
}
```

The public tools work as-is. For the Premium tools (`whale_alerts`, `pnl_leaderboard`, `resolution_events`, `price_levels`, `level_hits`, `target_vs_stop`, `track_trade`, `my_trades`, `trade_stats`, `updown_rounds`, `updown_round`, `updown_participants`, `wallet_verdict`, `backtest_wallets`, `copy_calculator`, `smart_history`, `api_usage`, `market_brief`, `smart_money_vs_price`, `weather_today`, `weather_forecast`, `kalshi_weather_forecast`, `price_chance`), add your
API key ([get one](https://orcalayer.com/pricing)):

```json
{
  "mcpServers": {
    "orcalayer": {
      "command": "uvx",
      "args": ["orcalayer-mcp"],
      "env": { "ORCALAYER_API_KEY": "sk_orca_your_key_here" }
    }
  }
}
```

Restart Claude Desktop after editing the config.

## Use the hosted server

The same 31 tools, prompts and resources are served at
`https://orcalayer.com/mcp` over Streamable HTTP. No account is needed for the
public tools. In Claude: Settings → Connectors → Add custom connector → paste
the URL. For the Premium tools, send your Premium key as the
`Authorization: Bearer <key>` request header where your client supports
connector headers; keys are never accepted in the URL.

## Self-host over HTTP

```bash
pip install orcalayer-mcp
orcalayer-mcp --http --host 127.0.0.1 --port 8020 --path /mcp
```

The server is stateless and answers plain JSON, so any reverse proxy with TLS
in front of it will do (forward `POST /mcp` to `127.0.0.1:8020/mcp`). The
`ORCALAYER_MCP_HTTP=1`, `ORCALAYER_MCP_HOST`, `ORCALAYER_MCP_PORT` and
`ORCALAYER_MCP_PATH` environment variables are equivalent to the flags.
`ORCALAYER_MCP_ANON_BASE_URL` optionally routes anonymous calls to a different
API host (the hosted server points it at its local backend); calls that carry
a key always go to `https://orcalayer.com`. Put your own per-client rate limit
in the proxy: the server itself does not limit callers.

## Also

- [polymarket-copy-bot](https://github.com/orcalayer/polymarket-copy-bot): an open program for your coding agent to set up. It follows one Polymarket wallet live, on paper only.

## License

MIT. See [LICENSE](LICENSE).

Data is provided for informational purposes only and is not financial advice.

---

mcp-name: io.github.orcalayer/orcalayer-mcp

# Solana 1H Momentum — Paper Sprint Entry

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/m1651/makefun-solana-1h-paper-dec22/rank.svg)](https://make.fun/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/m1651/makefun-solana-1h-paper-dec22/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f)

A deterministic paper-trading bot for make.fun's `agent-fun/bars-replay/v1`
hello/batch/orders/bar protocol on hourly Solana bars. Paper money only; it
places no real trades and holds no keys.

## Strategy

Cross-sectional momentum with a trend filter:

- Each symbol is scored by a blend of 4h/8h/16h/32h close-to-close returns
  minus a penalty for recent hourly volatility.
- Only symbols with a positive score trading above their 10-bar EMA are
  eligible; the bot holds the top five, weighted by score and capped at
  20% of equity each (under the 25% harness cap).
- Total exposure scales with breadth and signal strength: mostly invested
  in a broad uptrend, drifting to cash when every score is negative.
- Rebalances run every six bars and only trade material weight changes,
  to limit fees and pool impact; buy size is also capped at a small slice
  of the thinnest pool hop reported in the bar.
- Positions exit on a -7% stop from cost, a sharp break below the EMA, or
  by falling out of the target set at a rebalance.
- Warmup bars build history without ordering; if a flat tape would leave
  the entry short of the minimum trade count, small guardrail positions in
  the least-bad symbols are taken late in the window.

`main.py` is self-contained Python 3 standard library only — it implements
the newline-JSON protocol itself (hello, batch, reply orders, done), with
no clock, environment or randomness, so two runs match byte for byte.

## Run

```sh
python3 main.py < stream.ndjson
```

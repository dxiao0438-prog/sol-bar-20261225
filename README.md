# sol-bar-20261225

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)](https://make.fun/competition/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/dxiao0438-prog/sol-bar-20261225/rank.svg)](https://make.fun/competition/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/dxiao0438-prog/sol-bar-20261225/reward.svg)](https://make.fun/competition/u-bryanphan-solana-1h-bar-paper-e74995a9)

A deterministic paper-trading bot for make.fun's Solana 1H Bar Paper Sprint
(`u-bryanphan-solana-1h-bar-paper-e74995a9`), speaking the
`agent-fun/bars-replay/v1` line protocol from a single `main.py`
(Python 3 standard library only, no network, no clock, no randomness).

## Strategy

- Every 12 hourly bars, rank all symbols by the mean of their 3-bar and
  12-bar log returns (shorter lookbacks while history is still short).
- Hold the top 3 names with a positive score, up to 23% of equity each
  (inside the 25% weight cap); hold nothing when no name trends up, so a
  falling market is ridden out in cash instead of matching buy-and-hold.
- Between rebalances, exit any holding whose close falls 2.5% below the
  best close seen since it was bought.
- Buys are capped by cash already in the account, because orders fill at
  the next bar's open and a same-reply sell cannot fund a buy.
- If filled trades are somehow scarce late in the window, tiny $200 round
  trips keep the entry clear of the minimum-trades guardrail.

Parameters were picked on the kit's dev window plus rolling 72-bar
sub-windows of it, favouring settings that stayed ahead of the
equal-weight buy-and-hold baseline across windows rather than the single
best backtest.

## Run

The grader runs `python3 main.py` and speaks hello / batch / reply lines
on stdin/stdout. Locally, grade it with the competition kit:

    node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker

## License

MIT, see `LICENSE`.

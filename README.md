# Clean Hourly Solana Paper Bot Benchmark (Dec 22)

[![make.fun · u-luna-dev-clean-hourly-solana-7ff27998](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/cryptocollectorid/u-luna-dev-clean-hourly-solana-7ff27998/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/cryptocollectorid/u-luna-dev-clean-hourly-solana-7ff27998/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)

Deterministic hourly paper-trading bot for the `solana-bars-1h` universe
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF vs USDC), built for the
make.fun `bars-replay/v1` harness. Paper money only, long only, no
leverage, no network, no randomness: the same bars always produce the
same orders.

## Strategy

Breadth-scaled, volatility-normalised trend rotation, rebalanced every
6 hours starting after 12 bars of history:

- **Score** per asset: `0.6 * t-stat(18h log return) + 0.4 * t-stat(6h
  log return)`, where the t-stat divides by hourly volatility, so noisy
  memecoins do not dominate the ranking just by moving more.
- **Selection**: hold the top 4 assets with a positive score; a held
  asset is kept while its score stays above -0.5 (hysteresis against
  sell/buy churn at ~30bp + pool impact per round trip).
- **Exposure**: total invested fraction equals market breadth (share of
  the universe with a positive 18h return), split inverse-volatility
  and capped at 25% per asset. Broad downtrend -> mostly cash; broad
  uptrend -> fully invested.
- **No-trade band**: kept positions are resized only when the target is
  more than 7% of equity away; entries and full exits always trade.
- Sells and buys are split across consecutive bars because sell proceeds
  do not fund same-reply buys in this harness.
- A minimum-trades fallback buys a small top-4 basket at bar 54 if fewer
  than 8 fills have happened, so the guardrail is met even in a
  persistent downtrend.

Parameters were chosen on rolling 72h windows (the final window length)
over both the dev dataset and a sign-flipped mirror of it, so the bot is
not fitted to the dev window's downtrend alone. On the dev window
buy-and-hold loses about 8.7%; this bot's local grade is reported in the
entry notes.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — the kit's `bars-replay/v1` Python shim,
  copied as the kit instructs.

Run locally with the kit CLI:

```
node cli/makefun.mjs grade-local --kit <kit-dir> --bot <this-repo>
```

## License

MIT — see `LICENSE`.

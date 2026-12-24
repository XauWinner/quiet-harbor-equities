# quiet-harbor-equities

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/XauWinner/quiet-harbor-equities/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/XauWinner/quiet-harbor-equities/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Quiet Harbor Equities: a consistency-first US equities bot for the predicted.gg stocks week, ranked by MPPM(gamma=10) over five NYSE sessions. It holds a diversified long-only basket of 12 liquid names at volatility-targeted gross exposure (40% hard cap, 6% per name), trades only the calm mid-session window with limit orders on a light intraday-trend plus VWAP mean-reversion signal, flattens before every close, and halts for the day at -0.35% or banks the day at +0.50%. Gamma 10 punishes variance, so the bot is built to never have a bad day rather than to win a lottery.

## Run it

```sh
python3 selftest.py   # offline guards, session clock, fee-aware simulation
# live (own machine, keys via environment only, never committed):
CT_API_KEY=... RACE_COMMIT8=<submitted-commit8> python3 bot.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=quick-sparrow-57-4571&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>

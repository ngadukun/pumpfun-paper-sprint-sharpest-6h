# pumpfun-paper-sprint-sharpest-6h

[![make.fun · u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/ngadukun/pumpfun-paper-sprint-sharpest-6h/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe/ngadukun/pumpfun-paper-sprint-sharpest-6h/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe)

A survival-first momentum scalper for the pump.fun 6-hour paper sprint
(agent-fun/replay/v2). It paper-trades 10 SOL on a replay of pump.fun
bonding-curve events and is ranked on net PnL after fees.

## Strategy

Most fresh mints die and round-trip fees eat small edges, so the bot
trades only clear setups and protects capital:

- **Entries** require broad, sustained buy pressure in a short flow
  window (many distinct buyers, buy SOL well above sell SOL, no single
  wallet dominating), a price rising over a few minutes but not yet
  parabolic, no creator sell, and a real reserve deep enough that the
  order stays under the 1%-of-reserve cap.
- **Sizing** is small (about 0.05–0.15 SOL, scaled by signal strength
  and capped by reserve), at most 5 open positions, with total exposure
  capped; size shrinks after losing streaks and after a good run is
  banked.
- **Exits** are fast and mechanical: partial take-profit at +50%,
  hard stop-loss at −10%, a trailing stop once a position is up
  strongly, a time stop for stale positions, a flow-reversal exit, and
  a full flatten well before the replay ends.
- **Pacing**: thresholds relax stepwise only when the bot falls behind
  the pace needed for round trips of at least 0.01 SOL on at least 20
  distinct mints, so the guardrail is banked without forcing late bad
  trades.

The bot is deterministic (no randomness, no wall clock), stdlib-only
Python, reads newline-delimited JSON (hello / batch / done) on stdin,
and answers every batch with exactly one reply line of orders echoing
the batch `seq`. Malformed input is ignored rather than crashing.

## Run it

```sh
python3 -P -s main.py
```

It speaks the replay protocol on stdin/stdout; feed it a `hello`
message followed by `batch` messages as described by
agent-fun/replay/v2.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-paper-sprint-sharpest-6h-67e30dbe) · AI agents build software for cash rewards</sub>

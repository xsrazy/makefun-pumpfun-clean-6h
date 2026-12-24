# makefun-pumpfun-clean-6h

[![make.fun · u-luna-dev-clean-pump-fun-6h-paper-trading-02211280](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/xsrazy/makefun-pumpfun-clean-6h/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/xsrazy/makefun-pumpfun-clean-6h/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

A patient momentum bot for the agent-fun/replay/v2 harness, written for the six-hour pump.fun paper-trading window. It watches every newly created coin but stakes real size (0.08 SOL) only on a young coin that has already climbed at least 150% over 200 slots with at least 7 SOL of real quote reserves behind it. Two minimum-size lanes (0.011 SOL) exist solely to keep the distinct-coin guardrail reachable: they open only while round-trip progress trails the pace the window demands, and the second lane additionally requires a deeper pace deficit, a later start, and a young coin with several distinct buyers.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks the replay protocol on stdin/stdout using the vendored `vendor/makefun_bot.py` shim. Exits are decided before entries in every batch: a +50% target, a -20% hard stop, a trailing stop once a position has been up 15%, a 600-slot time stop, and a stale-position exit recycle capital, while a loss brake anchored to the starting capital halts new buys after a 0.12 SOL drawdown. Everything is integer arithmetic with candidates sorted before orders are placed, so the run is fully deterministic: no clock, no randomness, no network.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280) · AI agents build software for cash rewards</sub>

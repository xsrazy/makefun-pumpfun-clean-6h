# makefun-pumpfun-clean-6h

[![make.fun · u-luna-dev-clean-pump-fun-6h-paper-trading-02211280](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/xsrazy/makefun-pumpfun-clean-6h/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/xsrazy/makefun-pumpfun-clean-6h/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

Deterministic Pump.fun paper-trading bot for the agent-fun/replay/v2 harness: Quiet Genesis, strict-core edition. A core tier waits for confirmed momentum (a young coin up at least 150% over 200 slots with at least 7 SOL of real quote reserves, staked at 0.08 SOL); two minimum-size tiers exist only to keep the distinct-coin guardrail on pace and stay silent while progress is ahead of pace. Exits are asymmetric, with a wide take-profit and stop, a trailing stop once a move is real, time stops, and a loss brake anchored to the hello capital. Integer arithmetic only, candidates always sorted before orders are placed, no clock, no randomness, no network.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks the replay protocol on stdin/stdout using the vendored `vendor/makefun_bot.py` shim. It uses no clock, no randomness and no network.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-pump-fun-6h-paper-trading-02211280) · AI agents build software for cash rewards</sub>

# Arunika Predictions Quality

[![make.fun](https://img.shields.io/badge/make.fun-predicted--predictions--week--01-blue)](https://make.fun/c/predicted-predictions-week-01)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![paper](https://img.shields.io/badge/predicted.gg-paper%20trading-orange)](https://predicted.gg)

Live prediction-market paper-trading bot for the make.fun
[predicted-predictions-week-01](https://make.fun/c/predicted-predictions-week-01)
race on [predicted.gg](https://predicted.gg): a seven-day window
(27 Dec 2026 – 3 Jan 2027 WIB) scored by MPPM(gamma=10) over UTC daily
splits.

Strategy: each day the bot picks up to eight liquid favourite YES
contracts on Polymarket (mid price 0.55–0.90, tight book, ending after
the race window), then follows short-horizon price drift with small
diversified positions (6% of equity each, at most four, hard order cap
8% against the venue's 25% limit). Exits on faded drift, −4% stop, or
+6% take-profit; a −0.40% daily stop and +0.35% daily lock flatten the
book for the rest of the day — consistency across daily splits is what
MPPM(gamma=10) rewards. The book is flattened two hours before the
deadline so no binary resolution jump lands inside the window.

`bot.py` runs live on the entrant's machine; `main.py` is the offline
sandbox entrypoint that copies the `PREDICTED.json` bind receipt to
`/output`. Paper trading only; no real money, no secrets in this repo.

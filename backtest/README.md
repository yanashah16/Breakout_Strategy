# backtest/ - all desk strategies, one runner, with a stop-loss cap

```
backtest/
  run.py            the runner: every strategy, scenarios (no cap / skip / tighten at X %), tables + CSV
  make_engines.py   builds engines/ from the desk's research engines + the stop cap
  engines/          research backtest engines (flag/double, lines, flat zone, box) with the cap - generated, do not edit
  strategies/       the 49 strategies (copies of the desk cards), one folder per engine - edit freely
  results/          <time>_summary.csv (one row per strategy x scenario) and <time>_trades.csv (every trade)
```

## Run

```
python backtest/run.py                                # all strategies, no cap, 2023-10-14 -> 2026-10-14
python backtest/run.py --cap 0.5 0.6                  # + skip and tighten at 0.5 % and 0.6 %
python backtest/run.py --cap 0.4 0.5 0.6 0.8 --mode skip
python backtest/run.py --only nq flatzone             # ids / folders containing "nq" or "flatzone"
python backtest/run.py --start 2016-10-14             # the whole 10 years
python backtest/run.py --slip 1 --comm 0.5            # with costs
python backtest/run.py --full                         # $ per full-size contract instead of micro
```

All 49 strategies with 5 scenarios take about 15 minutes; one market's strategies are done in a minute or two.

## The stop cap

Cap = X % of the entry price (0.5 % of NQ 25,000 = 125 points; of ES 6,800 = 34 points).

* **skip**: a trade whose stop is wider than the cap is not taken (that pattern / breakout is used up).
* **tighten**: the stop is moved to the cap. Targets, trailing and break-even keep the point distances they had
  with the original stop - only the stop moves. Risk-sized strategies size on the capped stop. Stop-and-reverse
  trades are capped the same way.

## Numbers

* Unadjusted prices (real prices: what the % cap needs, the same as the live feed).
* Quantities = the strategy's own `qty` settings in `logic`, $ per micro contract (MNQ, MES, MYM, M2K, MGC, SIL,
  MCL; Nikkei = NKD). Strategies sized by `risk_usd` show the engine's $ (that $ risk per trade).
* Flat Zone runs without `qty_tiers` (the desk trades fixed quantities).
* "off" reproduces the research backtest of each strategy (checked against the desk replay: same trades).

## Editing strategies

`strategies/<engine>/<id>.yaml` - change anything under `logic:` and run again. These copies are for testing:
the live desk reads `../strategies/` and is not affected. To start from the live cards again, copy them back over.

After the research engines in `desk/logic/patterns/research/` change: `python backtest/make_engines.py`.

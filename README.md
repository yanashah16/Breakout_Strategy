# Pattern Desk

Runs the chart-pattern strategies (flags, double tops / bottoms, pullbacks, trendlines) live on
IBKR through the **Trading Hub**. Built to be operated by someone who does not need to know how the
strategies work inside.

## First time on a new computer (once)

1. Install **Python 3.12+** (python.org, tick "Add python.exe to PATH") and **Git** (git-scm.com).
2. Get the code: `git clone https://github.com/yanashah16/Breakout_Strategy.git pattern_desk`
   (or download the ZIP from GitHub and unzip it; `update.bat` links it to GitHub later).
3. Copy `config\settings.example.yaml` to `config\settings.yaml` and fill in your IBKR **account** and the
   hub **api_key**.
4. Set up the **Trading Hub** (separate repository, see its README) - Pattern Desk sends every order through it.
5. Double-click **`start.bat`** (it installs the Python packages the first time).
   The Strategies page then lists the deployed strategies with their sizes (`config/deployments.default.json`),
   **all switched OFF**: check the account / quantity of each row and switch on the ones you want.

To get a newer version later: close Pattern Desk, double-click **`update.bat`**, start again.
Your settings, trades and switches (`config\settings.yaml`, `state\`) are never touched by an update.

## Start

1. Start **TWS / IB Gateway** and log in.
2. Start the **Trading Hub** (`..\hub`, `python supervisor.py`).
3. Double-click **`start.bat`**. The page opens at <http://127.0.0.1:8002>.

Keep the black window open while trading. Nothing protects an open trade while Pattern Desk is closed.

## The pages

| Page | What it is for |
|---|---|
| **Strategies** | Every strategy on one line: on/off switch, market (ES, MES …), quantity boxes, what it is doing now. Click a name to read what it does. **Add strategy** runs one on another market too (e.g. ES *and* MES). |
| **Live** | Every open trade: entry, stop loss, target, price, profit / loss and in plain words what happens next. Below it: entries that are ready to trigger. The **Close everything** button is at the bottom. |
| **Stock Patterns** | The 88 flag and flat zone strategies on 8 US stocks (AAPL CRM INTC MU NVDA PLTR SNDK TSLA): risk per trade and limits, on/off per strategy or per stock, which stock data is loaded, open trades (entry, stop, target, P&L, what happens next), entries armed right now, closed trades, its own emergency button. The old stock strategies' last positions are shown here too while they close out. |
| **Premium Breakout** | Buys SPX options: notes the price of one call and one put at 09:35 and buys the first that rises 1.5 times. You choose DTE, quantity and strikes; **Add another** runs more than one. |
| **SPX Options** | Seven strategies that trade the ES / NQ futures signals as SPX options (sell with a hedge, or buy). Each one starts and stops on its own. |
| **History** | Closed trades with their result. |

### Stock Patterns (US stocks, 1-minute data only)
The strategies of `..\nq_wae_backtest\stocks\nq5_opt` (the NQ flag / flat zone strategies optimised per stock:
`set15_v2.pkl` = the 88 strategies of `final\PINE_FINAL`), each on its own chart timeframe (1, 2, 3, 5, 10 or 15 minutes):
Classic / Active / Swift Flag (63) and FlatZone hi / FZ Select (25). Backtest 2016-11 -> 2026-10, $1,000 risk per trade,
$0.005 / share + 1 cent slippage, each strategy on its own.

* **One data source:** one IBKR 1-minute bar stream per stock (regular hours, like the backtest's data). Every chart
  timeframe and every filter (15 / 30 / 60 / 120-minute EMA, Supertrend, ADX, daily range, time-of-day volume) is built
  from those 1-minute candles by the research code itself; the stream's live price watches stops and stop entries.
  No 5-minute, daily or quote requests.
* **History:** the 120-minute EMA 100 needs ~3 months to settle, so a stock's first start pages back ~100 days of
  1-minute history (10 days per request, paced under IBKR's limit: ~1-2 minutes per stock, once). Every candle is kept
  in `data\stock_bars\<SYM>.parquet`, so later starts ask IBKR only for the gap (one request). Needs a Trading Hub
  whose `/history` knows `end` (updated 2026-12-10) - an older hub is reported on the page.
* **Sizing:** *Risk per trade $* (one default at the top, any row can have its own). Flags: shares = risk / (entry - stop);
  flat zones: risk / (breakout close - stop), twice that on a strong-volume breakout - as in the backtest. Whole shares,
  rounded down, split over the legs in the strategy's ratio. Optional caps: *Max $ per trade* and a limit for all open
  stock positions together. Several strategies of one stock trade independently (each owns its shares, long and short
  can net at IBKR). Orders 09:30-16:00 New York only; positions are held overnight.
* **One difference to the backtest, on purpose:** the desk never enters a trade whose price is already past its stop
  (a gap at the open). The flat zone backtest does, is stopped in the same minute and reverses: over 2016-2026 those
  223 entries made -126 R and their 44 reverses +6 R, so live skips both.
* Code: `desk/stockpat/` - `catalog.py` (the cards, from `config/stock_patterns.json`), `book.py` (the 1-minute data),
  `deploy.py` (sizing, journal; the trading itself is the futures `Deployment` + `desk/logic`), `desk.py` (loop, broker
  check, API). State: `state/stockpat/`. Re-import after a new research run: `python tools/import_stock_patterns.py`.
* Tests: `python tests/replay_stockpat.py all 2025-11-01 2026-10-30 --window 15` (every strategy: live trade path vs the
  research simulate(), signals from the live 100-day window vs the full history, and the imported settings vs the stored
  backtest trades - 2026-12-10: 4,893 of 4,930 trades identical, the other 37 are the gap entries above),
  `python -m pytest tests/test_stockpat.py` (data paging / cache / stream, sizing),
  `python tests/sim_stockpat_desk.py NVDA 2026-09-01 2026-10-29` (the whole desk loop on real minutes vs the backtest).
* TradingView: `..\nq_wae_backtest\stocks\nq5_opt\final\PINE_FINAL\<SYM>_<TF>m.pine` (one script per stock and timeframe).

**Retired 2026-12-10:** the three earlier stock strategies (Stock Box Breakout 10m / 15m, Stock Pole & Flag 10m,
`desk/stocks/`) open no new trades. A position they still hold is managed by its own rules until it closes, and is
shown on the Stock Patterns page (with a Close button) until then.

### Premium Breakout (SPX options)
* **Rules** (New York time; every number is in *More settings*): note the mid price of one CE and one PE at 09:35; buy the first
  that reaches 1.5 x that price, no new entry after 10:30; stop loss 50% (regular hours only); exit next trading day 09:35
  (0 DTE: 5 minutes before the close). After a stop the other side may still be bought that day, each side once.
* **Strikes:** by delta, picked at 09:35 (the nearest strike, at most 5 delta away), or *My own strikes*. Typed strikes are used for
  one day only; the row then asks for new ones.
* **DTE** counts the listed SPX expiries: 0 = today, 1 = the next one. Changes made after 09:35 count from the next trading day.
* **Start it before 09:35.** A row switched on later, or a desk started later, begins the next trading day.
* **The stop loss is watched by Pattern Desk, not by IBKR.** Closed desk, hub or TWS = no stop loss and no exit.
* **Hub:** it registers as `<algo_id>_premium`, checks that every 10 seconds and registers again after a hub restart. Prices are
  read every second, so the hub never drops the feed.
* Code: `desk/premium/`. State: `state/premium/`. Tests: `python -m pytest tests/test_premium.py` (includes a replay that must give the
  same trades as `../ndx_spx_0dte_backtest/premium_breakout_backtest.py`).

### SPX Options (ES / NQ signals as SPX options)

| Strategy | Futures signals | Trade |
|---|---|---|
| ES Sell 5 | 4 ES patterns + ES mean reversion 10m | sells the 50 delta option, buys a 5 delta hedge |
| ES Buy 3 | 3 ES patterns | buys the 50 delta option |
| ES Buy 5 | the same 5 as ES Sell 5 | buys |
| NQ Sell 22 / NQ Buy 22 | 21 NQ strategies + NQ mean reversion 15m | sells + hedge / buys |
| NQ Sell 9 / NQ Buy 7 | the NQ signals with a net / drawdown above 5 | sells + hedge / buys |

* **NQ signals trade SPX options too**, as in the backtest. One futures signal = one option trade of its own; it ends when the futures signal ends.
* 1 DTE. After 85 % decay: close it and open a new 50 delta option. On the expiry day at 15:45: close it and open the next 1 DTE.
* **All orders are limit orders**: 10 seconds at the own side of the quote, 20 seconds at the mid price, then across the spread (all of it can be
  changed). The hub has no market orders: the hedge is sold with a limit order that crosses the spread at once. A hedge that has lost 90 % is not
  sold, it expires. The hedge is bought before the option is sold and sold after it is bought back.
* Settings per strategy: quantity per signal, most lots at once, deltas, DTE, decay, times, account, night trading, which signals are used.
* A futures trade that is already open when a strategy is started is not joined. The futures signals run on paper inside the desk: the rows of the
  Strategies and Mean Reversion pages can be on or off.
* The signals read the same prices as the original strategies: the ES / NQ minutes of the Strategies page, and the series of the Mean Reversion
  page (while that page has the market loaded; otherwise the same sources are loaded).
* IBKR refuses a buy and a sell order on the same option at the same time in one account: the second one waits, a close goes first.
* The same signal in two strategies is traded twice. Check the margin before several of them are started.
* Code: `desk/optcombo/`. State: `state/optcombo/`. The lists come from `python tools/deploy_optcombo.py`. Tests: `tests/test_optcombo.py`,
  `tests/test_optcombo_signals.py`, `tests/replay_optcombo.py` (signals against the backtest), `tests/show_optcombo.py` (the page with invented trades).
  With TWS on a **paper** account (they refuse any other): `tests/live_optcombo_check.py` (real orders, 5 minutes) and
  `tests/live_optcombo_full.py` (the whole page next to the original strategies). Stop the Pattern Desk before the second one.
* Start of the desk: when IBKR does not answer long history requests, the missing minutes are loaded in small parts. A market whose newest
  days are missing is not traded until they are there (`tests/test_long_history.py`).

### Quantity boxes
* **Target** = contracts that close at the profit target.
* **Runner** = contracts that stay in to ride the trend with a trailing stop.
* Strategies with one box trade all contracts the same way.
* A change is used from the **next** trade. Double top / bottom strategies trade double the size on
  strong-volume signals.

### Account and contract month
Each strategy row shows its contract month and IBKR account under the market (e.g. `Z6 · DU1234567`).
Change them with **⋯ → Account and contract month…**:
* **Account** - picked from the accounts of your IBKR login (the list comes from the hub). The strategy's
  orders go to that account only. It can be changed only while the strategy is flat. If the account
  disappears from the login, the row shows "Account not found in IBKR" and opens no new trades.
* **Contract month** - *Automatic* trades the front month and moves an open trade to the next month on
  the roll date by itself. A fixed month (e.g. H7) is traded until shortly before it expires.
  Picking another month while a trade is open asks: move the trade now, or keep it where it is.

**Moving a trade to the next month** (Live page button **Move to …**, or changing the month): Pattern Desk
sends both orders in one go - sell the old month, buy the new one (a short: the other way round). The trade
is not closed: stop loss, targets and runner carry on. P&L includes the roll (History shows it).
If only one side fills, the row asks for attention and says exactly what IBKR should hold.

### Switching off
Switching off a strategy with an open trade asks what to do: let the trade finish (stops and targets
keep working, no new trades) or close it now.

### "Needs attention"
Pattern Desk compares its own trades with IBKR every few minutes. If they do not match (for example a
position was closed by hand in TWS), orders for that contract pause and the Live page shows two buttons:
**Positions are correct** (carry on) or **I closed it by hand** (forget that trade).

## Ownership - what Pattern Desk touches

Only its own trades. Each strategy row counts only the contracts its own orders filled. Positions you
open by hand, positions that were already in the account, and trades from the Strategy Manager are never
closed, added to or counted. The emergency button closes only Pattern Desk's positions.

## Settings

`config/settings.yaml`: hub address, IBKR account, web port, and `dry_run: true` for a practice run
(signals and trades are simulated, no orders are sent; the top bar shows "Practice mode").
The `logging:` section sets how long logs are kept and the heartbeat interval (see `config/settings.example.yaml`).

## Logs - what happened overnight

Everything goes to `logs/`, one set of files per **New York** day (whatever time zone the server uses):

| File | What is in it |
|---|---|
| `errors-<day>.log` | **Read this first.** Every warning, error and crash with its full traceback and thread. |
| `desk-<day>.log` | Everything: signals, entries, fills, exits, stop orders, skips, hub problems. |
| `events-<day>.jsonl` | The same lines as JSON (time, level, strategy row, message, traceback) for scripts. |
| `heartbeat-<day>.jsonl` | One snapshot a minute: hub / IBKR links, how old each market's price is, open trades + P&L, armed entries, attention, problems, stocks, threads, memory. |
| `faults.log` | Hard crashes and hangs (Python faulthandler). |
| `report-<days>.md` | Made by `tools/log_report.py`. |

The desk also writes an ERROR line when: the previous run did not stop cleanly (crash, killed, power
loss, sleep), there is a gap between heartbeats (process frozen or computer asleep), the hub or IBKR is
down (at once and every 10 minutes while it lasts), an open trade's market has had no price for over
2 minutes, an engine cycle is stuck, or any thread dies with an exception.

**The morning check:**

```
python tools/log_report.py                    # yesterday + today
python tools/log_report.py --since "2026-12-01 18:00"
```

It lists starts / stops / crashes, heartbeat gaps, hub-down periods, stale prices, every kind of error
and warning with a count, the tracebacks, all trades with the closed P&L, and rows that asked for
attention. Log files older than `logging.retention_days` (default 60) are deleted automatically.

## Running on a VPS

1. Install Python 3.11+, Git, and IB Gateway or TWS (set it to auto-restart and to log in by itself;
   accept the paper-trading disclaimer once). Never log in with the same IBKR user anywhere else -
   IBKR then cuts this session's data (code 10197).
2. Copy or clone `..\hub` and this folder. `python -m pip install -r requirements.txt` in each.
3. `config\settings.yaml`: copy `settings.example.yaml`, fill in the account and the hub `api_key`.
4. **Open positions:** copy the whole `state\` folder from the old computer *while the desk is stopped*,
   so the desk knows its open trades and their stop orders. Without it, the desk sees them as outside
   positions and leaves them alone.
5. Start the hub (`python supervisor.py`), then the desk (`start.bat`, which restarts it if it stops).
   Run both from Windows Task Scheduler "At startup" so a VPS reboot brings them back.
6. Set the VPS time zone to anything - logs and the trading logic use New York time.

## For developers

* `ROADMAP.md` - design and phases.
* `strategies/README.md` - the strategy cards and how to add one.
* `desk/logic/patterns/research/` - the backtest code, vendored verbatim (`SOURCE_HASHES.txt`).
* `python tools/log_report.py` - summary of the logs (see "Logs" above).
* `python -m pytest tests` - trade-rule tests, roll / account tests and the backtest parity check.
* `python tools/live_paper_check.py [--market MNQ]` - real orders on the PAPER account through the real engine:
  entry, take profit, roll to the next month, restart, broker check, close (refuses non-DU accounts).

## Grains page (combined grain and soft strategies)

43 combined strategies (112 sub-strategies) from `nq_wae_backtest/FINAL_STRATEGIES`: ZS ZC ZW ZL ZM (CBOT), KC CC SB (ICE).

- One switch per combined strategy (market + timeframe). Every sub-strategy keeps its own position, stop, targets and P&L;
  click the name to see them or to switch a single one off. All start OFF.
- The **Performance** list (top right, off until you pick something) shows the P&L of everything, one combined strategy or one
  sub-strategy, for 7 days, 30 days or all time, next to its backtest. Every fill is kept in `state/grains/fills.jsonl`.
- Signals come from the research engines themselves (`desk/grains/engines`), in separate processes. Entries and time exits:
  market orders at the bar close; stop / limit entries and targets: watched on the live price; the stop rests at IBKR.
- A trade its backtest opened before the switch-on is not joined. A strategy that enters more often in a day than twice its
  backtest maximum stops for that day. Prices more than 4 minutes late, or VIX data that is old: no new trades.
- Size: $1,000 risk per trade as in the backtest, and never more contracts than that strategy ever held in its backtest
  (`max_qty` in `deployed.json`), also when the risk on the page is set higher.
- KC, CC and SB need the live ICE Futures U.S. market data subscription at IBKR.

After a change in FINAL_STRATEGIES: `python tools/whole_contracts.py` there, then `python tools/deploy_grains.py` here, restart.
Tests: `tests/check_grains_eval.py`, `tests/replay_grains.py` (against the backtest), `tests/test_grains_desk.py` (fake hub),
`tests/live_grains_check.py` (real hub, paper account only).

## Mean Reversion page (futures, grains and softs)

28 strategies on 13 markets (MNQ, MES, MYM, M2K, NKD, MGC, MCL, ZS, ZC, ZW, ZL, CC, SB), from `nq_wae_backtest/mean_reversion/general_v4`.
Works like the Grains page: one switch per market, one per strategy, everything starts off.

- Performance list: P&L, curve, open and closed trades for all, one market or one strategy; 7 days, 30 days or all time; next to the backtest.
  Every fill is kept in `state/meanrev/fills.jsonl`.
- Size: "Risk $ per daily ATR" / (daily ATR x point value), at least 1 contract and never more than 3 (NKD 2) per strategy.
- Signals come from the backtest's own code (`desk/meanrev/engine`), on completed bars; orders go out at the next bar's open.
- Data: one IBKR stream per market, whatever the number of strategies; MES / MNQ use the ES / NQ stream the other pages read too. An answer
  or a history request that another desk has just fetched is reused (`SharedHub` in `desk/hub.py`).
- The contract month follows the volume rule of the futures page (grains: the calendar, as on the Grains page). A position is closed on the last
  day its month may be held.

- History: `desk/meanrev/seed` (five years, part of the repository) is enough on a new computer. Newer bars come from IBKR; when the stored data
  ends more than 120 days ago, daily bars bridge the gap. Bars lost while the hub or the internet was off are loaded again by themselves, and
  no new trade is opened until they are there. Hold the mouse over a market at the top of the page to see its data. CC and SB need the
  ICE live data subscription at IBKR: without it prices are 15 minutes late and no new trades are opened.

After a change of the strategies: `python tools/deploy_meanrev.py`, restart.
Tests: `tests/check_meanrev_eval.py` (all strategies against the backtest's trades), `tests/replay_meanrev.py`, `tests/test_meanrev_desk.py` (fake hub), `tests/test_meanrev_data.py` (missing data).

The Stock Patterns page has the same Performance list (`desk/stockpat/analysis.py`, read from `state/stockpat/journal.jsonl`). An exit that IBKR
reported without a price counts at its stop level and is marked "est".

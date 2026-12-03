# Deployed futures strategies - Pine scripts (NQ / ES / GC / CL)

One file per strategy card, named like the card on the Strategies page. `index.csv` = card id, engine,
chart timeframe and the file each copy came from (the originals there are unchanged).

## Update 2026-12-03: 7 strategies removed, S&P Double Top/Bottom 10m v2 added (51 scripts)
Re-checked 2026-12-02 with the 5-test protocol (full 10 years, back-adjusted data, stop cap <= 1 %): these failed and
are REMOVED from the desk completely (cards, backtest copies, deployments, stop caps, import tools) and their Pines
are out of this folder. Everything is kept outside the project in
`..\..\_pattern_desk_archive_2026-12-03\pattern_desk\` (Pines: `pine_deployed\removed_2026-12-03\`, + index_removed.csv):
Crude Early-Trend Flag 5m, Dow Flat Zone 15m Active, Silver Box Breakout 5m, S&P Flat Zone 15m Long Active,
S&P Flat Zone 15m Long, S&P Multi-Touch Break 5m, S&P Double Top/Bottom 5m.
Added: `ES/S&P Double Top-Bottom 10m v2.pine` (card sp-double-measured-v2: 10-minute signals, LONG ONLY, chart
ADX(14) <= 25, stop cap tighten 0.8 %), built by `_1m_staging/make_sp_double_v2.py` from the old card's 1m Pine
(new inputs "Direction" and "Chart ADX(14)" = Python patterns_backtest.py rules; everything else unchanged).
Remove the 7 old scripts from your TradingView layouts by hand; add the v2 script on an ES1! 1-minute chart.
Generators: make_patterns_1m.py now builds 28 rows (not the v2 row), make_flatzone_1m.py 8, make_lines_1m.py 3.

## Update 2026-12-01: all 57 scripts - open EVERY script on a 1-MINUTE chart
All scripts (title ends with "[1m chart]", index.csv `chart_tf` = 1) read their signals from the card's own
timeframe internally (input "Signal timeframe") and enter / exit on the real minute, so TradingView's *List of
trades* shows the exact entry and exit minute. On any other chart they stop with "Put this strategy on a 1-MINUTE
chart". Symbol settings as before: continuous contract (NQ1!, ES1! ...), extended hours, back-adjusted. Use Deep
Backtesting for long history (1-minute charts load only a few weeks).
* Generators (every replacement assert-checked): `_1m_staging/make_patterns_1m.py` (flags + doubles),
  `_1m_staging/make_flatzone_1m.py`, `_1m_staging/make_lines_1m.py`,
  `..\..\nq_wae_backtest\box2\pine_new\make_new.py --stage1m` (box + PO; never run it without arguments).
* Checked on TradingView 1m Deep Backtesting vs the Python engines leg by leg: matched entries are on the same
  minute and price; the remaining misses are contract-roll dates (TradingView rolls 1-2 days earlier) and data
  differences. Live bars: the signal fires on the closing minute of the signal candle, or one minute later if
  that minute had no trade.
* Previous candle-chart versions: `..\..\_pattern_desk_archive_2026-12-01\pine_before_1m\` and version 1.0 of
  each saved TradingView script.
* Names: every strategy name says its timeframe ("Nasdaq Active Flag 5m"), the same on the desk's Strategies page,
  in the Pine title ("Nasdaq Active Flag 5m [1m chart]") and in the file name. `_1m_staging/set_titles.py --write`
  sets them from the cards - run it again after any generator above (the generators write the old titles).

The sections below describe the earlier candle-chart versions.

| Group | Count | Pine |
|---|---|---|
| Flags (`patterns`, 5m) | 26 | LIVE versions (Bar Magnifier, closed-HTF filters, intrabar trail, OCA) + fill-time block |
| Double top/bottom (`patterns`, 3m CL/GC, 5m NQ/ES) | 4 | Bar Magnifier + fill-time block |
| Flat Zone (`flatzone`, 3/10/15m) | 8 | **Bar Magnifier added 2026-11-25** + fill-time block |
| Lines (`lines`, 5m) | 4 | no Pine exists |

## Why TradingView showed "candle close" times

Both engines fill INSIDE the candle on 1-minute data. But TradingView's *List of trades* prints the chart
candle's open time for every fill (checked: all 1,527 rows of the ES_v3 export sit on 5-minute marks), and the
old Python trades CSV printed only the chart-bar time too. A 13:51 fill shows as 13:50 in both.

## What changed (2026-11-25)

**Python** - `nq_wae_backtest/patterns/patterns_backtest.py` (backup: `patterns_backtest.py.bak_20261125`):
two new columns in `*_trades.csv`, `entry_time_1m` and `exit_time_1m` = the 1-minute candle (New York time)
each fill happened in. Record only: ES_v3 rerun gave the same 747 rows, every value equal.
`flatzone_backtest.py` already printed 1-minute times (`entry_time`, `exit_time`) - unchanged.

**Pine** - every script ends with the block in `_fill_times_block.pine` ("Real fill times (1-minute)" inputs).
It never places or changes an order; it reads the strategy's own fills and the 1-minute candles inside the
fill candle, and shows:
* a label at every fill: `L in 13:51`, `Stop 14:43`, `Trail 04:25` (hover = date, price, trade number);
* a table (bottom right) of the last fills;
* Data Window values `Entry fill HHMM (1m)` / `Exit fill HHMM (1m)` (also in *Export chart data*);
* one Pine Logs line per fill: `FILL,<trade>,entry|exit,<side>,<yyyy-MM-dd HH:mm>,<price>,<order>`.

Rules: entry / target / stop = first 1-minute candle that reaches the fill price (after the entry minute on the
entry candle); trailing stop = first candle reaching it after the trade's best price; time exit = candle open.
`~` = trailing exit that could not be pinned (first touch shown); `n/a` = no 1-minute data for that candle
(TradingView keeps less 1-minute history than chart history, so very old trades may show n/a).

## Checks

* ES_v3 (S&P Long Flag Runner), 2016-11..2026-10, TradingView export vs Python: 97.1 % of trades on the same
  entry candle + side; the block's rule applied to those TradingView fills gives **the same entry minute as Python
  on 100 %** of 738 matched trades, the same exit minute on 99.7 % of stop exits and 91.7 % of trailing exits.
  Trailing misses are real 1-minute differences: TradingView moves the trail inside the minute, Python from the
  next minute (e.g. 2026-09-22: TradingView 04:25 @ 7814.75, Python 04:26 @ 7814.67).
* Nasdaq Flat Zone 3m with Bar Magnifier, TradingView Deep Backtest 2026-08-01..10-12 vs Python: 21 of 22 entries
  at the same minute, 42 of 44 exit legs on the same 3m candle.
* Compiled and run on TradingView: S&P Long Flag Runner and Nasdaq Flat Zone 3m (with the block). The other 36
  share the same block and are Pine v6 with no name clashes, but were not compiled one by one yet.

## Compare one trade

1. Python: run the backtest, open `results/..._trades.csv`, read `entry_time_1m` / `exit_time_1m`
   (flat zone: `entry_time` / `exit_time`).
2. TradingView: add the script, NQ1!/ES1!/GC1!/CL1! on the card's timeframe, back-adjusted; hover the label
   at that trade or open Pine Logs. Both are New York time (input "Time zone").

## Nikkei Box Breakout (NKD, added 2026-11-26)

`NKD/Nikkei Box Breakout.pine` = `nq_wae_backtest/box2/pine_best/box_NKD.pine` (card nikkei-box-breakout) + the
**stop cap** of config/stop_caps.yaml (`{pct: 1, mode: tighten, tighten_above: 2}`): a box stop wider than 2 % of the
entry price is moved to 1 % (floored to the tick); stops up to 2 % stay. TP1 / TP2 / TP3 / trail keep the box
distances (only the stop moves); reverses are capped the same way. Inputs "Stop cap / tighten to % / when the stop is
wider than %" (off = the old script). Python: backtest/ engine box2 cap_mode 3; live desk: `tighten_above` in
desk/deployment.py. Chart NKD1! 5 min, extended hours, B-ADJ on, Bar Magnifier on (set in the script).

Checked on TradingView (Deep Backtesting, CME:NKD1! 5m) vs Python (backtest/run.py, same card + cap):
* 2026-07-29 .. 10-13: 37 of 37 entries same side and price, all on the same 5m candle; 57 of 66 exit legs at the
  same price, every one on the same 5m candle.
* 2026-05-21 .. 07-29 (7 trades the cap tightens): 39 of 40 entries match; the capped trades exit at the same 1 %
  stop on the same candle (06-01 S 66580, 06-23 S, 06-24 L 70465, 07-13 S 68400, 07-29 L 62205).
* Differences left (not from the cap): 1-tick target / stop prices where TradingView's NKD1! box is 5 points
  taller / shorter than Databento's; the Python trailing stop moves minute by minute (65961 vs 65960); one 06-09
  box differs by 130 points (data), which shifts the next two trades.
* TradingView's trade list shows the 5m candle's OPEN time; Python shows the 1-minute candle of the fill (entry at
  the candle close = its last minute, e.g. TV 10:10 / Python 10:14 = the 10:15 close). The fill-time block's labels /
  Pine Logs give the 1-minute time to compare with Python.

## Stop cap in every script + TradingView vs Python check (2026-11-26)

All 49 cards have a Pine here now (new: Dow / Russell / Silver box, 3 Dow flat zones, 4 lines strategies). Every
script has the card's stop cap from config/stop_caps.yaml as inputs (on by default; off = the old behaviour):
tighten = only the stop moves to the cap (targets / trail / BE keep the original R); skip = the setup is not taken
and counts as used. Checked on TradingView Deep Backtesting 2016-10..2026-10 (3m charts from 2017-10; CL / GC 3m
and CL flags 2021-10..), commission 0, vs backtest/results/20261126_082730 (card scenario):

| group | pass (trades and net within 10 %) | over 10 % on net |
|---|---|---|
| box (4) | NKD -8.4 %, YM -1.2 %, RTY -6.6 %, SI -7.4 % | - |
| flat zone (11) | NQ 15m, 3m, 3m Select, S&P 15m Long, Long Active, Dow 15m Active, Dow 15m Long | NQ 15m Select -10.1 %, Dow 15m -10.6 %, NQ 10m Select -11.1 %, NQ 10m -18.8 % (-14.6 % with the cap off too) |
| double (4) | NQ -7.8 %, ES -5.0 %, GC -3.8 % | CL -49 % |
| flags (26) | all 10 NQ, 6 of 8 GC, 4 of 6 ES, CL Big-Thrust | GC Mature -10.9 %, GC Trend-Aligned -15.6 %, ES Long Flag Runner -12.3 %, ES Spike -11.3 %, CL Early-Trend -45 % |
| lines (4) | all 4 (TV size x100: TV $ / 100 = Python $) | - |

Timing (2+ windows per card, one with capped trades): every entry that both take is on the same chart candle,
same side and price (<= 2 ticks), and its exit legs fill in the same candle at the same price, except:
* ROLL WEEKS - nearly all unmatched trades and all the net gaps above. TradingView's NQ1!/ES1!/GC1!/CL1! switch
  contract on other days than the Databento data, and the unadjusted Python data books the roll gap inside trades
  that are open over the switch (GC Mature: 14 such trades = $297k of $840k). CL rolls every month -> the big CL gaps.
* break-even / profit lock after TP1 moves at the candle close in Pine, every minute in Python (a few exits one
  candle later, same price); TradingView trails inside a minute (some trail exits one candle earlier).
Fixes made on the way: Flat Zone LEG FIX (reverse armed per leg) + HOLD FIX (max hold after the break / weekend);
flag / double trail offset rounded away from the market; box reverses get their stop / targets in the fill bar;
ES Zone Retest lock with calc_on_order_fills; NQ skip-cap entries carry a limit so a gap past the cap is not taken;
Flat Zone "Quantity by price level" now off by default (the desk trades fixed quantities).

### 2026-11-26 (2): gap limit + CBOE
* Skip-mode caps (Gold Active / Big-Pole / Deep-Pause / Double, S&P Big-Move / Strong-Trend / Long Flag Runner,
  Crude Big-Thrust / Early-Trend; NQ flags already): the stop entry carries a LIMIT at the worst fill whose stop
  is still inside the cap, so a gap through the level that would make the stop too wide is not traded (Python
  skips it). On TradingView a bar that gaps past the limit can still fill later in that bar if price comes back.
* Double Top-Bottom: the IV index (CBOE) is requested only when an IV filter is on; a symbol input pointing at
  CBOE alone already makes TradingView refuse the script without CBOE data (symbol_not_auth).
* Box scripts (Nikkei / Russell / Dow / Silver) use VIX / VXN / GVZ as a real filter: they need CBOE data on
  TradingView.

## Added 2026-11-27 (box2 higher-timeframe box cards, NQ box, PO cards)
Generated by `nq_wae_backtest/box2/pine_new/make_new.py` from the card settings (re-run after a card changes):
Silver 15m / Nikkei 15m / Dow 15m / Dow 10m / Russell 10m / Nasdaq Box Breakout (box: max stop = `max_sl_pct` % of the
real price, targets on that R; deployed-box reverse brackets; desk cap input off) and Nikkei PO 5m / Nasdaq PO 5m
(PO 4 legs, **Bar Magnifier ON** = Python bar_magnifier true = the live desk). All end with the fill-time block.
Charts: SI1! 15m, NKD1! 15m / 5m, YM1! 15m / 10m, RTY1! 10m, NQ1! 5m - extended hours, B-ADJ on.
Checked on TradingView (2025-01 -> 2026-10, unadjusted, vs Python unadjusted): Silver 15m - the last 10 trades
(30 legs) identical to Python (time, side, size, TP1 / TP2 / stops); Nikkei PO 5m - the last 7 trades (28 legs)
identical, total 780 vs 808 legs, net $205k vs $212k. Only difference seen: Python does not round a % stop / trail
to the tick (64954.14), TradingView fills at the tick (64950).

### Update 2026-11-27 (later): box cards are now 1-MINUTE-chart Pines (exact Python / desk)
On a 10m / 15m chart TradingView can move the break-even / trail only at the candle close, Python and the live desk move
them every minute -> trades differed in fast markets (Nikkei 19-20 Nov). The box Pines in this folder now run on a
**1-minute chart**: signals from the closed card-timeframe candle (request.security), entry at that candle's close, and
Python's minute loop for TP1/TP2/TP3, stop, BE after TP1, trail, stop-and-reverse, EMA leg-2 exit and max hold.
The old candle-chart versions stay in box2/pine_new/*_chartNNm.pine (for looking at the chart only).
Checked on TradingView 1m (Nov 2026) vs Python on IBKR 1-minute + fresh IV: Nikkei 15m, Nasdaq 5m, Russell 10m, Dow 10m,
Dow 15m: same trades (minute, side, qty incl. size-up, reverse, TP / BE / stop prices); left: 1-tick IBKR-vs-CME data
differences, trail prices not on the tick in Python, and a few trades right after the Python data gap (27 Oct - 10 Nov).
Silver 15m could not be compared (the gap falls on a 5 % silver move). PO cards (5m chart, Bar Magnifier) matched too.
Silver chart: the desk trades the IBKR front month - check SI1! is the same month as state/contract_months.json.

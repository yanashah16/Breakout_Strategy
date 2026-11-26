"""
Nasdaq Flat Zone strategies after the research data ends (2026-10-14): download the missing NQ minutes from
IBKR through the hub, then backtest every Nasdaq card on them and list each trade with its stop.

    python tools/nq_recent_check.py                 # download (hub + IBKR must be connected), then check
    python tools/nq_recent_check.py --no-download   # re-use the last download

  1. download   hub /history NQ 1 min, the last --days days (front month), saved to data/ibkr_extra/NQ_1min.parquet
                (the research file ../nq_wae_backtest/data/NQ_1min.parquet is never changed)
  2. join       research minutes + the IBKR minutes after them, written to a temporary folder. Checked first:
                on the minutes both have, the prices must agree (same unadjusted front month)
  3. backtest   the research code (flatzone_backtest.run) per Nasdaq card from --start to the last minute:
                every trade with signal time, side, entry, stop (from the card's own entry rule) and each leg's exit
  4. parity     the live desk code replayed on the same minutes (tests/replay_flatzone.py): same trades?
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from desk import catalog  # noqa: E402
from desk import logic as L  # noqa: E402
from desk import settings as S  # noqa: E402
from desk.bars import frame  # noqa: E402
from desk.hub import Hub  # noqa: E402
from desk.logic import flatzone as FZ  # noqa: E402

RESEARCH = ROOT.parent / "nq_wae_backtest" / "data" / "NQ_1min.parquet"
EXTRA = S.DATA / "ibkr_extra" / "NQ_1min.parquet"
NY = "America/New_York"


def download(days: int) -> pd.DataFrame:
    s = S.load()
    hub = Hub(s.hub_url, s.hub_api_key, "pattern_desk_data", s.account_id)
    h = hub.health() or {}
    if not h.get("data_connected"):
        raise SystemExit(f"the hub has no IBKR data connection right now ({h or hub.last_error}) - log TWS in first")
    for d in (days, 30, 20, 10):
        print(f"asking IBKR for {d} days of NQ 1-minute bars...", flush=True)
        rows = hub.history("NQ", "CME", "1 min", f"{d} D")
        if rows:
            df = frame(rows)
            print(f"  got {len(df):,} minutes: {df.t.iloc[0]:%Y-%m-%d %H:%M} -> {df.t.iloc[-1]:%Y-%m-%d %H:%M} UTC")
            EXTRA.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(EXTRA)
            return df
        print(f"  no data for {d} days ({hub.last_error}) - trying fewer")
    raise SystemExit("IBKR returned no NQ minutes")


def join(new: pd.DataFrame, folder: Path) -> pd.Timestamp:
    old = pd.read_parquet(RESEARCH)
    last = old.ts_utc.max()
    both = old.merge(new.rename(columns={"t": "ts_utc"}), on="ts_utc", suffixes=("", "_ib"))
    if len(both):
        diff = (both.close - both.close_ib).abs()
        print(f"join check on {len(both):,} common minutes: median |close diff| {diff.median():g}, max {diff.max():g}")
        if diff.median() > 2.0:
            raise SystemExit("the IBKR minutes do not match the research minutes (another contract month?) - not joined")
    else:
        if new.t.min() > last + pd.Timedelta(days=4):
            print(f"WARNING: gap between the research data ({last:%Y-%m-%d}) and IBKR ({new.t.min():%Y-%m-%d}) - "
                  "the minutes in between are missing")
    add = new[new.t > last].rename(columns={"t": "ts_utc"}).copy()
    add["instrument_id"] = old.instrument_id.iloc[-1]          # same contract month: no roll at the join
    add["contract"] = old.contract.iloc[-1]
    out = pd.concat([old, add[old.columns]], ignore_index=True)
    out.to_parquet(folder / "NQ_1min.parquet")
    print(f"joined: research to {last:%Y-%m-%d %H:%M} + {len(add):,} IBKR minutes to {out.ts_utc.max():%Y-%m-%d %H:%M} UTC")
    return out.ts_utc.max()


def trades(card, m1, start):
    lg = L.make(card)
    cfg = {"data": {"instrument": "NQ"}, "backtest": {"start": str(start.tz_convert(NY).date())},
           "costs": {"commission": 0, "point_value": 1.0, "slippage_ticks": 0, "tick": 0.25}}
    bars = FZ.F.Bars(m1, cfg)
    _, T, _ = FZ.F.run(bars, dict(lg.p, qty_tiers=None), cfg, True)
    a = lg.arrays(bars)
    stops = {}
    for j in np.nonzero((a["sig"] != 0) & a["ok"])[0]:
        for p in lg.plans_at(a, j):
            stops[(pd.Timestamp(p.after).value, p.side)] = (p.stop, pd.Timestamp(p.signal_time))
    t = m1.t
    out = {}
    code = {0: "tp1", 1: "stop", 2: "be", 3: "trail", 4: "open", 5: "tp2", 6: "lock", 7: "time"}
    for r in T:
        et = pd.Timestamp(t.iloc[int(r[0])])
        side, rev = int(r[2]), bool(r[9])
        k = (et.value, side)
        tr = out.setdefault(k, {"entry_t": et, "side": side, "entry": float(r[3]), "rev": rev, "legs": []})
        tr["legs"].append((int(r[7]), code[int(r[6])], float(r[4]), pd.Timestamp(t.iloc[int(r[1])])))
    rows = []
    for tr in sorted(out.values(), key=lambda x: x["entry_t"]):
        if tr["entry_t"] < start:
            continue
        st, sig = stops.get((tr["entry_t"].floor(f"{lg.timeframe}min").value, tr["side"]), (np.nan, None))
        if tr["rev"]:
            st, sig = np.nan, None
        pnl = sum(tr["side"] * (px - tr["entry"]) for _, _, px, _ in tr["legs"])
        rows.append({"signal (NY)": f"{sig.tz_convert(NY):%m-%d %H:%M}" if sig is not None else "reverse",
                     "entry (NY)": f"{tr['entry_t'].tz_convert(NY):%m-%d %H:%M}", "side": "L" if tr["side"] > 0 else "S",
                     "entry": tr["entry"], "stop": round(st, 2) if np.isfinite(st) else "",
                     "stop pts": round(abs(tr["entry"] - st), 1) if np.isfinite(st) else "",
                     "exits": ", ".join(f"L{lg_}:{why}@{px:g}" for lg_, why, px, _ in sorted(tr["legs"])),
                     "pts/contract": round(pnl / len(tr["legs"]), 1)})
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=45)
    ap.add_argument("--start", default="2026-10-15")
    ap.add_argument("--no-download", action="store_true")
    a = ap.parse_args()
    new = pd.read_parquet(EXTRA) if a.no_download else download(a.days)
    cards, _ = catalog.load()
    ids = sorted(k for k, c in cards.items() if c.get("engine") == "flatzone" and c.get("signal") == "NQ")
    start = pd.Timestamp(a.start, tz=NY).tz_convert("UTC")
    with tempfile.TemporaryDirectory() as td:
        end = join(new, Path(td))
        import replay_flatzone as RF
        RF.DATA = Path(td)
        m1 = RF.load_m1("NQ", start, end, 60)
        print(f"\nbacktest {start.tz_convert(NY):%Y-%m-%d} -> {end.tz_convert(NY):%Y-%m-%d %H:%M} NY\n")
        for cid in ids:
            df = trades(cards[cid], m1, start)
            print(f"== {cards[cid]['name']} ({cid}): {len(df)} trade(s)")
            if len(df):
                print(df.to_string(index=False))
            print()
        print("parity: the live desk code on the same minutes")
        bad = 0
        for cid in ids:
            res = RF.run(cards[cid], start, end.tz_convert(NY).normalize().tz_convert("UTC"))
            bad += res["diff"]
        print("PARITY OK" if bad == 0 else f"PARITY: {bad} trade(s) differ")


if __name__ == "__main__":
    main()

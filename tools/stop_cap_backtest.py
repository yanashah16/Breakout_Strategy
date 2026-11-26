"""
Backtest of the stop-loss cap (config/stop_caps.yaml) through the desk's own trading code.

    python tools/stop_cap_backtest.py                              # all cards, caps from config/stop_caps.yaml
    python tools/stop_cap_backtest.py --cards nq-flatzone-10m --start 2023-10-14 --end 2026-10-14

Per card the live Deployment is replayed on the research 1-minute data (the parity replays in tests/) three times:
  off      no cap - the strategy as it is
  skip     a trade whose stop is wider than the cap is not taken
  tighten  the stop is moved to the cap, targets / trailing keep their point distances
Every closed trade's result comes from the desk's own exits (leg, level, contracts): default quantity boxes,
$ per MICRO contract (Nikkei: NKD), no commission / slippage. Compared: trades, net $, max drawdown $,
net / drawdown, win rate, worst trade $, widest stop taken.
Output: data/stop_ranges/cap_results.csv (+ cap_trades.csv), printed too.
"""
from __future__ import annotations

import argparse
import gc
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from desk import catalog, markets  # noqa: E402
from desk import deployment as DEP  # noqa: E402
from desk import logic as L  # noqa: E402
from desk import settings as S  # noqa: E402
from desk.trade import Trade  # noqa: E402

OUT = S.DATA / "stop_ranges"
NY = "America/New_York"
MODES = ("off", "skip", "tighten")
RECORD = []
_Base = DEP.Deployment


class Recorded(_Base):
    """The real Deployment; every trade close is also recorded with its P&L from the desk's own exits."""

    def __setattr__(self, k, v):
        if k == "_journal_close":                   # the replays hook the journal: record first, then theirs
            def both(fn=v, me=self):
                me._record()
                fn()
            return object.__setattr__(self, k, both)
        return object.__setattr__(self, k, v)

    def _record(self):
        tr, m = self.trade, self.meta
        if tr is None:
            return
        entry = m.get("entry_fill") if m.get("entry_fill") is not None else m.get("trigger")
        pts = sum(tr.side * (e["level"] - entry) * tr.q[e["leg"] - 1] for e in tr.exits)
        RECORD.append({"t": m.get("signal_time") or m.get("opened"), "side": tr.side, "entry": entry,
                       "stop_pts": abs(entry - tr.stop0), "capped": bool(m.get("stop_capped")),
                       "rev": bool(m.get("reverse")), "qty": sum(tr.q), "pts_x_qty": pts,
                       "exits": " ".join(f"{e['leg']}:{e['reason']}" for e in tr.exits)})


DEP.Deployment = Recorded


def replay_card(card, start, end):
    """{mode: list of trades} for one card."""
    lg = L.make(card)
    eng = card["engine"]
    out = {}
    if eng == "flatzone":
        import replay_flatzone as RF
        m1 = RF.load_m1(card["signal"], start, end, 60)
        _, bars, _ = RF.reference(lg, m1, start)
        arrays = lg.arrays(bars)
        run = lambda td: RF.live(card, lg, arrays, m1, start, td)            # noqa: E731
    elif eng == "box":
        import replay_box as RB
        RB.TF[0] = lg.timeframe
        m1 = RB.load_m1(card["signal"], start, end, 90)
        _, cfg = RB.reference(lg, m1, start)
        arrays = lg.arrays(m1, {"backtest": {"start": cfg["backtest"]["start"]}, "data": {"instrument": lg.inst}})
        run = lambda td: RB.live(card, lg, arrays, m1, start, td)            # noqa: E731
    else:
        import replay as RP
        m1 = RP.load_m1(card["signal"], start, end, 45)
        mk = RP.research(lg)[1](card["signal"], m1, lg.anchor_cfg)
        Trade.STRICT_ENTRY_MINUTE = True
        run = lambda td: RP.live(card, lg, mk, m1, start, td)                 # noqa: E731
    for mode in MODES:
        DEP.STOP_CAPS = {"mode": mode, "caps": CAPS}
        RECORD.clear()
        with tempfile.TemporaryDirectory() as td:
            run(Path(td))
        out[mode] = list(RECORD)
    return out


def stats(trs, pv, start, end):
    df = pd.DataFrame(trs)
    if not len(df):
        return {"trades": 0}
    df["t"] = pd.to_datetime(df.t, utc=True)
    df = df[(df.t >= start) & (df.t <= end)].sort_values("t")
    usd = df.pts_x_qty * pv
    eq = usd.cumsum()
    dd = float((eq.cummax().clip(lower=0) - eq).max())
    net = float(usd.sum())
    return {"trades": len(df), "net_usd": round(net), "max_dd_usd": round(dd),
            "net_dd": round(net / dd, 2) if dd > 0 else np.nan, "win_pct": round(float((usd > 0).mean()) * 100, 1),
            "worst_usd": round(float(usd.min())), "widest_stop": round(float(df.stop_pts.max()), 2),
            "capped": int(df.capped.sum())}


CAPS: dict = {}


def main():
    global CAPS
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2023-10-14")
    ap.add_argument("--end", default="2026-10-14")
    ap.add_argument("--cards", nargs="*")
    a = ap.parse_args()
    CAPS = DEP.load_stop_caps()["caps"]
    cards, _ = catalog.load()
    ids = a.cards or sorted((k for k in cards if k in CAPS), key=lambda k: (cards[k]["signal"], cards[k]["engine"], k))
    start = pd.Timestamp(a.start, tz=NY).tz_convert("UTC")
    end = pd.Timestamp(a.end, tz=NY).tz_convert("UTC")
    OUT.mkdir(parents=True, exist_ok=True)
    res_f, tr_f = OUT / "cap_results.csv", OUT / "cap_trades.csv"
    results, all_tr = [], []
    for cid in ids:
        card = cards[cid]
        pv = min(markets.get(m).point_value for m in card["markets"])
        t0 = time.time()
        try:
            by_mode = replay_card(card, start, end)
        except Exception as exc:                                  # noqa: BLE001
            print(f"{cid}: FAILED {type(exc).__name__}: {exc}", flush=True)
            continue
        line = []
        for mode, trs in by_mode.items():
            st = stats(trs, pv, start, end)
            results.append({"id": cid, "name": card["name"], "signal": card["signal"], "cap_pts": CAPS.get(cid),
                            "mode": mode, **st})
            all_tr += [{"id": cid, "mode": mode, **x} for x in trs]
            line.append(f"{mode} {st.get('trades', 0)}t ${st.get('net_usd', 0):,} dd ${st.get('max_dd_usd', 0):,}")
        print(f"{cid:30} cap {CAPS.get(cid)}  |  " + "  |  ".join(line) + f"  ({time.time() - t0:.0f}s)", flush=True)
        pd.DataFrame(results).to_csv(res_f, index=False)
        pd.DataFrame(all_tr).to_csv(tr_f, index=False)
        gc.collect()
    print(f"\nwritten: {res_f}")


if __name__ == "__main__":
    main()

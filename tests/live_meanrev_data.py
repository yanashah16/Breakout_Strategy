"""Load the price data of every Mean Reversion market from the real hub / IBKR as a new computer would (only the files of the
repository, an empty data folder). Asks for data only, sends no orders.   python tests/live_meanrev_data.py [SYM ...]"""
import json, sys, tempfile, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
import pandas as pd
from desk import markets as mkts, settings as S
from desk.grains import series as GS
from desk.grains.sessions import is_open
from desk.hub import SharedHub
from desk.meanrev import series as MS
s = S.load(); GS.DATA = Path(tempfile.mkdtemp(prefix="mr_live_")); hub = SharedHub(s.hub_url, s.hub_api_key, "pd_livetest_data", s.account_id); hub.register()
now = pd.Timestamp.now(tz="America/New_York").tz_localize(None).to_pydatetime(); bad = 0
for sym in sys.argv[1:] or [g["inst"] for g in json.loads((ROOT / "desk/meanrev/deployed.json").read_text(encoding="utf-8"))["groups"]]:
    t = time.time(); m = mkts.get(sym); b = MS.MeanRevBook(sym, mkts.front_month(m, now.date())); b.RETRY_WAIT = 2
    ok = b.warmup(hub); bad += not ok
    if ok:
        W = b.window(); d = W.groupby(MS.session_of(W.t, sym)).agg(o=("open", "first"), h=("high", "max"), l=("low", "min"), c=("close", "last"))
        jump = ((d.o - d.c.shift()).abs() / d.c.abs()).tail(120).max(); age = (pd.Timestamp.now(tz="UTC") - W.t.iloc[-1]).total_seconds() / 60 - 1
        print(f"{sym:4s} ok  {len(W):7,} rows since {b.info['since']}  last bar {age:5.0f} min old ({'open' if is_open(sym, now) else 'closed'})  price {W.close_raw.iloc[-1]:g}  sessions in 120 days {len(d.loc[d.index > d.index[-1] - pd.Timedelta(days=120)])}  biggest night gap {100 * jump:.1f} %  holes {b.info['holes'] or 'none'}  {time.time() - t:.0f} s", flush=True)
    else:
        print(f"{sym:4s} NOT READY: {b.problem}  {time.time() - t:.0f} s", flush=True)
hub._call("POST", "/algo/deregister", timeout=5, json={"algo_id": "pd_livetest_data"}); print("markets not ready:", bad)

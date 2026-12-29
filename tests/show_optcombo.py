"""The desk's pages on http://127.0.0.1:8077 with invented option trades: to look at the SPX Options page without the hub, TWS or
any real state.    python tests/show_optcombo.py [seconds]"""
import datetime as dt
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
import test_optcombo as T  # noqa: E402
import uvicorn  # noqa: E402

from desk import deployment as DEP, engine as E, settings as S  # noqa: E402
from desk.optcombo import desk as D, signals as SG  # noqa: E402
from desk.web.api import build  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="optcombo_show_"))
DEP.STATE = E.STATE = D.DIR = SG.DIR = tmp; E.DEPLOYMENTS, E.EVENTS, E.ACCOUNT = tmp / "deployments.json", tmp / "events.jsonl", tmp / "account.json"
s = S.load(); s.dry_run = False; s.account_id = "DU1234567"
eng = E.Engine(s); eng.deps.clear(); eng.hub_state.update(ok=True, ibkr=True, message="Connected")
rig = T.Rig.__new__(T.Rig); rig.now = T.at(T.TUE, "10:00"); rig.hub = T.Hub(rig)
D.Picker.start = lambda p: p._run() or p
d = D.OptComboDesk(eng, rig.hub, workers=False); d.clock = lambda: rig.now; d.make_hub = lambda: rig.hub
real, sig = d.signals, T.Signals(); sig.names = real.names; d.signals = sig; rig.d = d


def run(n):
    for _ in range(n):
        rig.now += dt.timedelta(seconds=1); d._health_next = 0
        if rig.now.second % 15 == 0: d.pickers.clear()
        d.cycle()


for c in ("es-sell-5", "nq-buy-7"):
    d.set_enabled(c, True)
for m, side in (("sp-thrust-flag", 1), ("nq-steady-flag", -1), ("mr-es-10m", -1), ("nq-big-move-flag", 1)):
    sig.now[m] = dict(id=m, side=side, opened=rig.now.isoformat()); run(25)
rig.hub.m.spot += 12; run(5); sig.now.pop("nq-steady-flag"); run(9)
u = next(u for u in d.units if u.st["member"] == "mr-es-10m"); u.not_there(u.st["main"])
sig.problem = lambda m: "loading NQ price data" if m == "nq-flatzone-15m" else ""
app = build(eng, optcombo=d)
srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8077, log_level="warning"))
threading.Thread(target=lambda: (time.sleep(float(sys.argv[1]) if len(sys.argv) > 1 else 120), setattr(srv, "should_exit", True)), daemon=True).start()


def tick():
    while True:
        with d.lock: run(1)
        time.sleep(1)


threading.Thread(target=tick, daemon=True).start(); srv.run()

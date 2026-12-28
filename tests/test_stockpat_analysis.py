"""desk/stockpat/analysis.py: missing fill prices, sold parts, New York days, the page's report."""
import datetime as dt
import json
from types import SimpleNamespace as N

from desk.stockpat import analysis as A


def row(**k):
    return {**dict(deployment="a", name="A", stock="AAPL", side="Short", shares=30, entry=332.34, exit=None, pnl=0.0, risk_usd=22.0, opened="2026-12-14T19:53:00+00:00",
                   closed="2026-12-15T03:26:28+00:00", result="Stop loss", legs=[dict(reason="sl", qty=30, level=333.08, fill=None, time="2026-12-15T03:26:28+00:00")]), **k}


def test_missing_fill_counts_at_the_stop(tmp_path):
    p = tmp_path / "j.jsonl"; p.write_text(json.dumps(row()) + "\n"); T = A.Trades(p); t = T.closed()[0]
    assert t["pnl"] == -22.2 and t["est"] and t["r"] == -1.01 and t["exit"][:10] == "2026-12-14"          # 22:26 in New York, not the 15th
    with p.open("a") as f:
        f.write(json.dumps(row(legs=[dict(reason="tp", qty=30, level=330.0, fill=330.34, time="2026-12-15T03:26:28+00:00")])) + "\n")
    assert [x["pnl"] for x in T.closed()] == [-22.2, 60.0] and not T.closed()[1]["est"]


def test_open_trade_with_a_sold_part():
    d = N(id="b", name="B", held=10, market=N(symbol="MU"), trade=N(risk=5.0), trade_px=108.0,
          meta=dict(entry_fill=100.0, opened="2026-12-28T15:00:00+00:00", exits=[dict(reason="tp", qty=20, level=106.0, fill=106.0, time="2026-12-28T16:00:00+00:00")]))
    o = A.open_row(d); assert (o["qty"], o["left"], o["pnl"], o["open"], o["r"]) == (30, 10, 120.0, 80.0, 1.6)
    cards = {k: dict(stock=s, backtest=dict(trades=100, net_usd=25000, win_pct=40, pf=1.4, net_dd=9)) for k, s in (("a", "AAPL"), ("b", "MU"))}
    now = dt.datetime(2026, 12, 28, 18, 0); c = A.Trades._row(row()); r = A.report([c], [o], cards, dict(a="A", b="B"), "all", 0, now)
    assert r["today"] == 120.0 and r["open_pl"] == 80.0 and r["stats"]["trades"] == 1 and r["stats"]["net"] == -22.2 and r["avg_r"] == -1.01 and len(r["open_list"]) == 1
    assert {x["name"]: x["bt_r"] for x in r["by_sub"]} == {"A": 0.25, "B": 0.25} and A.report([c], [o], cards, dict(a="A", b="B"), "group:MU", 7, now)["stats"]["trades"] == 0

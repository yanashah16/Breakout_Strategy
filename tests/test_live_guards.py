"""Guards added 2026-11-26 after the 2026-11-25 hub outage: no entry without a live traded-contract price,
frozen prices are dropped, the stock list keeps a removed stock out, hub failures are logged once a minute."""
from types import SimpleNamespace

import desk.deployment as DEP
from desk import hub as H
from desk import markets
from desk.logic.base import Plan
from desk.stocks import desk as SD

from test_roll_account import Logic, S, Hub, OLD   # same fakes as the roll tests


def make(tmp_path, monkeypatch):
    monkeypatch.setattr(DEP, "STATE", tmp_path)
    monkeypatch.setattr(DEP, "JOURNAL", tmp_path / "journal.jsonl")
    cfg = {"id": "x@mes", "strategy": "x", "market": "MES", "qty": [1, 2], "enabled": True, "account": "DU_B"}
    return DEP.Deployment(cfg, {"id": "x", "name": "Test", "default_qty": [1, 2]}, Logic(), markets.get("MES"),
                          Hub(), S())


def plan(px=7000.0):
    return Plan(side=1, kind="market", level=px, anchor="a", signal_time="2026-11-13T09:00:00-05:00",
                after="2026-11-13T09:05:00-05:00", final=True, session=1, stop=px - 10, tp_r=2.0, trail_r=1.0)


def test_no_entry_without_traded_contract_price(tmp_path, monkeypatch):
    d = make(tmp_path, monkeypatch)
    d.trade_px = None
    d._enter(plan(), 7000.0, "2026-11-13T14:05:00+00:00", (OLD, "202612"))
    assert d.trade is None and d.order is None and "no live price" in d.error
    d.trade_px = 7000.0                                      # prices back: the same signal enters
    d._enter(plan(), 7000.0, "2026-11-13T14:05:00+00:00", (OLD, "202612"))
    assert d.trade is not None


def test_stock_list_keeps_a_removed_stock_out(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(SD, "CONFIG", cfg)
    cfg.write_text('{"stocks": ["NVDA", "AAPL"]}')
    assert SD.StockDesk._load_cfg(None)["stocks"] == ["NVDA", "AAPL"]
    cfg.write_text("{}")                                     # no list saved yet: the defaults
    assert "BRK.B" in SD.StockDesk._load_cfg(None)["stocks"]


def test_hub_failure_logged_once_a_minute(caplog):
    h = H.Hub("http://x", "", "a", "DU")
    with caplog.at_level("WARNING", logger="desk.hub"):
        for sym in ("ES", "NQ", "GC", "ES"):
            h._warn("GET", f"/bars/{sym}", 503, '{"detail":"Data service not initialised"}')
    assert len(caplog.records) == 1

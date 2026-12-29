"""HTTP API + the static pages."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import List, Optional

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from desk import catalog as cat
from desk import describe
from desk.engine import EVENTS
from desk.store import finite, read_jsonl

STATIC = Path(__file__).resolve().parent / "static"
log = logging.getLogger("desk.web")


class SafeJSON(JSONResponse):
    """NaN / inf are not valid JSON: send them as null instead of failing the whole response."""
    def render(self, content) -> bytes:
        try:
            return super().render(content)
        except ValueError:                      # a NaN / inf somewhere in the payload
            log.warning("API response held NaN/inf values; sent them as null")
            return json.dumps(finite(content), ensure_ascii=False, allow_nan=False,
                              separators=(",", ":")).encode("utf-8")


class AddReq(BaseModel):
    strategy: str
    market: str
    qty: List[int]
    account: Optional[str] = None
    expiry: Optional[str] = None


class AccountReq(BaseModel):
    account: str


class RatioReq(BaseModel):
    ratio: float


class ExpiryReq(BaseModel):
    expiry: str
    move_trade: bool = True


class QtyReq(BaseModel):
    qty: List[int]


class EnableReq(BaseModel):
    on: bool
    mode: Optional[str] = "after_trade"


class AttentionReq(BaseModel):
    how: str


class RiskReq(BaseModel):
    usd: float


class RowRiskReq(BaseModel):
    usd: Optional[float] = None          # None = use the desk default


class ManyReq(BaseModel):
    ids: List[str]
    on: bool


class LimitsReq(BaseModel):
    default_risk_usd: Optional[float] = None
    max_position_usd: Optional[float] = None
    max_exposure_usd: Optional[float] = None
    max_stock_pct: Optional[float] = None


def build(engine, stocks=None, stockpat=None, premium=None, grains=None, meanrev=None,
          optcombo=None) -> FastAPI:
    app = FastAPI(title="Pattern Desk", docs_url=None, redoc_url=None, default_response_class=SafeJSON)

    @app.middleware("http")
    async def no_cache(request, call_next):        # the browser always loads the current page code
        resp = await call_next(request)
        if not request.url.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    def run(fn, *a):
        try:
            return fn(*a)
        except KeyError as exc:
            raise HTTPException(404, f"not found: {exc}")
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/api/state")
    def state():
        return describe.snapshot(engine)

    @app.get("/api/catalog")
    def catalog():
        cards = sorted(engine.cards.values(), key=lambda c: (c["family"], c.get("experimental", False), c["name"]))
        return {"strategies": [cat.public(c) for c in cards], "problems": engine.problems}

    @app.get("/api/history")
    def history():
        return {"trades": describe.history()}

    @app.get("/api/events")
    def events():
        return {"events": list(reversed(read_jsonl(EVENTS, 100)))}

    @app.post("/api/deployments")
    def add(req: AddReq):
        return {"id": run(engine.add, req.strategy, req.market, req.qty, req.account, req.expiry)}

    @app.get("/api/accounts")
    def accounts():
        a = engine.accounts()
        if a is None:
            return {"accounts": [], "managed": [], "default": engine.s.account_id,
                    "error": "The Trading Hub cannot list the accounts right now."}
        rows = [{"account": r.get("account"), "net_liquidation": r.get("net_liquidation"),
                 "available_funds": r.get("available_funds")} for r in a.get("accounts") or []]
        return {"accounts": rows, "managed": a.get("managed") or [r["account"] for r in rows],
                "default": engine.s.account_id}

    @app.get("/api/roll")
    def roll_status():
        with engine.lock:
            return {"ratio": engine.rolls.ratio, "instruments": engine.roll_status()}

    @app.post("/api/roll/ratio")
    def roll_ratio(req: RatioReq):
        return {"ratio": run(engine.set_roll_ratio, req.ratio)}

    @app.post("/api/roll/check")
    def roll_check():
        with engine.lock:
            return {"instruments": engine.check_volumes_now()}

    @app.get("/api/months/{market}")
    def months(market: str):
        return {"months": run(engine.month_choices, market.upper())}

    @app.post("/api/accounts/all")
    def account_all(req: AccountReq):
        return run(engine.set_all_accounts, req.account)

    @app.post("/api/deployments/{did}/account")
    def account(did: str, req: AccountReq):
        run(engine.set_account, did, req.account)
        return {"ok": True}

    @app.post("/api/deployments/{did}/expiry")
    def expiry(did: str, req: ExpiryReq):
        return {"ok": True, "message": run(engine.set_expiry, did, req.expiry, req.move_trade)}

    @app.post("/api/deployments/{did}/roll")
    def roll(did: str):
        return {"ok": True, "message": run(engine.roll_next, did)}

    @app.delete("/api/deployments/{did}")
    def remove(did: str):
        run(engine.remove, did)
        return {"ok": True}

    @app.post("/api/deployments/{did}/qty")
    def qty(did: str, req: QtyReq):
        run(engine.set_qty, did, req.qty)
        return {"ok": True}

    @app.post("/api/deployments/{did}/enable")
    def enable(did: str, req: EnableReq):
        run(engine.set_enabled, did, req.on, req.mode or "after_trade")
        return {"ok": True}

    @app.post("/api/deployments/{did}/close")
    def close(did: str):
        run(engine.close_trade, did)
        return {"ok": True}

    @app.post("/api/deployments/{did}/attention")
    def attention(did: str, req: AttentionReq):
        if req.how not in ("correct", "closed_by_hand"):
            raise HTTPException(400, "how must be correct | closed_by_hand")
        run(engine.resolve_attention, did, req.how)
        return {"ok": True}

    @app.post("/api/close-everything")
    def close_everything():
        engine.close_everything()
        if stocks is not None:
            stocks.close_all()
        if stockpat is not None:
            stockpat.close_all()
        if premium is not None:
            premium.close_all()
        if grains is not None:
            grains.close_all()
        if meanrev is not None:
            meanrev.close_all()
        if optcombo is not None:
            optcombo.close_all()
        return {"ok": True}

    # ---------------------------------------------------------------- US stocks (desk/stocks)
    def _stocks():
        if stocks is None:
            raise HTTPException(503, "the stock desk is not running")
        return stocks

    @app.get("/api/stocks/state")
    def stocks_state():
        return _stocks().snapshot()

    @app.get("/api/stocks/history")
    def stocks_history():
        return {"trades": _stocks().history()}

    @app.post("/api/stocks/copies/{cid}/enable")
    def stocks_enable(cid: str, req: EnableReq):
        run(_stocks().set_enabled, cid, req.on, req.mode or "after_trade")
        return {"ok": True}

    @app.post("/api/stocks/copies/{cid}/capital")
    def stocks_capital(cid: str, req: RiskReq):
        run(_stocks().set_capital, cid, req.usd)
        return {"ok": True}

    @app.post("/api/stocks/exposure")
    def stocks_exposure(req: RiskReq):
        run(_stocks().set_exposure, req.usd)
        return {"ok": True}

    @app.post("/api/stocks/positions/{bid}/close")
    def stocks_close(bid: str):
        run(_stocks().close_trade, bid)
        return {"ok": True}

    @app.post("/api/stocks/positions/{bid}/attention")
    def stocks_attention(bid: str, req: AttentionReq):
        if req.how not in ("correct", "closed_by_hand"):
            raise HTTPException(400, "how must be correct | closed_by_hand")
        run(_stocks().resolve_attention, bid, req.how)
        return {"ok": True}

    @app.post("/api/stocks/close-all")
    def stocks_close_all():
        _stocks().close_all()
        return {"ok": True}

    # ---------------------------------------------------------------- Grains (desk/grains), Mean Reversion (desk/meanrev)
    def _book_page(base: str, desk, title: str):
        """the routes of a page with combined strategies: both desks are the same kind"""
        def _d():
            if desk is None:
                raise HTTPException(503, f"the {title} desk is not running")
            return desk

        @app.get(f"/api/{base}/state", name=f"{base}_state")
        def b_state():
            return _d().state()

        @app.get(f"/api/{base}/analysis", name=f"{base}_analysis")
        def b_analysis(scope: str = "all", days: int = 0):
            return run(_d().analysis, scope, max(0, days))

        @app.post(f"/api/{base}/groups/{{gid}}/enable", name=f"{base}_enable")
        def b_enable(gid: str, body: dict = Body(...)):
            run(_d().set_enabled, gid, bool(body.get("enabled")))
            return {"ok": True}

        @app.post(f"/api/{base}/enable-all", name=f"{base}_enable_all")
        def b_enable_all(body: dict = Body(...)):
            run(_d().set_all, bool(body.get("enabled")))
            return {"ok": True}

        @app.post(f"/api/{base}/subs/{{sid}}/enable", name=f"{base}_sub")
        def b_sub(sid: str, body: dict = Body(...)):
            run(_d().set_sub, sid, bool(body.get("enabled")))
            return {"ok": True}

        @app.post(f"/api/{base}/groups/{{gid}}/risk", name=f"{base}_risk")
        def b_risk(gid: str, body: dict = Body(...)):
            run(_d().set_risk, gid, body.get("risk_usd"))
            return {"ok": True}

        @app.post(f"/api/{base}/groups/{{gid}}/close", name=f"{base}_close")
        def b_close(gid: str):
            run(_d().close, gid)
            return {"ok": True}

        @app.post(f"/api/{base}/close-all", name=f"{base}_close_all")
        def b_close_all():
            _d().close_all()
            return {"ok": True}

    _book_page("grains", grains, "Grains")
    _book_page("meanrev", meanrev, "Mean Reversion")

    # ---------------------------------------------------------------- Stock Patterns (desk/stockpat)
    def _sp():
        if stockpat is None:
            raise HTTPException(503, "the Stock Patterns desk is not running")
        return stockpat

    @app.get("/api/stockpat/state")
    def sp_state():
        return _sp().snapshot()

    @app.get("/api/stockpat/history")
    def sp_history():
        return {"trades": _sp().history()}

    @app.get("/api/stockpat/analysis")
    def sp_analysis(scope: str = "all", days: int = 0):
        return run(_sp().analysis, scope, max(0, days))

    @app.get("/api/stockpat/about/{did}")
    def sp_about(did: str):
        return run(_sp().about, did)

    @app.post("/api/stockpat/rows/{did}/enable")
    def sp_enable(did: str, req: EnableReq):
        if (req.mode or "after_trade") not in ("after_trade", "close_now"):
            raise HTTPException(400, "mode must be after_trade | close_now")
        run(_sp().set_enabled, did, req.on, req.mode or "after_trade")
        return {"ok": True}

    @app.post("/api/stockpat/rows/{did}/risk")
    def sp_risk(did: str, req: RowRiskReq):
        run(_sp().set_risk, did, req.usd)
        return {"ok": True}

    @app.post("/api/stockpat/enable-many")
    def sp_many(req: ManyReq):
        run(_sp().set_many, req.ids, req.on)
        return {"ok": True}

    @app.post("/api/stockpat/limits")
    def sp_limits(req: LimitsReq):
        run(_sp().set_limits, req.default_risk_usd, req.max_position_usd, req.max_exposure_usd, req.max_stock_pct)
        return {"ok": True}

    @app.post("/api/stockpat/positions/{did}/close")
    def sp_close(did: str):
        run(_sp().close_trade, did)
        return {"ok": True}

    @app.post("/api/stockpat/positions/{did}/attention")
    def sp_attention(did: str, req: AttentionReq):
        if req.how not in ("correct", "closed_by_hand"):
            raise HTTPException(400, "how must be correct | closed_by_hand")
        run(_sp().resolve_attention, did, req.how)
        return {"ok": True}

    @app.post("/api/stockpat/close-all")
    def sp_close_all():
        _sp().close_all()
        return {"ok": True}

    # ---------------------------------------------------------------- Premium Breakout (desk/premium)
    def _pb():
        if premium is None:
            raise HTTPException(503, "Premium Breakout is not running")
        return premium

    @app.get("/api/premium/state")
    def pb_state():
        return _pb().snapshot()

    @app.get("/api/premium/history")
    def pb_history():
        return {"trades": _pb().history()}

    @app.post("/api/premium/rows")
    def pb_add(cfg: dict):
        return {"id": run(_pb().add, cfg)}

    @app.post("/api/premium/rows/{bid}")
    def pb_edit(bid: str, cfg: dict):
        return {"ok": True, "message": run(_pb().edit, bid, cfg)}

    @app.delete("/api/premium/rows/{bid}")
    def pb_remove(bid: str):
        run(_pb().remove, bid)
        return {"ok": True}

    @app.post("/api/premium/rows/{bid}/enable")
    def pb_enable(bid: str, req: EnableReq):
        if (req.mode or "after_trade") not in ("after_trade", "close_now"):
            raise HTTPException(400, "mode must be after_trade | close_now")
        run(_pb().set_enabled, bid, req.on, req.mode or "after_trade")
        return {"ok": True}

    @app.post("/api/premium/rows/{bid}/close")
    def pb_close(bid: str):
        run(_pb().close_trade, bid)
        return {"ok": True}

    @app.post("/api/premium/rows/{bid}/attention")
    def pb_attention(bid: str, req: AttentionReq):
        if req.how not in ("correct", "closed_by_hand"):
            raise HTTPException(400, "how must be correct | closed_by_hand")
        run(_pb().resolve_attention, bid, req.how)
        return {"ok": True}

    @app.post("/api/premium/close-all")
    def pb_close_all():
        _pb().close_all()
        return {"ok": True}

    @app.post("/api/reload")
    def reload():
        return {"problems": engine.reload_catalog()}

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def page_strategies():
        return FileResponse(STATIC / "index.html")

    @app.get("/zones")
    def page_zones():
        return FileResponse(STATIC / "zones.html")

    @app.get("/grains")
    def page_grains():
        return FileResponse(STATIC / "grains.html")

    @app.get("/mean-reversion")
    def page_meanrev():
        return FileResponse(STATIC / "meanrev.html")

    @app.get("/live")
    def page_live():
        return FileResponse(STATIC / "live.html")

    @app.get("/history")
    def page_history():
        return FileResponse(STATIC / "history.html")

    @app.get("/stocks")
    def page_stocks():                          # the old stock page: its strategies are retired
        return RedirectResponse("/stock-patterns")

    @app.get("/stock-patterns")
    def page_stock_patterns():
        return FileResponse(STATIC / "stockpat.html")

    # ---------------------------------------------------------------- SPX Options (desk/optcombo)
    def _oc():
        if optcombo is None:
            raise HTTPException(503, "SPX Options is not running")
        return optcombo

    @app.get("/api/spx-options/state")
    def oc_state():
        return _oc().snapshot()

    @app.get("/api/spx-options/history")
    def oc_history():
        return {"trades": _oc().history()}

    @app.post("/api/spx-options/rows/{cid}")
    def oc_edit(cid: str, cfg: dict):
        return {"ok": True, "message": run(_oc().edit, cid, cfg)}

    @app.post("/api/spx-options/rows/{cid}/enable")
    def oc_enable(cid: str, req: EnableReq):
        if (req.mode or "after_trade") not in ("after_trade", "close_now"):
            raise HTTPException(400, "mode must be after_trade | close_now")
        run(_oc().set_enabled, cid, req.on, req.mode or "after_trade")
        return {"ok": True}

    @app.post("/api/spx-options/rows/{cid}/close")
    def oc_close(cid: str):
        run(_oc().close_combo, cid)
        return {"ok": True}

    @app.post("/api/spx-options/trades/{uid}/close")
    def oc_close_trade(uid: str):
        run(_oc().close_unit, uid)
        return {"ok": True}

    @app.post("/api/spx-options/trades/{uid}/attention")
    def oc_attention(uid: str, req: AttentionReq):
        if req.how not in ("correct", "closed_by_hand"):
            raise HTTPException(400, "how must be correct | closed_by_hand")
        run(_oc().resolve_attention, uid, req.how)
        return {"ok": True}

    @app.post("/api/spx-options/close-all")
    def oc_close_all():
        _oc().close_all()
        return {"ok": True}

    @app.get("/spx-options")
    def page_spx_options():
        return FileResponse(STATIC / "spxoptions.html")

    @app.get("/premium-breakout")
    def page_premium():
        return FileResponse(STATIC / "premium.html")

    return app

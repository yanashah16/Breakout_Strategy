"""
Start Pattern Desk:   python -m desk.main      (or double-click start.bat)
Then open http://127.0.0.1:8002

Logs: logs/  (see desk/logsetup.py - desk-, errors-, events-, heartbeat- files per New York day).
"""
from __future__ import annotations

import logging
import os
import signal
import sys

import uvicorn

from desk import logsetup
from desk import settings as S


def main():
    os.chdir(S.ROOT)
    s = S.load()
    logsetup.setup(S.LOGS, retention_days=s.log_retention_days, level=s.log_level, console=s.log_console,
                   root=S.ROOT)
    log = logging.getLogger("desk")

    def _on_signal(signum, _frame):
        log.warning(f"signal {signal.Signals(signum).name} received - stopping")
        raise KeyboardInterrupt

    for sig in (signal.SIGTERM, getattr(signal, "SIGBREAK", None)):
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    log.info(f"Pattern Desk starting - account {s.account_id}, hub {s.hub_url}, page http://{s.host}:{s.port}"
             + (" - DRY RUN (no orders are sent)" if s.dry_run else " - LIVE ORDERS"))
    reason = "normal stop"
    stocks = engine = stockpat = premium = grains = meanrev = optcombo = None
    try:
        from desk.engine import Engine
        from desk.web.api import build
        engine = Engine(s)
        for p in engine.problems:
            log.warning(f"catalog: {p}")
        log.info(f"{len(engine.cards)} strategies in the catalog, {len(engine.deps)} rows, "
                 f"{sum(1 for d in engine.deps.values() if d.enabled)} switched on: "
                 + ", ".join(sorted(d.id for d in engine.deps.values() if d.enabled)))
        engine.start()
        from desk.stocks.desk import StockDesk
        stocks = StockDesk(engine)
        stocks.start()
        busy = [b.id for b in stocks.bots.values() if b.busy]
        log.info(f"Old stock strategies (retired): {len(busy)} position(s) still managed until they close"
                 + (f": {', '.join(busy)}" if busy else ""))
        from desk.stockpat.desk import StockPatternDesk
        stockpat = StockPatternDesk(engine, legacy=stocks)
        for p in stockpat.problems:
            log.warning(f"stock patterns: {p}")
        stockpat.start()
        log.info(f"Stock Patterns: {len(stockpat.deps)} strategies, "
                 f"{sum(1 for d in stockpat.deps.values() if d.enabled)} switched on")
        from desk.premium.desk import PremiumDesk
        premium = PremiumDesk(engine)
        for p in premium.problems:
            log.warning(f"premium breakout: {p}")
        premium.start()
        log.info(f"Premium Breakout: {len(premium.bots)} instance(s), "
                 f"{sum(1 for b in premium.bots.values() if b.cfg['enabled'])} switched on")
        from desk.grains.desk import GrainDesk
        grains = GrainDesk(engine)
        grains.start()
        log.info(f"Grains: {len(grains.groups)} combined strategies ({len(grains.runners)} sub-strategies), "
                 f"{sum(1 for g in grains.cfg['groups'].values() if g.get('enabled'))} switched on")
        from desk.meanrev.desk import MeanRevDesk
        meanrev = MeanRevDesk(engine)
        meanrev.start()
        log.info(f"Mean Reversion: {len(meanrev.groups)} markets ({len(meanrev.runners)} strategies), "
                 f"{sum(1 for g in meanrev.cfg['groups'].values() if g.get('enabled'))} switched on")
        from desk.optcombo.desk import OptComboDesk
        optcombo = OptComboDesk(engine, premium=premium)
        premium.others = (optcombo,)
        for p in optcombo.problems:
            log.warning(f"SPX options: {p}")
        optcombo.start()
        log.info(f"SPX Options: {len(optcombo.defs)} strategies, {sum(1 for c in optcombo.cfg.values() if c['enabled'])} switched on, "
                 f"{len(optcombo.units)} open trade(s)")
        logsetup.start_heartbeat(engine, stocks, s.heartbeat_seconds, s.log_retention_days, stockpat=stockpat,
                                 premium=premium, optcombo=optcombo)
        app = build(engine, stocks, stockpat, premium, grains, meanrev, optcombo)
        uvicorn.run(app, host=s.host, port=s.port, log_level="warning")
    except KeyboardInterrupt:
        reason = "stopped by Ctrl+C / signal"
    except SystemExit as exc:
        reason = f"exit {exc.code}"
        raise
    except BaseException:
        reason = "CRASH"
        log.critical("Pattern Desk crashed", exc_info=True)
        raise
    finally:
        try:
            if optcombo is not None:
                optcombo.stop()
            if meanrev is not None:
                meanrev.stop()
            if grains is not None:
                grains.stop()
            if premium is not None:
                premium.stop()
            if stockpat is not None:
                stockpat.stop()
            if stocks is not None:
                stocks.stop()
            if engine is not None:
                engine.stop()
        except Exception:  # noqa: BLE001
            log.error("error while stopping", exc_info=True)
        logsetup.shutdown(reason)


if __name__ == "__main__":
    sys.exit(main())

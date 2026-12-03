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
    stocks = engine = None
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
        log.info(f"Stocks: {len(stocks.bots)} stock rows, copies on: "
                 f"{[c for c in stocks.cfg['copies'] if stocks.enabled(c)] or 'none'}")
        logsetup.start_heartbeat(engine, stocks, s.heartbeat_seconds, s.log_retention_days)
        app = build(engine, stocks)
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
            if stocks is not None:
                stocks.stop()
            if engine is not None:
                engine.stop()
        except Exception:  # noqa: BLE001
            log.error("error while stopping", exc_info=True)
        logsetup.shutdown(reason)


if __name__ == "__main__":
    sys.exit(main())

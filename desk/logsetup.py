"""Pattern Desk logging - everything needed to find out the next morning what happened overnight.

Files in logs/ (one set per New York calendar day, whatever time zone the server runs in):

  desk-YYYY-MM-DD.log         every INFO+ line, human-readable, New York time
  errors-YYYY-MM-DD.log       WARNING+ only, with full tracebacks - read this first
  events-YYYY-MM-DD.jsonl     every line as JSON (time, level, logger, thread, row id, message, traceback)
                              - for scripts: tools/log_report.py reads it
  heartbeat-YYYY-MM-DD.jsonl  one snapshot per minute: hub / IBKR links, how old each market's price is,
                              open trades + P&L, armed entries, warming, attention, problems, stocks,
                              threads, memory. A gap between two lines = the process was frozen,
                              killed or the computer slept.
  faults.log                  hard crashes and hangs (Python faulthandler: segfault, deadlock dump)
  .running                    exists while the desk runs; still there at the next start = the last run
                              did not stop cleanly (crash, kill, power loss, sleep) - logged as an ERROR.

Every file is written line by line and flushed at once, so a crash loses nothing. Files older than
logging.retention_days (settings.yaml, default 60) are deleted at the day change.
Uncaught exceptions in any thread are logged as CRITICAL with their traceback.
"""
from __future__ import annotations

import datetime as dt
import faulthandler
import json
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
_ROW = re.compile(r"^\[([^\]]+)\]")
_KINDS = ("desk", "errors", "events", "heartbeat")
log = logging.getLogger("desk.logs")

_state = {"dir": None, "fault_file": None, "heartbeat": None}


def ny_now() -> dt.datetime:
    return dt.datetime.now(NY)


def ny_day(ts: Optional[float] = None) -> str:
    return dt.datetime.fromtimestamp(ts if ts is not None else time.time(), NY).strftime("%Y-%m-%d")


# ============================================================================ formatters
class NYFormatter(logging.Formatter):
    """Text lines with a New York time stamp."""

    def formatTime(self, record, datefmt=None):
        return dt.datetime.fromtimestamp(record.created, NY).strftime(datefmt or "%Y-%m-%d %H:%M:%S")


class JsonFormatter(logging.Formatter):
    """One JSON object per record."""

    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()
        m = _ROW.match(msg)
        d = {"t": dt.datetime.fromtimestamp(record.created, NY).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
             "utc": dt.datetime.fromtimestamp(record.created, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
             "level": record.levelname, "logger": record.name, "thread": record.threadName,
             "row": m.group(1) if m else None, "msg": msg}
        if record.exc_info:
            d["exc"] = "".join(traceback.format_exception(*record.exc_info))
        elif record.stack_info:
            d["exc"] = record.stack_info
        return json.dumps(d, ensure_ascii=False, default=str)


# ============================================================================ handler
class DailyFileHandler(logging.Handler):
    """Writes to <dir>/<kind>-<New York date>.<ext>; switches file at New York midnight, flushes every
    line, and deletes this kind's files older than `keep_days` at each switch."""

    def __init__(self, folder: Path, kind: str, ext: str = "log", keep_days: int = 60, level=logging.NOTSET):
        super().__init__(level)
        self.folder, self.kind, self.ext, self.keep_days = Path(folder), kind, ext, keep_days
        self._day: Optional[str] = None
        self._fh = None

    def path_for(self, day: str) -> Path:
        return self.folder / f"{self.kind}-{day}.{self.ext}"

    def _open(self, day: str):
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
        self.folder.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path_for(day), "a", encoding="utf-8")
        self._day = day
        self._prune()

    def _prune(self):
        if self.keep_days <= 0:
            return
        cutoff = (ny_now() - dt.timedelta(days=self.keep_days)).strftime("%Y-%m-%d")
        for f in self.folder.glob(f"{self.kind}-*.{self.ext}"):
            day = f.stem[len(self.kind) + 1:]
            if len(day) == 10 and day < cutoff:
                try:
                    f.unlink()
                except OSError:
                    pass

    def write_line(self, line: str, created: Optional[float] = None):
        day = ny_day(created)
        if day != self._day or self._fh is None:
            self._open(day)
        self._fh.write(line + "\n")
        self._fh.flush()

    def emit(self, record: logging.LogRecord):
        try:
            self.write_line(self.format(record), record.created)
        except Exception:            # never let logging take the desk down
            self.handleError(record)

    def close(self):
        self.acquire()
        try:
            if self._fh:
                self._fh.close()
                self._fh = None
        finally:
            self.release()
        super().close()


# ============================================================================ setup
def _git_version(root: Path) -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True,
                             text=True, timeout=5).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root,
                               capture_output=True, text=True, timeout=5).stdout.strip()
        return (sha or "unknown") + (f" + {len(dirty.splitlines())} changed file(s)" if dirty else "")
    except Exception:
        return "unknown (git not available)"


def _excepthooks():
    def sys_hook(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logging.getLogger("desk.crash").critical("UNCAUGHT EXCEPTION (main thread)", exc_info=(exc_type, exc, tb))

    def thread_hook(args):
        if args.exc_type is SystemExit:
            return
        logging.getLogger("desk.crash").critical(
            f"UNCAUGHT EXCEPTION in thread '{args.thread.name if args.thread else '?'}' - that thread has stopped",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    sys.excepthook = sys_hook
    threading.excepthook = thread_hook


def setup(logs_dir: Path, retention_days: int = 60, level: str = "INFO", console: bool = True,
          root: Optional[Path] = None):
    """Install the handlers. Call once at start, before anything else logs."""
    logs_dir = Path(logs_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)
    _state["dir"] = logs_dir
    text = NYFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    text_thread = NYFormatter("%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
                              "%Y-%m-%d %H:%M:%S")

    handlers = []
    main = DailyFileHandler(logs_dir, "desk", "log", retention_days, logging.INFO)
    main.setFormatter(text)
    handlers.append(main)
    errors = DailyFileHandler(logs_dir, "errors", "log", retention_days, logging.WARNING)
    errors.setFormatter(text_thread)
    handlers.append(errors)
    events = DailyFileHandler(logs_dir, "events", "jsonl", retention_days, logging.INFO)
    events.setFormatter(JsonFormatter())
    handlers.append(events)
    if console:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(text)
        handlers.append(sh)

    rootlog = logging.getLogger()
    rootlog.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    rootlog.handlers = handlers
    logging.captureWarnings(True)
    for noisy in ("uvicorn.access", "urllib3", "numba", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _excepthooks()
    try:
        _state["fault_file"] = open(logs_dir / "faults.log", "a", encoding="utf-8")
        _state["fault_file"].write(f"\n===== {ny_now():%Y-%m-%d %H:%M:%S} NY  pid {os.getpid()} started =====\n")
        _state["fault_file"].flush()
        faulthandler.enable(file=_state["fault_file"], all_threads=True)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"faulthandler not enabled: {exc}")

    _check_last_run(logs_dir)
    log.info("=" * 70)
    log.info(f"Pattern Desk process start - pid {os.getpid()}, host {socket.gethostname()}, "
             f"{platform.system()} {platform.release()}, Python {platform.python_version()}")
    log.info(f"code version {_git_version(root or logs_dir.parent)}; machine time zone "
             f"{time.tzname[0]} (UTC{time.strftime('%z')}); logs: {logs_dir} (kept {retention_days} days)")


def _check_last_run(logs_dir: Path):
    marker = logs_dir / ".running"
    if marker.exists():
        try:
            info = json.loads(marker.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            info = {}
        last = _last_heartbeat(logs_dir)
        log.error("PREVIOUS RUN DID NOT STOP CLEANLY (crash, killed, power loss or sleep) - "
                  f"started {info.get('started', '?')} pid {info.get('pid', '?')}, "
                  f"last heartbeat {last or 'none'}. Check errors-*.log and faults.log around that time.")
    marker.write_text(json.dumps({"pid": os.getpid(), "started": f"{ny_now():%Y-%m-%d %H:%M:%S}"}),
                      encoding="utf-8")


def _last_heartbeat(logs_dir: Path) -> Optional[str]:
    files = sorted(logs_dir.glob("heartbeat-*.jsonl"))
    for f in reversed(files):
        try:
            with open(f, "rb") as fh:
                fh.seek(max(0, f.stat().st_size - 4000))
                lines = [x for x in fh.read().decode("utf-8", "replace").splitlines() if x.strip()]
            if lines:
                return json.loads(lines[-1]).get("t")
        except Exception:  # noqa: BLE001
            continue
    return None


def shutdown(reason: str = "normal stop"):
    """Clean stop: remove the .running marker so the next start does not report a crash."""
    hb = _state.get("heartbeat")
    if hb:
        hb.stop()
    log.info(f"Pattern Desk process stop ({reason})")
    d = _state.get("dir")
    if d:
        try:
            (d / ".running").unlink()
        except OSError:
            pass
    f = _state.get("fault_file")
    if f:
        try:
            faulthandler.disable()
            f.write(f"===== {ny_now():%Y-%m-%d %H:%M:%S} NY  pid {os.getpid()} stopped ({reason}) =====\n")
            f.close()
        except Exception:  # noqa: BLE001
            pass
    logging.shutdown()


# ============================================================================ heartbeat
def _memory_mb() -> Optional[float]:
    try:
        import psutil  # optional
        return round(psutil.Process().memory_info().rss / 1e6, 1)
    except Exception:  # noqa: BLE001
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class PMC(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            k32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                return None
            return round(pmc.WorkingSetSize / 1e6, 1)
        except Exception:  # noqa: BLE001
            return None
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1000, 1)
    except Exception:  # noqa: BLE001
        pass
    return None


class Heartbeat:
    """Every `every` seconds one JSON line to heartbeat-<day>.jsonl, plus WARNING / ERROR lines in the
    normal log when something changes for the worse (hub / IBKR down, a market's price stale, an engine
    cycle stuck, the clock jumped = the machine slept or the process froze)."""

    def __init__(self, engine, stocks, logs_dir: Path, every: float = 60.0, retention_days: int = 60, stockpat=None,
                 premium=None, optcombo=None):
        self.engine, self.stocks, self.every = engine, stocks, max(10.0, float(every))
        self.stockpat = stockpat
        self.premium = premium
        self.optcombo = optcombo
        self.out = DailyFileHandler(logs_dir, "heartbeat", "jsonl", retention_days)
        self.running = False
        self.last_wall = None
        self.hub_bad_since = None
        self.hub_bad_logged = 0.0
        self.prev_hub = None
        self.stale_logged = {}

    def start(self):
        self.running = True
        threading.Thread(target=self._run, name="heartbeat", daemon=True).start()

    def stop(self):
        self.running = False

    def _run(self):
        while self.running:
            t0 = time.time()
            try:
                self.beat()
            except Exception:  # noqa: BLE001
                log.error("heartbeat failed:\n" + traceback.format_exc())
            time.sleep(max(1.0, self.every - (time.time() - t0)))

    def beat(self):
        now = time.time()
        if self.last_wall is not None and now - self.last_wall > 3 * self.every:
            log.error(f"HEARTBEAT GAP: {now - self.last_wall:.0f} s since the last heartbeat (expected "
                      f"{self.every:.0f} s) - the computer slept, the clock jumped or the process was frozen")
        self.last_wall = now

        e = self.engine
        rec = {"t": f"{ny_now():%Y-%m-%d %H:%M:%S}", "pid": os.getpid(),
               "threads": sorted(t.name for t in threading.enumerate()), "mem_mb": _memory_mb()}
        cyc = getattr(e, "last_cycle_wall", None)
        rec["engine_cycle_age_s"] = None if cyc is None else round(now - cyc, 1)
        if cyc is not None and now - cyc > 60:
            log.error(f"ENGINE STUCK: no engine cycle for {now - cyc:.0f} s (normally every "
                      f"{e.s.tick_seconds:g} s) - stops / targets / entries are not being handled")

        # never wait long for the engine: a slow engine cycle used to stop the heartbeat with it (2026-12-01:
        # 452 s "HEARTBEAT GAP"s that were really one slow cycle, not a frozen process)
        got = e.lock.acquire(timeout=5) if hasattr(e, "lock") else True
        try:
            if not got:
                rec["engine_busy"] = True
                raise TimeoutError("engine busy for 5 s - snapshot skipped")
            from desk import describe
            snap = describe.snapshot(e)
            hub = snap["hub"]
            rec["hub"] = {"ok": hub.get("ok"), "ibkr": hub.get("ibkr"), "message": hub.get("message")}
            rec["data_age_s"] = {s: v.get("age") for s, v in snap["data"].items()}
            rec["data_not_ready"] = sorted(s for s, v in snap["data"].items() if not v.get("ready"))
            rec["warming"] = snap["warming"]
            rec["open"] = [{"id": r.get("id"), "side": r.get("side"), "qty": r.get("qty"),
                            "entry": r.get("entry"), "stop": r.get("stop"), "pnl": r.get("pnl")}
                           for r in snap["live"]]
            rec["armed"] = [r.get("id") for r in snap["armed"]]
            rec["attention"] = [f"{a['id']}: {a['text']}" for a in snap["attention"]]
            rec["problems"] = snap["problems"]
            rec["summary"] = snap["summary"]
            self._watch_hub(hub, now)
            self._watch_data(snap, now)
        except Exception as exc:  # noqa: BLE001
            rec["engine_error"] = repr(exc)
        finally:
            if got and hasattr(e, "lock"):
                e.lock.release()

        if self.stocks is not None:
            try:
                ss = self.stocks.snapshot()
                rec["stocks"] = {"open": [{"id": p.get("id"), "held": p.get("held"), "upnl": p.get("upnl"),
                                           "attention": p.get("attention")}
                                          for p in ss["positions"]],
                                 "exposure": ss.get("exposure"),
                                 "feeds_not_ready": sorted(s for s, f in ss["feeds"].items() if not f.get("ready")),
                                 "failed": ss.get("failed"),
                                 "copies_on": [c["id"] for c in ss["copies"] if c["enabled"]]}
            except Exception as exc:  # noqa: BLE001
                rec["stocks_error"] = repr(exc)
        sp = self.stockpat
        if sp is not None:
            cyc = getattr(sp, "last_cycle_wall", 0.0) or None
            if cyc is not None and now - cyc > 60:
                log.error(f"STOCK PATTERNS STUCK: no cycle for {now - cyc:.0f} s - stock stops / entries are not handled")
            got = sp.lock.acquire(timeout=5)
            try:
                if not got:
                    raise TimeoutError("stock patterns desk busy for 5 s - snapshot skipped")
                on = [d.id for d in sp.deps.values() if d.enabled]
                rec["stockpat"] = {
                    "cycle_age_s": None if cyc is None else round(now - cyc, 1), "on": len(on),
                    "open": [{"id": d.id, "held": d.held, "stop": (d.trade.stop0 if d.trade else None),
                              "px": d.trade_px, "attention": d.attention or None}
                             for d in sp.deps.values() if d.trade or d.held],
                    "armed": [d.id for d in sp.deps.values() if d.plans],
                    "books": {s: {"ready": b.ready, "candles": len(b.df), "delayed": b.delayed,
                                  "price_age_s": round(time.monotonic() - b.price_at, 0) if b.price_at else None}
                              for s, b in sp.books.items()},
                    "warming": sorted(sp._warming), "failed": dict(sp._failed),
                    "errors": {d.id: d.error for d in sp.deps.values() if d.error}}
            except Exception as exc:  # noqa: BLE001
                rec["stockpat_error"] = repr(exc)
            finally:
                if got:
                    sp.lock.release()
        pr = self.premium
        if pr is not None:
            cyc = pr.last_cycle_wall or None
            if cyc is not None and now - cyc > 60:
                log.error(f"PREMIUM BREAKOUT STUCK: no cycle for {now - cyc:.0f} s - stops / entries are not handled")
            got = pr.lock.acquire(timeout=5)
            try:
                if not got:
                    raise TimeoutError("premium breakout busy for 5 s - snapshot skipped")
                ss = pr.snapshot()
                rec["premium"] = {"hub": ss["hub"], "feeds": ss["feeds"],
                                  "rows": [{"id": r["id"], "on": r["enabled"], "status": r["status"]["text"],
                                            "pos": r["pos"], "sides": r["sides"], "attention": r["attention"] or None,
                                            "error": r["error"] or None} for r in ss["rows"]]}
            except Exception as exc:  # noqa: BLE001
                rec["premium_error"] = repr(exc)
            finally:
                if got:
                    pr.lock.release()
        oc = self.optcombo
        if oc is not None:
            cyc = oc.last_cycle_wall or None
            if cyc is not None and now - cyc > 60:
                log.error(f"SPX OPTIONS STUCK: no cycle for {now - cyc:.0f} s - option trades are not handled")
            got = oc.lock.acquire(timeout=5)
            try:
                if not got:
                    raise TimeoutError("SPX options desk busy for 5 s - snapshot skipped")
                rec["optcombo"] = {"linked": oc.linked, "on": [k for k, c in oc.cfg.items() if c["enabled"]], "left": len(oc.left),
                                   "units": [{**u.st, "pnl": u.pnl(), "note": u.note or None, "error": u.error or None} for u in oc.units]}
            except Exception as exc:  # noqa: BLE001
                rec["optcombo_error"] = repr(exc)
            finally:
                if got:
                    oc.lock.release()
        self.out.write_line(json.dumps(rec, ensure_ascii=False, default=str), now)

    def _watch_hub(self, hub: dict, now: float):
        state = (bool(hub.get("ok")), bool(hub.get("ibkr")))
        if self.prev_hub is None and state != (True, True):
            log.error(f"HUB / IBKR DOWN at the first heartbeat (hub up {state[0]}, IBKR linked {state[1]}): "
                      f"{hub.get('message')}")
        if self.prev_hub is not None and state != self.prev_hub:
            if state == (True, True):
                down = f" after {now - self.hub_bad_since:.0f} s" if self.hub_bad_since else ""
                log.warning(f"HUB / IBKR BACK{down}: {hub.get('message')}")
            else:
                log.error(f"HUB / IBKR DOWN (hub up {state[0]}, IBKR linked {state[1]}): {hub.get('message')}")
        if state != (True, True):
            if self.hub_bad_since is None:
                self.hub_bad_since = now
            elif now - self.hub_bad_since > 120 and now - self.hub_bad_logged > 600:
                self.hub_bad_logged = now
                log.error(f"HUB / IBKR STILL DOWN for {(now - self.hub_bad_since) / 60:.0f} min: "
                          f"{hub.get('message')} - no prices, no orders. Check the hub log and TWS.")
        else:
            self.hub_bad_since = None
            self.hub_bad_logged = 0.0
        self.prev_hub = state

    def _watch_data(self, snap: dict, now: float):
        from desk import markets
        since = markets.secs_since_open(ny_now())
        if since is None or since < 300:
            return          # Globex halt 17:00-18:00 / weekend / just reopened: no prices is normal
        open_syms = set()
        for d in self.engine.deps.values():
            if d.trade or d.held:
                open_syms.add(d.market.signal_symbol)
        for sym, v in snap["data"].items():
            age = v.get("age")
            if sym in open_syms and age is not None and age > 120:
                if now - self.stale_logged.get(sym, 0) > 600:
                    self.stale_logged[sym] = now
                    log.error(f"[{sym}] OPEN TRADE, PRICE {age} s OLD - the desk is not watching this market "
                              f"(broker stop orders still rest at IBKR)")
            elif age is not None and age <= 120:
                self.stale_logged.pop(sym, None)


def start_heartbeat(engine, stocks, every: float = 60.0, retention_days: int = 60, stockpat=None, premium=None,
                    optcombo=None):
    d = _state.get("dir")
    if d is None:
        raise RuntimeError("logsetup.setup() first")
    hb = Heartbeat(engine, stocks, d, every, retention_days, stockpat=stockpat, premium=premium, optcombo=optcombo)
    _state["heartbeat"] = hb
    hb.start()
    log.info(f"heartbeat every {hb.every:.0f} s -> {d / 'heartbeat-<day>.jsonl'}")
    return hb

"""One process per engine: the research engines need their own import paths and seconds of CPU at a bar close, and must
never slow down the futures / stock desks that live in the main process."""
from __future__ import annotations

import logging
import multiprocessing as mp
import threading
import time
import traceback

import pandas as pd

log = logging.getLogger("desk.grains")


def _main(conn, engine: str, vix: str):
    data = {}
    try:
        if engine == "meanrev":
            from desk.meanrev.evalcore import start
        else:
            from desk.grains.evalcore import start
        eng = start(engine, vix)
        conn.send(("ready", engine))
    except (Exception, SystemExit):  # noqa: BLE001
        conn.send(("dead", traceback.format_exc()))
        return
    while True:
        try:
            msg = conn.recv()
        except (EOFError, OSError, KeyboardInterrupt):
            return
        op = msg[0]
        try:
            if op == "data":
                _, inst, df, reset = msg
                data[inst] = df if reset or inst not in data else pd.concat(
                    [data[inst][data[inst].t < df.t.iloc[0]], df], ignore_index=True)
            elif op == "eval":
                _, inst, asof, jobs = msg
                t0 = time.perf_counter()
                m = data[inst]
                m = m[m.t < pd.Timestamp(asof).tz_localize("America/New_York").tz_convert("UTC")].reset_index(drop=True)
                conn.send(("result", inst, asof, eng.run(inst, m, asof, jobs), time.perf_counter() - t0))
            elif op == "warm":                              # compile now, not at the first bar close (20 s late, 2026-12-21)
                _, inst, asof, jobs = msg
                m = data[inst]
                eng.run(inst, m[m.t < pd.Timestamp(asof).tz_localize("America/New_York").tz_convert("UTC")].reset_index(drop=True), asof, jobs)
            elif op == "stop":
                return
        except (Exception, SystemExit):  # noqa: BLE001
            conn.send(("error", op, msg[1] if len(msg) > 1 else "", traceback.format_exc()[-1500:]))


class Worker:
    """starts the process; send() does not wait for an answer, poll() returns the finished results"""

    def __init__(self, engine: str, vix):
        self.engine, self.vix = engine, str(vix)
        self.results, self.pending, self.ready, self.dead = [], 0, False, ""
        self.lock = threading.Lock()
        self.start()

    def start(self):
        ctx = mp.get_context("spawn")
        self.conn, child = ctx.Pipe()
        self.proc = ctx.Process(target=_main, args=(child, self.engine, self.vix), name=f"grains-{self.engine}", daemon=True)
        self.proc.start()
        child.close()
        self.ready, self.pending, self.started = False, 0, time.monotonic()
        threading.Thread(target=self._read, args=(self.conn,), name=f"grains-{self.engine}-read", daemon=True).start()

    def _read(self, conn):
        while True:
            try:
                m = conn.recv()
            except (EOFError, OSError):
                if conn is self.conn:
                    self.ready = False
                return
            if m[0] == "ready":
                self.ready = True
            elif m[0] == "dead":
                self.dead = m[1]
                log.error(f"[grains {self.engine}] engine did not start:\n{m[1]}")
            elif m[0] == "error":
                log.error(f"[grains {self.engine}] {m[1]} {m[2]} failed:\n{m[3]}")
                if m[1] == "eval":
                    with self.lock:
                        self.pending = max(0, self.pending - 1)
            else:
                with self.lock:
                    self.pending = max(0, self.pending - 1)
                    self.results.append(m[1:])

    def alive(self) -> bool:
        return self.proc.is_alive()

    def send(self, *msg):
        if msg[0] == "eval":
            with self.lock:
                self.pending += 1
        try:
            self.conn.send(msg)
            return True
        except (OSError, ValueError):                       # the process is gone: alive() tells the desk
            return False

    def poll(self) -> list:
        with self.lock:
            r, self.results = self.results, []
        return r

    def stop(self):
        try:
            self.conn.send(("stop",))
        except (OSError, ValueError):
            pass
        self.proc.join(2)
        if self.proc.is_alive():
            self.proc.terminate()

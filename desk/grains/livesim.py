"""The research engines' trade loops, stopped at "now": instead of closing an open trade at the last bar they return
its state (side, stop, targets). Built from the vendored engine sources, so the rules cannot drift apart:
  kit      realistic.sim       chart bars; a moved stop acts from the next bar
  grains   xeng3._sim          1-minute bars; the source text is patched at the "end of data" line (asserted)
"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from numba import njit


# ------------------------------------------------------------------ kit
@njit(cache=True)
def _rnd(p, sd, is_stop, tick):
    q = p / tick
    if is_stop == (sd == 1):
        return math.floor(q + 1e-9) * tick
    return math.ceil(q - 1e-9) * tick


@njit(cache=True)
def kit_state(EB, SD, F, AT, PX, o, h, l, c, kind, slk, cap, minstop, tp1, frac, lock, tval, maxhold, tick, only):
    """realistic.sim(real=True) up to the last bar. only >= 0: just that entry (a trade held live).
    -> [status, entry index, exit bar, open1, stop, tp, fill, risk]; status 0 flat, 1 open, 2 that entry has ended"""
    n = len(EB); N = len(c)
    out = np.zeros(8); out[1] = -1
    busy = -1
    for t in range(n if only < 0 else only + 1):
        if only >= 0 and t != only:
            continue
        i = EB[t]
        if i <= busy:
            continue
        sd = SD[t]; f = F[t]; a = AT[t]
        if not (a > 0):
            continue
        dist = min(slk * a, cap * PX[t] / 100.0)
        if dist < minstop:
            continue
        s = _rnd(f - sd * dist, sd, True, tick); tpx = _rnd(f + sd * tp1 * dist, sd, False, tick)
        start = i + 1 if kind == 2 else i
        last = min(N - 1, i + maxhold)
        open1 = True; w = 1.0; ns = s; best = f; done = False; jx = last
        for j in range(start, last + 1):
            s = ns
            if (sd == 1 and l[j] <= s) or (sd == -1 and h[j] >= s):
                done = True; jx = j
                break
            if open1 and ((sd == 1 and h[j] >= tpx) or (sd == -1 and l[j] <= tpx)):
                w = 1.0 - frac; open1 = False
                lk = _rnd(f + sd * lock * dist, sd, True, tick)
                ns = max(ns, lk) if sd == 1 else min(ns, lk)
                if w <= 1e-9:
                    done = True; jx = j
                    break
            best = max(best, h[j]) if sd == 1 else min(best, l[j])
            if not open1:
                tl = _rnd(best - sd * tval * a, sd, True, tick)
                ns = max(ns, tl) if sd == 1 else min(ns, tl)
        if not done and i + maxhold > N - 1:
            out[0] = 1; out[1] = t; out[2] = -1; out[3] = 1.0 if open1 else 0.0; out[4] = ns; out[5] = tpx; out[6] = f; out[7] = dist
            return out
        busy = jx
        out[0] = 2 if only >= 0 else 0; out[1] = t; out[2] = jx
    return out


# ------------------------------------------------------------------ grains (patched copy of xeng3._sim)
def grains_sim(engine_live: Path):
    src = (engine_live / "xeng3.py").read_text(encoding="utf-8")
    a = src.index("@nb.njit(cache=True)\ndef _sim("); b = src.index("@nb.njit(cache=True)\ndef _nd(")
    s = src[a:b].replace("@nb.njit(cache=True)\ndef _sim(", "@nb.njit\ndef _live(")

    def sub(old, new):
        nonlocal s
        assert s.count(old) == 1, f"xeng3.py changed: {old!r} found {s.count(old)}x"
        s = s.replace(old, new)
    sub("out_u, out_y, out_e, out_x, out_d, out_m):", "out_u, out_y, out_e, out_x, out_d, out_m, S):")
    sub("            if j + 1 >= nm or tmin[j + 1] - t0 >= hold:",
        "            if j + 1 >= nm:\n"
        "                S[0] = 1; S[1] = e; S[2] = d; S[3] = left; S[4] = stop; S[5] = t1 if not done1 else np.nan\n"
        "                S[6] = min(q1, left); S[7] = t2; S[8] = ep; S[9] = dist; S[10] = fi; S[11] = qb\n"
        "                return k\n"
        "            if tmin[j + 1] - t0 >= hold:")
    sub("        last = xj\n    return k", "        last = xj; S[12] = xj\n    return k")
    ns = {"nb": __import__("numba"), "np": np, "math": math}
    exec(compile(s, "xeng3_live", "exec"), ns)       # noqa: S102 - our own vendored source
    return ns["_live"]

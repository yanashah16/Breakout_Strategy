"""
Builds backtest/engines/ : the research backtest engines the desk trades (desk/logic/patterns/research/, verbatim
copies of the research code) + a stop-loss cap. The desk's own copies are never changed.

    python backtest/make_engines.py          # (re)build after the research engines change

The cap is two extra simulate() arguments (cap_pct = max stop in % of the entry price, 0 = off;
cap_mode 0 off | 1 skip | 2 tighten). At the entry, when entry -> stop is wider than cap_pct % of the entry price:
  skip      the trade is not taken (the pattern / breakout counts as used: no second try on the next bar)
  tighten   the stop moves to cap_pct % from the entry; targets, trailing and break-even keep the point distances
            they had with the original stop (only the stop moves); risk sizing (risk_usd) uses the capped stop.
            Reverse trades (stop-and-reverse) are capped the same way.
cap_mode 3 (box engine only): tighten to cap_pct ONLY the stops wider than cap_skip % (e.g. 1 % from 1.5 %).
cap_skip = X (0 = off): a trade whose stop is wider than X % is skipped whatever cap_mode says (e.g. tighten to
0.8 %, but skip above 2 %).
Every patch below must match exactly once, so a changed research file stops the build instead of being patched wrong.
"""
from __future__ import annotations

import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "desk" / "logic" / "patterns" / "research"
DST = HERE / "engines"
COPY = ["patterns_backtest.py", "lines_backtest.py", "flatzone_backtest.py", "box2_backtest.py",
        "box_backtest.py", "orb_backtest.py", "filters.py"]

CAP_ARGS = "cap_pct=0.0, cap_mode=0, cap_skip=0.0"

# ---------------------------------------------------------------- flag / double (patterns_backtest.py)
PATTERNS = [
    ("LB, SB, bq1, bq2):", f"LB, SB, bq1, bq2, {CAP_ARGS}):"),
    # kind 1: stop order fills at f
    ("""                        risk = (f - st0) * sd
                        if risk > 0:
                            pt = LT[i - 1] if sd == 1 else ST[i - 1]""",
     """                        risk = (f - st0) * sd
                        rsz = risk                               # stop distance used for risk sizing
                        cpx = cap_pct * 0.01 * f                 # STOP CAP in price
                        if (cap_mode > 0 and cpx > 0 and risk > cpx) or (cap_skip > 0 and risk > cap_skip * 0.01 * f):
                            if cap_mode == 1 or (cap_skip > 0 and risk > cap_skip * 0.01 * f):                    # skip: the pattern is used, no trade
                                if (sd == 1) != rv:
                                    lastL = anc
                                else:
                                    lastS = anc
                                risk = -1.0
                            else:                                # tighten: only the stop moves
                                st0 = f - sd * cpx
                                rsz = cpx
                        if risk > 0:
                            pt = LT[i - 1] if sd == 1 else ST[i - 1]"""),
    ("""                            X[13] = size_of(risk_usd, max_mult, risk, pv)
                            X[14] = x_tr
                            X[15] = 1.0 if rv else 0.0""",
     """                            X[13] = size_of(risk_usd, max_mult, rsz, pv)
                            X[14] = x_tr
                            X[15] = 1.0 if rv else 0.0"""),
    # kind 2: market at the close
    ("""                risk = (f - st0) * sd
                if risk <= 0:
                    continue
                X[0] = sd; X[1] = f; X[2] = risk; X[3] = o1; X[4] = o2; X[5] = st0; X[6] = st0
                X[7] = f + sd * x_tp * risk
                X[8] = f + sd * tp2_r * risk if tp2_r > 0 else np.nan
                X[9] = f; X[10] = 0.0; X[11] = 0.0; X[12] = 0.0
                X[13] = size_of(risk_usd, max_mult, risk, pv)""",
     """                risk = (f - st0) * sd
                if risk <= 0:
                    continue
                rsz = risk
                cpx = cap_pct * 0.01 * f                 # STOP CAP
                if (cap_mode > 0 and cpx > 0 and risk > cpx) or (cap_skip > 0 and risk > cap_skip * 0.01 * f):
                    if cap_mode == 1 or (cap_skip > 0 and risk > cap_skip * 0.01 * f):
                        if sd == 1:
                            lastL = anc
                        else:
                            lastS = anc
                        continue
                    st0 = f - sd * cpx
                    rsz = cpx
                X[0] = sd; X[1] = f; X[2] = risk; X[3] = o1; X[4] = o2; X[5] = st0; X[6] = st0
                X[7] = f + sd * x_tp * risk
                X[8] = f + sd * tp2_r * risk if tp2_r > 0 else np.nan
                X[9] = f; X[10] = 0.0; X[11] = 0.0; X[12] = 0.0
                X[13] = size_of(risk_usd, max_mult, rsz, pv)"""),
]

# ---------------------------------------------------------------- lines (lines_backtest.py)
LINES = [
    ("to_bars, fail_bars, fail_mode, cap, LNL, SPL, LNS, SPS):",
     f"to_bars, fail_bars, fail_mode, cap, LNL, SPL, LNS, SPS, {CAP_ARGS}):"),
    ("""                        risk = (f - st0) * sd
                        if risk > 0:
                            pt = LT[i - 1] if sd == 1 else ST[i - 1]
                            d1 = pt if use_pole and not np.isnan(pt) else x_tp * risk
                            X[0] = sd; X[1] = f; X[2] = risk; X[3] = o1; X[4] = o2; X[5] = st0; X[6] = st0
                            X[7] = f + sd * d1; X[8] = f + sd * tp2_r * risk if tp2_r > 0 else np.nan
                            X[9] = f; X[10] = 0.0; X[11] = 0.0; X[12] = 0.0
                            X[13] = risk_usd / (risk * pv) if risk_usd > 0 else 0.0""",
     """                        risk = (f - st0) * sd
                        rsz = risk
                        cpx = cap_pct * 0.01 * f                 # STOP CAP
                        if (cap_mode > 0 and cpx > 0 and risk > cpx) or (cap_skip > 0 and risk > cap_skip * 0.01 * f):
                            if cap_mode == 1 or (cap_skip > 0 and risk > cap_skip * 0.01 * f):
                                if sd == 1:
                                    lastL = anc
                                else:
                                    lastS = anc
                                risk = -1.0
                            else:
                                st0 = f - sd * cpx
                                rsz = cpx
                        if risk > 0:
                            pt = LT[i - 1] if sd == 1 else ST[i - 1]
                            d1 = pt if use_pole and not np.isnan(pt) else x_tp * risk
                            X[0] = sd; X[1] = f; X[2] = risk; X[3] = o1; X[4] = o2; X[5] = st0; X[6] = st0
                            X[7] = f + sd * d1; X[8] = f + sd * tp2_r * risk if tp2_r > 0 else np.nan
                            X[9] = f; X[10] = 0.0; X[11] = 0.0; X[12] = 0.0
                            X[13] = risk_usd / (rsz * pv) if risk_usd > 0 else 0.0"""),
    # failed-trade reverse: tighten only (it reverses a trade that was taken)
    ("""                    f = c[i] + sd2 * slip * tick
                    risk = (f - st0) * sd2
                    if risk > 0:""",
     """                    f = c[i] + sd2 * slip * tick
                    risk = (f - st0) * sd2
                    rsz = risk
                    cpx = cap_pct * 0.01 * f             # STOP CAP (tighten)
                    if cap_mode == 2 and cpx > 0 and risk > cpx:
                        st0 = f - sd2 * cpx
                        rsz = cpx
                    if risk > 0:"""),
    ("""                        X[9] = f; X[10] = 0.0; X[11] = 0.0; X[12] = 0.0
                        X[13] = risk_usd / (risk * pv) if risk_usd > 0 else 0.0""",
     """                        X[9] = f; X[10] = 0.0; X[11] = 0.0; X[12] = 0.0
                        X[13] = risk_usd / (rsz * pv) if risk_usd > 0 else 0.0"""),
    ("""                risk = (f - st0) * sd
                if risk <= 0:
                    continue
                X[0] = sd; X[1] = f; X[2] = risk; X[3] = o1; X[4] = o2; X[5] = st0; X[6] = st0
                X[7] = f + sd * x_tp * risk
                X[8] = f + sd * tp2_r * risk if tp2_r > 0 else np.nan
                X[9] = f; X[10] = 0.0; X[11] = 0.0; X[12] = 0.0
                X[13] = risk_usd / (risk * pv) if risk_usd > 0 else 0.0""",
     """                risk = (f - st0) * sd
                if risk <= 0:
                    continue
                rsz = risk
                cpx = cap_pct * 0.01 * f                 # STOP CAP
                if (cap_mode > 0 and cpx > 0 and risk > cpx) or (cap_skip > 0 and risk > cap_skip * 0.01 * f):
                    if cap_mode == 1 or (cap_skip > 0 and risk > cap_skip * 0.01 * f):
                        if sd == 1:
                            lastL = anc
                        else:
                            lastS = anc
                        continue
                    st0 = f - sd * cpx
                    rsz = cpx
                X[0] = sd; X[1] = f; X[2] = risk; X[3] = o1; X[4] = o2; X[5] = st0; X[6] = st0
                X[7] = f + sd * x_tp * risk
                X[8] = f + sd * tp2_r * risk if tp2_r > 0 else np.nan
                X[9] = f; X[10] = 0.0; X[11] = 0.0; X[12] = 0.0
                X[13] = risk_usd / (rsz * pv) if risk_usd > 0 else 0.0"""),
]

# ---------------------------------------------------------------- flat zone (flatzone_backtest.py)
FLATZONE = [
    ("mt, hold_m):", f"mt, hold_m, {CAP_ARGS}):"),
    ("""            is_rev = False
            rv_go = False
        elif be_pend:""",
     """            is_rev = False
            rv_go = False
            cpx = cap_pct * 0.01 * mo[j]                   # STOP CAP (x space: xe - sl = stop distance)
            if (cap_mode > 0 and cpx > 0 and xe - sl > cpx) or (cap_skip > 0 and xe - sl > cap_skip * 0.01 * mo[j]):
                if cap_mode == 1 or (cap_skip > 0 and xe - sl > cap_skip * 0.01 * mo[j]):                          # skip: no position
                    pos = 0
                    entries -= 1
                else:                                      # tighten (the reverse then uses this distance too)
                    sl = xe - cpx
        elif be_pend:"""),
]

# ---------------------------------------------------------------- box breakout (box2_backtest.py)
BOX = [
    ("QS, comm, mcomm, pv, tk, slip, rec):", f"QS, comm, mcomm, pv, tk, slip, rec, {CAP_ARGS}):"),
    # breakout entry
    ("""        unit = max(1.0, np.floor(pct / 100.0 * height / tk + 0.5)) * tk
        if not np.isnan(slcap):                                    # box2: stop at most slcap % of the real price
            unit = min(unit, max(1.0, np.floor(slcap / 100.0 * RC[i] / tk)) * tk)
        if not np.isnan(r_tr) or not np.isnan(r_pc):""",
     """        unit = max(1.0, np.floor(pct / 100.0 * height / tk + 0.5)) * tk
        if not np.isnan(slcap):                                    # box2: stop at most slcap % of the real price
            unit = min(unit, max(1.0, np.floor(slcap / 100.0 * RC[i] / tk)) * tk)
        cpx = cap_pct * 0.01 * c[i]                                # STOP CAP
        sdist = max(1.0, np.floor(unit / tk + 0.5)) * tk
        su = unit                                                  # stop distance for the sizing
        if cap_mode == 3:                                          # tighten to cap_pct only stops wider than cap_skip %
            if cpx > 0 and cap_skip > 0 and sdist > cap_skip * 0.01 * c[i] + 1e-9:
                sdist = max(1.0, np.floor(cpx / tk + 1e-9)) * tk
                su = sdist
        elif (cap_mode > 0 and cpx > 0 and sdist > cpx + 1e-9) or (cap_skip > 0 and sdist > cap_skip * 0.01 * c[i]):
            if cap_mode == 1 or (cap_skip > 0 and sdist > cap_skip * 0.01 * c[i]):                                      # skip
                continue
            sdist = max(1.0, np.floor(cpx / tk + 1e-9)) * tk       # tighten: only the stop moves
            su = sdist
        if not np.isnan(r_tr) or not np.isnan(r_pc):"""),
    ("            sz = max(unit, s_floor * xa) if not np.isnan(s_floor) else unit",
     "            sz = max(su, s_floor * xa) if not np.isnan(s_floor) else su"),
    ("            mult = 1.0 if np.isnan(risk) else min(max_mult, max(1.0, np.floor(risk / (unit * pv))))",
     "            mult = 1.0 if np.isnan(risk) else min(max_mult, max(1.0, np.floor(risk / (su * pv))))"),
    ("        stop = c[i] - d * max(1.0, np.floor(unit / tk + 0.5)) * tk",
     "        stop = c[i] - d * sdist"),
    # stop-and-reverse
    ("                    stop = entry - d * max(1.0, np.floor(unit / tk + 0.5)) * tk",
     """                    sdist = max(1.0, np.floor(unit / tk + 0.5)) * tk
                    cpr = cap_pct * 0.01 * entry                   # STOP CAP (tighten) on the reverse
                    if (cap_mode == 2 and cpr > 0 and sdist > cpr + 1e-9) or                             (cap_mode == 3 and cpr > 0 and cap_skip > 0 and sdist > cap_skip * 0.01 * entry + 1e-9):
                        sdist = max(1.0, np.floor(cpr / tk + 1e-9)) * tk
                    stop = entry - d * sdist"""),
]

CALL = 'float(p.get("cap_pct") or 0), int(p.get("cap_mode") or 0), float(p.get("cap_skip") or 0)'    # the run functions pass p's cap
RET = "\n    return (st[0] if single else st), T, sig"
PATTERNS.append(("LB, SB, bq1, bq2)" + RET, f"LB, SB, bq1, bq2, {CALL})" + RET))
LINES.append(("LNL, SPL, LNS, SPS)" + RET, f"LNL, SPL, LNS, SPS, {CALL})" + RET))
FLATZONE.append(('bars.minutes(), int(round(float(p["max_hold_days"] or 0) * 1440)))',
                 f'bars.minutes(), int(round(float(p["max_hold_days"] or 0) * 1440)), {CALL})'))

PATCHES = {"patterns_backtest.py": PATTERNS, "lines_backtest.py": LINES,
           "flatzone_backtest.py": FLATZONE, "box2_backtest.py": BOX}


def main():
    DST.mkdir(exist_ok=True)
    for f in COPY:
        txt = (SRC / f).read_text(encoding="utf-8")
        for old, new in PATCHES.get(f, []):
            n = txt.count(old)
            if n != 1:
                raise SystemExit(f"{f}: patch found {n} times (needs exactly 1):\n{old[:200]}")
            txt = txt.replace(old, new)
        if f in PATCHES:
            txt = ('# GENERATED by backtest/make_engines.py from desk/logic/patterns/research/' + f +
                   ' + the stop cap (cap_pct / cap_mode). Do not edit: change make_engines.py and rebuild.\n' + txt)
        (DST / f).write_text(txt, encoding="utf-8")
        print(f"{f:24} {'patched (' + str(len(PATCHES[f])) + ')' if f in PATCHES else 'copied'}")
    shutil.rmtree(DST / "__pycache__", ignore_errors=True)


if __name__ == "__main__":
    main()

"""Extra entry filters for every pattern (grain_search + run.py), 2026-12-19. Keys in pattern_settings, all optional (null = off):

  xf_rvol       signal-bar volume / average volume of the 20 bars before it >= this
  xf_tvol       signal-bar volume / average volume of the SAME time-of-day bar over the last 20 sessions >= this
  xf_adx_min / xf_adx_max     ADX(14) of the chart bars at the signal bar
  xf_dadx_min / xf_dadx_max   daily ADX(14), yesterday's value
  xf_hvr_min / xf_hvr_max     volatility rank 0-100: yesterday's 20-day historical volatility vs the last 252 days
                              (stand-in for IV rank: there is no public implied-volatility index for ZS ZC KC CC SB)
  xf_vix_min / xf_vix_max     CBOE VIX close of the last trading day before the session (market-wide fear)
  xf_vixr_min / xf_vixr_max   VIX rank 0-100 over the last 252 closes (same day as above)

The filter looks at the last bar that is complete when the order fills: the entry bar for close entries (kind 2),
the bar before it for stop / open entries. Daily values are yesterday's (session = 18:00-17:00 New York), so no look-ahead.
"""
from pathlib import Path
import numpy as np
import pandas as pd

VIXF = Path(__file__).resolve().parents[2] / "data" / "iv" / "VIX.csv"
_C = {}


def split(ps):
    ps = dict(ps or {})
    xs = {k: ps.pop(k) for k in [k for k in ps if k.startswith("xf_")]}
    return ps, {k: v for k, v in xs.items() if v is not None}


def _rma(x, n): return pd.Series(x).ewm(alpha=1 / n, adjust=False).mean().to_numpy()


def adx(h, l, c, n=14):
    ph = np.r_[np.nan, h[:-1]]; pl = np.r_[np.nan, l[:-1]]; pc = np.r_[np.nan, c[:-1]]
    up = h - ph; dn = pl - l
    pdm = np.where((up > dn) & (up > 0), up, 0.); mdm = np.where((dn > up) & (dn > 0), dn, 0.)
    tr = np.fmax(h - l, np.fmax(np.abs(h - pc), np.abs(l - pc))); tr[0] = h[0] - l[0]
    with np.errstate(invalid="ignore", divide="ignore"):
        at = _rma(tr, n); pdi = 100 * _rma(pdm, n) / at; mdi = 100 * _rma(mdm, n) / at
        dx = 100 * np.abs(pdi - mdi) / (pdi + mdi)
    return _rma(np.nan_to_num(dx), n)


def _rank(s, n=252):
    return s.rolling(n, min_periods=60).apply(lambda x: 100.0 * (x <= x[-1]).mean(), raw=True)


def _feat(cx, tf):
    key = (cx.inst, tf)
    if key in _C: return _C[key]
    t, o, h, l, c = cx.mk.bars(tf)[:5]
    rc = cx.raw.bars(tf)[4]
    tl = t.tz_localize(None)
    sess = (tl + pd.Timedelta(hours=6)).normalize()                 # CME session 18:00-17:00 NY (softs: same calendar day)
    D = pd.DataFrame({"s": sess, "h": h, "l": l, "c": c, "rc": rc}).groupby("s").agg(h=("h", "max"), l=("l", "min"), c=("c", "last"), rc=("rc", "last"))
    ret = D.c.diff() / D.rc.shift(1).abs()
    hv = ret.rolling(20).std() * np.sqrt(252)
    f = pd.DataFrame(index=D.index)
    f["hvr"] = _rank(hv).shift(1)
    f["dadx"] = pd.Series(adx(D.h.to_numpy(), D.l.to_numpy(), D.c.to_numpy()), D.index).shift(1)
    if VIXF.exists():
        v = pd.read_csv(VIXF); v.columns = [x.strip().upper() for x in v.columns]
        v = pd.Series(v.CLOSE.to_numpy(float), pd.to_datetime(v.DATE)).sort_index()
        vr = _rank(v)
        k = np.searchsorted(v.index.values, D.index.values, side="left") - 1    # last VIX day strictly before the session date
        ok = k >= 0
        f["vix"] = np.where(ok, v.to_numpy()[np.maximum(k, 0)], np.nan); f["vixr"] = np.where(ok, vr.to_numpy()[np.maximum(k, 0)], np.nan)
    else:
        f["vix"] = np.nan; f["vixr"] = np.nan
    daily = f.reindex(sess)
    out = dict(adx=adx(h, l, c), hvr=daily.hvr.to_numpy(), dadx=daily.dadx.to_numpy(), vix=daily.vix.to_numpy(), vixr=daily.vixr.to_numpy(), n=len(c))
    if len(_C) > 6: _C.clear()
    _C[key] = out
    return out


def apply(cx, tf, e, xs):
    if not xs: return e
    F = _feat(cx, tf)
    EB = np.asarray(e["EB"], np.int64)
    ref = EB if int(np.max(e["kind"])) == 2 else EB - 1
    ref = np.clip(ref, 0, F["n"] - 1)
    keep = np.ones(len(EB), bool)

    def ge(a, v): return np.nan_to_num(a[ref], nan=-1e18) >= float(v)

    def le(a, v): return np.nan_to_num(a[ref], nan=1e18) <= float(v)

    if "xf_rvol" in xs: keep &= ge(np.asarray(cx.mk.rvol(tf, 20), float), xs["xf_rvol"])
    if "xf_tvol" in xs: keep &= ge(np.asarray(cx.mk.tvol(tf, 20), float), xs["xf_tvol"])
    for nm in ("adx", "dadx", "hvr", "vix", "vixr"):
        if f"xf_{nm}_min" in xs: keep &= ge(F[nm], xs[f"xf_{nm}_min"])
        if f"xf_{nm}_max" in xs: keep &= le(F[nm], xs[f"xf_{nm}_max"])
    out = dict(e)
    for k in ("EB", "SD", "F", "AT", "PX", "ISB"):
        if k in out: out[k] = np.asarray(e[k])[keep]
    return out


XF_VARIANTS = {
    "xf_rvol": [1.2, 1.5, 2.0], "xf_tvol": [1.2, 1.5, 2.0],
    "xf_adx_min": [20, 25, 30], "xf_adx_max": [20, 25],
    "xf_dadx_min": [20, 25], "xf_dadx_max": [20, 25],
    "xf_hvr_min": [20, 40, 60], "xf_hvr_max": [40, 60, 80],
    "xf_vix_min": [15, 20], "xf_vix_max": [20, 25, 30],
    "xf_vixr_min": [20, 50], "xf_vixr_max": [50, 80],
}

"""Build the "1m exact" versions of the 4 lines Pines (engine "lines" in index.csv: multi-touch break + zone line).

    python pine_deployed/_1m_staging/make_lines_1m.py [card ids]      # -> _1m_staging/<MKT>/<name>.pine

Source = the 5-minute Pine of each card as it was before the 1m change (_pattern_desk_archive_2026-12-01/pine_before_1m/
<MKT>/<name>.pine; the deployed file must still be that one or already this script's output). Every transform below is
asserted, nothing is edited by hand:
  * header       : kept + a note; title gets " 1m exact"; Bar Magnifier off; calc_on_order_fills off (Python moves the
                   runner stop after TP1 from the NEXT minute); process_orders_on_close stays on (market at the close)
  * guard        : runtime.error unless the chart is 1-minute
  * inputs       : kept verbatim + one "Signal timeframe" input (after them, so the old input ids keep their place)
  * signal code  : kept verbatim (ATR, detector coordinates, Det type, detStep). The per-bar detector calls become one
                   function evaluated on the 5m bars with request.security; the signal bar is taken at its LAST traded
                   minute (history: the bucket's final values, like box make_new.py exact_close; realtime: the minute
                   that closes the bucket, or one minute late when the bucket's last minute had no trade)
  * zone ADX     : kept, keyed to the signal bar's close instead of the chart bar's close
  * trading      : replaced by ENGINE = backtest/engines/lines_backtest.py simulate(kind 2) / manage() minute by minute
  * fill times   : the "Real fill times (1-minute)" block, kept verbatim
"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEPLOYED = HERE.parent
OLD = DEPLOYED.parent.parent / "_pattern_desk_archive_2026-12-01" / "pine_before_1m"

SIG_START = "A    = ta.atr(atrLen)"
TRADING = "// ---------------------------------------------------------------- trade state"
FILLS = "// ============================================================================ real 1-minute fill times"

MT_BLOCK = """var Det dS = newDet()
var Det dL = newDet()
sigS = detStep(dS, xS, hS, cS)
sigL = detStep(dL, xL, hL, cL)
longSig  = direction != "Short only" and not na(sigL)
shortSig = direction != "Long only" and not na(sigS)
"""
MT_RET = ("    [time, A, longSig, shortSig, dS.active ? dS.xa + dS.s * (bar_index - dS.a) : na, "
          "dL.active ? -(dL.xa + dL.s * (bar_index - dL.a)) : na]\n")

ZL_BLOCK = """var Det dN = newDet()
var Det dF = newDet()
[bN, rN] = detStep(dN, xN, yN, hN, lN, cN, oN)
[bF, rF] = detStep(dF, xF, yF, hF, lF, cF, oF)
// pattern sides: long = bounce at a rising line / retest of a broken falling line; short = the mirror
bool useB = entryMode != "Retest"
bool useR = entryMode != "Bounce"
patL = (useB and not na(bN)) or (useR and not na(rF) and not (useB and not na(bN)))
patS = (useB and not na(bF)) or (useR and not na(rN) and not (useB and not na(bF)))
"""
ZL_RET = ("    [time, A, patL, patS, dN.active ? dN.xa + dN.s * (bar_index - dN.a) : na, "
          "dF.active ? -(dF.xa + dF.s * (bar_index - dF.a)) : na]\n")
ZL_ADX_OLD = "hAdx = time_close % (math.max(adxTf, 1) * 60000) == 0 ? adxCur : adxPrev\n"
ZL_ADX_NEW = ("// 1m exact: the 60m candle that is complete at the SIGNAL bar's close (sigEnd), seen from this minute\n"
              "hAdx = sigEnd % (math.max(adxTf, 1) * 60000) == 0 and time < sigEnd ? adxCur : adxPrev\n")
ZL_SIG_OLD = ('longSig  = direction != "Short only" and adxOk and (reverse ? patS : patL)\n'
              'shortSig = direction != "Long only" and adxOk and (reverse ? patL : patS)\n')
ZL_SIG_NEW = ('longSig  = direction != "Short only" and adxOk and (reverse ? sPS : sPL)\n'
              'shortSig = direction != "Long only" and adxOk and (reverse ? sPL : sPS)\n')

SELECT = r'''// ---------------------------------------------------------------- 1m exact: the closed {TF}-minute signal bar
// The detector above runs on the {TF}-minute bars (request.security = the same bars as a {TF}m chart) and is read at
// the signal bar's close as Python books it: the close of the LAST 1-minute bar inside the bucket (a bucket whose last
// minutes had no trade closes at its last traded minute). History: the bucket's final values at that minute.
// Realtime: the minute that closes the bucket; a bucket that ended without its last minute is read one minute late.
sigStr = str.tostring(sigTf)
tfMs   = sigTf * 60000
lastMinT() =>
    array<int> ts = request.security_lower_tf(syminfo.tickerid, "1", time)
    ts.size() > 0 ? ts.last() : na
[oT, oA, oPL, oPS, oLnN, oLnF] = request.security(syminfo.tickerid, sigStr, sigBar(), lookahead = barmerge.lookahead_off)
[gT, gA, gPL, gPS, gLnN, gLnF] = request.security(syminfo.tickerid, sigStr, sigBar(), lookahead = barmerge.lookahead_on)
bLastT = request.security(syminfo.tickerid, sigStr, lastMinT(), lookahead = barmerge.lookahead_on)
int bNow = time - time % tfMs                    // open of the {TF}m bucket of this minute
var int sDone = na                               // last signal bar handled
bool  fire = false
int   sT   = na                                  // signal bar open time
float sA   = na                                  // its ATR
bool  sPL  = false                               // its long / short pattern
bool  sPS  = false
var float sLnN = na
var float sLnF = na
if barstate.ishistory
    if not na(bLastT) and time == bLastT and not na(gT) and gT > nz(sDone, -1)
        fire := true
        sT   := gT
        sA   := gA
        sPL  := gPL
        sPS  := gPS
        sLnN := gLnN
        sLnF := gLnF
else
    if time_close % tfMs == 0 and not na(oT) and oT == bNow and oT > nz(sDone, -1)
        fire := true
        sT   := oT
        sA   := oA
        sPL  := oPL
        sPS  := oPS
        sLnN := oLnN
        sLnF := oLnF
    else if not na(oT[1]) and oT[1] < bNow and oT[1] > nz(sDone, -1)
        fire := true
        sT   := oT[1]
        sA   := oA[1]
        sPL  := oPL[1]
        sPS  := oPS[1]
        sLnN := oLnN[1]
        sLnF := oLnF[1]
if fire
    sDone := sT
int sigEnd = nz(sT, bNow) + tfMs                 // close time of the signal bar
'''

ENGINE = r'''// ============================================================================ 1-MINUTE ENGINE (exact Python / Pattern Desk)
// Generated by pine_deployed/_1m_staging/make_lines_1m.py - do not edit by hand.
// Python's rules (backtest/engines/lines_backtest.py simulate kind 2 + manage), minute by minute:
//   * at the {TF}m signal bar's close (its last traded minute): time exit after N {TF}m bars, then - flat, and no trade
//     closed inside that bar - a market entry at that close (long first), stop x ATR, risk filters, stop cap.
//   * every later minute: stops first (both legs), then TP1 (leg 1) -> runner stop to entry + lock R (valid from the NEXT
//     minute), then TP2. The entry minute itself is not managed (the entry is at its close).
//   * stop cap (config/stop_caps.yaml) on the UNADJUSTED entry price: wider than skip % = no trade; wider than the cap
//     % = only the stop moves (TP / lock keep the original R; the size uses the capped distance).
// Exit levels go to TradingView rounded away from the market to the tick (Python: the exact level, same minute).
pv   = syminfo.pointvalue
tick = syminfo.mintick
eRawC   = request.security(ticker.modify(syminfo.tickerid, backadjustment = backadjustment.off), timeframe.period, close)
eRawOff = nz(eRawC - close)                      // unadjusted - chart price (0 without back-adjustment)
eStopPx(int sd, float x) => na(x) ? na : sd == 1 ? math.floor(x / tick + 1e-6) * tick : math.ceil(x / tick - 1e-6) * tick
eTgtPx(int sd, float x) => na(x) ? na : sd == 1 ? math.ceil(x / tick - 1e-6) * tick : math.floor(x / tick + 1e-6) * tick
eNyMin(int t) => hour(t, "America/New_York") * 60 + minute(t, "America/New_York")
eCanEnter(int t) => not (eNyMin(t) >= 16 * 60 + 45 and eNyMin(t) < 18 * 60) and t >= fromT and t < toT

var int    eSide   = 0                   // open trade (Python X)
var float  eEnt    = na
var float  eRisk   = na                  // 1 R = ORIGINAL stop distance
var float  eSt1    = na
var float  eSt2    = na
var float  eTp1    = na
var float  eTp2    = na
var bool   eO1     = false               // Python's leg flags
var bool   eO2     = false
var bool   eTpDone = false
var int    eK2     = 0                   // runner stop kind: 0 stop, 1 lock after TP1
var float  eQa     = 0.0                 // TradingView contracts per leg
var float  eQb     = 0.0
var int    eEntBar = -1
var int    eNB     = 0                   // {TF}m bars since the entry bar
var int    eExitB  = na                  // {TF}m bucket of the last exit (Python closed_now)
var string eId     = ""
var int    eDone   = 0                   // closed trades already read

// ---------------------------------------------------------------- 1) TradingView fills of this minute
bool tv1 = false
bool tv2 = false
if strategy.closedtrades > eDone
    for i = eDone to strategy.closedtrades - 1
        string xid = strategy.closedtrades.exit_id(i)
        if xid == eId + "1"
            tv1 := true
        else if xid == eId + "2"
            tv2 := true
    eDone := strategy.closedtrades
bool s1 = false                          // Python closed leg 1 / leg 2 on this minute
bool s2 = false

// ---------------------------------------------------------------- 2) Python manage(): this minute vs the levels of the last close
if eSide != 0 and bar_index > eEntBar
    float fav = eSide == 1 ? high : low
    float adv = eSide == 1 ? low : high
    if eO1 and eSide * (adv - eSt1) <= 0
        eO1 := false
        s1  := true
    if eO2 and eSide * (adv - eSt2) <= 0
        eO2 := false
        s2  := true
    if not eTpDone and eSide * (fav - eTp1) >= 0
        if eO1
            eO1 := false
            s1  := true
        eTpDone := true
        float lk = eEnt + eSide * lockR * eRisk
        if beTp1 and eO2 and eSide * (lk - eSt2) > 0
            eSt2 := lk
            eK2  := 1
    if eO2 and not na(eTp2) and eSide * (fav - eTp2) >= 0
        eO2 := false
        s2  := true

// ---------------------------------------------------------------- 3) keep TradingView on Python's legs
bool eXNow = false                       // a close-all went out on this minute
if eSide != 0
    if tv1 and eO1                       // TradingView filled a leg Python keeps (same-minute stop + target): follow it
        eO1 := false
    if tv2 and eO2
        eO2 := false
    float sq = (s1 and not tv1 ? eQa : 0) + (s2 and not tv2 ? eQb : 0)
    if sq > 0
        strategy.close(eId, qty = sq, comment = "Sync")
        if s1 and not tv1
            strategy.cancel(eId + "1")
        if s2 and not tv2
            strategy.cancel(eId + "2")
    if not eO1 and not eO2
        eSide  := 0
        eExitB := bNow

// ---------------------------------------------------------------- 4) the {TF}m signal bar closed
if fire
    if eSide != 0
        eNB += 1
        if maxBars > 0 and eNB >= maxBars    // time exit at this close
            strategy.close_all(comment = "Time")
            eXNow  := true
            eSide  := 0
            eO1    := false
            eO2    := false
            eExitB := sT
    // new entry at this close (long first, as Python); no entry in a bar where a trade closed
    if eSide == 0 and nz(eExitB, -1) != sT and strategy.position_size == 0 and eCanEnter(sT) and not na(sA) and sA > 0
        for sd in array.from(1, -1)
            if eSide != 0
                break
            if not (sd == 1 ? longSig : shortSig)
                continue
            float r0 = stopAtr * sA
            if r0 / sA < rMinAtr or r0 / sA > rMaxAtr or (rMinPts > 0 and r0 < rMinPts)
                continue
            float f   = close
            float fr  = f + eRawOff              // real (unadjusted) price for the cap
            float stp = f - sd * r0
            float rsz = r0
            float cpx = capPct / 100 * fr
            if capOn and capSkip > 0 and r0 > capSkip / 100 * fr
                continue
            if capOn and cpx > 0 and r0 > cpx
                stp := f - sd * cpx
                rsz := cpx
            float tot = riskUsd > 0 ? riskUsd / (rsz * pv) : q1 + q2
            if sizing == "Python (fractional x multiplier)"
                tot := tot * sizeMult
            else if riskUsd > 0
                tot := math.min(20, math.floor(tot + 1e-9))
            if tot < 1
                continue
            eSide   := sd
            eEnt    := f
            eRisk   := r0
            eSt1    := stp
            eSt2    := stp
            eTp1    := f + sd * tpR * r0
            eTp2    := tp2R > 0 ? f + sd * tp2R * r0 : na
            eQa     := q2 > 0 ? math.round(tot * q1 / (q1 + q2)) : math.round(tot)
            eQb     := q2 > 0 ? math.round(tot) - eQa : 0.0
            eO1     := q1 > 0
            eO2     := q2 > 0
            eTpDone := false
            eK2     := 0
            eEntBar := bar_index
            eNB     := 0
            eId     := sd > 0 ? "L" : "S"
            strategy.entry(eId, sd > 0 ? strategy.long : strategy.short, qty = eQa + eQb)
            if showLbl
                label.new(bar_index, close, (sd > 0 ? "BUY " : "SELL ") + str.tostring(eQa + eQb, "#.###"), style = sd > 0 ? label.style_label_up : label.style_label_down, color = sd > 0 ? color.green : color.red, textcolor = color.white, size = size.tiny)

// ---------------------------------------------------------------- 5) exit orders for the next minute
if eSide != 0
    if eO1 and eQa > 0
        strategy.exit(eId + "1", eId, qty = eQa, limit = eTgtPx(eSide, eTp1), stop = eStopPx(eSide, eSt1), comment_profit = "TP1", comment_loss = "Stop")
    if eO2 and eQb > 0
        strategy.exit(eId + "2", eId, qty = eQb, limit = eTgtPx(eSide, eTp2), stop = eStopPx(eSide, eSt2), comment_profit = "TP2", comment_loss = eK2 > 0 ? "BE stop" : "Stop")
else if strategy.position_size != 0 and not eXNow
    strategy.close_all(comment = "Sync")     // Python is flat (safety net)

plot(eSide != 0 ? eEnt : na, "Entry", color.gray, style = plot.style_linebr)
plot(eSide != 0 ? eSt1 : na, "Stop", color.red, style = plot.style_linebr)
plot(eSide != 0 ? eTp1 : na, "TP1", color.lime, style = plot.style_linebr)
plot(sLnN, "Rising line", color.orange, style = plot.style_linebr)
plot(sLnF, "Falling line", color.aqua, style = plot.style_linebr)

'''


def rep(s, a, b, n=1):
    assert s.count(a) == n, (a[:70], s.count(a))
    return s.replace(a, b)


def strategy_span(lines):
    st = [i for i, ln in enumerate(lines) if ln.startswith("strategy(")]
    assert len(st) == 1, st
    i, depth = st[0], 0
    for j in range(i, len(lines)):
        depth += lines[j].count("(") - lines[j].count(")")
        if depth == 0:
            return i, j
    raise AssertionError("strategy() not closed")


def build(src: str, tf: int) -> str:
    src = src.replace("\r\n", "\n")
    assert src.startswith("//@version=6\n")
    lines = src.split("\n")
    s0, s1 = strategy_span(lines)
    head = "\n".join(lines[1:s0]) + "\n"
    strat = "\n".join(lines[s0:s1 + 1]) + "\n"
    rest = "\n".join(lines[s1 + 1:])
    # ---- strategy(): title, Bar Magnifier off, no recalculation on fills
    m = re.match(r'strategy\("([^"]+)"', strat)
    assert m
    strat = rep(strat, f'strategy("{m.group(1)}"', f'strategy("{m.group(1)} 1m exact"')
    strat = rep(strat, "use_bar_magnifier = true", "use_bar_magnifier = false")
    assert strat.count("process_orders_on_close = true") == 1
    if "calc_on_order_fills = true" in strat:
        strat = rep(strat, "calc_on_order_fills = true", "calc_on_order_fills = false")
    assert strat.count("calc_on_order_fills = false") == 1
    # ---- header note
    head = rep(head, "// Chart: ",
               f"// 1m EXACT VERSION (generated by _1m_staging/make_lines_1m.py): put it on a 1-MINUTE chart. Signals = the closed\n"
               f"// {tf}-minute bar (request.security); the entry is a market order at that bar's close (its last traded minute) and\n"
               f"// stops / targets / the runner lock run minute by minute like the Python engine, so the List of Trades shows the\n"
               f"// real minute of every fill - see \"1-MINUTE ENGINE\" below. Bar Magnifier off (not needed on 1m).\n"
               f"// The notes below describe the {tf}m original. (was) Chart: ")
    guard = ('\nif timeframe.period != "1"\n'
             f'    runtime.error("Put this strategy on a 1-MINUTE chart (signals use the {tf}-minute bars internally)")\n')
    # ---- sections
    a0 = rest.index(SIG_START)
    assert rest.count(SIG_START) == 1 and rest.count(TRADING) == 1 and rest.count(FILLS) == 1
    tr, fl = rest.index(TRADING), rest.index(FILLS)
    assert a0 < tr < fl
    inputs, sig, fills = rest[:a0], rest[a0:tr], rest[fl:]
    assert "sigTf" not in rest and "sigStr" not in rest
    inputs += f'sigTf = input.int({tf}, "Signal timeframe (minutes) = the card\'s chart timeframe", minval = 1, group = "1-minute engine")\n\n'
    sel = SELECT.replace("{TF}", str(tf))
    if "det_multitouch" in head:
        kind = "multitouch"
        body = "".join("    " + ln + "\n" for ln in MT_BLOCK.splitlines())
        fn = ("// 1m exact: the per-bar detector calls of the 5m script as one function, evaluated on the closed signal-timeframe\n"
              "// bar by request.security below (all series it reads are computed in that context)\nsigBar() =>\n" + body + MT_RET)
        sig = rep(sig, MT_BLOCK, fn + "\n" + sel + "longSig  = sPL\nshortSig = sPS\n")
    else:
        kind = "zoneline"
        assert "det_zoneline" in head
        body = "".join("    " + ln + "\n" for ln in ZL_BLOCK.splitlines())
        fn = ("// 1m exact: the per-bar detector calls of the 5m script as one function, evaluated on the closed signal-timeframe\n"
              "// bar by request.security below (all series it reads are computed in that context)\nsigBar() =>\n" + body + ZL_RET)
        sig = rep(sig, ZL_BLOCK, fn + "\n" + sel)
        sig = rep(sig, ZL_ADX_OLD, ZL_ADX_NEW)
        sig = rep(sig, ZL_SIG_OLD, ZL_SIG_NEW)
    eng = ENGINE.replace("{TF}", str(tf))
    out = "//@version=6\n" + head + strat + guard + inputs + sig + eng + fills
    assert not re.search(r"\{[A-Z]+\}", out.replace(fills, ""))
    # nothing of the old trading section may remain; old globals only inside sigBar()
    code = "\n".join(ln.split("//")[0] for ln in out.split("\n"))
    for bad in ("entryBar", "closedNow", "leg1Done", "use_bar_magnifier = true", "calc_on_order_fills = true", "time_close %"):
        assert bad not in code.replace("time_close % tfMs", ""), bad
    g = code[code.index("sigStr = str.tostring(sigTf)"):]
    for v in ("dS.", "dL.", "dN.", "dF."):
        assert v not in g, v
    # old input lines are kept verbatim
    for ln in src.split("\n"):
        if re.match(r"^\w+\s*=\s*input\.", ln):
            assert out.count(ln + "\n") >= 1, ln
    return out, kind


def main():
    rows = [r for r in csv.DictReader(open(DEPLOYED / "index.csv", encoding="utf-8")) if r["engine"] == "lines"]
    assert len(rows) == 3, len(rows)       # 2026-12-03: es-multi-touch-break removed
    only = sys.argv[1:]
    for r in rows:
        if only and r["card_id"] not in only:
            continue
        src = (OLD / r["pine_file"]).read_text(encoding="utf-8")
        text, kind = build(src, int(r["chart_tf"]))
        dep = (DEPLOYED / r["pine_file"]).read_text(encoding="utf-8")
        assert dep == src or dep == text, f"{r['pine_file']}: deployed file is neither the 5m source nor this output"
        out = HERE / r["pine_file"]
        out.parent.mkdir(exist_ok=True)
        out.write_text(text, encoding="utf-8", newline="\n")
        print(f"{r['card_id']:24} {kind:10} {len(text.splitlines())} lines -> {out.relative_to(HERE)}")


if __name__ == "__main__":
    main()

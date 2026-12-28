/* Pattern Desk - the performance panel of the Grains, Mean Reversion and Stock Patterns pages: P&L, curve, open and closed trades of one
   strategy, one group or everything. Loaded before the page's own script; uses app.js helpers at call time. */
"use strict";

const px = v => v == null ? "—" : String(Number(Number(v).toFixed(4)));
const sgn = v => (v > 0 ? "+" : "") + v;
const usd = v => v == null ? "—" : `${Math.round(v) > 0 ? "+" : Math.round(v) < 0 ? "−" : ""}$${Math.abs(Math.round(v)).toLocaleString("en-US")}`;   // whole dollars
const ax = v => `${v < 0 ? "−" : ""}$${Math.abs(Math.round(v)).toLocaleString("en-US")}`;

/* ------------------------------------------------------------------ the panel (off until something is picked) */
const perf = { api: "", an: null, scope: "", days: 0 };

/* api = the desk's address; options = the <option>s of the picker */
function initPerf(api) {
  perf.api = api;
  $("#gr-pick").addEventListener("change", ev => pick(ev.target.value));
  $("#gr-analysis").addEventListener("click", ev => {
    const d = ev.target.closest("[data-days]"), s = ev.target.closest("[data-scope]");
    if (d) { perf.days = Number(d.dataset.days); perf.an = null; loadAnalysis(); } else if (s) pick(s.dataset.scope); else if (ev.target.closest("[data-off]")) pick("");
  });
  addEventListener("resize", () => { if (perf.an && $("#gr-chart")) drawCurve($("#gr-chart"), JSON.parse(perf.an).curve); });
}

function pick(scope) {
  perf.scope = scope; perf.an = null; $("#gr-pick").value = scope;
  const box = $("#gr-analysis"); box.hidden = !scope;
  if (scope) { box.innerHTML = `<div class="empty">Loading…</div>`; loadAnalysis(); box.scrollIntoView({ block: "nearest" }); }
}

async function loadAnalysis() {
  const want = perf.scope, days = perf.days;
  try {
    const a = await api(`${perf.api}/analysis?scope=${encodeURIComponent(want)}&days=${days}`), key = JSON.stringify(a);
    if (want !== perf.scope || days !== perf.days || key === perf.an) return;
    perf.an = key; renderAnalysis(a);
  } catch (e) { if (want === perf.scope) $("#gr-analysis").innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}

function tile(label, value, sub = "", cls = "") { return `<div class="gr-tile"><div class="gr-sub">${label}</div><div class="v num ${cls}">${value}</div><div class="gr-sub">${sub}</div></div>`; }
const pct = v => v == null ? "—" : `${v}%`, dec = v => v == null ? "—" : v;

function renderAnalysis(a) {
  const s = a.stats, f = a.ref || {}, few = s.trades < 30, w = a.words || {}, R = v => v == null ? "—" : `${v > 0 ? "+" : ""}${v} R`;
  const inR = a.avg_r != null || f.r != null || a.by_sub.some(r => r.bt_r != null);                 // stocks: live and backtest sizes differ, R compares
  const cmp = (title, rows) => rows.length ? `<h3>${esc(title)}</h3><div class="gr-scroll tall"><table class="gr-table"><thead><tr><th>Strategy</th><th>Net P&amp;L</th><th>Open</th><th>Today</th><th>Trades</th><th>Win</th><th>Profit factor</th><th>Avg trade</th><th>Max DD</th><th>${inR ? "Avg R" : "Backtest avg"}</th><th>${inR ? "Backtest avg R" : ""}${inR ? "</th><th>" : ""}Backtest win</th></tr></thead><tbody>${rows.map(r =>
    `<tr><td><button class="gr-link" data-scope="${esc(r.id)}">${esc(r.name)}</button></td><td class="${tone(r.net)}">${r.trades ? usd(r.net) : "—"}</td><td class="${tone(r.open)}">${usd(r.open)}</td><td class="${tone(r.today)}">${r.today ? usd(r.today) : "—"}</td><td>${r.trades}</td><td>${pct(r.win)}</td><td>${dec(r.pf)}</td><td>${usd(r.avg)}</td><td>${r.trades ? usd(-r.dd) : "—"}</td>${inR ? `<td>${R(r.r)}</td><td>${R(r.bt_r)}</td>` : `<td>${usd(r.bt_avg)}</td>`}<td>${pct(r.bt_win)}</td></tr>`).join("")}</tbody></table></div>` : "";
  const when = t => t ? esc(t.slice(0, 16).replace("T", " ")) : "—", nm = t => esc(t.name || t.sub), est = t => t.est ? ' <span class="gr-warn" title="IBKR reported this fill without a price: the stop / target level is used">est</span>' : "";
  const parts = t => (t.parts || []).length > 1 || (!t.exit && (t.parts || []).length) ? `<div class="gr-sub">${t.parts.map(p => `${p.qty} @ ${px(p.px)} ${esc(p.why)} ${usd(p.pnl)}`).join(" · ")}</div>` : "";
  $("#gr-analysis").innerHTML = `<div class="gr-an-head"><h2>${esc(a.title)}</h2><div class="seg" role="group" aria-label="Period">${[[7, "7 days"], [30, "30 days"], [0, "All"]].map(([d, t]) =>
      `<button class="btn small ${a.days === d ? "primary" : ""}" data-days="${d}" aria-pressed="${a.days === d}">${t}</button>`).join("")}<button class="btn small" data-off>Hide</button></div></div>
    <div class="gr-tiles">
      ${tile("Net P&L (closed)", s.trades ? usd(s.net) : "—", `${s.trades} trade${s.trades === 1 ? "" : "s"}`, tone(s.net))}
      ${tile("Open P&L", usd(a.open_pl), `${a.open_trades} open`, tone(a.open_pl))}
      ${tile("Taken today", a.today ? usd(a.today) : "—", "closed trades and sold parts", tone(a.today))}
      ${tile("Win rate", pct(s.win), f.win != null ? `backtest ${f.win}%` : "")}
      ${tile("Profit factor", dec(s.pf), f.pf != null ? `backtest ${f.pf}` : "")}
      ${inR ? tile("Average trade", R(a.avg_r), `${usd(s.avg)}${f.r != null ? ` · backtest ${R(f.r)}` : ""}`) : tile("Average trade", usd(s.avg), f.avg != null ? `backtest ${usd(f.avg)}` : "")}
      ${tile("Max drawdown", s.trades ? usd(-s.dd) : "—", s.nd != null ? `net/DD ${s.nd}` : "")}
      ${tile("Avg win / loss", `${usd(s.avg_win)} / ${usd(s.avg_loss)}`, s.best != null ? `best ${usd(s.best)}, worst ${usd(s.worst)}` : "")}
      ${tile("Long / short", s.trades ? `${usd(s.long)} / ${usd(s.short)}` : "—", s.trades ? `${s.n_long} long, ${s.trades - s.n_long} short` : "")}
      ${tile("Days", s.days ? `${s.days_up} of ${s.days} up` : "—", s.days ? `best ${usd(s.best_day)}, worst ${usd(s.worst_day)}` : "")}
      ${tile("Average hold", s.hours != null ? (s.hours >= 48 ? `${(s.hours / 24).toFixed(1)} days` : `${s.hours} h`) : "—", a.since ? `on since ${esc(a.since.slice(0, 10))}` : "")}
    </div>
    ${s.trades && few ? `<p class="gr-sub">Only ${s.trades} closed trade${s.trades === 1 ? "" : "s"}: too few to judge a strategy (30 or more is a start).</p>` : ""}
    ${s.trades ? `<h3>Closed P&amp;L over time</h3><div class="gr-chart" id="gr-chart"></div>` : `<div class="empty">No closed trades ${a.days ? `in the last ${a.days} days` : "yet"}. They show up here after the first exit.</div>`}
    ${f.trades ? `<p class="gr-sub">Backtest ${esc(f.since)} to ${esc(f.until)}: ${f.trades.toLocaleString()} trades, net/DD ${dec(f.nd)}.${f.m3_net != null ? ` An average month of its last 3 years: ${f.m3_trades} trades, ${usd(f.m3_net)}; worst month ${usd(f.m3_worst)}; ${f.m3_up}% of months up.` : ""}</p>` : ""}
    ${(a.open_list || []).length ? `<h3>Open trades</h3><div class="gr-scroll tall"><table class="gr-table"><thead><tr><th>Strategy</th><th>Side</th><th>Entry</th><th>In</th><th>Taken so far</th><th>Open P&amp;L</th></tr></thead><tbody>${a.open_list.map(t =>
      `<tr><td>${nm(t)}${parts(t)}</td><td>${t.side > 0 ? "Long" : "Short"} ${t.left ?? t.qty} ${esc(t.inst)}</td><td>${when(t.entry)}</td><td>${px(t.avg_in)}</td><td class="${tone(t.pnl)}">${t.pnl ? usd(t.pnl) : "—"}</td><td class="${tone(t.open)}">${usd(t.open)}</td></tr>`).join("")}</tbody></table></div>` : ""}
    ${cmp(w.groups || "Combined strategies", a.by_group)}${cmp(a.scope === "all" ? (w.subs || "Every strategy") : "Strategies in it", a.by_sub)}
    ${a.trades.length ? `<h3>Closed trades</h3><div class="gr-scroll tall"><table class="gr-table"><thead><tr><th>Strategy</th><th>Side</th><th>Entry</th><th>Exit</th><th>In</th><th>Out</th><th>P&amp;L</th>${inR ? "<th>R</th>" : ""}<th>Exit reason</th></tr></thead><tbody>${a.trades.map(t =>
      `<tr><td>${nm(t)}${parts(t)}</td><td>${t.side > 0 ? "Long" : "Short"} ${t.qty} ${esc(t.inst)}</td><td>${when(t.entry)}</td><td>${when(t.exit)}</td><td>${px(t.avg_in)}</td><td>${px(t.avg_out)}${est(t)}</td><td class="${tone(t.pnl)}">${usd(t.pnl)}</td>${inR ? `<td>${dec(t.r)}</td>` : ""}<td>${esc(t.why)}</td></tr>`).join("")}</tbody></table></div>` : ""}
    <p class="gr-sub">From real fill prices, before commissions. New York time.</p>`;
  if (s.trades) drawCurve($("#gr-chart"), a.curve);
}

function drawCurve(box, C) {
  const W = Math.max(320, box.clientWidth), H = 220, L = 64, R = 12, T = 10, B = 24, t0 = Date.parse(C[0][0]), t1 = Math.max(Date.parse(C[C.length - 1][0]), t0 + 36e5);
  const P = [[t0 - (t1 - t0) * 0.02, 0, 0, ""], ...C.map(c => [Date.parse(c[0]), c[1], c[2], c[3], c[0]])];
  let lo = Math.min(0, ...P.map(p => p[1])), hi = Math.max(0, ...P.map(p => p[1])); if (hi === lo) hi = lo + 1;
  const raw = (hi - lo) / 4, mag = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 5, 10].map(k => k * mag).find(k => k >= raw);
  lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step;
  const x = t => L + (t - P[0][0]) / (t1 - P[0][0]) * (W - L - R), y = v => T + (hi - v) / (hi - lo) * (H - T - B);
  let g = "";
  for (let v = lo; v <= hi + step / 2; v += step) g += `<line x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}" class="${Math.abs(v) < step / 2 ? "zero" : "grid"}"/><text x="${L - 8}" y="${y(v) + 4}" text-anchor="end">${ax(v)}</text>`;
  const day = t => new Date(t).toLocaleDateString("en-US", { month: "short", day: "numeric" }), d = P.map((p, i) => (i ? `H${x(p[0]).toFixed(1)}V` : `M${x(p[0]).toFixed(1)},`) + y(p[1]).toFixed(1)).join("");
  const ends = day(t0) === day(t1) ? `<text x="${L}" y="${H - 6}">${day(t0)}</text>` : `<text x="${L}" y="${H - 6}">${day(t0)}</text><text x="${W - R}" y="${H - 6}" text-anchor="end">${day(t1)}</text>`;
  box.innerHTML = `<svg width="${W}" height="${H}" role="img" aria-label="Closed P&L over time, now ${usd(C[C.length - 1][1])}">${g}${ends}<path d="${d}" class="line"/><line class="cross" y1="${T}" y2="${H - B}" hidden/><circle r="4" class="dot" hidden/></svg><div class="gr-tip" hidden></div>`;
  const tip = $(".gr-tip", box), cross = $(".cross", box), dot = $(".dot", box), show = on => { tip.hidden = !on; for (const e of [cross, dot]) on ? e.removeAttribute("hidden") : e.setAttribute("hidden", ""); };
  box.onpointermove = ev => {
    const mx = ev.clientX - box.getBoundingClientRect().left; let k = 1;
    for (let i = 1; i < P.length; i++) if (Math.abs(x(P[i][0]) - mx) <= Math.abs(x(P[k][0]) - mx)) k = i;
    const p = P[k], cx = x(p[0]); show(true); cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); dot.setAttribute("cx", cx); dot.setAttribute("cy", y(p[1]));
    tip.innerHTML = `<b>${usd(p[1])}</b><br>${esc(p[4].slice(0, 16).replace("T", " "))}<br>${esc(p[3])} ${usd(p[2])}`;
    tip.style.left = `${Math.min(Math.max(0, cx + 12), W - tip.offsetWidth - 4)}px`; tip.style.top = `${T}px`;
  };
  box.onpointerleave = () => show(false);
}

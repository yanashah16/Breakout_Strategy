/* Pattern Desk - Grains page (desk/grains): the combined grain / soft strategies. Loaded before app.js; uses its helpers at call time. */
"use strict";

let GR = null;
const gr = { keys: "", open: new Set(), an: null, scope: "", days: 0, poll: 0 };

async function grPoll() {
  try { GR = await api("/api/grains/state"); renderGrains(); } catch (e) { /* desk starting */ }
  if (gr.scope && gr.poll++ % 5 === 0) loadAnalysis();
}

const tfLabel = tf => tf >= 1440 ? "1D" : `${tf}m`;
const px = v => v == null ? "—" : String(Number(Number(v).toFixed(4)));
const sgn = v => (v > 0 ? "+" : "") + v;
const usd = v => v == null ? "—" : `${Math.round(v) > 0 ? "+" : Math.round(v) < 0 ? "−" : ""}$${Math.abs(Math.round(v)).toLocaleString("en-US")}`;   // whole dollars
const ax = v => `${v < 0 ? "−" : ""}$${Math.abs(Math.round(v)).toLocaleString("en-US")}`;

/* ------------------------------------------------------------------ list */
function grSubText(s) {
  const p = [];
  if (s.pos) {
    p.push(`<b>${s.pos > 0 ? "Long" : "Short"} ${Math.abs(s.pos)}</b> @ ${px(s.avg)} · stop ${px(s.stop)}${s.at_ibkr ? " (at IBKR)" : " (desk)"} · <span class="${tone(s.pl)}">${usd(s.pl)}</span>`);
    if (s.exits.length) p.push(`target ${s.exits.map(e => `${e.qty} @ ${px(e.px)}`).join(", ")}`);
  } else if (!s.on) p.push(s.off ? "Off (this sub only)" : "Off");
  else if (s.blocked) p.push(`<span class="gr-warn">${esc(s.blocked)}</span>`);
  else if (s.entries.length) p.push(s.entries.map(e => `${e.side > 0 ? "buy" : "sell"} ${e.qty} ${e.stop ? "stop" : "limit"} ${px(e.px)}`).join(" · "));
  else if (s.book) p.push(`backtest holds ${sgn(s.book)} (started earlier, not joined)`);
  else p.push("Flat");
  if (s.next_open) p.push(`next open: go to ${sgn(s.next_open.target)}`);
  if (s.note) p.push(`<span class="gr-warn">${esc(s.note)}</span>`);
  return p.join(" · ");
}

function grSubsHtml(r) {
  return r.subs.map(s => `<div class="gr-sub-row" data-sub="${esc(s.id)}">
    <button class="toggle ${s.off ? "" : "on"}" role="switch" aria-checked="${!s.off}" aria-label="Use ${esc(s.id)}" title="Use this sub-strategy"></button>
    <button class="gr-link" data-an title="Show its performance">${esc(s.tag)} ${esc(s.id)}</button>
    <span class="gr-sub gr-t">${grSubText(s)}</span>
    <span class="num ${tone(s.real)}">${usd(s.real)}</span></div>`).join("");
}

function grRowHtml(r) {
  return `<div class="gr-card" data-gr="${esc(r.id)}"><div class="row gr-row">
    <div class="c-toggle"><button class="toggle" role="switch" aria-label="Switch ${esc(r.name)} on or off"></button></div>
    <button class="gr-name" aria-expanded="false"><span class="nm">${esc(r.name)}</span> <span class="tag">${r.subs.length} ${r.subs.length > 1 ? "strategies" : "strategy"}</span>
      <span class="gr-sub gr-status"></span></button>
    <div class="c-risk"><label class="gr-sub">Risk $/trade <input type="number" min="50" step="50" placeholder="1000"></label></div>
    <div class="gr-pl"></div>
    <div><button class="btn small" data-close-gr>Close</button></div></div>
    <div class="gr-subs" hidden></div></div>`;
}

function renderGrains() {
  if (PAGE !== "grains" || !GR) return;
  const on = GR.rows.filter(r => r.enabled).length, open = GR.rows.reduce((n, r) => n + r.subs.filter(s => s.pos).length, 0);
  $("#gr-sum").textContent = `${on} of ${GR.rows.length} on · ${open} open trade${open === 1 ? "" : "s"}` + (GR.dry_run ? " · PRACTICE MODE" : ` · account ${GR.account}`);
  $("#gr-data").innerHTML = Object.entries(GR.books).map(([s, b]) => {
    const t = b.ready && !b.problem ? `${b.contract} ${px(b.price)}${b.open ? "" : " · closed"}${b.net ? ` · net ${sgn(b.net)}` : ""}` : b.problem ? `${s}: ${b.problem}` : b.warming ? `${s}: loading history…` : `${s}: off`;
    return `<span class="badge ${b.problem ? "gr-warn" : ""}">${esc(t)}</span>`;
  }).join("") + (GR.vix.ok ? "" : `<span class="badge gr-warn">VIX data old (${esc(GR.vix.date || "none")})</span>`)
    + (GR.orphans.length ? `<span class="badge gr-warn">Open trades of removed strategies: ${esc(GR.orphans.join(", "))}</span>` : "");
  const keys = GR.rows.map(r => r.id).join();
  if (keys !== gr.keys) {
    gr.keys = keys;
    $("#gr-groups").innerHTML = [...new Set(GR.rows.map(r => r.family))].map(f => `<section class="group"><div class="group-head"><h2>${esc(f)}</h2></div>
      <div class="list">${GR.rows.filter(r => r.family === f).map(grRowHtml).join("")}</div></section>`).join("");
    fillPicker(); bindGrains();
    const want = new URLSearchParams(location.search).get("show");      // /grains?show=sub:<id> opens its performance
    if (want) pick(want);
  }
  for (const r of GR.rows) {
    const el = document.querySelector(`[data-gr="${CSS.escape(r.id)}"]`), held = r.subs.filter(s => s.pos), arm = r.subs.filter(s => s.entries.length).length;
    const tg = $(".toggle", el); tg.classList.toggle("on", r.enabled); tg.setAttribute("aria-checked", r.enabled);
    const warn = r.subs.filter(s => s.note).length;
    $(".gr-status", el).innerHTML = (held.length ? `${held.length} open (net ${sgn(held.reduce((n, s) => n + s.pos, 0))})` : r.enabled ? "flat" : "off")
      + (arm ? ` · ${arm} with entry orders` : "") + (warn ? ` · <span class="gr-warn">${warn} note${warn > 1 ? "s" : ""}</span>` : "");
    $(".gr-pl", el).innerHTML = `<span class="gr-sub">open</span> <span class="num ${tone(r.pl)}">${usd(r.pl)}</span> <span class="gr-sub">today</span> <span class="num ${tone(r.today)}">${usd(r.today)}</span> <span class="gr-sub">total</span> <span class="num ${tone(r.real)}">${usd(r.real)}</span>`;
    $("[data-close-gr]", el).disabled = !held.length;
    const inp = $(".c-risk input", el);
    if (document.activeElement !== inp) inp.value = r.risk_usd ?? "";
    const box = $(".gr-subs", el), show = gr.open.has(r.id);
    box.hidden = !show; $(".gr-name", el).setAttribute("aria-expanded", show);
    if (show) box.innerHTML = grSubsHtml(r);
  }
  $("#gr-events").innerHTML = (GR.events || []).slice().reverse().map(e => `<div>${esc(e.t.replace("T", " "))} · ${esc(e.text)}</div>`).join("") || "<div class='muted'>No events yet</div>";
}

async function grDo(path, body, done) {
  try { await api(`/api/grains/${path}`, { method: "POST", body }); if (done) toast(done); await grPoll(); } catch (e) { toast(e.message, true); }
}

function bindGrains() {
  $$(".gr-card").forEach(el => {
    const id = el.dataset.gr, row = () => GR.rows.find(x => x.id === id), enc = encodeURIComponent(id);
    $(".c-toggle .toggle", el).addEventListener("click", async () => {
      const r = row(), on = !r.enabled;
      if (on && !(await confirmDialog({ title: `Switch on ${r.name}?`, text: `${r.subs.length} strategies trade ${r.inst} on account ${GR.account}${GR.dry_run ? " (practice mode)" : ""}, from the next bar close. Trades their backtests opened before now are not joined.`, ok: "Switch on" }))) return;
      grDo(`groups/${enc}/enable`, { enabled: on }, on ? "Switched on" : "Switched off - open trades finish by their rules");
    });
    $(".gr-name", el).addEventListener("click", () => { gr.open.has(id) ? gr.open.delete(id) : gr.open.add(id); renderGrains(); });
    $(".c-risk input", el).addEventListener("change", ev => grDo(`groups/${enc}/risk`, { risk_usd: Number(ev.target.value) || null }, "Risk saved - used from the next trade"));
    $("[data-close-gr]", el).addEventListener("click", async () => {
      if (await confirmDialog({ title: `Close ${row().name}?`, text: "Closes its open trades at market and switches it off.", ok: "Close", danger: true })) grDo(`groups/${enc}/close`, {}, "Closed");
    });
    $(".gr-subs", el).addEventListener("click", ev => {
      const s = ev.target.closest("[data-sub]"); if (!s) return;
      if (ev.target.closest(".toggle")) { const x = row().subs.find(q => q.id === s.dataset.sub); grDo(`subs/${encodeURIComponent(x.id)}/enable`, { enabled: x.off }); }
      else if (ev.target.closest("[data-an]")) pick(`sub:${s.dataset.sub}`);
    });
  });
}

/* ------------------------------------------------------------------ performance panel (off until something is picked) */
function fillPicker() {
  $("#gr-pick").innerHTML = `<option value="">Performance: off</option><option value="all">All combined strategies</option>` + GR.rows.map(r =>
    `<optgroup label="${esc(r.name)}"><option value="group:${esc(r.id)}">${esc(r.name)} (total)</option>${r.subs.map(s => `<option value="sub:${esc(s.id)}">${esc(s.tag)} ${esc(s.id)}</option>`).join("")}</optgroup>`).join("");
  $("#gr-pick").value = gr.scope;
}

function pick(scope) {
  gr.scope = scope; gr.an = null; $("#gr-pick").value = scope;
  const box = $("#gr-analysis"); box.hidden = !scope;
  if (scope) { box.innerHTML = `<div class="empty">Loading…</div>`; loadAnalysis(); box.scrollIntoView({ block: "nearest" }); }
}

async function loadAnalysis() {
  const want = gr.scope, days = gr.days;
  try {
    const a = await api(`/api/grains/analysis?scope=${encodeURIComponent(want)}&days=${days}`), key = JSON.stringify(a);
    if (want !== gr.scope || days !== gr.days || key === gr.an) return;
    gr.an = key; renderAnalysis(a);
  } catch (e) { if (want === gr.scope) $("#gr-analysis").innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}

function tile(label, value, sub = "", cls = "") { return `<div class="gr-tile"><div class="gr-sub">${label}</div><div class="v num ${cls}">${value}</div><div class="gr-sub">${sub}</div></div>`; }
const pct = v => v == null ? "—" : `${v}%`, dec = v => v == null ? "—" : v;

function renderAnalysis(a) {
  const s = a.stats, f = a.ref || {}, few = s.trades < 30;
  const cmp = (title, rows) => rows.length ? `<h3>${title}</h3><div class="gr-scroll"><table class="gr-table"><thead><tr><th>Strategy</th><th>Net P&amp;L</th><th>Open</th><th>Trades</th><th>Win</th><th>Profit factor</th><th>Avg trade</th><th>Max DD</th><th>Backtest avg</th><th>Backtest win</th></tr></thead><tbody>${rows.map(r =>
    `<tr><td><button class="gr-link" data-scope="${esc(r.id)}">${esc(r.name)}</button></td><td class="${tone(r.net)}">${r.trades ? usd(r.net) : "—"}</td><td class="${tone(r.open)}">${usd(r.open)}</td><td>${r.trades}</td><td>${pct(r.win)}</td><td>${dec(r.pf)}</td><td>${usd(r.avg)}</td><td>${r.trades ? usd(-r.dd) : "—"}</td><td>${usd(r.bt_avg)}</td><td>${pct(r.bt_win)}</td></tr>`).join("")}</tbody></table></div>` : "";
  $("#gr-analysis").innerHTML = `<div class="gr-an-head"><h2>${esc(a.title)}</h2><div class="seg" role="group" aria-label="Period">${[[7, "7 days"], [30, "30 days"], [0, "All"]].map(([d, t]) =>
      `<button class="btn small ${a.days === d ? "primary" : ""}" data-days="${d}" aria-pressed="${a.days === d}">${t}</button>`).join("")}<button class="btn small" data-off>Hide</button></div></div>
    <div class="gr-tiles">
      ${tile("Net P&L (closed)", s.trades ? usd(s.net) : "—", `${s.trades} trade${s.trades === 1 ? "" : "s"}`, tone(s.net))}
      ${tile("Open P&L", usd(a.open_pl), `${a.open_trades} open`, tone(a.open_pl))}
      ${tile("Win rate", pct(s.win), f.win != null ? `backtest ${f.win}%` : "")}
      ${tile("Profit factor", dec(s.pf), f.pf != null ? `backtest ${f.pf}` : "")}
      ${tile("Average trade", usd(s.avg), f.avg != null ? `backtest ${usd(f.avg)}` : "")}
      ${tile("Max drawdown", s.trades ? usd(-s.dd) : "—", s.nd != null ? `net/DD ${s.nd}` : "")}
      ${tile("Avg win / loss", `${usd(s.avg_win)} / ${usd(s.avg_loss)}`, s.best != null ? `best ${usd(s.best)}, worst ${usd(s.worst)}` : "")}
      ${tile("Long / short", s.trades ? `${usd(s.long)} / ${usd(s.short)}` : "—", s.trades ? `${s.n_long} long, ${s.trades - s.n_long} short` : "")}
      ${tile("Days", s.days ? `${s.days_up} of ${s.days} up` : "—", s.days ? `best ${usd(s.best_day)}, worst ${usd(s.worst_day)}` : "")}
      ${tile("Average hold", s.hours != null ? (s.hours >= 48 ? `${(s.hours / 24).toFixed(1)} days` : `${s.hours} h`) : "—", a.since ? `on since ${esc(a.since.slice(0, 10))}` : "")}
    </div>
    ${s.trades && few ? `<p class="gr-sub">Only ${s.trades} closed trade${s.trades === 1 ? "" : "s"}: too few to judge a strategy (30 or more is a start).</p>` : ""}
    ${s.trades ? `<h3>Closed P&amp;L over time</h3><div class="gr-chart" id="gr-chart"></div>` : `<div class="empty">No closed trades ${a.days ? `in the last ${a.days} days` : "yet"}. They show up here after the first exit.</div>`}
    ${f.trades ? `<p class="gr-sub">Backtest ${esc(f.since)} to ${esc(f.until)}: ${f.trades.toLocaleString()} trades, net/DD ${dec(f.nd)}. An average month of its last 3 years: ${f.m3_trades} trades, ${usd(f.m3_net)}; worst month ${usd(f.m3_worst)}; ${f.m3_up}% of months up.</p>` : ""}
    ${cmp("Combined strategies", a.by_group)}${cmp(a.scope === "all" ? "Every strategy" : "Strategies in it", a.by_sub)}
    ${a.trades.length ? `<h3>Closed trades</h3><div class="gr-scroll tall"><table class="gr-table"><thead><tr><th>Strategy</th><th>Side</th><th>Entry</th><th>Exit</th><th>In</th><th>Out</th><th>P&amp;L</th><th>Exit reason</th></tr></thead><tbody>${a.trades.map(t =>
      `<tr><td>${esc(t.sub)}</td><td>${t.side > 0 ? "Long" : "Short"} ${t.qty} ${esc(t.inst)}</td><td>${esc(t.entry.slice(0, 16).replace("T", " "))}</td><td>${esc(t.exit.slice(0, 16).replace("T", " "))}</td><td>${px(t.avg_in)}</td><td>${px(t.avg_out)}</td><td class="${tone(t.pnl)}">${usd(t.pnl)}</td><td>${esc(t.why)}</td></tr>`).join("")}</tbody></table></div>` : ""}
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

function initGrains() {
  $("#gr-closeall").addEventListener("click", async () => {
    if (await confirmDialog({ title: "Close all grain trades?", text: "Closes every position of this page at market and switches all strategies off.", ok: "Close all", danger: true })) grDo("close-all", {}, "All closed");
  });
  $("#gr-allon").addEventListener("click", async () => {
    if (!GR) return;
    const n = GR.rows.reduce((k, r) => k + r.subs.length, 0);
    if (await confirmDialog({ title: `Switch on all ${GR.rows.length} combined strategies?`, text: `${n} strategies then trade on account ${GR.account}${GR.dry_run ? " (practice mode)" : ""}. In the backtest up to 178 contracts were open at once.`, ok: "Switch all on" })) grDo("enable-all", { enabled: true }, "All switched on");
  });
  $("#gr-alloff").addEventListener("click", () => grDo("enable-all", { enabled: false }, "All switched off - open trades finish by their rules"));
  $("#gr-pick").addEventListener("change", ev => pick(ev.target.value));
  $("#gr-analysis").addEventListener("click", ev => {
    const d = ev.target.closest("[data-days]"), s = ev.target.closest("[data-scope]");
    if (d) { gr.days = Number(d.dataset.days); gr.an = null; loadAnalysis(); } else if (s) pick(s.dataset.scope); else if (ev.target.closest("[data-off]")) pick("");
  });
  addEventListener("resize", () => { if (gr.an && $("#gr-chart")) drawCurve($("#gr-chart"), JSON.parse(gr.an).curve); });
  grPoll();
  setInterval(grPoll, 3000);
}

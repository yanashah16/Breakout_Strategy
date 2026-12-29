/* Pattern Desk - Grains page (desk/grains) and Mean Reversion page (desk/meanrev): one switch per group, every strategy in it with its
   own position and P&L. Loaded after perf.js and before app.js; uses their helpers at call time. */
"use strict";

const BOOK = document.body.dataset.page === "meanrev"
  ? { api: "/api/meanrev", what: "mean reversion strategie", one: "market", many: "markets", risk: "Risk $ per daily ATR", warn: "No strategy holds more than 3 contracts (Nikkei 2); in the last 3 years of the backtest at most 9 were open in one market at once." }
  : { api: "/api/grains", what: "combined strategie", one: "combined strategy", many: "combined strategies", risk: "Risk $/trade", warn: "In the backtest up to 178 contracts were open at once." };

let GR = null;
const gr = { keys: "", open: new Set(), poll: 0 };

async function grPoll() {
  try { GR = await api(`${BOOK.api}/state`); renderGrains(); } catch (e) { /* desk starting */ }
  if (perf.scope && gr.poll++ % 5 === 0) loadAnalysis();
}

const tfLabel = tf => tf >= 1440 ? "1D" : `${tf}m`;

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
    <span class="num" title="total closed P&amp;L${s.today ? `, today ${usd(s.today)}` : ""}"><span class="${tone(s.real)}">${usd(s.real)}</span></span></div>`).join("");
}

function grRowHtml(r) {
  return `<div class="gr-card" data-gr="${esc(r.id)}"><div class="row gr-row">
    <div class="c-toggle"><button class="toggle" role="switch" aria-label="Switch ${esc(r.name)} on or off"></button></div>
    <button class="gr-name" aria-expanded="false"><span class="nm">${esc(r.name)}</span> <span class="tag">${r.subs.length} ${r.subs.length > 1 ? "strategies" : "strategy"}</span>
      <span class="gr-sub gr-status"></span></button>
    <div class="c-risk"><label class="gr-sub">${esc(BOOK.risk)} <input type="number" min="50" step="50" placeholder="${r.risk_default}"></label></div>
    <div class="gr-pl"></div>
    <div><button class="btn small" data-close-gr>Close</button></div></div>
    <div class="gr-subs" hidden></div></div>`;
}

function renderGrains() {
  if (!["grains", "meanrev"].includes(PAGE) || !GR) return;
  const on = GR.rows.filter(r => r.enabled).length, open = GR.rows.reduce((n, r) => n + r.subs.filter(s => s.pos).length, 0);
  $("#gr-sum").textContent = `${on} of ${GR.rows.length} on · ${open} open trade${open === 1 ? "" : "s"}` + (GR.dry_run ? " · PRACTICE MODE" : ` · account ${GR.account}`);
  $("#gr-data").innerHTML = Object.entries(GR.books).map(([s, b]) => {
    const t = b.ready && !b.problem ? `${b.contract} ${px(b.price)}${b.open ? "" : " · closed"}${b.net ? ` · net ${sgn(b.net)}` : ""}` : b.problem ? `${s}: ${b.problem}` : b.warming ? `${s}: loading history…` : `${s}: off`;
    const d = b.data, tip = d ? `Price data since ${d.since}, loaded ${d.loaded} New York time.${d.holes.length ? ` IBKR has no bars for: ${d.holes.join("; ")}` : " No gaps."}` : "";
    return `<span class="badge ${b.problem ? "gr-warn" : ""}" title="${esc(tip)}">${esc(t)}</span>`;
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
  try { await api(`${BOOK.api}/${path}`, { method: "POST", body }); if (done) toast(done); await grPoll(); } catch (e) { toast(e.message, true); }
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

function fillPicker() {
  $("#gr-pick").innerHTML = `<option value="">Performance: off</option><option value="all">All ${BOOK.what}s</option>` + GR.rows.map(r =>
    `<optgroup label="${esc(r.name)}"><option value="group:${esc(r.id)}">${esc(r.name)} (total)</option>${r.subs.map(s => `<option value="sub:${esc(s.id)}">${esc(s.tag)} ${esc(s.id)}</option>`).join("")}</optgroup>`).join("");
  $("#gr-pick").value = perf.scope;
}

function initGrains() {
  $("#gr-closeall").addEventListener("click", async () => {
    if (await confirmDialog({ title: "Close all trades of this page?", text: "Closes every position of this page at market and switches all strategies off.", ok: "Close all", danger: true })) grDo("close-all", {}, "All closed");
  });
  $("#gr-allon").addEventListener("click", async () => {
    if (!GR) return;
    const n = GR.rows.reduce((k, r) => k + r.subs.length, 0);
    if (await confirmDialog({ title: `Switch on all ${GR.rows.length} ${BOOK.many}?`, text: `${n} strategies then trade on account ${GR.account}${GR.dry_run ? " (practice mode)" : ""}. ${BOOK.warn}`, ok: "Switch all on" })) grDo("enable-all", { enabled: true }, "All switched on");
  });
  $("#gr-alloff").addEventListener("click", () => grDo("enable-all", { enabled: false }, "All switched off - open trades finish by their rules"));
  initPerf(BOOK.api);
  grPoll();
  setInterval(grPoll, 3000);
}

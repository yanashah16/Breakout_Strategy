/* Pattern Desk - Stock Patterns page (desk/stockpat): the flag + flat zone stock strategies.
   Also draws the small "Stock Patterns" group on the Strategies page.
   Loaded before app.js; uses its helpers ($, api, esc, money, tone, toast, dialogs, ICON, showMenu) at call time. */
"use strict";

let SP = null;
const sp = { keys: "", filter: "all", q: "", hist: [], open: {} };

async function spPoll() {
  try {
    SP = await api("/api/stockpat/state");
    if (PAGE === "stockpat") renderStockpat();
    if (PAGE === "strategies") renderSpGroup();
  } catch (e) { /* the desk is starting / not running */ }
}

function usd0(v) { return v ? "$" + Number(v).toLocaleString("en-US", { maximumFractionDigits: 0 }) : "—"; }
function k$(v) { return v == null ? "—" : (Math.abs(v) >= 1000 ? `$${Math.round(v / 1000)}k` : `$${Math.round(v)}`); }

/* ------------------------------------------------------------------ Strategies page: one summary group */
function renderSpGroup() {
  const box = $("#stock-group");
  if (!box || !SP) return;
  const on = SP.rows.filter(r => r.enabled).length;
  const open = SP.positions.length, legacy = SP.legacy.length;
  const upnl = SP.positions.reduce((a, p) => a + (p.pnl || 0), 0);
  box.innerHTML = `<section class="group"><div class="group-head"><h2>US Stocks · Stock Patterns</h2>
      <span class="muted">${on} of ${SP.rows.length} on</span>
      <a href="/stock-patterns" class="btn small" style="margin-left:auto">Open Stock Patterns →</a></div>
    <div class="list"><div class="row"><div class="c-name" style="min-width:0">
      <div class="s-name"><span class="nm">${SP.rows.length} flag and flat zone strategies on ${new Set(SP.rows.map(r => r.stock)).size} stocks</span></div>
      <div class="s-sub">${open ? `${open} open trade${open === 1 ? "" : "s"} · ${money(upnl)}` : "No open trades"}${legacy ? ` · ${legacy} old stock position${legacy === 1 ? "" : "s"} closing out` : ""}
        · switch them on and set the risk per trade on the Stock Patterns page</div></div></div></div></section>`;
}

/* ------------------------------------------------------------------ Stock Patterns page */
function spFamilies() { return [...new Set(SP.rows.map(r => r.family))]; }

function spMatch(r) {
  const f = sp.filter;
  if (f === "on" && !r.enabled) return false;
  if (f === "trade" && !r.has_trade) return false;
  if (f.startsWith("fam:") && r.family !== f.slice(4)) return false;
  if (sp.q) {
    const hay = `${r.name} ${r.stock} ${r.family} ${r.tf}m ${r.direction}`.toLowerCase();
    if (!sp.q.toLowerCase().split(/\s+/).every(w => hay.includes(w))) return false;
  }
  return true;
}

function spChips() {
  const chips = [["all", "All"], ["on", "On"], ["trade", "In a trade"], ...spFamilies().map(f => ["fam:" + f, f])];
  $("#sp-chips").innerHTML = chips.map(([k, t]) => `<button class="chip ${sp.filter === k ? "on" : ""}" data-f="${esc(k)}">${esc(t)}</button>`).join("");
  $$("#sp-chips .chip").forEach(b => b.addEventListener("click", () => { sp.filter = b.dataset.f; sp.keys = ""; spChips(); renderStockpat(); }));
}

function spRowHtml(r) {
  const b = r.bt || {};
  return `<div class="row sp-row" data-sp="${esc(r.id)}">
    <div class="c-toggle"><button class="toggle" role="switch" aria-label="Switch ${esc(r.name)} on or off"></button></div>
    <div class="c-name"><div class="s-name"><span class="nm">${esc(r.family)} ${r.tf}m</span>
      <span class="tag">${esc(r.direction === "Both" ? "Long + Short" : r.direction)}</span></div>
      <div class="s-sub sp-stats">backtest: net/DD ${b.net_dd ?? "—"} · ${b.per_year ?? "—"} trades/yr · win ${b.win_pct ?? "—"} % · PF ${b.pf ?? "—"} · ${k$(b.net_usd)} net, ${k$(b.dd_usd)} DD per $1k risk</div></div>
    <div class="c-qty qty"><label title="Risk per trade for this strategy. Empty = the default at the top.">Risk $
      <input type="number" min="10" step="50" data-risk placeholder="default"></label><span class="saved">Saved</span></div>
    <div class="c-status"><span class="pill"><span class="pdot"></span><span class="ptxt"></span></span><div class="s-sub num" data-pl></div></div>
    <div class="c-menu"><button class="icon-btn" aria-label="More">${ICON.more}</button></div>
  </div>`;
}

function spGroups() {
  const rows = SP.rows.filter(spMatch);
  const keys = sp.filter + "|" + sp.q + "|" + rows.map(r => r.id).join(",");
  const box = $("#sp-groups");
  if (keys !== sp.keys) {
    sp.keys = keys;
    if (!rows.length) { box.innerHTML = `<div class="empty">No strategy matches.</div>`; return; }
    const stocks = [...new Set(rows.map(r => r.stock))];
    box.innerHTML = stocks.map(s => {
      const rs = rows.filter(r => r.stock === s).sort((a, b) => a.tf - b.tf || a.family.localeCompare(b.family));
      return `<section class="group sp-stock" data-stock="${esc(s)}"><div class="group-head"><h2>${esc(s)}</h2>
        <span class="muted" data-on></span><span class="muted" data-px style="margin-left:10px"></span>
        <span style="margin-left:auto"></span>
        <button class="btn small" data-all="on">All ${esc(s)} on</button><button class="btn small" data-all="off">All off</button></div>
        <div class="list">${rs.map(spRowHtml).join("")}</div></section>`;
    }).join("");
    for (const g of $$(".sp-stock", box)) {
      const ids = rows.filter(r => r.stock === g.dataset.stock).map(r => r.id);
      $$("[data-all]", g).forEach(btn => btn.addEventListener("click", () => spMany(ids, btn.dataset.all === "on", g.dataset.stock)));
    }
    for (const el of $$("[data-sp]", box)) {
      const id = el.dataset.sp;
      $(".toggle", el).addEventListener("click", () => spToggle(id));
      $(".c-name", el).addEventListener("click", () => spAbout(id));
      $(".c-menu .icon-btn", el).addEventListener("click", e => {
        e.stopPropagation();
        const r = SP.rows.find(x => x.id === id);
        const items = [{ label: "About this strategy", run: () => spAbout(id) }];
        items.push({ label: "Its trades and P&L", run: () => { pick("sub:" + id); $("#gr-analysis").scrollIntoView({ behavior: "smooth" }); } });
        if (r && r.has_trade) items.push({ label: "Close its trade now", run: () => spClose(id, r.name) });
        showMenu(e.currentTarget, items);
      });
      const inp = $("input[data-risk]", el);
      inp.addEventListener("input", () => (inp.dataset.dirty = "1"));
      inp.addEventListener("keydown", e => { if (e.key === "Enter") inp.blur(); });
      inp.addEventListener("change", () => spSaveRowRisk(id, inp, el));
    }
  }
  for (const r of SP.rows) {
    const el = $(`[data-sp="${CSS.escape(r.id)}"]`, box);
    if (!el) continue;
    el.classList.toggle("off", !r.enabled);
    const tg = $(".toggle", el);
    tg.classList.toggle("on", r.enabled);
    tg.setAttribute("aria-checked", r.enabled ? "true" : "false");
    const p = $(".pill", el);
    p.className = "pill " + r.status.tone;
    $(".ptxt", p).textContent = r.status.text;
    $("[data-pl]", el).innerHTML = [r.pl != null ? `open <span class="${tone(r.pl)}">${usd(r.pl)}</span>` : "", r.today ? `today <span class="${tone(r.today)}">${usd(r.today)}</span>` : "",
      r.closed || r.real ? `total <span class="${tone(r.real)}">${usd(r.real)}</span> (${r.closed})` : ""].filter(Boolean).join(" · ");
    const inp = $("input[data-risk]", el);
    if (document.activeElement !== inp && !inp.dataset.dirty) {
      inp.value = r.risk_usd || "";
      inp.placeholder = SP.settings.default_risk_usd ? `${usd0(SP.settings.default_risk_usd)}` : "set default";
    }
  }
  for (const g of $$(".sp-stock", box)) {
    const s = g.dataset.stock, all = SP.rows.filter(r => r.stock === s), on = all.filter(r => r.enabled).length;
    $("[data-on]", g).textContent = `${on} of ${all.length} on`;
    const bk = SP.books[s] || {};
    const pl = all.reduce((a, r) => a + (r.pl || 0), 0), real = all.reduce((a, r) => a + r.real, 0), n = all.reduce((a, r) => a + r.closed, 0);
    $("[data-px]", g).innerHTML = (bk.price ? `last ${Number(bk.price).toFixed(2)}` : "")
      + (all.some(r => r.pl != null) ? ` · open <span class="${tone(pl)}">${usd(pl)}</span>` : "") + (n || real ? ` · total <span class="${tone(real)}">${usd(real)}</span> (${n} trade${n === 1 ? "" : "s"})` : "");
  }
}

function spDataStrip() {
  const chips = Object.entries(SP.books).filter(([, b]) => b.needed || b.ready).map(([s, b]) => {
    let tone = "idle", txt;
    if (b.ready) { tone = b.error ? "warn" : "trade"; txt = b.error ? b.error : `${b.candles.toLocaleString()} one-minute candles since ${b.from} · last ${b.last}`; }
    else if (b.error) { tone = "warn"; txt = b.error; }
    else txt = b.progress || "waiting to load";
    return `<span class="pill ${tone}" title="${esc(txt)}"><span class="pdot"></span><span class="ptxt">${esc(s)}: ${esc(txt.length > 70 ? txt.slice(0, 70) + "…" : txt)}</span></span>`;
  });
  $("#sp-data").innerHTML = chips.length ? chips.join("") :
    `<span class="muted">No stock is loaded yet: a stock's 1-minute history loads when one of its strategies is switched on (the first time ~1-2 minutes per stock, after that from the disk cache).</span>`;
}

function spTradeCard(p) {
  return `<article class="tcard ${p.attention ? "attention" : ""}">
    <div class="tc-head"><div><div class="tc-name">${esc(p.name)}</div>
      <div class="tc-sub">${p.qty} shares${p.reverse ? " · reverse trade" : ""}${p.risk_usd ? ` · risking ${money(p.risk_usd, false)}` : ""} · ${money(p.value, false)} · ${esc(p.account || "")}</div></div>
      <span class="side ${p.side.toLowerCase()}">${p.side.toUpperCase()}</span></div>
    <div class="tc-grid">
      <div><div class="k">Entry</div><div class="v">${esc(p.entry ?? "—")}</div></div>
      <div><div class="k">Stop loss</div><div class="v">${esc(p.stop ?? "—")}</div></div>
      <div><div class="k">${esc(p.target_label || "Target")}</div><div class="v">${esc(p.target ?? "—")}</div></div>
      <div><div class="k">Price now</div><div class="v">${esc(p.price ?? "—")}</div></div>
      <div style="grid-column: span 2"><div class="k">Open profit / loss</div><div class="pnl-big ${tone(p.pnl)}">${money(p.pnl)}</div>
        ${p.r !== null && p.r !== undefined ? `<div class="k">${p.r >= 0 ? "+" : ""}${Number(p.r).toFixed(2)} R${p.realised ? ` · banked ${money(p.realised)}` : ""}</div>` : ""}</div>
    </div>
    <div class="tc-story"><div class="now">${esc(p.state)}</div>${p.next ? `<div class="next">${esc(p.next)}</div>` : ""}
      ${p.attention ? `<div class="next" style="color:var(--warn)">${esc(p.attention)}</div>` : ""}
      ${p.error ? `<div class="next" style="color:var(--warn)">${esc(p.error)}</div>` : ""}</div>
    <div class="tc-foot">Opened ${esc(p.opened || "—")}${p.working ? " · order working…" : ""}<span class="grow"></span>
      <button class="btn small danger" data-sp-close="${esc(p.id)}" data-name="${esc(p.name)}">Close trade</button></div>
  </article>`;
}

function spLegacyCard(p) {
  return `<article class="tcard ${p.attention ? "attention" : ""}">
    <div class="tc-head"><div><div class="tc-name">${esc(p.stock)} <span class="muted" style="font-weight:500">· ${esc(p.strategy)} (retired)</span></div>
      <div class="tc-sub">${Math.abs(p.held)} shares</div></div>
      ${p.side ? `<span class="side ${p.side.toLowerCase()}">${p.side.toUpperCase()}</span>` : ""}</div>
    <div class="tc-grid">
      <div><div class="k">Entry</div><div class="v">${p.fill ?? p.rule_entry ?? "—"}</div></div>
      <div><div class="k">Stop loss</div><div class="v">${p.stop != null ? Number(p.stop).toFixed(2) : "—"}</div></div>
      <div><div class="k">Price now</div><div class="v">${p.price != null ? Number(p.price).toFixed(2) : "—"}</div></div>
      <div><div class="k">Open profit / loss</div><div class="v ${tone(p.upnl)}">${money(p.upnl)}</div></div>
    </div>
    <div class="tc-story"><div class="now">${esc(p.stage || "")}</div>${p.next ? `<div class="next">${esc(p.next)}</div>` : ""}
      ${p.attention ? `<div class="next" style="color:var(--warn)">${esc(p.attention)}</div>` : ""}</div>
    <div class="tc-foot">${p.working ? "order working…" : ""}<span class="grow"></span>
      ${p.attention ? `<button class="btn small" data-legacy-att="${esc(p.id)}" data-how="correct">Positions are correct</button>
        <button class="btn small" data-legacy-att="${esc(p.id)}" data-how="closed_by_hand">I closed it by hand</button>` : ""}
      <button class="btn small danger" data-legacy-close="${esc(p.id)}" data-name="${esc(p.stock + " · " + p.strategy)}">Close trade</button></div>
  </article>`;
}

function renderStockpat() {
  const s = SP;
  if (!s) return;
  const att = s.positions.filter(p => p.attention);
  $("#banner").innerHTML = (STATE ? connectionBanner(STATE) : "") + att.map(a => `
    <div class="banner warn"><div><div class="b-title">${esc(a.name)} needs attention</div><div class="b-text">${esc(a.attention)}</div></div>
      <div class="b-actions"><button class="btn small" data-spatt="${esc(a.id)}" data-how="correct">Positions are correct</button>
      <button class="btn small" data-spatt="${esc(a.id)}" data-how="closed_by_hand">I closed it by hand</button></div></div>`).join("")
    + (s.problems.length ? `<div class="banner warn"><div><div class="b-title">Some strategies could not be loaded</div><div class="b-text">${esc(s.problems.join(" · "))}</div></div></div>` : "");
  $$("[data-spatt]").forEach(b => b.addEventListener("click", () => spAttention(b.dataset.spatt, b.dataset.how)));
  const on = s.rows.filter(r => r.enabled).length;
  const upnl = s.positions.reduce((a, p) => a + (p.pnl || 0), 0);
  $("#sp-sum").textContent = `${on} of ${s.rows.length} on.`;
  $("#sp-tiles").innerHTML = `
    <div class="tile"><div class="t-label">Strategies on</div><div class="t-value">${on} / ${s.rows.length}</div></div>
    <div class="tile"><div class="t-label">Open trades</div><div class="t-value">${s.positions.length}</div></div>
    <div class="tile"><div class="t-label">Open profit / loss</div><div class="t-value ${tone(upnl)}">${s.positions.length ? money(upnl) : "—"}</div></div>
    <div class="tile"><div class="t-label">Value of open positions</div><div class="t-value">${money(s.exposure, false)}</div>
      <div class="k">${s.settings.max_exposure_usd ? "limit " + money(s.settings.max_exposure_usd, false) : "no limit"}</div></div>
    <div class="tile"><div class="t-label">Taken today</div><div class="t-value ${tone(s.today)}">${money(s.today)}</div><div class="k">New York day, sold parts included</div></div>
    <div class="tile"><div class="t-label">Taken in all</div><div class="t-value ${tone(s.real)}">${money(s.real)}</div><div class="k">${s.closed} closed trade${s.closed === 1 ? "" : "s"}</div></div>`;
  spPicker();
  spDataStrip();
  $("#sp-trades").innerHTML = s.positions.length ? `<div class="cards">${s.positions.map(spTradeCard).join("")}</div>` :
    `<div class="empty"><div class="e-title">No open trades</div>${on ? "The switched-on strategies are watching their stocks; a trade appears here the moment it opens." : "Set the risk per trade above, then switch strategies on below."}</div>`;
  $$("[data-sp-close]").forEach(b => b.addEventListener("click", () => spClose(b.dataset.spClose, b.dataset.name)));
  $("#sp-armed-wrap").hidden = !s.armed.length;
  $("#sp-armed").innerHTML = s.armed.length ? `<div class="table-wrap"><table><thead><tr><th>Strategy</th><th>Side</th><th class="r">Enters at</th>
      <th class="r">Stop</th><th>Valid until</th></tr></thead><tbody>${s.armed.flatMap(a => a.plans.map(p => `<tr><td><b>${esc(a.name)}</b></td>
      <td><span class="side ${p.side.toLowerCase()}" style="margin:0">${esc(p.side.toUpperCase())}</span></td><td class="r">${esc(p.level ?? "—")}</td>
      <td class="r">${esc(p.stop ?? "—")}</td><td>${esc(p.until || "")}${p.boost ? " · strong volume" : ""}</td></tr>`)).join("")}</tbody></table></div>` : "";
  $("#sp-legacy-wrap").hidden = !s.legacy.length;
  $("#sp-legacy").innerHTML = s.legacy.length ? `<div class="cards">${s.legacy.map(spLegacyCard).join("")}</div>` : "";
  $$("[data-legacy-close]").forEach(b => b.addEventListener("click", () => spLegacyClose(b.dataset.legacyClose, b.dataset.name)));
  $$("[data-legacy-att]").forEach(b => b.addEventListener("click", () => spLegacyAttention(b.dataset.legacyAtt, b.dataset.how)));
  if (!$("#sp-chips").children.length) spChips();
  spGroups();
  spHistory();
  for (const [id, key] of [["#sp-risk", "default_risk_usd"], ["#sp-maxpos", "max_position_usd"], ["#sp-maxexp", "max_exposure_usd"], ["#sp-maxstock", "max_stock_pct"]]) {
    const el = $(id);
    if (document.activeElement !== el && !el.dataset.dirty) el.value = s.settings[key] || (key === "default_risk_usd" ? "" : 0);
  }
  $("#sp-foot").textContent = `Account ${s.account || "—"}${s.dry_run ? " · practice mode (no real orders)" : " · LIVE orders"} · data: one 1-minute IBKR stream per stock`;
}

/* the performance panel (perf.js): everything, one stock, one strategy */
function spPicker() {
  const el = $("#gr-pick");
  if (document.activeElement === el || el.dataset.n === String(SP.rows.length)) return;
  el.dataset.n = SP.rows.length;
  el.innerHTML = `<option value="">Performance: off</option><option value="all">All stock strategies</option>` + [...new Set(SP.rows.map(r => r.stock))].map(s =>
    `<optgroup label="${esc(s)}"><option value="group:${esc(s)}">${esc(s)}, all its strategies</option>${SP.rows.filter(r => r.stock === s).map(r => `<option value="sub:${esc(r.id)}">${esc(r.name)}</option>`).join("")}</optgroup>`).join("");
  el.value = perf.scope;
}

function spHistory() {
  const rows = sp.hist;
  $("#sp-history").innerHTML = rows.length ? `<div class="table-wrap"><table><thead><tr><th>Opened</th><th>Closed</th><th>Strategy</th>
      <th>Side</th><th class="r">Shares</th><th class="r">Entry</th><th class="r">Exit</th><th>How it ended</th><th class="r">R</th><th class="r">Profit / loss</th></tr></thead><tbody>
      ${rows.map(r => `<tr><td>${esc((r.entry || "—").slice(0, 16).replace("T", " "))}</td><td>${esc((r.exit || "—").slice(0, 16).replace("T", " "))}</td>
        <td><b>${esc(r.name)}</b>${r.dry ? ' <span class="tag exp">practice</span>' : ""}</td>
        <td><span class="side ${r.side > 0 ? "long" : "short"}" style="margin:0">${r.side > 0 ? "LONG" : "SHORT"}</span></td>
        <td class="r">${r.qty}</td><td class="r">${r.avg_in != null ? Number(r.avg_in).toFixed(2) : "—"}</td>
        <td class="r">${r.avg_out != null ? Number(r.avg_out).toFixed(2) : "—"}${r.est ? ' <span class="muted" title="IBKR reported this fill without a price: the stop / target level is used">est</span>' : ""}</td>
        <td class="result">${esc(r.why || "")}</td><td class="r">${r.r != null ? r.r.toFixed(2) : "—"}</td>
        <td class="r ${tone(r.pnl)}"><b>${money(r.pnl)}</b></td></tr>`).join("")}</tbody></table></div>`
    : `<div class="empty">No closed trades yet.</div>`;
}

/* ------------------------------------------------------------------ actions */
function spRow(id) { return SP.rows.find(r => r.id === id); }

async function spToggle(id) {
  const r = spRow(id);
  if (!r.enabled) {
    if (!r.risk_eff) { toast("Enter the risk per trade first (the default at the top, or this row's Risk $)", true); return; }
    return spSetEnabled(id, true);
  }
  if (r.has_trade) {
    const d = openDialog(`${dialogHead(`Switch off ${r.name}?`)}<div class="d-body">
      <p>This strategy has an open trade. What should happen to it?</p>
      <button class="choice" data-m="after_trade"><b>Let the trade finish</b><span>Stops and targets keep working. No new trades are opened.</span></button>
      <button class="choice" data-m="close_now"><b>Close it now</b><span>Sends an order to close this strategy's shares at the market price.</span></button>
      </div><div class="d-foot"><button class="btn" data-close>Cancel</button></div>`);
    $$(".choice", d).forEach(b => b.addEventListener("click", () => { closeDialog(); spSetEnabled(id, false, b.dataset.m); }));
    return;
  }
  spSetEnabled(id, false);
}

async function spSetEnabled(id, on, mode) {
  try {
    await api(`/api/stockpat/rows/${encodeURIComponent(id)}/enable`, { method: "POST", body: { on, mode: mode || "after_trade" } });
    toast(`${spRow(id).name} is ${on ? "on" : "off"}`);
    spPoll();
  } catch (e) { toast(e.message, true); }
}

async function spMany(ids, on, stock) {
  if (on) {
    const risk = SP.settings.default_risk_usd;
    const ok = await confirmDialog({ title: `Switch on all ${ids.length} ${esc(stock)} strategies?`, ok: "Switch on",
      text: `They trade in <b>${esc(SP.account || "the selected account")}</b>${SP.dry_run ? " (practice mode)" : ""}.
        Each trade risks ${risk ? `<b>${usd0(risk)}</b>` : "its row's Risk $"} at its first stop (flat zone volume breakouts twice that).
        Several of them can be in a trade at the same time, long and short, and positions are held overnight.` });
    if (!ok) return;
  }
  try {
    await api("/api/stockpat/enable-many", { method: "POST", body: { ids, on } });
    toast(`${ids.length} ${stock} strateg${ids.length === 1 ? "y" : "ies"} ${on ? "on" : "off"}${on ? "" : " - open trades finish by their own rules"}`);
    sp.keys = "";
    spPoll();
  } catch (e) { toast(e.message, true); }
}

async function spSaveRowRisk(id, inp, el) {
  const raw = inp.value.trim();
  const v = raw === "" ? null : parseFloat(raw);
  if (v !== null && (!Number.isFinite(v) || v < 10)) { toast("Enter $10 or more, or leave it empty for the default", true); delete inp.dataset.dirty; return; }
  try {
    await api(`/api/stockpat/rows/${encodeURIComponent(id)}/risk`, { method: "POST", body: { usd: v } });
    delete inp.dataset.dirty;
    const sv = $(".saved", el);
    if (sv) { sv.classList.add("show"); setTimeout(() => sv.classList.remove("show"), 1600); }
    toast(v ? `Saved: ${spRow(id).name} risks ${usd0(v)} per trade from its next trade` : "Saved: this row uses the default risk");
    spPoll();
  } catch (e) { toast(e.message, true); delete inp.dataset.dirty; }
}

async function spSaveLimit(el, key) {
  let v = parseFloat(el.value);
  if (!Number.isFinite(v) || v < 0) v = 0;
  try {
    await api("/api/stockpat/limits", { method: "POST", body: { [key]: v } });
    delete el.dataset.dirty;
    toast(key === "default_risk_usd" ? (v ? `Every row without its own amount now risks ${usd0(v)} per trade (from its next trade)` : "Default risk cleared")
      : key === "max_position_usd" ? `One trade buys at most ${money(v || 10000, false)} of stock`
      : key === "max_stock_pct" ? (v ? `One stock holds at most ${v}% of the total limit` : "No limit per stock")
      : (v ? `New trades are skipped while the open positions would be worth more than ${money(v, false)}` : "No limit on the open stock value"));
    spPoll();
  } catch (e) { toast(e.message, true); delete el.dataset.dirty; }
}

async function spAbout(id) {
  try {
    const a = await api(`/api/stockpat/about/${encodeURIComponent(id)}`);
    openDialog(`${dialogHead(a.name)}<div class="d-body">
      <p>${esc(a.summary)}</p>
      <h4>How it enters</h4><p>${esc(a.how_it_enters)}</p>
      <h4>How it exits</h4><p>${esc(a.how_it_exits)}</p>
      <h4>Backtest</h4><p>${esc(a.backtest_text)}. Optimised from the NQ strategy ${esc(a.origin || "")}.</p></div>
      <div class="d-foot"><button class="btn" data-close>Close</button></div>`, true);
  } catch (e) { toast(e.message, true); }
}

async function spClose(id, name) {
  const ok = await confirmDialog({ title: "Close this trade?", ok: "Close at market", danger: true,
    text: `Pattern Desk will close <b>${esc(name)}</b> at the market price. The strategy stays on and can trade again.` });
  if (!ok) return;
  try { await api(`/api/stockpat/positions/${encodeURIComponent(id)}/close`, { method: "POST" }); toast("Closing order sent"); spPoll(); }
  catch (e) { toast(e.message, true); }
}

async function spAttention(id, how) {
  const ok = await confirmDialog(how === "correct" ?
    { title: "Positions are correct?", ok: "Yes, carry on", text: "Use this after you checked in TWS that the shares are really there. Orders for this stock are allowed again." } :
    { title: "Closed by hand?", ok: "Yes, I closed it", danger: true, text: "Pattern Desk will forget this trade and send no order for it. Use this only if you closed the shares yourself in TWS." });
  if (!ok) return;
  try { await api(`/api/stockpat/positions/${encodeURIComponent(id)}/attention`, { method: "POST", body: { how } }); toast("Done"); spPoll(); }
  catch (e) { toast(e.message, true); }
}

async function spLegacyClose(id, name) {
  const ok = await confirmDialog({ title: "Close this old stock trade?", ok: "Close at market", danger: true,
    text: `Pattern Desk will close <b>${esc(name)}</b> at the market price now, instead of waiting for its own exit.` });
  if (!ok) return;
  try { await api(`/api/stocks/positions/${encodeURIComponent(id)}/close`, { method: "POST" }); toast("Closing order sent"); spPoll(); }
  catch (e) { toast(e.message, true); }
}

async function spLegacyAttention(id, how) {
  const ok = await confirmDialog(how === "correct" ?
    { title: "Positions are correct?", ok: "Yes, carry on", text: "Use this after you checked in TWS that the shares are really there." } :
    { title: "Closed by hand?", ok: "Yes, I closed it", danger: true, text: "Pattern Desk will forget this trade. Use this only if you closed the shares yourself in TWS." });
  if (!ok) return;
  try { await api(`/api/stocks/positions/${encodeURIComponent(id)}/attention`, { method: "POST", body: { how } }); toast("Done"); spPoll(); }
  catch (e) { toast(e.message, true); }
}

async function spLoadHistory() {
  try { sp.hist = (await api("/api/stockpat/history")).trades; } catch (e) { /* retried */ }
}

function initStockpat() {
  for (const [id, key] of [["#sp-risk", "default_risk_usd"], ["#sp-maxpos", "max_position_usd"], ["#sp-maxexp", "max_exposure_usd"], ["#sp-maxstock", "max_stock_pct"]]) {
    const el = $(id);
    el.addEventListener("input", () => (el.dataset.dirty = "1"));
    el.addEventListener("keydown", e => { if (e.key === "Enter") el.blur(); });
    el.addEventListener("change", () => spSaveLimit(el, key));
  }
  const q = $("#sp-search");
  q.addEventListener("input", () => { sp.q = q.value.trim(); renderStockpat(); });
  $("#sp-panic").addEventListener("click", async () => {
    const ok = await confirmDialog({ title: "Close every stock pattern trade?", ok: "Close all", danger: true,
      text: "Every stock pattern strategy is switched off and <b>every position they opened</b> is closed at market. Shares you bought yourself are not touched." });
    if (!ok) return;
    try { await api("/api/stockpat/close-all", { method: "POST" }); toast("All off. Closing orders sent."); sp.keys = ""; spPoll(); }
    catch (e) { toast(e.message, true); }
  });
  spLoadHistory().then(renderStockpat);
  setInterval(spLoadHistory, 15000);
  initPerf("/api/stockpat");
  pick("all");
  setInterval(() => { if (perf.scope) loadAnalysis(); }, 15000);
}

document.addEventListener("DOMContentLoaded", () => {
  if (PAGE === "stockpat") { spPoll(); setInterval(spPoll, 2000); }
  if (PAGE === "strategies") { spPoll(); setInterval(spPoll, 5000); }
});

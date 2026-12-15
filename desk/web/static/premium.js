/* Pattern Desk - Premium Breakout page (desk/premium): long SPX options, one or more instances. */
"use strict";

let PB = null;
const pb = { hist: [] };
const PB_DELTAS = [20, 30, 40, 50];

function pbDay(iso, withYear = false) {                 // "2026-12-16" or "20261216" -> "Wed 16 Dec"
  if (!iso) return "—";
  const s = String(iso).replace(/-/g, "");
  return new Date(+s.slice(0, 4), +s.slice(4, 6) - 1, +s.slice(6, 8))
    .toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short", ...(withYear ? { year: "numeric" } : {}) });
}
function pbTime(iso) { return iso ? `${pbDay(iso.slice(0, 10))} ${iso.slice(11, 16)}` : "—"; }
function pbPx(v) { return v === null || v === undefined ? "—" : Number(v).toFixed(2); }
function pbRow(id) { return PB.rows.find(r => r.id === id); }

async function pbPoll() {
  try { PB = await api("/api/premium/state"); renderPremium(); } catch (e) { /* the top bar says so */ }
}
async function pbSend(path, body, method = "POST") {
  const res = await api(`/api/premium/${path}`, { method, body });
  await pbPoll();
  return res;
}

/* ------------------------------------------------------------------ one instance */
function pbCard(r) {
  const own = r.mode === "fixed";
  const listed = PB_DELTAS.includes(r.delta);
  const n = esc(r.id);
  return `<section class="pb-card" id="pb-${n}" data-id="${n}">
    <div class="pb-head">
      <button class="toggle" data-a="toggle" role="switch" aria-label="Switch ${esc(r.name)} on or off"></button>
      <div class="pb-name"><b>${esc(r.name)}</b><span data-v="plan"></span></div>
      <span data-v="status"></span>
      <button class="icon-btn c-menu" data-a="menu" aria-label="More">${ICON.more}</button>
    </div>
    <div class="pb-set">
      <label>DTE<select data-k="dte">${Array.from({ length: 21 }, (_, i) => `<option ${i === r.dte ? "selected" : ""}>${i}</option>`).join("")}</select></label>
      <label>Quantity (lots)<input type="number" min="1" max="${PB.max_qty}" step="1" data-k="qty" value="${r.qty}"></label>
      <label>Strikes<select data-k="strikes">
        ${(listed ? PB_DELTAS : [...PB_DELTAS, r.delta]).map(d => `<option value="${d}" ${!own && d === r.delta ? "selected" : ""}>${d} delta, picked at ${esc(r.ref_time)}</option>`).join("")}
        <option value="fixed" ${own ? "selected" : ""}>My own strikes</option></select></label>
      <div class="pb-own" ${own ? "" : "hidden"}>
        <label>CE strike<input type="number" step="5" data-k="ce" value="${r.ce ?? ""}" placeholder="none"></label>
        <label>PE strike<input type="number" step="5" data-k="pe" value="${r.pe ?? ""}" placeholder="none"></label>
        <button class="btn small" data-a="own">Use these strikes</button>
      </div>
      <button class="btn small" data-a="more">More settings</button>
    </div>
    <p class="pb-rule">Buys the first side that reaches <b>${r.trigger} ×</b> its ${esc(r.ref_time)} price, until <b>${esc(r.last_entry)}</b>.
      Stop loss <b>${r.stop_pct}%</b>. Exit <b>${r.dte === 0 ? "5 minutes before the close" : `next trading day ${esc(r.exit_time)}`}</b>. New York time.</p>
    <div data-v="alert"></div>
    <div data-v="pos"></div>
    <div data-v="sides"></div>
  </section>`;
}

function pbSides(r) {
  if (!r.sides.length) return "";
  return `<div class="table-wrap pb-table"><table><thead><tr><th>Watching</th><th class="r">Delta at ${esc(r.ref_time)}</th><th class="r">Price at ${esc(r.ref_time)}</th>
      <th class="r">Buys at</th><th class="r">Price now</th><th class="r">Bid / ask</th><th>Way to the breakout</th></tr></thead><tbody>
    ${r.sides.map(s => {
      const way = s.now === null ? 0 : Math.max(0, Math.min(100, 100 * (s.now - s.ref) / (s.trigger - s.ref)));
      return `<tr><td><b>${s.strike} ${s.side}</b> <span class="muted">${pbDay(r.expiry)}</span></td><td class="r">${s.delta ?? "—"}</td>
        <td class="r">${pbPx(s.ref)}</td><td class="r">${pbPx(s.trigger)}</td>
        <td class="r"><b>${r.watching ? pbPx(s.now) : "—"}</b></td><td class="r">${r.watching && s.now !== null ? `${pbPx(s.bid ?? 0)} / ${pbPx(s.ask)}` : "—"}</td>
        <td>${s.used ? '<span class="muted">traded today</span>' : !r.watching ? '<span class="muted">not watched any more</span>'
          : s.now === null ? '<span class="neg">no price</span>' : !s.fresh ? '<span class="neg">price not usable</span>'
          : `<span class="pb-bar"><i style="width:${way}%"></i></span> ${s.now < s.ref ? `${Math.round(100 * (s.now / s.ref - 1))}%` : `+${Math.round(100 * (s.now / s.ref - 1))}%`}`}</td></tr>`;
    }).join("")}</tbody></table></div>`;
}

function pbPos(r) {
  const p = r.pos;
  if (!p) return "";
  return `<div class="tcard pb-pos"><div class="tc-head"><div><div class="tc-name">${p.qty} × ${esc(p.what)}</div>
      <div class="tc-sub">bought ${pbTime(p.opened)} · ${esc(p.account)}</div></div>
      <span class="pnl-big ${tone(p.pnl)}" style="margin-left:auto">${money(p.pnl)}</span></div>
    <div class="tc-grid"><div><div class="k">Bought at</div><div class="v">${pbPx(p.entry)}</div></div>
      <div><div class="k">Price now${p.fresh ? "" : " (not usable)"}</div><div class="v">${pbPx(p.now)} <span class="muted">${p.now === null ? "" : `${pbPx(p.bid ?? 0)} / ${pbPx(p.ask)}`}</span></div></div>
      <div><div class="k">Stop loss</div><div class="v">${pbPx(p.stop)}</div></div></div>
    <div class="tc-foot"><span class="grow">${p.closing ? "Selling now…" : `Sells ${pbTime(p.exit_at)} New York time, or at the stop loss (regular hours only)`}</span>
      <button class="btn small danger" data-a="close" ${p.closing ? "disabled" : ""}>Close now</button></div></div>`;
}

function pbAlert(r) {
  let h = "";
  if (r.attention) h += `<div class="banner warn"><div><div class="b-title">Needs attention</div><div class="b-text">${esc(r.attention)}</div></div>
      <div class="b-actions"><button class="btn small" data-a="correct">Position is correct</button><button class="btn small" data-a="byhand">I closed it by hand</button></div></div>`;
  if (r.error) h += `<div class="banner bad"><div class="b-text">${esc(r.error)}</div></div>`;
  return h;
}

function pbPlan(r) {
  const acct = `account ${r.account_used || "not chosen"}`;
  if (r.mode === "fixed" && r.fixed_day) return `Strikes typed for ${pbDay(r.fixed_day)} · ${acct}`;
  return `Next: ${pbDay(r.next_day)}, options expiring ${r.next_expiry ? pbDay(r.next_expiry) : "— (no expiry list yet)"} · ${acct}`;
}

const PB_KEYS = ["name", "dte", "qty", "mode", "delta", "ce", "pe", "trigger", "stop_pct", "ref_time", "last_entry", "exit_time"];
function setHtml(el, html) { if (el._h !== html) { el._h = html; el.innerHTML = html; } }

function renderPremium() {
  if (!PB || !STATE) return;
  $("#banner").innerHTML = connectionBanner(STATE);
  const h = PB.hub;
  const open = PB.rows.filter(r => r.pos), pnl = open.reduce((a, r) => a + (r.pos.pnl || 0), 0);
  $("#pb-hub").innerHTML = `<div class="tile"><div class="t-label">Open trades</div><div class="t-value ${tone(pnl)}">${open.length ? `${open.length} · ${money(pnl)}` : "0"}</div></div>
    <div class="tile"><div class="t-label">New York time</div><div class="t-value">${esc(PB.now.slice(-8))}</div></div>
    <div class="tile"><div class="t-label">Trading Hub</div><div class="t-value">${h.linked ? (h.registered ? "Registered" : "Connected") : esc(h.text)}</div></div>
    <div class="tile"><div class="t-label">Live prices held open</div><div class="t-value">${PB.feeds}</div></div>`;
  const box = $("#pb-list");
  const key = JSON.stringify(PB.rows.map(r => [r.id, ...PB_KEYS.map(k => r[k])]));
  const typing = box.contains(document.activeElement) && /INPUT|SELECT/.test(document.activeElement.tagName);
  if (box._key !== key && !(typing && box._key)) {          // settings changed: draw the cards again, but never while typing
    box._key = key;
    box.innerHTML = PB.rows.map(pbCard).join("") || `<div class="empty"><div class="e-title">No instance</div>Press "Add another" to set one up.</div>`;
  }
  for (const r of PB.rows) {
    const el = $(`#pb-${CSS.escape(r.id)}`);
    if (!el) continue;
    const v = k => $(`[data-v="${k}"]`, el);
    const t = $('[data-a="toggle"]', el);
    t.className = "toggle" + (r.enabled ? " on" : "");
    t.setAttribute("aria-checked", r.enabled);
    setHtml(v("status"), `<span class="pill ${r.status.tone}"><span class="pdot"></span><span>${esc(r.status.text)}</span></span>`);
    setHtml(v("plan"), esc(pbPlan(r)));
    setHtml(v("alert"), pbAlert(r));
    setHtml(v("pos"), pbPos(r));
    setHtml(v("sides"), pbSides(r));
  }
  pbHistory();
}

function pbHistory() {
  const rows = pb.hist;
  const tot = rows.reduce((a, r) => a + r.pnl, 0), wins = rows.filter(r => r.pnl > 0).length;
  setHtml($("#pb-sum"), rows.length ? `${rows.length} trade${rows.length === 1 ? "" : "s"} · ${Math.round(100 * wins / rows.length)}% winners · <b class="${tone(tot)}">${money(tot)}</b> before commission` : "");
  setHtml($("#pb-history"), rows.length ? `<div class="table-wrap"><table><thead><tr><th>Bought</th><th>Sold</th><th>Instance</th><th>Option</th><th class="r">Lots</th>
      <th class="r">Noted price</th><th class="r">Bought at</th><th class="r">Sold at</th><th>How it ended</th><th class="r">Profit / loss</th></tr></thead><tbody>
    ${rows.map(r => `<tr><td>${pbTime(r.opened)}</td><td>${pbTime(r.closed)}</td><td><b>${esc(r.name)}</b>${r.dry_run ? ' <span class="tag exp">practice</span>' : ""}</td>
      <td>${esc(r.what)} <span class="muted">${r.dte} DTE</span></td><td class="r">${r.qty}</td><td class="r">${pbPx(r.ref)}</td><td class="r">${pbPx(r.entry)}</td><td class="r">${pbPx(r.exit)}</td>
      <td class="result">${esc(r.result)}</td><td class="r ${tone(r.pnl)}"><b>${money(r.pnl)}</b></td></tr>`).join("")}</tbody></table></div>`
    : `<div class="empty">No closed trades yet.</div>`);
}

/* ------------------------------------------------------------------ actions */
async function pbEdit(id, body, quiet = false) {
  try {
    const res = await pbSend(`rows/${encodeURIComponent(id)}`, body);
    toast(res.message);
    return true;
  } catch (e) {
    toast(e.message, true);
    if (!quiet) { $("#pb-list")._key = ""; document.activeElement.blur(); renderPremium(); }    // show the saved values again
    return false;
  }
}

async function pbToggle(r) {
  if (!r.enabled) {
    const ok = await confirmDialog({ title: `Switch on ${esc(r.name)}?`, ok: "Switch on",
      text: `It buys <b>${r.qty} lot${r.qty === 1 ? "" : "s"}</b> of SPX ${r.dte} DTE options by itself in <b>${esc(r.account_used)}</b>${
        PB.dry_run ? " (practice mode, no real orders)" : String(r.account_used).startsWith("DU") ? " (a paper account)" : " (<b>real money</b>)"}${
        r.dte ? " and holds them overnight" : ""}. The stop loss only works while Pattern Desk is running.` });
    if (!ok) return;
    return pbEnable(r, true);
  }
  if (r.busy) {
    const d = openDialog(`${dialogHead(`Switch off ${r.name}?`)}<div class="d-body"><p>It has an open trade. What should happen to it?</p>
      <button class="choice" data-m="after_trade"><b>Let the trade finish</b><span>The stop loss and the exit time keep working. No new trades.</span></button>
      <button class="choice" data-m="close_now"><b>Close it now</b><span>Sells the options at the market price.</span></button></div>
      <div class="d-foot"><button class="btn" data-close>Cancel</button></div>`);
    $$(".choice", d).forEach(b => b.addEventListener("click", () => { closeDialog(); pbEnable(r, false, b.dataset.m); }));
    return;
  }
  pbEnable(r, false);
}
async function pbEnable(r, on, mode) {
  try { await pbSend(`rows/${encodeURIComponent(r.id)}/enable`, { on, mode: mode || "after_trade" }); toast(`${r.name} is ${on ? "on" : "off"}`); }
  catch (e) { toast(e.message, true); }
}

async function pbMore(r) {
  const accts = await loadAccounts();
  const d = openDialog(`${dialogHead(`Settings of ${r.name}`)}<div class="d-body">
    <div class="field"><label for="pm-name">Name</label><input type="text" maxlength="40" id="pm-name" value="${esc(r.name)}"></div>
    <div class="field"><label for="pm-acct">IBKR account</label><select id="pm-acct"><option value="">Same as Pattern Desk (${esc(PB.account || "none")})</option>
      ${accts.length || r.account ? accountOptions(accts, r.account) : ""}</select></div>
    <div class="pb-two">
      <div class="field"><label for="pm-delta">Delta</label><input type="number" min="5" max="70" id="pm-delta" value="${r.delta}"></div>
      <div class="field"><label for="pm-trig">Buy at (× noted price)</label><input type="number" min="1.05" max="5" step="0.05" id="pm-trig" value="${r.trigger}"></div>
      <div class="field"><label for="pm-stop">Stop loss (% of entry)</label><input type="number" min="5" max="95" step="5" id="pm-stop" value="${r.stop_pct}"></div>
      <div class="field"><label for="pm-ref">Note prices at</label><input type="time" id="pm-ref" value="${esc(r.ref_time)}"></div>
      <div class="field"><label for="pm-last">No new entry after</label><input type="time" id="pm-last" value="${esc(r.last_entry)}"></div>
      <div class="field"><label for="pm-exit">Exit next day at</label><input type="time" id="pm-exit" value="${esc(r.exit_time)}"></div>
    </div><p class="muted">New York time. Backtested: 1.5 ×, 50% stop loss, prices noted 09:35, no entry after 10:30, exit 09:35.</p></div>
    <div class="d-foot"><button class="btn" data-close>Cancel</button><button class="btn primary" id="pm-ok">Save</button></div>`, true);
  $("#pm-ok", d).addEventListener("click", async () => {
    const val = k => $(`#pm-${k}`, d).value;
    const ok = await pbEdit(r.id, { name: val("name"), account: val("acct") || null, delta: val("delta"), trigger: val("trig"), stop_pct: val("stop"),
      ref_time: val("ref"), last_entry: val("last"), exit_time: val("exit") }, true);
    if (ok) closeDialog();
  });
}

async function pbAction(e) {
  const b = e.target.closest("[data-a]"), card = e.target.closest(".pb-card");
  if (!b || !card) return;
  const r = pbRow(card.dataset.id), a = b.dataset.a, id = encodeURIComponent(r.id);
  if (a === "toggle") return pbToggle(r);
  if (a === "more") return pbMore(r);
  if (a === "own") return pbEdit(r.id, { mode: "fixed", ce: $('[data-k="ce"]', card).value || null, pe: $('[data-k="pe"]', card).value || null });
  if (a === "menu") return showMenu(b, [{ label: "More settings", run: () => pbMore(r) }, { label: "Copy to a new instance", run: () => pbAdd(r) },
    { label: "Remove", danger: true, run: async () => {
      if (!await confirmDialog({ title: `Remove ${esc(r.name)}?`, text: "Its closed trades stay in the list below.", ok: "Remove", danger: true })) return;
      try { await pbSend(`rows/${id}`, undefined, "DELETE"); toast("Removed"); } catch (x) { toast(x.message, true); }
    } }]);
  try {
    if (a === "close") {
      if (await confirmDialog({ title: "Close this trade?", text: `Sells <b>${r.pos.qty} × ${esc(r.pos.what)}</b> at the market price.`, ok: "Close now", danger: true })) {
        await pbSend(`rows/${id}/close`, {}); toast("Closing order sent");
      }
    } else if (a === "correct" || a === "byhand") {
      const hand = a === "byhand";
      if (await confirmDialog(hand
        ? { title: "Closed by hand?", ok: "Yes, I closed it", danger: true, text: "Pattern Desk will forget this trade and send no order for it. Use this only if you closed it yourself in TWS." }
        : { title: "Position is correct?", ok: "Yes, carry on", text: "Use this after you checked in TWS that the options are really there. The stop loss and exit work again." })) {
        await pbSend(`rows/${id}/attention`, { how: hand ? "closed_by_hand" : "correct" }); toast("Done");
      }
    }
  } catch (x) { toast(x.message, true); }
}

function pbChange(e) {
  const k = e.target.dataset.k, card = e.target.closest(".pb-card");
  if (!k || !card || k === "ce" || k === "pe") return;       // typed strikes are saved with their own button
  if (k === "strikes") {
    const own = e.target.value === "fixed";
    $(".pb-own", card).hidden = !own;
    if (own) return;
    e.target.blur();
    return pbEdit(card.dataset.id, { mode: "delta", delta: +e.target.value });
  }
  e.target.blur();
  pbEdit(card.dataset.id, { [k]: e.target.value });
}

async function pbAdd(from) {
  const c = from ? Object.fromEntries([...PB_KEYS, "account"].map(k => [k, from[k]])) : {};
  delete c.name;
  try { await pbSend("rows", c); toast("Added, switched off. Set it up, then switch it on."); }
  catch (e) { toast(e.message, true); }
}

async function pbLoadHistory() {
  try { pb.hist = (await api("/api/premium/history")).trades; } catch (e) { /* retried */ }
}

function initPremium() {
  const box = $("#pb-list");
  box.addEventListener("click", pbAction);
  box.addEventListener("change", pbChange);
  box.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.dataset.k === "qty") e.target.blur(); });
  $("#pb-add").addEventListener("click", () => pbAdd(null));
  $("#pb-panic").addEventListener("click", async () => {
    if (!await confirmDialog({ title: "Close every Premium Breakout trade?", ok: "Close all", danger: true,
      text: "Every instance is switched off and the options they bought are sold at the market price. Nothing else is touched." })) return;
    try { await pbSend("close-all", {}); toast("All off. Closing orders sent."); } catch (e) { toast(e.message, true); }
  });
  pbLoadHistory().then(pbPoll);
  setInterval(pbPoll, 1000);
  setInterval(pbLoadHistory, 10000);
}

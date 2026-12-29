/* Pattern Desk - SPX Options page (desk/optcombo): ES / NQ futures signals traded as SPX options. */
"use strict";

let SO = null;
const so = { hist: [] };

function soPx(v) { return v === null || v === undefined ? "—" : Number(v).toFixed(2); }
function soTime(iso) {
  if (!iso) return "—";
  const d = new Date(+iso.slice(0, 4), +iso.slice(5, 7) - 1, +iso.slice(8, 10));
  return `${d.toLocaleDateString("en-GB", { day: "numeric", month: "short" })} ${iso.slice(11, 16)}`;
}
function soUsd(v) { return `$${Math.round(v).toLocaleString("en-US")}`; }
function soRow(id) { return SO.rows.find(r => r.id === id); }
function soHtml(el, html) { if (el && el._h !== html) { el._h = html; el.innerHTML = html; } }
async function soPoll() {
  try { SO = await api("/api/spx-options/state"); renderSpxOptions(); } catch (e) { /* the top bar says so */ }
}
async function soSend(path, body) {
  const res = await api(`/api/spx-options/${path}`, { method: "POST", body: body || {} });
  await soPoll();
  return res;
}
function soMoney(r) { return SO.dry_run ? " (practice mode, no real orders)" : String(r.account_used).startsWith("DU") ? " (a paper account)" : " (<b>real money</b>)"; }

/* ------------------------------------------------------------------ one strategy */
function soCard(r) {
  const n = esc(r.id), sell = r.kind === "sell";
  return `<section class="so-card" id="so-${n}" data-id="${n}">
    <div class="so-head">
      <button class="toggle" data-a="toggle" role="switch" aria-label="Start or stop ${esc(r.name)}"></button>
      <div class="so-name"><b>${esc(r.name)}</b><span data-v="plan"></span></div>
      <span data-v="status"></span>
    </div>
    <div class="so-set">
      <label>Quantity per signal<input type="number" min="1" max="${SO.max_qty}" step="1" data-k="qty" value="${r.qty}"></label>
      <label>Most lots at once<input type="number" min="0" max="500" step="1" data-k="max_lots" value="${r.max_lots}" title="0 = no limit"></label>
      <button class="btn small" data-a="more">All settings</button>
      <button class="btn small danger" data-a="closeall" hidden>Close open trades</button>
    </div>
    <p class="so-rule">${sell ? `Sells the <b>${r.delta} delta</b> option and buys a <b>${r.hedge_delta} delta</b> hedge` : `Buys the <b>${r.delta} delta</b> option`}, <b>${r.dte} DTE</b>.
      New strike after <b>${r.decay_pct}%</b> decay, next expiry at <b>${esc(r.roll_time)}</b> New York time.</p>
    <p class="so-rule">Backtest May 2022 – Dec 2026, 1 lot per signal: profit <b>${soUsd(r.ref.net)}</b>, drawdown <b>${soUsd(r.ref.dd)}</b>, ${r.ref.trades.toLocaleString("en-US")} trades, ${r.ref.win}% winners.
      At most <b>${r.ref.most_lots} lots</b> open, about <b>${soUsd(r.ref.most_capital)}</b> ${sell ? "margin" : "premium"}.</p>
    <div data-v="alert"></div>
    <div data-v="trades"></div>
  </section>`;
}
function soTrades(r) {
  if (!r.units.length) return "";
  return `<div class="table-wrap so-table"><table><thead><tr><th>Signal</th><th>Option</th><th class="r">Lots</th><th class="r">Opened at</th><th class="r">Now</th><th class="r">Bid / ask</th>
      <th>Status</th><th class="r">Profit / loss</th><th></th></tr></thead><tbody>
    ${r.units.map(u => {
      const legs = u.legs.length ? u.legs : [null], span = legs.length > 1 ? ` rowspan="${legs.length}"` : "";
      return legs.map((x, i) => `<tr>${i ? "" : `<td${span}><b>${esc(u.signal)}</b><br><span class="muted">${u.side > 0 ? "Long" : "Short"} ${esc(r.market)} · ${soTime(u.opened)}</span></td>`}
        ${x ? `<td>${esc(x.what)}${x.leg === "hedge" ? ' <span class="muted">hedge</span>' : ""}</td><td class="r">${x.qty > 0 ? "+" : ""}${x.qty}</td><td class="r">${soPx(x.entry)}</td>
          <td class="r"><b>${soPx(x.now)}</b></td><td class="r">${x.now === null ? "—" : `${soPx(x.bid || 0)} / ${soPx(x.ask)}`}</td>` : `<td colspan="5" class="muted">No option yet</td>`}
        ${i ? "" : `<td${span}><span class="pill ${u.status.tone}"><span class="pdot"></span><span>${esc(u.status.text)}</span></span></td>
          <td class="r ${tone(u.pnl)}"${span}><b>${u.pnl === null ? "—" : money(u.pnl)}</b></td>
          <td class="r"${span}><button class="btn small danger" data-a="close" data-u="${esc(u.id)}" ${u.closing ? "disabled" : ""}>Close</button></td>`}</tr>`).join("");
    }).join("")}</tbody></table></div>`;
}
function soAlert(r) {
  let h = "";
  for (const u of r.units) {
    if (u.attention) h += `<div class="banner warn"><div><div class="b-title">${esc(u.signal)} needs attention</div><div class="b-text">${esc(u.attention)}</div></div>
      <div class="b-actions"><button class="btn small" data-a="correct" data-u="${esc(u.id)}">Position is correct</button><button class="btn small" data-a="byhand" data-u="${esc(u.id)}">I closed it by hand</button></div></div>`;
    if (u.error) h += `<div class="banner bad"><div class="b-text">${esc(u.signal)}: ${esc(u.error)}</div></div>`;
  }
  const bad = r.members.filter(m => m.problem);
  if (bad.length) h += `<div class="banner warn"><div><div class="b-title">No signals from ${bad.length} of ${r.members.length} futures strategies right now</div>
      <div class="b-text">${bad.map(m => `${esc(m.name)}: ${esc(m.problem)}`).join("<br>")}</div></div></div>`;
  return h;
}
function soPlan(r) {
  const on = r.members.filter(m => !m.off).length;
  return `${on === r.members.length ? on : `${on} of ${r.members.length}`} ${r.market} signals · SPX options · account ${r.account_used || "not chosen"}`;
}
const SO_KEYS = ["qty", "max_lots", "delta", "hedge_delta", "dte", "decay_pct", "roll_time"];

function renderSpxOptions() {
  if (!SO || !STATE) return;
  soHtml($("#banner"), connectionBanner(STATE));
  const units = SO.rows.flatMap(r => r.units), pnl = units.reduce((a, u) => a + (u.pnl || 0), 0), on = SO.rows.filter(r => r.enabled).length;
  soHtml($("#so-tiles"), `<div class="tile"><div class="t-label">Running</div><div class="t-value">${on} of ${SO.rows.length}</div></div>
    <div class="tile"><div class="t-label">Open trades</div><div class="t-value ${tone(pnl)}">${units.length ? `${units.length} · ${money(pnl)}` : "0"}</div></div>
    <div class="tile"><div class="t-label">New York time</div><div class="t-value">${esc(SO.now.slice(-8))}</div></div>
    <div class="tile"><div class="t-label">Trading Hub</div><div class="t-value">${SO.hub.linked ? (SO.hub.registered ? "Registered" : "Connected") : esc(SO.hub.text)}</div></div>`);
  soHtml($("#so-problems"), (SO.problems.length ? `<div class="banner warn"><div class="b-text">${SO.problems.map(esc).join("<br>")}</div></div>` : "")
    + (SO.left.length ? `<p class="so-rule" style="margin:0 0 14px">Hedges left to expire: ${SO.left.map(x => `${x.qty} × ${esc(x.what)}`).join(", ")}</p>` : ""));
  const box = $("#so-list"), key = JSON.stringify(SO.rows.map(r => [r.id, ...SO_KEYS.map(k => r[k])]));
  const typing = box.contains(document.activeElement) && document.activeElement.tagName === "INPUT";
  if (box._key !== key && !(typing && box._key)) { box._key = key; box.innerHTML = SO.rows.map(soCard).join(""); }
  for (const r of SO.rows) {
    const el = $(`#so-${CSS.escape(r.id)}`);
    if (!el) continue;
    const v = k => $(`[data-v="${k}"]`, el), t = $('[data-a="toggle"]', el);
    t.className = "toggle" + (r.enabled ? " on" : "");
    t.setAttribute("aria-checked", r.enabled);
    $('[data-a="closeall"]', el).hidden = !r.units.length;
    soHtml(v("status"), `<span class="pill ${r.status.tone}"><span class="pdot"></span><span>${esc(r.status.text)}</span></span>`);
    soHtml(v("plan"), esc(soPlan(r)));
    soHtml(v("alert"), soAlert(r));
    soHtml(v("trades"), soTrades(r));
  }
  const rows = so.hist, tot = rows.reduce((a, r) => a + r.pnl, 0), wins = rows.filter(r => r.pnl > 0).length;
  soHtml($("#so-sum"), rows.length ? `${rows.length} trade${rows.length === 1 ? "" : "s"} · ${Math.round(100 * wins / rows.length)}% winners · <b class="${tone(tot)}">${money(tot)}</b> before commission` : "");
  soHtml($("#so-history"), rows.length ? `<div class="table-wrap"><table><thead><tr><th>Opened</th><th>Closed</th><th>Strategy</th><th>Signal</th><th>Trade</th><th class="r">Lots</th><th class="r">Strikes used</th>
      <th>How it ended</th><th class="r">Profit / loss</th></tr></thead><tbody>${rows.map(r => `<tr><td>${soTime(r.opened)}</td><td>${soTime(r.closed)}</td>
      <td><b>${esc(r.name)}</b>${r.dry_run ? ' <span class="tag exp">practice</span>' : ""}</td><td>${esc(r.signal)}</td><td>${esc(r.what || "—")}</td><td class="r">${r.qty}</td><td class="r">${r.rounds || "—"}</td>
      <td class="result">${esc(r.result)}</td><td class="r ${tone(r.pnl)}"><b>${money(r.pnl)}</b></td></tr>`).join("")}</tbody></table></div>`
    : `<div class="empty">No closed trades yet.</div>`);
}

/* ------------------------------------------------------------------ actions */
async function soEdit(id, body) {
  try { toast((await soSend(`rows/${encodeURIComponent(id)}`, body)).message); return true; }
  catch (e) { toast(e.message, true); return false; }
}
async function soEnable(r, on, mode) {
  try { await soSend(`rows/${encodeURIComponent(r.id)}/enable`, { on, mode: mode || "after_trade" }); toast(`${r.name} is ${on ? "on" : "off"}`); }
  catch (e) { toast(e.message, true); }
}
async function soToggle(r) {
  if (!r.enabled) {
    const twins = SO.rows.filter(x => x.id !== r.id && x.enabled && x.market === r.market);
    const ok = await confirmDialog({ title: `Start ${r.name}?`, ok: "Start",
      text: `It ${r.kind === "sell" ? "sells" : "buys"} <b>${r.qty} lot${r.qty === 1 ? "" : "s"}</b> of SPX options for every new signal, day and night, in <b>${esc(r.account_used)}</b>${soMoney(r)}.
        In the backtest up to <b>${r.ref.most_lots} signals</b> were open together. Futures trades that are open now are not joined.
        ${twins.length ? `<br><br><b>${twins.map(x => esc(x.name)).join(", ")}</b> also runs on ${esc(r.market)} signals: the same signal is then traded once by each of them.` : ""}` });
    if (ok) soEnable(r, true);
    return;
  }
  if (!r.units.length) return soEnable(r, false);
  const d = openDialog(`${dialogHead(`Stop ${r.name}?`)}<div class="d-body"><p>It has ${r.units.length} open trade${r.units.length > 1 ? "s" : ""}. What should happen?</p>
    <button class="choice" data-m="after_trade"><b>Let open trades finish</b><span>They close when their futures signal ends. No new trades.</span></button>
    <button class="choice" data-m="close_now"><b>Close them now</b><span>Closing orders go out at once.</span></button></div>
    <div class="d-foot"><button class="btn" data-close>Cancel</button></div>`);
  $$(".choice", d).forEach(b => b.addEventListener("click", () => { closeDialog(); soEnable(r, false, b.dataset.m); }));
}
async function soMore(r) {
  const accts = await loadAccounts(), sell = r.kind === "sell";
  const num = (k, label, min, max, hint) => `<div class="field"><label for="sm-${k}">${label}</label><input type="number" min="${min}" max="${max}" id="sm-${k}" value="${r[k]}">${hint ? `<div class="hint">${hint}</div>` : ""}</div>`;
  const box = (k, label) => `<label class="so-check"><input type="checkbox" id="sm-${k}" ${r[k] ? "checked" : ""}><span>${label}</span></label>`;
  const d = openDialog(`${dialogHead(`Settings of ${r.name}`)}<div class="d-body">
    <div class="field"><label for="sm-acct">IBKR account</label><select id="sm-acct"><option value="">Same as Pattern Desk (${esc(SO.account || "none")})</option>${accts.length || r.account ? accountOptions(accts, r.account) : ""}</select></div>
    <div class="so-two">
      ${num("qty", "Quantity per signal", 1, SO.max_qty)}${num("max_lots", "Most lots at once", 0, 500, "0 = no limit")}
      ${num("delta", "Delta of the option", 20, 80)}${sell ? num("hedge_delta", "Delta of the hedge", 1, 30) : ""}
      ${num("dte", "DTE at entry", 0, 10)}${num("decay_pct", "New strike after decay of %", 0, 99, "0 = never")}
      ${sell ? num("hedge_skip_pct", "Leave the hedge after decay of %", 0, 100, "then no exit order, it expires") : ""}
      <div class="field"><label for="sm-roll_time">Expiry day: roll at</label><input type="time" id="sm-roll_time" value="${esc(r.roll_time)}"></div>
    </div>
    <h4>Limit orders</h4>
    <div class="so-two">${num("own_secs", "Seconds at own side of the quote", 0, 300, "buy at bid, sell at ask")}${num("mid_secs", "Then seconds at the mid price", 0, 600)}</div>
    ${box("cross", "Then cross the spread, so that an entry surely fills. Closing orders always do.")}
    ${box("night", "Trade outside regular hours too (as in the backtest)")}
    <h4>Futures signals used</h4>
    <div class="so-two">${r.members.map(m => `<label class="so-check"><input type="checkbox" data-m="${esc(m.id)}" ${m.off ? "" : "checked"}><span>${esc(m.name)}</span></label>`).join("")}</div>
    <p class="muted">The backtest used 50 delta${sell ? ", 5 delta hedge" : ""}, 1 DTE, 85% decay and 15:45. Other values are not tested.</p></div>
    <div class="d-foot"><button class="btn" data-close>Cancel</button><button class="btn primary" id="sm-ok">Save</button></div>`, true);
  $("#sm-ok", d).addEventListener("click", async () => {
    const body = { account: $("#sm-acct", d).value || null, off: $$("[data-m]", d).filter(x => !x.checked).map(x => x.dataset.m) };
    for (const k of ["qty", "max_lots", "delta", "hedge_delta", "dte", "decay_pct", "hedge_skip_pct", "roll_time", "own_secs", "mid_secs"]) { const el = $(`#sm-${k}`, d); if (el) body[k] = el.value; }
    for (const k of ["cross", "night"]) body[k] = $(`#sm-${k}`, d).checked;
    if (await soEdit(r.id, body)) closeDialog();
  });
}
async function soAction(e) {
  const b = e.target.closest("[data-a]"), card = e.target.closest(".so-card");
  if (!b || !card) return;
  const r = soRow(card.dataset.id), a = b.dataset.a, u = b.dataset.u && r.units.find(x => x.id === b.dataset.u);
  if (a === "toggle") return soToggle(r);
  if (a === "more") return soMore(r);
  try {
    if (a === "closeall") {
      if (await confirmDialog({ title: `Close the open trades of ${r.name}?`, ok: "Close them", danger: true, text: `${r.units.length} open. ${r.enabled ? "The strategy stays on and trades the next new signal." : ""}` })) {
        await soSend(`rows/${encodeURIComponent(r.id)}/close`); toast("Closing orders are going out");
      }
    } else if (a === "close" && u) {
      if (await confirmDialog({ title: "Close this trade?", ok: "Close now", danger: true, text: `Closes the options of <b>${esc(u.signal)}</b>. The strategy does not enter this signal again.` })) {
        await soSend(`trades/${encodeURIComponent(u.id)}/close`); toast("Closing order is going out");
      }
    } else if ((a === "correct" || a === "byhand") && u) {
      const hand = a === "byhand";
      if (await confirmDialog(hand
        ? { title: "Closed by hand?", ok: "Yes, I closed it", danger: true, text: "Pattern Desk forgets this trade and sends no order for it. Use this only if you closed <b>all</b> its options yourself in TWS." }
        : { title: "Position is correct?", ok: "Yes, carry on", text: "Use this after you checked in TWS that the options are really there. The trade is then managed again." })) {
        await soSend(`trades/${encodeURIComponent(u.id)}/attention`, { how: hand ? "closed_by_hand" : "correct" }); toast("Done");
      }
    }
  } catch (x) { toast(x.message, true); }
}
async function soChange(e) {
  const k = e.target.dataset.k, card = e.target.closest(".so-card");
  if (!k || !card) return;
  e.target.blur();
  if (!await soEdit(card.dataset.id, { [k]: e.target.value })) { $("#so-list")._key = ""; renderSpxOptions(); }
}
async function soLoadHistory() {
  try { so.hist = (await api("/api/spx-options/history")).trades; } catch (e) { /* retried */ }
}
function initSpxOptions() {
  const box = $("#so-list");
  box.addEventListener("click", soAction);
  box.addEventListener("change", soChange);
  box.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.dataset.k) e.target.blur(); });
  $("#so-panic").addEventListener("click", async () => {
    if (!await confirmDialog({ title: "Close every SPX Options trade?", ok: "Close all", danger: true, text: "All seven strategies are switched off and the options they opened are closed." })) return;
    try { await soSend("close-all"); toast("All off. Closing orders are going out."); } catch (e) { toast(e.message, true); }
  });
  soLoadHistory().then(soPoll);
  setInterval(soPoll, 1000);
  setInterval(soLoadHistory, 10000);
}

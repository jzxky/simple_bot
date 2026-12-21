/* Income > Banking > History and Bank Work.
 *
 * History: the bank.asp statement the bot saves to bank.db — totals for a
 * range, a balance line, a breakdown by transaction type, transfers by person
 * and the full statement in the player-hub DataTable.
 * Bank Work (bank staff): bankwork.asp snapshots — bank holdings over time
 * and every account's balance with its change since the last snapshot.
 */
(function () {
  "use strict";
  let sub = "settings";
  let range = localStorage.getItem("bank-range") || "7d";
  let character = "";
  let table = null;
  let labels = {};
  let seenRev = null, latestRev = null, refreshing = false;
  const openClients = new Set();

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  }
  function money(v, signed) {
    if (v === null || v === undefined || v === "") return "";
    v = Number(v);
    const s = "$" + Math.abs(v).toLocaleString();
    if (v < 0) return "-" + s;
    return signed && v > 0 ? "+" + s : s;
  }
  function short(v) {
    v = Number(v) || 0;
    const a = Math.abs(v);
    const f = a >= 1e9 ? (a / 1e9).toFixed(a >= 1e10 ? 0 : 1) + "B" : a >= 1e6 ? (a / 1e6).toFixed(a >= 1e7 ? 0 : 1) + "M"
      : a >= 1e3 ? (a / 1e3).toFixed(a >= 1e4 ? 0 : 1) + "K" : String(a);
    return (v < 0 ? "-$" : "$") + f;
  }
  function kindLabel(k) { return labels[k] || k || ""; }
  function hoursAgo(ts) {
    if (!ts) return null;
    const t = Date.parse(ts.replace(" ", "T") + "Z");
    return isNaN(t) ? null : (Date.now() - t) / 3600000;
  }
  function ago(ts) {
    const h = hoursAgo(ts);
    if (h === null) return "never";
    if (h < 1 / 60) return "just now";
    if (h < 1) return Math.round(h * 60) + " min ago";
    if (h < 48) return Math.round(h) + "h ago";
    return Math.round(h / 24) + " days ago";
  }
  function q(extra) {
    const p = new URLSearchParams({range});
    if (character) p.set("character", character);
    return p.toString() + (extra ? "&" + extra : "");
  }

  // ── Sub tabs ─────────────────────────────────────────────────────────────
  function bankSubTab(name) {
    sub = name;
    document.querySelectorAll("#income-banking [data-bank-sub]").forEach(b =>
      b.classList.toggle("active", b.dataset.bankSub === name));
    document.getElementById("bank-sub-settings").hidden = name !== "settings";
    document.getElementById("bank-sub-history").hidden = name !== "history";
    document.getElementById("bank-sub-work").hidden = name !== "work";
    localStorage.setItem("bank-sub", name);
    if (name === "history") loadHistory();
    if (name === "work") loadWork();
  }

  async function loadCharacters() {
    const r = await fetch("/api/bank/characters" + (character ? "?character=" + encodeURIComponent(character) : ""));
    const d = await r.json();
    const sel = document.getElementById("bank-char");
    const names = d.characters.map(c => c.character);
    if (d.current && !names.includes(d.current)) names.unshift(d.current);
    character = character || d.current || names[0] || "";
    sel.innerHTML = names.map(n => `<option value="${esc(n)}"${n === character ? " selected" : ""}>${esc(n)}</option>`).join("");
    sel.hidden = names.length < 2;
    return d;
  }

  // ── History ──────────────────────────────────────────────────────────────
  async function loadHistory() {
    if (!character) await loadCharacters();
    document.querySelectorAll("#bank-range .bank-chip").forEach(b => b.classList.toggle("on", b.dataset.range === range));
    const r = await fetch("/api/bank/summary?" + q());
    const d = await r.json();
    labels = d.kind_labels || labels;
    renderHistory(d);
    if (!table) buildTable(); else table.reload();
    seenRev = latestRev;
  }

  function tile(label, value, note, cls) {
    return `<div class="bank-tile${cls ? " " + cls : ""}"><div class="bank-tile-label">${esc(label)}</div>` +
      `<div class="bank-tile-value">${value}</div>${note ? `<div class="bank-tile-note">${note}</div>` : ""}</div>`;
  }

  function renderHistory(d) {
    const empty = !d.rows_saved;
    document.getElementById("bank-empty").hidden = !empty;
    document.getElementById("bank-history-body").hidden = empty;
    const note = document.getElementById("bank-sync-note");
    const since = hoursAgo(d.last_sync);
    let txt = `Last saved ${esc(ago(d.last_sync))}`;
    if (d.oldest_saved) txt += ` · ${Number(d.rows_saved).toLocaleString()} rows back to ${esc(d.oldest_saved.slice(0, 16))}`;
    if (d.bank) txt += ` · ${esc(d.bank)} bank${d.account ? " #" + esc(d.account) : ""}`;
    if (d.sync_pending) txt += ` · <b>sync queued${d.running ? "" : " (starts when the bot runs)"}</b>`;
    const warn = since !== null && since > (d.window_days || 4) * 24 - 24;
    if (warn) txt += ` · <span class="bank-warn">⚠ The game only keeps about ${d.window_days} days. Rows older than that may be lost.</span>`;
    note.innerHTML = txt;
    if (empty) return;

    const hackNote = d.hacked_n ? `${d.hacked_n} time${d.hacked_n === 1 ? "" : "s"}` : "";
    document.getElementById("bank-tiles").innerHTML = [
      tile("Balance", esc(money(d.balance))),
      tile("Money in", esc(money(d.money_in)), "", "in"),
      tile("Money out", esc(money(d.money_out)), "", "out"),
      tile("Net", esc(money(d.net, true)), "", d.net < 0 ? "out" : "in"),
      tile("Investment profit", esc(money(d.invest_profit, true))),
      tile("Transfer fees", esc(money(d.fees))),
      tile("Lost to hacks", esc(money(d.hacked)), esc(hackNote), d.hacked ? "out" : ""),
    ].join("");

    document.getElementById("bank-chart-range").textContent =
      d.first ? `${d.first.slice(0, 16)} to ${d.last.slice(0, 16)} (game time)` : "";
    drawLine(document.getElementById("bank-chart"), (d.series || []).map(p => [p[0], p[1]]), "Balance");

    const kinds = d.kinds || [];
    document.getElementById("bank-kinds").innerHTML = kinds.length
      ? `<thead><tr><th>Type</th><th class="num">Count</th><th class="num">In</th><th class="num">Out</th></tr></thead><tbody>` +
        kinds.map(k => `<tr class="bank-click" data-kind="${esc(k.kind)}"><td>${esc(k.label)}</td><td class="num">${k.n.toLocaleString()}</td>` +
          `<td class="num in">${k.inn ? esc(money(k.inn)) : ""}</td><td class="num out">${k.outt ? esc(money(k.outt)) : ""}</td></tr>`).join("") + "</tbody>"
      : `<tbody><tr><td class="bank-muted">Nothing in this range.</td></tr></tbody>`;
    document.querySelectorAll("#bank-kinds tr[data-kind]").forEach(tr =>
      tr.addEventListener("click", () => quick(tr.dataset.kind)));

    const people = d.people || [];
    document.getElementById("bank-people").innerHTML = people.length
      ? `<thead><tr><th>Player</th><th class="num">Received</th><th class="num">Sent</th></tr></thead><tbody>` +
        people.slice(0, 50).map(p => `<tr class="bank-click" data-name="${esc(p.name)}"><td>${esc(p.name)}</td>` +
          `<td class="num in">${p.received ? esc(money(p.received)) + ` <span class="bank-muted">×${p.n_in}</span>` : ""}</td>` +
          `<td class="num out">${p.sent ? esc(money(p.sent)) + ` <span class="bank-muted">×${p.n_out}</span>` : ""}</td></tr>`).join("") + "</tbody>"
      : `<tbody><tr><td class="bank-muted">No transfers in this range.</td></tr></tbody>`;
    document.querySelectorAll("#bank-people tr[data-name]").forEach(tr =>
      tr.addEventListener("click", () => {
        if (!table) return;
        table.setFilter("kind", []);
        table.setFilter("counterparty", [tr.dataset.name]);
        document.getElementById("bank-dt").scrollIntoView({behavior: "smooth", block: "start"});
      }));
  }

  function tableFetch(qs) {
    return fetch("/api/bank/table" + qs + "&" + q()).then(r => r.json());
  }
  function buildTable() {
    table = new DataTable("bank-dt", {
      id: "bank-statement",
      columns: [
        {key: "id", label: "#", hidden: true, filter: false, type: "number"},
        {key: "server_time", label: "Time (game)", filter: false, title: true},
        {key: "kind", label: "Type", filterLabel: v => kindLabel(v), render: r => esc(kindLabel(r.kind))},
        {key: "text", label: "Transaction", filter: false},
        {key: "counterparty", label: "Player"},
        {key: "amount", label: "Change", type: "number", filter: false, cls: "num",
         render: r => `<span class="${r.amount < 0 ? "out" : r.amount > 0 ? "in" : ""}">${esc(money(r.amount, true))}</span>`},
        {key: "balance", label: "Balance", type: "number", filter: false, cls: "num", render: r => esc(money(r.balance))},
        {key: "bank", label: "Bank", hidden: true},
        {key: "account", label: "Account", hidden: true, filter: false},
      ],
      noun: "transactions", nounOne: "transaction",
      searchPlaceholder: "Search transaction or player…",
      defaultSort: [{key: "server_time", dir: "desc"}, {key: "id", dir: "desc"}],
      columnChooser: true,
      perPage: 50,
      emptyText: "No transactions in this range.",
      server: {load: tableFetch, facet: tableFetch},
      onStateChange: syncQuick,
    });
    document.querySelectorAll("#bank-quick .bank-chip").forEach(b =>
      b.addEventListener("click", () => quick(b.dataset.kind)));
    syncQuick(table.getState());
  }
  function quick(kinds) {
    if (!table) return;
    const want = kinds.split(",");
    const cur = (table.getState().filters || {}).kind || [];
    const same = cur.length === want.length && want.every(k => cur.includes(k));
    table.setFilter("kind", same ? [] : want);
  }
  function syncQuick(st) {
    const cur = (st.filters || {}).kind || [];
    document.querySelectorAll("#bank-quick .bank-chip").forEach(b => {
      const want = b.dataset.kind.split(",");
      b.classList.toggle("on", cur.length === want.length && want.every(k => cur.includes(k)));
    });
  }

  function selectRange(r) {
    range = r;
    localStorage.setItem("bank-range", r);
    if (table) table.state.page = 1;
    loadHistory();
  }
  function bankCharChange() {
    character = document.getElementById("bank-char").value;
    if (table) table.state.page = 1;
    loadHistory();
  }
  async function bankSync() {
    const btn = document.getElementById("bank-sync-btn");
    btn.disabled = true;
    try { await fetch("/api/bank/sync", {method: "POST"}); } finally { btn.disabled = false; }
    loadHistory();
  }
  function bankExport() {
    window.location = "/api/bank/export.csv?" + q();
  }

  // ── Line chart (one series, crosshair + tooltip) ─────────────────────────
  function drawLine(el, pts, name, second) {
    if (!pts.length) { el.innerHTML = `<div class="bank-muted" style="padding:20px 0">No data yet.</div>`; return; }
    const W = Math.max(280, el.clientWidth || 600), H = 180, L = 56, R = 10, T = 10, B = 24;
    const xs = pts.map(p => Date.parse(p[0].replace(" ", "T") + "Z"));
    const ys = pts.map(p => p[1]);
    let x0 = Math.min(...xs), x1 = Math.max(...xs);
    if (x0 === x1) { x0 -= 3600000; x1 += 3600000; }
    let y0 = Math.min(...ys), y1 = Math.max(...ys);
    if (y0 === y1) { y0 -= 1; y1 += 1; }
    const pad = (y1 - y0) * 0.08; y0 = Math.max(0, y0 - pad); y1 += pad;
    const X = t => L + (t - x0) / (x1 - x0) * (W - L - R);
    const Y = v => T + (1 - (v - y0) / (y1 - y0)) * (H - T - B);
    const grid = [0, 0.5, 1].map(f => {
      const v = y0 + (y1 - y0) * f, y = Y(v).toFixed(1);
      return `<line x1="${L}" x2="${W - R}" y1="${y}" y2="${y}" class="bank-grid-line"/>` +
        `<text x="${L - 6}" y="${y}" class="bank-axis" text-anchor="end" dominant-baseline="middle">${esc(short(v))}</text>`;
    }).join("");
    const fmtD = t => new Date(t).toISOString().slice(5, 16).replace("T", " ");
    const xl = `<text x="${L}" y="${H - 6}" class="bank-axis">${fmtD(x0)}</text>` +
      `<text x="${W - R}" y="${H - 6}" class="bank-axis" text-anchor="end">${fmtD(x1)}</text>`;
    const path = pts.map((p, i) => (i ? "L" : "M") + X(xs[i]).toFixed(1) + " " + Y(ys[i]).toFixed(1)).join(" ");
    const lastDot = `<circle cx="${X(xs[xs.length - 1]).toFixed(1)}" cy="${Y(ys[ys.length - 1]).toFixed(1)}" r="4" class="bank-dot"/>`;
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="${esc(name)} over time">` +
      grid + xl + `<path d="${path}" class="bank-line"/>` + lastDot +
      `<line class="bank-cross" y1="${T}" y2="${H - B}" x1="0" x2="0" visibility="hidden"/><circle class="bank-hover-dot" r="4" cx="0" cy="0" visibility="hidden"/>` +
      `<rect x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent" class="bank-hit"/></svg>` +
      `<div class="bank-tip" hidden></div>`;
    const svg = el.querySelector("svg"), tip = el.querySelector(".bank-tip");
    const cross = el.querySelector(".bank-cross"), dot = el.querySelector(".bank-hover-dot");
    function move(ev) {
      const rect = svg.getBoundingClientRect();
      const px = (ev.clientX - rect.left) / rect.width * W;
      let best = 0, bd = Infinity;
      xs.forEach((t, i) => { const dd = Math.abs(X(t) - px); if (dd < bd) { bd = dd; best = i; } });
      const cx = X(xs[best]), cy = Y(ys[best]);
      cross.setAttribute("x1", cx); cross.setAttribute("x2", cx);
      cross.setAttribute("visibility", "visible"); dot.setAttribute("visibility", "visible");
      dot.setAttribute("cx", cx); dot.setAttribute("cy", cy);
      tip.hidden = false;
      tip.innerHTML = `<div class="bank-muted">${esc(pts[best][0].slice(0, 16))}</div><b>${esc(money(ys[best]))}</b>` +
        (second ? second(best) : "");
      const left = cx / W * rect.width;
      tip.style.left = Math.min(Math.max(left, 60), rect.width - 60) + "px";
    }
    function leave() { tip.hidden = true; cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); }
    const hit = el.querySelector(".bank-hit");
    hit.addEventListener("mousemove", move);
    hit.addEventListener("touchstart", e => move(e.touches[0]), {passive: true});
    hit.addEventListener("touchmove", e => move(e.touches[0]), {passive: true});
    hit.addEventListener("mouseleave", leave);
  }

  // ── Bank Work ────────────────────────────────────────────────────────────
  async function loadWork() {
    if (!character) await loadCharacters();
    const r = await fetch("/api/bank/work?" + (character ? "character=" + encodeURIComponent(character) : ""));
    const d = await r.json();
    renderWork(d);
    seenRev = latestRev;
  }

  function renderWork(d) {
    const empty = !d.snapshots;
    document.getElementById("bank-work-empty").hidden = !empty;
    document.getElementById("bank-work-body").hidden = empty;
    let note = d.accounts_at ? `Accounts read ${esc(ago(d.accounts_at))}` : "";
    if (d.previous_at) note += ` · changes since ${esc(d.previous_at.slice(0, 16))} UTC`;
    if (d.pending) note += ` · <b>snapshot queued${d.running ? "" : " (starts when the bot runs)"}</b>`;
    if (d.details_pending && d.details_pending.length) note += ` · <b>${d.details_pending.length} account detail page(s) queued</b>`;
    if (d.unavailable_at && (!d.accounts_at || d.unavailable_at > d.accounts_at))
      note += ` · <span class="bank-warn">bankwork.asp wasn't open to this character ${esc(ago(d.unavailable_at))}</span>`;
    if (!d.staff) note += ` · <span class="bank-muted">current job isn't at the bank</span>`;
    document.getElementById("bank-work-note").innerHTML = note;
    if (empty) return;

    const lt = d.last_total || {}, latest = d.latest || {};
    const accounts = d.accounts || [];
    const open = accounts.filter(a => !a.closed);
    document.getElementById("bank-work-tiles").innerHTML = [
      tile("Bank holds", esc(money(lt.bank_total)), lt.bank ? esc(lt.bank) : ""),
      tile("Loans out", esc(money(lt.loans_total))),
      tile("Accounts", open.length.toLocaleString()),
      tile("Held in accounts", esc(money(latest.accounts_total ?? open.reduce((s, a) => s + (a.balance || 0), 0)))),
    ].join("");
    const pend = (lt.pending || "").trim();
    document.getElementById("bank-work-pending").hidden = !pend;
    document.getElementById("bank-work-pending-text").textContent = pend;
    drawLine(document.getElementById("bank-work-chart"), (d.series || []).map(p => [p[0], p[1]]), "Bank holdings",
      i => d.series[i][2] != null ? `<div class="bank-muted">Loans ${esc(money(d.series[i][2]))}</div>` : "");

    document.getElementById("bank-work-acc-note").textContent = accounts.length ? `${open.length} accounts` : "";
    const loans = accounts.some(a => a.loan || a.due);
    const rows = accounts.map(a => {
      const ch = a.change == null ? (a.new ? `<span class="bank-tag">new</span>` : "")
        : a.closed ? `<span class="bank-tag">closed</span>` : a.change ? `<span class="${a.change < 0 ? "out" : "in"}">${esc(money(a.change, true))}</span>` : "";
      const btn = a.details_id
        ? `<button type="button" class="btn-secondary bank-sm" data-details="${esc(a.details_id)}" data-holder="${esc(a.holder)}">${a.tx_saved ? "Transactions (" + a.tx_saved + ")" : "Transactions"}</button>` : "";
      const isOpen = openClients.has(a.holder);
      const name = a.details_id
        ? `<td class="bank-holder" data-details="${esc(a.details_id)}" data-holder="${esc(a.holder)}" title="Show transactions">${esc(a.holder)}${a.tx_saved ? ` <span class="bank-muted">(${a.tx_saved})</span>` : ""}</td>`
        : `<td>${esc(a.holder)}</td>`;
      return `<tr${a.closed ? ' class="bank-closed"' : ""}>${name}<td class="num">${esc(money(a.balance))}</td>` +
        `<td class="num">${ch}</td>${loans ? `<td>${esc(a.loan)}</td><td>${esc(a.due)}</td>` : ""}<td class="num bank-btn-cell">${btn}</td></tr>` +
        (isOpen ? `<tr class="bank-client-row"><td colspan="${loans ? 6 : 4}"><div class="bank-client" data-client="${esc(a.holder)}">Loading…</div></td></tr>` : "");
    }).join("");
    document.getElementById("bank-work-accounts").innerHTML =
      `<thead><tr><th>Holder</th><th class="num">Balance</th><th class="num">Change</th>${loans ? "<th>Loan</th><th>Due</th>" : ""}<th class="bank-btn-cell"></th></tr></thead><tbody>${rows}</tbody>`;
    document.querySelectorAll("#bank-work-accounts [data-details]").forEach(b =>
      b.addEventListener("click", () => toggleClient(b.dataset.holder, b.dataset.details)));
    document.querySelectorAll("#bank-work-accounts [data-client]").forEach(loadClient);
  }

  async function toggleClient(holder, did) {
    if (openClients.has(holder)) { openClients.delete(holder); loadWork(); return; }
    openClients.add(holder);
    // Always ask for a fresh read of their DETAILS page; saved rows show meanwhile.
    await fetch("/api/bank/work/details", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({id: did})});
    loadWork();
  }
  async function loadClient(el) {
    const holder = el.dataset.client;
    const r = await fetch("/api/bank/work/client?" + new URLSearchParams({holder, character}));
    const d = await r.json();
    el.innerHTML = d.rows.length
      ? `<table class="bank-table"><thead><tr><th>Time (game)</th><th>Transaction</th><th class="num">Change</th><th class="num">Balance</th></tr></thead><tbody>` +
        d.rows.map(t => `<tr><td>${esc(t.server_time)}</td><td>${esc(t.text)}</td>` +
          `<td class="num ${t.amount < 0 ? "out" : t.amount > 0 ? "in" : ""}">${esc(money(t.amount, true))}</td><td class="num">${esc(money(t.balance))}</td></tr>`).join("") +
        `</tbody></table>`
      : `<span class="bank-muted">Nothing saved yet. The bot opens their DETAILS page on its next step while it runs.</span>`;
  }
  async function bankWorkRefresh() {
    const btn = document.getElementById("bank-work-btn");
    btn.disabled = true;
    try { await fetch("/api/bank/work/refresh", {method: "POST"}); } finally { btn.disabled = false; }
    loadWork();
  }

  // ── Live refresh (app.js passes /status's bank_rev) ──────────────────────
  async function onRev(rev) {
    latestRev = rev;
    if (seenRev === null) seenRev = rev;
    if (rev === seenRev || refreshing || sub === "settings") return;
    const panel = document.getElementById(sub === "work" ? "bank-sub-work" : "bank-sub-history");
    if (!panel || panel.offsetParent === null || document.hidden) return;
    if (document.querySelector("#bank-dt tr.dt-open")) return;
    refreshing = true;
    try { if (sub === "work") await loadWork(); else await loadHistory(); } finally { refreshing = false; }
  }

  async function init() {
    if (!document.getElementById("income-banking")) return;
    document.querySelectorAll("#bank-range .bank-chip").forEach(b =>
      b.addEventListener("click", () => selectRange(b.dataset.range)));
    try {
      const d = await loadCharacters();
      const showWork = d.staff;
      const btn = document.getElementById("bank-sub-work-btn");
      btn.hidden = !showWork;
      if (!showWork) {
        // Snapshots from an earlier bank job are still worth showing.
        const w = await (await fetch("/api/bank/work")).json();
        btn.hidden = !w.snapshots;
      }
    } catch (e) { /* bot UI still works without the bank tabs */ }
    const saved = localStorage.getItem("bank-sub");
    if (saved && saved !== "settings" && !(saved === "work" && document.getElementById("bank-sub-work-btn").hidden)) bankSubTab(saved);
  }

  window.bankSubTab = bankSubTab;
  window.bankCharChange = bankCharChange;
  window.bankSync = bankSync;
  window.bankExport = bankExport;
  window.bankWorkRefresh = bankWorkRefresh;
  window.bankOnRev = onRev;
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
})();

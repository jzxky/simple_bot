/* Bot history — the "Database" tab of the Activity Log section.
 *
 * Character picker, then two sub-tabs:
 *   Table              → player-hub DataTable (sort, filter, search) with
 *                        quick category filters
 *   Character history  → a summary laid out like the game's character
 *                        history page, built from the bot's own log
 * "Import logs…" at the bottom opens an overlay to rebuild history from
 * activity log files, with a date range to tick logs quickly.
 */
(function () {
  "use strict";
  const CATEGORY_LABELS = window.ACTION_CATEGORY_LABELS || {};
  let ahCharacters = [];
  let ahCurrent = "";
  let ahTable = null;
  let loaded = false;

  function esc(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  }
  function catLabel(c) { return CATEGORY_LABELS[c] || c; }
  function money(v) {
    if (v === null || v === undefined || v === "") return "";
    v = Number(v);
    return (v < 0 ? "-$" : "$") + Math.abs(v).toLocaleString();
  }
  function fmtTs(ts) { return (ts || "").replace("T", " ").replace("Z", ""); }
  function character() { return document.getElementById("ah-char").value; }

  // Tabs inside this panel only (the page's showTab() would reset the whole card).
  function ahTab(group, name, btn) {
    const root = document.getElementById("action-history");
    root.querySelectorAll(`[data-ah-group="${group}"]`).forEach(p =>
      p.classList.toggle("ah-panel-hidden", p.dataset.ahPanel !== name));
    btn.parentElement.querySelectorAll(".tab-btn").forEach(b => b.classList.toggle("active", b === btn));
    if (name === "summary") loadSummary();
  }

  // Top-level Activity Log tabs: Text Log | Database (table) | Bot History (character
  // history layout). Database and Bot History share the character picker and import.
  function logTab(name) {
    const sec = document.getElementById("s-log");
    const ah = name === "db" || name === "history";
    sec.querySelectorAll("[data-log-panel]").forEach(p =>
      p.classList.toggle("ah-panel-hidden", ah ? p.dataset.logPanel !== "db" : p.dataset.logPanel !== name));
    sec.querySelectorAll("[data-log-tab]").forEach(b =>
      b.classList.toggle("active", b.dataset.logTab === name));
    try { localStorage.setItem("ob-log-tab", name); } catch (e) { /* private mode */ }
    if (!ah) return;
    document.querySelectorAll('#action-history [data-ah-group="actions"]').forEach(p =>
      p.classList.toggle("ah-panel-hidden", p.dataset.ahPanel !== (name === "db" ? "table" : "summary")));
    init().then(() => { if (name === "history") loadSummary(); refreshIfStale(); });
  }

  // ── Characters ────────────────────────────────────────────────────────────
  async function loadCharacterList() {
    const r = await fetch("/api/actions/characters");
    const data = await r.json();
    ahCharacters = data.characters;
    ahCurrent = data.current;
    const sel = document.getElementById("ah-char");
    const prev = sel.value;
    sel.innerHTML = ahCharacters.map(c => {
      const span = `${c.first_seen.slice(0, 10)} to ${c.current ? "now" : c.last_seen.slice(0, 10)}`;
      const tag = c.current ? "current" : c.status;
      return `<option value="${esc(c.name)}">${esc(c.name)} (${esc(span)}, ${esc(tag)})</option>`;
    }).join("") + '<option value="">All characters</option>';
    if (prev && ahCharacters.some(c => c.name === prev)) sel.value = prev;
    else if (ahCurrent && ahCharacters.some(c => c.name === ahCurrent)) sel.value = ahCurrent;
  }
  function onCharChange() {
    if (ahTable) { ahTable.state.page = 1; ahTable.reload(); }
    loadSummary();
  }

  // ── Table (player-hub DataTable, server mode) ─────────────────────────────
  function tableFetch(q) {
    const ch = character();
    return fetch("/api/actions/table" + q + (ch ? "&character=" + encodeURIComponent(ch) : "")).then(r => r.json());
  }
  // Agg and case work kinds under the game's own names.
  function kindLabel(kind) {
    return KIND_LABELS[kind] || kind || "";
  }
  function sourceLabel(v) { return v ? "Imported · " + v.replace(/^import:/, "") : "Live"; }
  function buildTable() {
    ahTable = new DataTable("ah-dt", {
      id: "actions",
      columns: [
        {key: "ts", label: "Time (UTC)", filter: false, title: true, render: r => esc(fmtTs(r.ts))},
        {key: "server_time", label: "Game time", filter: false},
        {key: "character", label: "Character", hidden: true},
        {key: "category", label: "Category", filterLabel: catLabel},
        {key: "kind", label: "Type", summary: true, filterLabel: v => kindLabel(v), render: r => esc(kindLabel(r.kind))},
        {key: "result", label: "Result", summary: "head", render: r => `<span class="pill ${esc(r.result)}">${esc(r.result)}</span>`},
        {key: "target", label: "Target"},
        {key: "amount", label: "Amount", type: "number", filter: false, cls: "num", summary: true, render: r => esc(money(r.amount))},
        {key: "paid_back", label: "Paid back", type: "number", filter: false, cls: "num", render: r => esc(money(r.paid_back))},
        {key: "city", label: "City"},
        {key: "message", label: "Message", filter: false, sortable: false, cls: "ah-msg",
         render: r => {
           const d = Object.keys(r.detail || {}).length ? "\n" + JSON.stringify(r.detail, null, 2) : "";
           return `<span title="${esc((r.message || "") + d)}">${esc(r.message)}</span>`;
         }},
        {key: "source", label: "Source", hidden: true, filterLabel: sourceLabel, render: r => esc(sourceLabel(r.source))},
      ],
      noun: "actions", nounOne: "action",
      searchPlaceholder: "Search target, type or message…",
      defaultSort: [{key: "ts", dir: "desc"}],
      columnChooser: true,
      perPage: 25,
      emptyText: "No actions recorded yet.",
      server: {load: tableFetch, facet: tableFetch},
      onStateChange: syncQuick,
    });
    document.querySelectorAll("#ah-quick .ah-chip").forEach(b =>
      b.addEventListener("click", () => quickFilter(b.dataset.cat)));
    syncQuick(ahTable.getState());
  }

  // Quick filters: one tap shows only that category; tap again to clear.
  function quickFilter(cat) {
    const cur = (ahTable.getState().filters || {}).category || [];
    const only = cur.length === 1 && cur[0] === cat;
    ahTable.setFilter("category", only ? [] : [cat]);
  }
  function syncQuick(st) {
    const cur = (st.filters || {}).category || [];
    document.querySelectorAll("#ah-quick .ah-chip").forEach(b =>
      b.classList.toggle("on", cur.length === 1 && cur[0] === b.dataset.cat));
  }

  // ── Bot History (character history layout) ───────────────────────────────
  let lastSummary = null;
  async function loadSummary() {
    const panel = document.querySelector('[data-ah-panel="summary"]');
    if (!panel || panel.classList.contains("ah-panel-hidden")) return;
    const ch = character();
    const r = await fetch("/api/actions/summary" + (ch ? "?character=" + encodeURIComponent(ch) : ""));
    lastSummary = await r.json();
    renderSummaryGrid(lastSummary);
  }

  // Laid out like the game's character history page: two columns of section
  // cards, each with a hide-zeros toggle, then a full-width Earn History table
  // grouped by earn category. Counted from the bot's own action log, so it
  // works for players without character history. Counts are successful
  // actions; the % beside a row is its success rate.
  const CRIME_ROWS = [  // [action kind, character history row name]
    ["pickpocket", "Pickpocketing"], ["mugging", "Muggings"], ["breaking", "Break & Enters"],
    ["torch", "Torches"], ["armed", "Armed Robberies"], ["hack", "Hacking"],
  ];
  const GYM_ROWS = [["weights", "Weights"], ["pool", "Pool Lengths"], ["treadmill", "Treadmill"], ["spa", "Spa / Sauna"]];
  const MEDICAL_ROWS = [["sex_change", "Sex Changes"], ["bionics", "Bionic Surgery"], ["flu", "Flu Treatment"],
                        ["recover", "Recovery"], ["dna", "DNA Processing"]];
  const FIRE_ROWS = [["fire", "Fires Put Out"], ["investigation", "Investigations"], ["inspection", "Inspections"]];
  // Labels for action types in the Database table.
  const KIND_LABELS = Object.assign(Object.fromEntries(CRIME_ROWS), {
    banking: "Banking Work", hospital: "Medical Work", lawyer: "Law Work", engineering: "Engineering",
    fire: "Fire Fighter", manufacture: "Drug manufacturing", study: "Study", degree: "Degree completed",
  });
  const CASE_TYPE_LABELS = {unknown: "Other", other: "Other"};

  function titleCase(s) { s = String(s || "–"); return s.charAt(0).toUpperCase() + s.slice(1); }
  function n(v) { return Number(v || 0).toLocaleString(); }
  function rateCell(success, fail) {
    const done = (success || 0) + (fail || 0);
    if (!done) return '<td class="ah-rate"></td>';
    const pct = Math.round(100 * success / done);
    return `<td class="ah-rate ${pct >= 75 ? "good" : pct < 40 ? "poor" : ""}" title="${n(success)} of ${n(done)} succeeded">${pct}%</td>`;
  }
  function sumOf(kinds, key) { return kinds.reduce((a, k) => a + (k[key] || 0), 0); }

  // A row: {label, value, money, rate: [success, fail], cls}. zero = hideable.
  function row(label, value, opts) { return Object.assign({label, value}, opts || {}); }
  function rowZero(r) { return !Number(r.value || 0) && !(r.rate && r.rate[1]); }
  // A row with r.sub expands (tap) to show its breakdown; which rows are open
  // is kept across live refreshes.
  const groupOpen = new Set();
  let _grp = 0;
  function rowHtml(r, withRate, hz) {
    const val = r.money ? esc(money(r.value) || "$0") : n(r.value);
    const rate = withRate ? (r.rate ? rateCell(r.rate[0], r.rate[1]) : '<td class="ah-rate"></td>') : "";
    const sub = r.sub ? (hz ? r.sub.filter(x => !rowZero(x)) : r.sub) : [];
    if (!sub.length) {
      return `<tr${r.cls ? ` class="${r.cls}"` : ""}><td class="ch-key">${esc(r.label)}</td>` +
        `<td class="ch-val${r.money ? " ch-money" : ""}">${val}</td>${rate}</tr>`;
    }
    const g = "g" + (++_grp), open = groupOpen.has(r.label);
    let html = `<tr class="ah-exp${r.cls ? " " + r.cls : ""}${open ? " open" : ""}" data-group="${g}" data-label="${esc(r.label)}" onclick="ahToggleSummaryGroup(this)">` +
      `<td class="ch-key"><span class="ah-caret">▸</span>${esc(r.label)}</td><td class="ch-val">${val}</td>${rate}</tr>`;
    for (const x of sub) {
      html += `<tr class="ah-sub${x.cls ? " " + x.cls : ""}" data-parent="${g}"${open ? "" : ' style="display:none"'}>` +
        `<td class="ch-key">${esc(x.label)}</td><td class="ch-val${x.money ? " ch-money" : ""}">${x.money ? esc(money(x.value) || "$0") : n(x.value)}</td>` +
        `${withRate ? (x.rate ? rateCell(x.rate[0], x.rate[1]) : '<td class="ah-rate"></td>') : ""}</tr>`;
    }
    return html;
  }
  function toggleSummaryGroup(tr) {
    const open = !tr.classList.contains("open");
    tr.classList.toggle("open", open);
    if (open) groupOpen.add(tr.dataset.label); else groupOpen.delete(tr.dataset.label);
    tr.closest("table").querySelectorAll(`tr.ah-sub[data-parent="${tr.dataset.group}"]`)
      .forEach(x => x.style.display = open ? "" : "none");
  }

  // Per-card "hide zero values" and the page-wide "Hide empty" toggle, both
  // remembered like the character history page's.
  function hzKey(title) { return "ah-hz-" + title; }
  function hideZeros(title) {
    try { const v = localStorage.getItem(hzKey(title)); return v === null ? true : v === "true"; } catch (e) { return true; }
  }
  function hideEmpty() { try { return localStorage.getItem("ah-hide-empty") === "true"; } catch (e) { return false; } }
  function toggleHideZeros(title) {
    try { localStorage.setItem(hzKey(title), hideZeros(title) ? "false" : "true"); } catch (e) { /* private mode */ }
    if (lastSummary) renderSummaryGrid(lastSummary);
  }
  function toggleHideEmpty() {
    try { localStorage.setItem("ah-hide-empty", hideEmpty() ? "false" : "true"); } catch (e) { /* private mode */ }
    if (lastSummary) renderSummaryGrid(lastSummary);
  }

  // One card. rows: array of row() objects. Returns "" when the page hides
  // empty cards and this one has nothing.
  function card(title, rows, note) {
    const allZero = !rows.length || rows.every(r => r.keep || rowZero(r));
    if (allZero && hideEmpty()) return "";
    const hz = hideZeros(title);
    const shown = hz ? rows.filter(r => !rowZero(r) && !(allZero && r.keep)) : rows;
    const withRate = shown.some(r => [r].concat(r.sub || []).some(x => x.rate && (x.rate[0] || x.rate[1])));
    const toggle = `<label class="toggle-label ch-hz-toggle" title="Hide zero values">
      <input type="checkbox" ${hz ? "checked" : ""} data-title="${esc(title)}" onchange="ahToggleHideZeros(this.dataset.title)">
      <span class="toggle"></span></label>`;
    const body = shown.length
      ? `<table class="ch-table">${shown.map(r => rowHtml(r, withRate, hz)).join("")}</table>`
      : `<p class="ch-empty-note">All values zero</p>`;
    return `<div class="ch-grid-item"><div class="ch-section${shown.length ? "" : " ch-section-empty"}">
      <div class="ch-section-head"><span class="ch-section-title">${esc(title)}</span>${toggle}</div>
      ${body}${note && shown.length ? `<div class="ah-sec-note">${esc(note)}</div>` : ""}</div></div>`;
  }

  // Rows for known types in a fixed order, then any others the log holds.
  function fixedRows(items, fixed, keyOf, labelOf) {
    const known = new Set(fixed.map(f => f[0]));
    const out = fixed.map(([k, label]) => {
      const it = items.find(x => keyOf(x) === k);
      return row(label, it ? it.success : 0, {rate: it ? [it.success, it.fail] : null});
    });
    items.filter(x => !known.has(keyOf(x))).sort((a, b) => (b.success || 0) - (a.success || 0))
      .forEach(x => out.push(row(labelOf(x), x.success, {rate: [x.success, x.fail]})));
    return out;
  }
  function kindRows(kinds, label) {
    return kinds.slice().sort((a, b) => (b.success || 0) - (a.success || 0))
      .map(k => row(label ? label(k.kind) : (k.kind || "–"), k.success, {rate: [k.success, k.fail]}));
  }
  function totalRow(label, kinds, opts) {
    return row(label, sumOf(kinds, "success"), Object.assign({rate: [sumOf(kinds, "success"), sumOf(kinds, "fail")], cls: "ah-total", keep: true}, opts || {}));
  }

  function renderSummaryGrid(summary) {
    const byKind = summary.by_kind || [];
    const caseTypes = (summary.case_types || []).map(t => Object.assign({}, t, {success: t.n}));
    const box = document.getElementById("ah-summary");
    _grp = 0;
    const he = document.getElementById("ah-hide-empty");
    if (he) he.checked = hideEmpty();
    const byCat = {};
    byKind.forEach(k => (byCat[k.category] = byCat[k.category] || []).push(k));
    const cat = c => byCat[c] || [];
    const kindOf = (c, kind) => cat(c).find(k => k.kind === kind);
    const ok = k => (k ? k.success || 0 : 0);
    const caseKind = kind => kindOf("case_work", kind);
    const typesOf = kind => caseTypes.filter(t => t.kind === kind);
    let html = "";

    const aggs = cat("agg"), cw = cat("case_work"), earns = cat("earn");
    const gym = cat("gym").filter(k => k.kind !== "membership");
    const cs = cat("community_service"), dogs = cat("dog_train");

    // ── Character Information: headline counts; tap a ▸ row for its breakdown ──
    const jailed = kindOf("jail", "jailed"), jb = kindOf("jail", "jailbreak");
    // Laundered money was already the player's (or a client's), so banking
    // work isn't counted as money made; Banking Work shows Total Laundered.
    const made = sumOf(aggs, "amount") + sumOf(cw.filter(k => k.kind !== "banking"), "amount") + sumOf(earns, "amount");
    const split = summary.cs_split || {};
    const GYM = Object.fromEntries(GYM_ROWS);
    const DOG = {walkdog: "Walk the Dog", throwstick: "Throw a Stick", givebone: "Give a Bone"};
    const cons = cat("consume"), sent = cat("launder");
    const mem = kindOf("gym", "membership");
    html += card("Character Information", [
      row("Community Services", sumOf(cs, "success"), {sub: kindRows(cs).concat([
        row("In Home City", split.home || 0, {cls: "ah-subtotal"}),
        row("In Other Cities", split.away || 0, {cls: "ah-subtotal"}),
        row("Served as a Sentence", split.sentence || 0, {cls: "ah-subtotal"}),
      ])}),
      row("Gym Trains", sumOf(gym, "success"), {sub: kindRows(gym, k => GYM[k] || titleCase(k))
        .concat([row("Memberships Bought", ok(mem), {cls: "ah-subtotal"})])}),
      row("Dog Trains", sumOf(dogs, "success"), {sub: kindRows(dogs, k => DOG[k] || k || "–")}),
      row("Consumables Used", sumOf(cons, "units"), {sub: cons.slice().sort((a, b) => b.units - a.units)
        .map(k => row(k.kind || "–", k.units))}),
      row("Gangster Launders", sumOf(sent, "success"), {rate: [sumOf(sent, "success"), sumOf(sent, "fail")],
        sub: kindRows(sent).concat([row("Total Sent", sumOf(sent, "amount"), {money: true, cls: "ah-subtotal"})])}),
      row("Case Work", sumOf(cw, "success"), {rate: [sumOf(cw, "success"), sumOf(cw, "fail")]}),
      row("Aggravated Crimes", sumOf(aggs, "success") + ok(jb),
          {rate: [sumOf(aggs, "success") + ok(jb), sumOf(aggs, "fail") + (jb ? jb.fail || 0 : 0)]}),
      row("Manual Earns", sumOf(earns, "success"), {rate: [sumOf(earns, "success"), sumOf(earns, "fail")]}),
      row("Times Jailed", jailed ? jailed.n : 0),
      row("Money Made", made, {money: true, cls: "ah-total"}),
    ]);

    // ── Crimes Committed (jailbreaks count with the aggravated crimes) ──
    html += card("Crimes Committed", fixedRows(aggs, CRIME_ROWS, k => k.kind, k => k.kind || "Other").concat([
      row("Jail Breaks", ok(jb), {rate: jb ? [jb.success, jb.fail] : null}),
      row("Total Aggravated", sumOf(aggs, "success") + ok(jb),
          {rate: [sumOf(aggs, "success") + ok(jb), sumOf(aggs, "fail") + (jb ? jb.fail || 0 : 0)], cls: "ah-total", keep: true}),
      row("Money Taken", sumOf(aggs, "amount"), {money: true, cls: "ah-total"}),
    ]));

    // ── Medical Work: each case type, and why cases failed ──
    const med = caseKind("hospital");
    const medRows = fixedRows(typesOf("hospital"), MEDICAL_ROWS, t => t.type, t => CASE_TYPE_LABELS[t.type] || titleCase(t.type));
    medRows.push(row("Total Treated", ok(med), {rate: med ? [med.success, med.fail] : null, cls: "ah-total", keep: true}));
    medRows.push(row("Earned", med ? med.amount : 0, {money: true, cls: "ah-total"}));
    (summary.hospital_fails || []).forEach(f => medRows.push(row("Failed · " + (f.message || "(no message)"), f.n, {cls: "ah-sub"})));
    html += card("Medical Work", medRows);

    // ── Law Work: cases defended by crime ──
    const law = caseKind("lawyer");
    html += card("Law Work", kindRowsFromTypes(typesOf("lawyer")).concat([
      row("Cases Defended", ok(law), {rate: law ? [law.success, law.fail] : null, cls: "ah-total", keep: true}),
      row("Earned", law ? law.amount : 0, {money: true, cls: "ah-total"}),
    ]));

    // ── Banking Work: launders for clients vs own money ──
    const bank = caseKind("banking");
    const own = typesOf("banking").find(t => t.type === "own"), client = typesOf("banking").find(t => t.type === "client");
    html += card("Banking Work", [
      row("Launders for Clients", client ? client.n : 0),
      row("Own Money Laundered", own ? own.n : 0),
      row("Total Laundered", bank ? bank.amount : 0, {money: true, cls: "ah-total"}),
    ]);

    // ── Engineering: each job type ──
    const eng = caseKind("engineering");
    html += card("Engineering", kindRowsFromTypes(typesOf("engineering")).concat([
      row("Total Jobs", ok(eng), {rate: eng ? [eng.success, eng.fail] : null, cls: "ah-total", keep: true}),
      row("Earned", eng ? eng.amount : 0, {money: true, cls: "ah-total"}),
    ]));

    // ── Fire Fighter: fires, investigations, inspections, plus fire duties ──
    const fire = caseKind("fire"), fd = cat("fire_duty");
    html += card("Fire Fighter", fixedRows(typesOf("fire"), FIRE_ROWS, t => t.type, t => titleCase(t.type)).concat([
      row("Total Case Work", ok(fire), {rate: fire ? [fire.success, fire.fail] : null, cls: "ah-total", keep: true}),
      row("Fire Duties", sumOf(fd, "success"), {rate: [sumOf(fd, "success"), sumOf(fd, "fail")]}),
      row("Earned", fire ? fire.amount : 0, {money: true, cls: "ah-total"}),
    ]));

    // Any other case work kind the bot logs later.
    const careerKinds = new Set(["hospital", "lawyer", "banking", "engineering", "fire"]);
    cw.filter(k => !careerKinds.has(k.kind)).forEach(k => {
      html += card(titleCase(k.kind || "Case Work"), kindRowsFromTypes(typesOf(k.kind)).concat([
        row("Total", k.success, {rate: [k.success, k.fail], cls: "ah-total", keep: true}),
        row("Earned", k.amount, {money: true, cls: "ah-total"}),
      ]));
    });

    // ── Drug Dealing ──
    const dBuy = cat("drug_buy"), dSell = cat("drug_sell");
    if (dBuy.length || dSell.length) {
      const src = {contact: "From contacts", drug_house: "Drug house", trade_offer: "Trade offers accepted",
                   middle: "!middle runs", offer: "Offers"};
      const units = (pre, ks) => ks.map(k => row(pre + (src[k.kind] || k.kind || "–"), k.units));
      html += card("Drug Dealing", [
        row("Units Bought", sumOf(dBuy, "units"), {rate: [sumOf(dBuy, "success"), sumOf(dBuy, "fail")], cls: "ah-total", keep: true}),
      ].concat(units("Bought · ", dBuy), [
        row("Spent", sumOf(dBuy, "amount"), {money: true}),
        row("Units Sold", sumOf(dSell, "units"), {rate: [sumOf(dSell, "success"), sumOf(dSell, "fail")], cls: "ah-total", keep: true}),
      ], units("Sold · ", dSell), [
        row("Sales", sumOf(dSell, "amount"), {money: true, cls: "ah-total"}),
      ]), "A sale counts when the buyer accepts the offer.");
    }

    // ── Black Market ──
    const bmBuy = cat("bm_buy"), bmSell = cat("bm_sell");
    if (bmBuy.length || bmSell.length) {
      html += card("Black Market", kindRows(bmBuy, k => "Bought · " + (k || "–"))
        .concat(kindRows(bmSell, k => "Sold · " + (k || "–")), [
          row("Spent", Math.abs(sumOf(bmBuy, "amount")), {money: true}),
          row("Sales", sumOf(bmSell, "amount"), {money: true, cls: "ah-total"}),
        ]));
    }

    // ── Business ──
    const biz = cat("business_collect");
    if (biz.length) {
      html += card("Business", [
        totalRow("Profit Collections", biz),
        row("Collected", sumOf(biz, "amount"), {money: true, cls: "ah-total"}),
      ]);
    }

    // Anything else the bot records later still shows up.
    const shown = new Set(["gym", "community_service", "dog_train", "consume", "jail", "jail_duty",
                           "agg", "case_work", "earn", "earn_queue", "fire_duty", "career_training",
                           "training_centre", "university", "drug_manufacture", "launder",
                           "drug_buy", "drug_sell", "bm_buy", "bm_sell", "business_collect"]);
    Object.keys(byCat).filter(c => !shown.has(c)).forEach(c => {
      html += card(catLabel(c), kindRows(byCat[c]));
    });

    html = `<div class="ch-grid">${html}</div>` + earnHistory(summary, cat, kindOf);

    box.innerHTML = byKind.length ? html : '<div class="ah-empty">No actions recorded yet.</div>';
  }

  // Case types (law crimes, engineering jobs) as rows, most done first.
  function kindRowsFromTypes(types) {
    return types.slice().sort((a, b) => (b.n || 0) - (a.n || 0))
      .map(t => row(CASE_TYPE_LABELS[t.type] || titleCase(t.type), t.n, {rate: [t.n, t.fail]}));
  }

  // Full-width Earn History table: category on the left, earns on the right,
  // like the game's. Auto earns run on the game's servers, so only manual
  // earns, earn queue top-ups and drug manufacturing are counted.
  function earnHistory(summary, cat, kindOf) {
    const earns = cat("earn"), queue = cat("earn_queue");
    const drugs = kindOf("drug_manufacture", "manufacture");
    const groups = summary.earn_groups || {};
    const title = "Earn History";
    const hz = hideZeros(title);
    const jd = cat("jail_duty"), gym = cat("gym").filter(k => k.kind !== "membership");
    const ct = cat("career_training"), tc = cat("training_centre");
    const study = kindOf("university", "study"), degree = kindOf("university", "degree");
    const allZero = !earns.length && !queue.length && !drugs && !jd.length
      && !cat("jail").some(k => k.kind === "stuffing" || k.kind === "gym") && !gym.length
      && !ct.length && !tc.length && !study && !degree;
    if (allZero && hideEmpty()) return "";

    const cats = [["Summary", [
      {type: "Manual earns", count: sumOf(earns, "success"), summary: true},
      {type: "Failed", count: sumOf(earns, "fail"), summary: true},
      {type: "Money earned", count: sumOf(earns, "amount"), money: true, summary: true},
      {type: "Earn queue top-ups", count: sumOf(queue, "success"), summary: true},
    ]]];
    const byGroup = {};
    earns.slice().sort((a, b) => (b.success || 0) - (a.success || 0)).forEach(k => {
      const g = groups[k.kind] || "Other";
      (byGroup[g] = byGroup[g] || []).push({type: k.kind || "–", count: k.success, rate: [k.success, k.fail]});
    });
    const order = ["General", "Secret", "Crime", "Hospital", "Funeral", "Jail"];
    Object.keys(byGroup).sort((a, b) => {
      const ia = order.indexOf(a), ib = order.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
    }).forEach(g => cats.push([g, byGroup[g]]));
    if (queue.length) {
      cats.push(["Queued", queue.slice().sort((a, b) => (b.success || 0) - (a.success || 0))
        .map(k => ({type: k.kind || "–", count: k.success}))]);
    }
    if (drugs) cats.push(["Drugs", [{type: "Drug manufacturing", count: drugs.success, rate: [drugs.success, drugs.fail]}]]);
    // Jail duties, gym trains and study done by the bot, each type with its success rate.
    const entries = (ks, label) => ks.slice().sort((a, b) => (b.success || 0) - (a.success || 0))
      .map(k => ({type: label ? label(k.kind) : (k.kind || "–"), count: k.success, rate: [k.success, k.fail]}));
    const addCat = (name, list) => {
      const have = cats.find(c => c[0] === name);
      if (have) have[1].push(...list); else cats.push([name, list]);
    };
    // Jail actions (stuffing, jail gym) sit with the jail duties.
    const JAIL_ACT = {stuffing: "Stuffing", gym: "Jail gym"};
    const ja = cat("jail").filter(k => JAIL_ACT[k.kind]);
    if (jd.length || ja.length) addCat("Jail", entries(ja, k => JAIL_ACT[k]).concat(entries(jd)));
    const GYM = Object.fromEntries(GYM_ROWS);
    if (gym.length) addCat("Gym", entries(gym, k => GYM[k] || titleCase(k)));
    const edu = entries(ct, k => "Career training · " + (k || "–")).concat(entries(tc, k => "Training centre · " + (k || "–")));
    if (study) edu.push({type: "University study", count: study.success, rate: [study.success, study.fail]});
    if (degree) edu.push({type: "Degrees completed", count: degree.success});
    if (edu.length) addCat("Study", edu);

    let rows = "";
    for (const [name, entries] of cats) {
      const list = hz ? entries.filter(e => Number(e.count || 0)) : entries;
      if (!list.length) continue;
      rows += `<tr><td class="ch-earn-cat">${esc(name)}</td><td class="ch-earn-entries">` + list.map(e => {
        const rate = e.rate && (e.rate[0] + e.rate[1]) ? Math.round(100 * e.rate[0] / (e.rate[0] + e.rate[1])) : null;
        return `<div class="ch-earn-entry${e.summary ? " ch-earn-summary" : ""}"><span class="ch-earn-label">${esc(e.type)}</span>` +
          `<span class="ch-earn-count">${e.money ? esc(money(e.count) || "$0") : n(e.count)}` +
          `${rate !== null ? ` <span class="ah-earn-rate ${rate >= 75 ? "good" : rate < 40 ? "poor" : ""}">${rate}%</span>` : ""}</span></div>`;
      }).join("") + `</td></tr>`;
    }
    const toggle = `<label class="toggle-label ch-hz-toggle" title="Hide zero values">
      <input type="checkbox" ${hz ? "checked" : ""} data-title="${title}" onchange="ahToggleHideZeros(this.dataset.title)">
      <span class="toggle"></span></label>`;
    return `<div class="ch-section ch-section-full ah-earn-history">
      <div class="ch-section-head"><span class="ch-section-title">${title}</span>${toggle}</div>
      ${rows ? `<table class="ch-earn-table">${rows}</table>` : '<p class="ch-empty-note">All values zero</p>'}
      <div class="ah-sec-note">Auto earns can't be counted: the game runs the auto earn queue on its own servers.</div></div>`;
  }

  function table(headers, rows) {
    return `<table class="ah-table"><thead><tr>${headers.map((h, i) =>
      `<th class="${i ? "num" : ""}">${esc(h)}</th>`).join("")}</tr></thead><tbody>${rows.map(r =>
      `<tr>${r.map((c, i) => `<td class="${i ? "num" : ""}">${esc(c)}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
  }

  // ── Import from activity logs ───────────────────────────────────────────────
  async function loadLogs() {
    const r = await fetch("/api/actions/logs");
    const data = await r.json();
    const inp = document.getElementById("imp-char");
    if (!inp.value) inp.value = document.getElementById("ah-char").value || data.current || "";
    document.getElementById("imp-char-list").innerHTML =
      ahCharacters.map(c => `<option value="${esc(c.name)}">`).join("");
    const body = document.getElementById("imp-logs");
    document.getElementById("imp-all").checked = false;
    if (!data.logs.length) {
      body.innerHTML = '<tr><td colspan="4" class="ah-empty">No activity logs found.</td></tr>';
      return;
    }
    const end = document.getElementById("imp-end");
    if (!end.value) end.value = data.game_date || "";
    body.innerHTML = data.logs.map(l => `<tr>
        <td><input type="checkbox" class="imp-file" value="${esc(l.file)}"
                   data-start="${esc(l.start || "")}" data-end="${esc(l.end || l.start || "")}"></td>
        <td>${esc(l.file)}</td>
        <td class="num">${(l.size / 1024).toFixed(0)} KB</td>
        <td>${l.imported.map(i => `${esc(i.character)} (${i.rows})`).join(", ") || "–"}</td>
      </tr>`).join("");
    if (document.getElementById("imp-start").value) selectRange();
  }
  function toggleAllLogs(on) {
    document.querySelectorAll(".imp-file").forEach(c => c.checked = on);
    document.getElementById("imp-range-note").textContent = "";
  }
  // Tick every log that was written to between the start and end dates.
  function selectRange() {
    const start = document.getElementById("imp-start").value;
    const end = document.getElementById("imp-end").value;
    const note = document.getElementById("imp-range-note");
    if (!start && !end) { note.textContent = ""; return; }
    if (start && end && start > end) { note.textContent = "Start date is after the end date."; return; }
    let n = 0;
    document.querySelectorAll(".imp-file").forEach(c => {
      const fs = c.dataset.start, fe = c.dataset.end || fs;
      const on = !!fs && (!end || fs <= end) && (!start || fe >= start);
      c.checked = on;
      if (on) n++;
    });
    document.getElementById("imp-all").checked = false;
    note.textContent = `${n} log${n === 1 ? "" : "s"} selected`;
  }
  function openImport() {
    document.getElementById("ah-import-overlay").classList.add("active");
    document.body.classList.add("ah-modal-open");
    loadLogs();
  }
  function closeImport() {
    document.getElementById("ah-import-overlay").classList.remove("active");
    document.body.classList.remove("ah-modal-open");
  }
  async function runImport(dryRun) {
    const files = [...document.querySelectorAll(".imp-file:checked")].map(c => c.value);
    const character = document.getElementById("imp-char").value.trim();
    const status = document.getElementById("imp-status");
    const out = document.getElementById("imp-result");
    if (!files.length) { status.textContent = "Select at least one log."; return; }
    if (!character) { status.textContent = "Enter the character name."; return; }
    const existing = ahCharacters.some(c => c.name === character);
    if (!dryRun && !existing &&
        !confirm(`"${character}" isn't a character in the database yet. Import as a new character?`)) return;
    status.textContent = dryRun ? "Reading logs…" : "Importing…";
    const r = await fetch("/api/actions/import", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({files, character, dry_run: dryRun}),
    });
    const data = await r.json();
    if (!r.ok) { status.innerHTML = `<span class="imp-err">${esc(data.error || "Import failed")}</span>`; return; }
    status.textContent = (dryRun ? "Preview: " : "Imported ") +
      `${data.total.toLocaleString()} actions for ${data.character}` + (dryRun ? " (nothing saved yet)" : ".");
    out.innerHTML = '<div class="ah-box">' + table(
      ["Log file", "Actions", "Skipped (already live)", "By category"],
      data.files.map(f => f.error ? [f.file, "–", "–", f.error] : [
        f.file, f.rows, f.skipped_live,
        Object.entries(f.by_category).map(([k, v]) => `${catLabel(k)} ${v}`).join(", ") || "none",
      ])) + "</div>";
    if (!dryRun) {
      await loadCharacterList();
      document.getElementById("ah-char").value = character;
      loadLogs();
      onCharChange();
    }
  }

  // ── Live refresh ──────────────────────────────────────────────────────────
  // app.js passes /status's actions_rev here on every poll (every ~3 s). When it
  // moves, the visible table / summary is re-fetched in place: filters, sort,
  // page, search, open panels and expanded rows are kept, and nothing flashes.
  // While hidden (other tab, background browser tab) or while the person is
  // mid-interaction, the refresh waits and runs once they're done.
  let seenRev = null;   // revision the tables were last loaded at
  let latestRev = null; // newest revision /status reported
  let refreshing = false;
  function visible(el) { return !!el && el.offsetParent !== null; }
  function busy() {
    const root = document.getElementById("action-history");
    if (!root) return true;
    if (document.getElementById("ah-import-overlay")?.classList.contains("active")) return true;
    // Expanded phone cards would collapse on re-render.
    if (root.querySelector("#ah-dt tr.dt-open")) return true;
    return false;
  }
  async function refreshIfStale() {
    if (!loaded || refreshing || latestRev === null || latestRev === seenRev) return;
    if (document.hidden || busy()) return;
    const tableShown = visible(document.getElementById("ah-dt"));
    const summaryShown = visible(document.getElementById("ah-summary"));
    if (!tableShown && !summaryShown) return;
    refreshing = true;
    const rev = latestRev;
    try {
      // Rebuilding the picker's options would close it if it's open.
      if (document.activeElement !== document.getElementById("ah-char")) await loadCharacterList();
      const jobs = [];
      if (tableShown && ahTable) jobs.push(ahTable.reload({quiet: true}));
      if (summaryShown) jobs.push(loadSummary());
      await Promise.all(jobs);
      seenRev = rev;
    } catch (e) { /* offline for a moment: retry on the next poll */ }
    finally { refreshing = false; }
  }
  function onActionsRev(rev) {
    if (rev == null) return;
    latestRev = rev;
    refreshIfStale();
  }
  document.addEventListener("visibilitychange", refreshIfStale);

  // The picker sticks just under the main menu, which is itself sticky.
  function setStickyTop() {
    const bar = document.getElementById("main-tab-bar");
    const root = document.getElementById("action-history");
    if (bar && root) root.style.setProperty("--ah-sticky-top", bar.offsetHeight + "px");
  }

  // ── Init: load when the Activity Log section is first opened ─────────────
  async function init() {
    if (loaded || !document.getElementById("action-history")) return;
    loaded = true;
    seenRev = latestRev;
    setStickyTop();
    window.addEventListener("resize", setStickyTop);
    await loadCharacterList();
    buildTable();
  }
  window.ahTab = ahTab;
  window.ahLogTab = logTab;
  window.ahSelectRange = selectRange;
  window.ahOpenImport = openImport;
  window.ahCloseImport = closeImport;
  window.ahOnCharChange = onCharChange;
  window.ahToggleHideZeros = toggleHideZeros;
  window.ahToggleSummaryGroup = toggleSummaryGroup;
  window.ahToggleHideEmpty = toggleHideEmpty;
  window.ahToggleAllLogs = toggleAllLogs;
  window.ahRunImport = runImport;
  window.ahInit = init;
  window.ahOnActionsRev = onActionsRev;
  // Load the database the first time its tab is shown.
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && document.getElementById("ah-import-overlay")?.classList.contains("active")) closeImport();
  });
  document.addEventListener("DOMContentLoaded", () => {
    let tab = "text";
    try { tab = localStorage.getItem("ob-log-tab") || "text"; } catch (e) { /* private mode */ }
    if (tab === "db" || tab === "history") logTab(tab);
  });
})();

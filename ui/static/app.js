function _pctClass(pct) {
  if (pct == null) return "pct-none";
  if (pct < 25) return "pct-low";
  if (pct < 50) return "pct-mid";
  if (pct < 75) return "pct-high";
  return "pct-full";
}
function _applyProgress(bgEl, pctEl, pct) {
  if (!bgEl) return;
  const cls = _pctClass(pct);
  bgEl.className = "stat-progress-bg " + cls;
  bgEl.style.width = (pct != null ? pct : 0) + "%";
  if (pctEl) {
    pctEl.className = "stat-pct " + cls;
    pctEl.textContent = pct != null ? pct + "%" : "--";
  }
}

let _earnCatalog = [];
let _earnsLastUpdated = 0;

const ACTION_SUB_MAP = {
  community_service: [],  // bot always picks the highest tier automatically
  career_training: [
    ["fire","Fire Department"],
    ["customs","Customs"],
    ["police","Police"],
  ],
  university: [
    ["","All"],
    ["Business","Business"],
    ["Science","Science"],
    ["Medicine","Medicine"],
    ["Engineering","Engineering"],
    ["Law","Law"],
  ],
  training_centre: [
    ["Jui Jitsu","Jui Jitsu"],
    ["Muay Thai","Muay Thai"],
    ["Karate","Karate"],
    ["MMA","MMA"],
  ],
  drug_manufacturing: [],
};

function loadAvailableEarns() {
  const earnTypeSel = document.getElementById("earn_type");
  const currentType = earnTypeSel ? earnTypeSel.dataset.current || "" : "";
  fetch("/api/available_earns")
    .then(r => r.json())
    .then(opts => {
      _earnCatalog = opts;
      _populateEarnCategories(currentType);
    })
    .catch(() => {});
}

function _showAllEarns() {
  const cb = document.getElementById("earn_show_all");
  return cb && cb.checked;
}

// Earn Mode change: a manual-only earn (Pizza Restaurant, Local 7/11,
// Bar/Nightclub) can't be queued in Auto mode — keep Manual and explain.
function onEarnModeChange(sel) {
  const earnSel = document.getElementById("earn_type");
  const current = earnSel ? (earnSel.value || earnSel.dataset.current || "") : "";
  if (sel.value === "auto" && current.startsWith("manual:")) {
    sel.value = "manual";
    const entry = _earnCatalog.find(e => _earnValue(e) === current);
    document.getElementById("earn-mode-block-name").textContent =
      entry ? entry.label : current.slice("manual:".length);
    document.getElementById("earn-mode-block").classList.add("active");
    return;
  }
  _populateEarnCategories();
  if (sel.value === "manual") {
    // The save drops the planner's queued final batches — reload it to match.
    _doSave().then(() => loadEarnPlanner()).catch(() => {});
    _updateIncomePills();
    _updateIncomeTabColors();
    return;
  }
  autoSave();
}

function closeEarnModeBlock() {
  document.getElementById("earn-mode-block").classList.remove("active");
}

function _earnModeIsManual() {
  const m = document.getElementById("earn_mode");
  return !!m && m.value === "manual";
}

// The value the bot stores for an earn: its auto schedule value, or
// "manual:<data-earn>" for manual-only earns.
function _earnValue(e) {
  if (e.schedule_value) return e.schedule_value;
  return e.data_earn ? "manual:" + e.data_earn : "";
}

// Currently usable: Auto mode → offered in the auto list; Manual mode → a
// real (non-trapped) option in the manual list.
function _earnUsable(e, manualMode) {
  if (e.enabled === false) return false;
  if (manualMode) {
    if (e.manual_available !== undefined) return e.manual_available === true && !!_earnValue(e);
    return e.available === true && !!_earnValue(e);
  }
  return !!e.schedule_value && e.available === true;
}

// Earn selector: one dropdown with the categories as <optgroup> headers (same
// style as the Earn Planner's add selector).
function _populateEarnCategories(selectedEarnType) {
  const sel = document.getElementById("earn_type");
  if (!sel) return;

  // When called without an argument (e.g. from Show All toggle), preserve
  // the currently selected earn so the dropdown doesn't reset.
  if (selectedEarnType === undefined) {
    selectedEarnType = sel.value || sel.dataset.current || "";
  }

  // Default: only earns currently available on the earn page. Show All lists
  // every earn in the catalog — including ones not currently offered
  // (enabled === false) — so you can pick one ahead of time.
  const showAll = _showAllEarns();
  const manualMode = _earnModeIsManual();
  const groups = new Map();   // category -> [entries], in catalog order
  _earnCatalog.forEach(e => {
    if (!showAll && !_earnUsable(e, manualMode)) return;
    const cat = e.category || "Uncategorized";
    if (!groups.has(cat)) groups.set(cat, []);
    groups.get(cat).push(e);
  });

  if (!groups.size) {
    // Preserve current value so a failed/empty catalog load doesn't overwrite config
    const preserved = selectedEarnType || "";
    sel.innerHTML = preserved
      ? `<option value="${escHtml(preserved)}">${escHtml(preserved)}</option>`
      : '<option value="">— no earns available —</option>';
    _updateEarnsPills();
    return;
  }

  let html = "";
  let found = false;
  groups.forEach((items, cat) => {
    html += `<optgroup label="${escHtml(cat)}">` + items.map(e => {
      // Manual-only earns (no schedule value, e.g. Pizza Restaurant) can be
      // used in Manual earn mode; in Auto mode they can't be queued.
      const value = _earnValue(e);
      if (!value) return `<option disabled>${escHtml(e.label || "?")}</option>`;
      if (!e.schedule_value && !manualMode) {
        return `<option disabled>${escHtml(e.label || "?")} (manual mode only)</option>`;
      }
      const selected = value === selectedEarnType;
      if (selected) found = true;
      return `<option value="${escHtml(value)}"${selected ? " selected" : ""}>${escHtml(e.label || value)}</option>`;
    }).join("") + "</optgroup>";
  });
  // Keep the saved earn selectable even if it's hidden by the current filter,
  // so re-rendering never silently switches earns.
  if (selectedEarnType && !found) {
    const entry = _earnCatalog.find(e => _earnValue(e) === selectedEarnType);
    const label = entry ? (entry.label || selectedEarnType) : selectedEarnType;
    html = `<option value="${escHtml(selectedEarnType)}" selected>${escHtml(label)} (not available)</option>` + html;
  }
  sel.innerHTML = html;
  _updateEarnsPills();
}

// ── Earn Planner ─────────────────────────────────────────────────────────────
let _earnPlannerLimits = {};   // {schedule_value: limit} — current save payload
let _earnPlannerData = null;   // last /api/earn_planner response

function loadEarnPlanner() {
  fetch("/api/earn_planner")
    .then(r => r.json())
    .then(d => {
      _earnPlannerData = d;
      _syncEarnPlannerHistory(d.history_enabled);
      const charEl = document.getElementById("earn-planner-character");
      if (charEl) {
        charEl.style.display = d.character ? "" : "none";
        charEl.innerHTML = d.character ? `Plan for <b>${escHtml(d.character)}</b> — each character keeps its own plan.` : "";
      }
      _renderEarnPlannerDefault(d);
      const waitEl = document.getElementById("earn-planner-waiting");
      if (waitEl) {
        waitEl.style.display = d.waiting ? "" : "none";
        if (d.waiting && d.earns_enabled && d.default_earn) {
          waitEl.textContent = `No earn in the queue is available — using the default earn (${_earnPlannerLabel(d, d.default_earn)}). The queue is re-checked after each earns list refresh.`;
        } else if (d.waiting) {
          waitEl.textContent = "No earn in the queue is available — earns are disabled. The planner rechecks every 10 minutes and turns earns back on when one becomes available.";
        }
      }
      const intEl = document.getElementById("earn-planner-interval");
      if (intEl && d.history_interval) intEl.textContent = d.history_interval + " min";
      _earnPlannerLimits = {};
      (d.earns || []).forEach(e => { _earnPlannerLimits[e.value] = e.limit; });
      _renderEarnPlanner();
      _syncEarnPlannerLock();
    })
    .catch(() => {});
}

function _earnPlannerLabel(d, value) {
  for (const items of Object.values(d.catalog || {})) {
    const hit = items.find(e => e.value === value);
    if (hit) return hit.label;
  }
  return value;
}

// Until the planner data has loaded the selector only holds "None" — report the
// saved value then, so an early save can't wipe the default earn.
function _earnPlannerDefaultValue() {
  const sel = document.getElementById("earn-planner-default");
  if (!sel) return "";
  if (sel.options.length <= 1 && sel.dataset.current) return sel.dataset.current;
  return sel.value;
}

// Default earn selector: "None" plus every catalog earn, grouped by category.
function _renderEarnPlannerDefault(d) {
  const sel = document.getElementById("earn-planner-default");
  if (!sel) return;
  const current = d.default_earn != null ? d.default_earn : (sel.value || sel.dataset.current || "");
  const catalog = d.catalog || {};
  let html = '<option value="">None — disable earns</option>';
  let found = !current;
  Object.keys(catalog).sort().forEach(cat => {
    html += `<optgroup label="${escHtml(cat)}">` + catalog[cat].map(e => {
      const selected = e.value === current;
      if (selected) found = true;
      return `<option value="${escHtml(e.value)}"${selected ? " selected" : ""}>${escHtml(e.label)}</option>`;
    }).join("") + "</optgroup>";
  });
  if (!found) html += `<option value="${escHtml(current)}" selected>${escHtml(current)}</option>`;
  sel.innerHTML = html;
  sel.dataset.current = current;
}

// Earn counts come from Character History when it's on, otherwise from Bot
// History (the action log) — show which one the planner is using.
function _syncEarnPlannerHistory(historyOn) {
  const fromHistory = document.getElementById("earn-planner-source-history");
  const fromLog = document.getElementById("earn-planner-source-log");
  if (fromHistory) fromHistory.style.display = historyOn ? "" : "none";
  if (fromLog) fromLog.style.display = historyOn ? "none" : "";
  _syncEarnPlannerLock();
}

function toggleEarnPlanner() {
  const body = document.getElementById("earn-planner-body");
  const toggle = document.getElementById("earn-planner-toggle");
  if (!body || !toggle) return;
  body.style.display = toggle.checked ? "" : "none";
  _syncEarnPlannerLock();
}

function _syncEarnPlannerLock() {
  const toggle = document.getElementById("earn-planner-toggle");
  const hasEntries = toggle && toggle.checked && !toggle.disabled && Object.keys(_earnPlannerLimits).length > 0;
  const earnSel = document.getElementById("earn_type");
  if (earnSel) earnSel.disabled = hasEntries;
}

function _renderEarnPlanner() {
  if (!_earnPlannerData) return;
  const d = _earnPlannerData;

  const addSel = document.getElementById("earn-planner-add-select");
  if (addSel) {
    const catalog = d.catalog || {};
    const listed = new Set(Object.keys(_earnPlannerLimits));
    const groups = Object.keys(catalog).sort().map(cat => {
      const opts = catalog[cat]
        .filter(e => !listed.has(e.value))
        .map(e => `<option value="${e.value}">${e.label}</option>`)
        .join("");
      return opts ? `<optgroup label="${cat}">${opts}</optgroup>` : "";
    }).filter(Boolean).join("");
    addSel.innerHTML = groups || '<option value="">— all earns listed —</option>';
  }

  const earnsByValue = {};
  (d.earns || []).forEach(e => { earnsByValue[e.value] = e; });

  const tbody = document.getElementById("earn-planner-tbody");
  const emptyEl = document.getElementById("earn-planner-empty");
  if (!tbody) return;

  const values = Object.keys(_earnPlannerLimits);
  if (!values.length) {
    tbody.innerHTML = "";
    if (emptyEl) emptyEl.innerHTML = '<p style="color:var(--muted);font-size:0.82rem">No limits set — every earn is unlimited.</p>';
    _syncEarnPlannerLock();
    return;
  }
  if (emptyEl) emptyEl.innerHTML = "";

  tbody.innerHTML = values.map((value, idx) => {
    const info = earnsByValue[value] || {};
    const name = escHtml(info.label || value);
    const limit = _earnPlannerLimits[value];
    const completed = info.completed || 0;
    const finished = info.finished === true || completed >= limit;
    const pct = limit > 0 ? Math.min(100, Math.round((completed / limit) * 100)) : 0;
    // Handed off with its final batch still in the game queue: QUEUED until
    // history reaches the limit, with the queued part striped on the bar.
    const queued = finished ? (info.queued || 0) : 0;
    const qPct = limit > 0 ? Math.max(0, Math.min(100 - pct, Math.round((queued / limit) * 100))) : 0;
    let badge = "";
    if (queued > 0) badge = '<span class="ep-badge queued">Queued</span>';
    else if (finished) badge = '<span class="ep-badge done">Done</span>';
    else if (value === d.active && !d.waiting) badge = '<span class="ep-badge active">Active</span>';
    else if (info.catalog_available === false) badge = '<span class="ep-badge unavail">Not available</span>';
    return `<tr draggable="true" data-item="${escHtml(value)}">
      <td class="priority-num">${idx + 1}</td>
      <td class="ep-earn-cell">
        <div class="ep-earn-name">${name} ${badge}</div>
        <div class="ep-progress">
          <div class="ep-bar${finished ? " done" : ""}"><div style="width:${pct}%"></div>${queued > 0 ? `<div class="ep-bar-queued" style="width:${qPct}%"></div>` : ""}</div>
          <span class="ep-count">${queued > 0
            ? `${completed.toLocaleString()} done + <b class="ep-count-queued">${queued.toLocaleString()} queued</b> / ${Number(limit).toLocaleString()}`
            : `${completed.toLocaleString()} / ${Number(limit).toLocaleString()} (${pct}%)`}</span>
        </div>
      </td>
      <td class="ep-limit-cell"><input type="text" inputmode="numeric" maxlength="5" value="${limit}"
        oninput="this.value=this.value.replace(/\\D/g,'')"
        onchange="earnPlannerSetLimit('${escHtml(value)}', this.value)"></td>
      <td><div class="priority-move">
        <button type="button" title="Move up" onclick="_moveRow(this,-1)">▲</button>
        <button type="button" title="Move down" onclick="_moveRow(this,1)">▼</button>
      </div></td>
      <td><button type="button" class="pl-icon-btn pl-icon-btn-danger" title="Remove"
        onclick="earnPlannerRemove('${escHtml(value)}')">✕</button></td>
    </tr>`;
  }).join("");

  _initPriorityDrag("earn-planner-tbody");
  _syncEarnPlannerLock();
}

function earnPlannerAdd() {
  const sel = document.getElementById("earn-planner-add-select");
  const limitEl = document.getElementById("earn-planner-add-limit");
  if (!sel || !limitEl) return;
  const value = sel.value;
  const limit = parseInt(limitEl.value, 10);
  if (!value || !limit || limit < 1) return;
  _earnPlannerLimits[value] = limit;
  limitEl.value = "";
  _renderEarnPlanner();
  _doSave().then(() => loadEarnPlanner());
}

function earnPlannerSetLimit(value, raw) {
  const limit = parseInt(raw, 10);
  if (!limit || limit < 1) return;
  _earnPlannerLimits[value] = limit;
  _renderEarnPlanner();
  autoSave();
}

function earnPlannerRemove(value) {
  delete _earnPlannerLimits[value];
  _renderEarnPlanner();
  _syncEarnPlannerLock();
  autoSave();
}

function populateActionSub(selectedValue) {
  const type = document.getElementById("action_type").value;
  const sel = document.getElementById("action_sub");
  const label = document.getElementById("action_sub_label");
  const opts = ACTION_SUB_MAP[type] || [];

  if (opts.length === 0) {
    label.style.visibility = "hidden";
    sel.innerHTML = "";
  } else {
    label.style.visibility = "visible";
    sel.innerHTML = opts.map(([v, l]) =>
      `<option value="${v}" ${v === selectedValue ? "selected" : ""}>${l}</option>`
    ).join("");
  }

  const ctOpts = document.getElementById("career_training_options");
  if (ctOpts) ctOpts.style.display = type === "career_training" ? "" : "none";

  const amOpts = document.getElementById("action_automations_options");
  if (amOpts) {
    amOpts.style.display = ["community_service", "dog_trains", "drug_manufacturing"].includes(type) ? "" : "none";
    const on = document.getElementById("action_use_automations")?.checked;
    const batchRow = document.getElementById("action_automation_batch_row");
    if (batchRow) batchRow.style.display = on ? "" : "none";
  }

  const fbLabel = document.getElementById("action_fallback_label");
  if (fbLabel) {
    const show = type === "career_training" || type === "university" || type === "training_centre";
    fbLabel.style.display = show ? "" : "none";
  }
  updateActionWarnings();
}

const _CS_AWAY_ALLOWED_RANKS = new Set([
  "loan officer", "bank manager", "mortician", "undertaker", "funeral director",
  "doctor", "surgeon", "hospital director", "technician", "engineer",
  "chief engineer", "supervisor", "superintendent", "commissioner-general",
  "lawyer", "judge", "supreme court judge", "sergeant", "senior sergeant",
  "detective", "commissioner", "fire fighter", "fire chief", "mayor",
]);
const _CAREER_TRAINING_BLOCKED = new Set(["Customs", "Fire", "Police"]);

function updateActionWarnings() {
  const ctWarn = document.getElementById("career-training-warning");
  const csWarn = document.getElementById("cs-away-warning");
  if (ctWarn) {
    const actionType = document.getElementById("action_type")?.value;
    const occ = (_botState.occupation || "").toLowerCase();
    const blocked = actionType === "career_training" && _CAREER_TRAINING_BLOCKED.has(_careerGroup(_botState.occupation));
    ctWarn.style.display = blocked ? "" : "none";
  }
  if (csWarn) {
    const awayType = document.getElementById("away_action_type")?.value;
    const rank = (_botState.rank || "").toLowerCase();
    const occ = (_botState.occupation || "").toLowerCase();
    const eligible = _CS_AWAY_ALLOWED_RANKS.has(rank) || _CS_AWAY_ALLOWED_RANKS.has(occ);
    const blocked = awayType === "community_service" && !eligible;
    csWarn.style.display = blocked ? "" : "none";
  }
}

// Show only the agg crimes the game offers (read from agcrime.asp by the bot):
// `offered` null = not known (bot off / not read yet) -> show every crime. The
// selected crime stays visible, marked, so a save never changes it silently.
function _filterAggSelect(id, offered) {
  const sel = document.getElementById(id);
  if (!sel) return;
  for (const opt of sel.options) {
    if (opt.dataset.label == null) opt.dataset.label = opt.textContent;
    const ok = !Array.isArray(offered) || offered.includes(opt.value);
    const keep = ok || opt.value === sel.value;
    opt.hidden = !keep;
    opt.disabled = !keep;
    opt.textContent = ok ? opt.dataset.label : opt.dataset.label + " (not available)";
  }
}

function _filterAggSelects(home, away) {
  _filterAggSelect("primary_crime", home);
  _filterAggSelect("away_crime", away);
}

function toggleAwayCrime() {
  const primary = document.getElementById("primary_crime").value;
  document.getElementById("away_crime_row").style.display = primary === "hack" ? "" : "none";
}

function showTab(id, btn) {
  const section = btn.closest(".tabs-card") || btn.closest(".card");
  if (section) {
    section.querySelectorAll(".tab-panel").forEach(p => p.classList.remove("active"));
    // Only this tab bar's buttons: nested sub tabs (Journals, Lawyer) keep theirs.
    (btn.parentElement || section).querySelectorAll(":scope > .tab-btn").forEach(b => b.classList.remove("active"));
  }
  document.getElementById(id).classList.add("active");
  btn.classList.add("active");
}

// ── Save ─────────────────────────────────────────────────────────────────────

function _buildPayload() {
  return {
    // Absent when credentials are hidden (Settings › General › Developer) — the
    // keys are then dropped from the payload and the server leaves .env alone.
    email: document.getElementById("email")?.value,
    password: document.getElementById("password")?.value,
    // Left out while the toggle is locked on (credentials already hidden), so
    // an old tab can't turn hiding back on after .env was changed.
    hide_credentials: document.getElementById("hide_credentials").disabled
      ? undefined : document.getElementById("hide_credentials").checked,
    pin_required: document.getElementById("pin_required").checked,
    ui_pin: document.getElementById("ui_pin").value,
    earns_enabled: document.getElementById("earns_enabled").checked,
    earn_mode: document.getElementById("earn_mode").value,
    earn_show_all: document.getElementById("earn_show_all").checked,
    earn_type: document.getElementById("earn_type").value,
    earn_planner_enabled: document.getElementById("earn-planner-toggle").checked,
    earn_planner_default: _earnPlannerDefaultValue(),
    // The character the planner data was loaded for: the server ignores this
    // page's queue/default if the plan has since switched to another character.
    earn_planner_character: _earnPlannerData === null ? undefined : (_earnPlannerData.character || ""),
    // Left out (undefined → dropped by JSON.stringify) until the planner data
    // has loaded, so an early save can't overwrite the saved queue with {}.
    earn_planner_limits: _earnPlannerData === null ? undefined : (() => {
      const tbody = document.getElementById("earn-planner-tbody");
      if (!tbody || !tbody.rows.length) return {..._earnPlannerLimits};
      const ordered = {};
      tbody.querySelectorAll("tr").forEach(tr => {
        const v = tr.dataset.item;
        if (v && _earnPlannerLimits[v] != null) ordered[v] = _earnPlannerLimits[v];
      });
      return ordered;
    })(),
    crimes_enabled: document.getElementById("crimes_enabled").checked,
    primary_crime: document.getElementById("primary_crime").value,
    primary_threshold: document.getElementById("primary_threshold").value,
    away_crime: document.getElementById("away_crime").value,
    away_threshold: document.getElementById("away_threshold").value,
    armed_agg_private: document.getElementById("armed_agg_private").checked,
    armed_agg_drug_house: document.getElementById("armed_agg_drug_house").checked,
    torch_private: document.getElementById("torch_private").checked,
    torch_payback_public: document.getElementById("torch_payback_public").value,
    torch_payback_private: document.getElementById("torch_payback_private").value,
    action_enabled: document.getElementById("action_enabled").checked,
    action_type: document.getElementById("action_type").value,
    action_sub: document.getElementById("action_sub").value,
    action_fallback: (document.getElementById("action_fallback")||{value:""}).value,
    career_training_stop_at_14: document.getElementById("career_training_stop_at_14")?.checked ?? false,
    action_use_automations: document.getElementById("action_use_automations")?.checked ?? false,
    action_automation_batch: parseInt(document.getElementById("action_automation_batch")?.value, 10) || 20,
    away_action_enabled: document.getElementById("action_enabled").checked,
    away_action_type: document.getElementById("away_action_type").value,
    fallback_to_away: document.getElementById("fallback_to_away").checked,
    agg_separate_tab: (document.getElementById("agg_separate_tab")||{checked:false}).checked,
    target_young_only: (document.getElementById("target_young_only")||{checked:false}).checked,
    young_age_threshold_hours: (document.getElementById("young_age_threshold_hours")||{value:24}).value,
    payback_mode: document.getElementById("payback_mode").value,
    monitor_top_job: document.getElementById("monitor_top_job").checked,
    promo_thread_id: (document.getElementById("promo_thread_id") || {value:""}).value.trim(),
    snipe_own_tab: (document.getElementById("snipe_own_tab") || {checked:true}).checked,
    snipe_interval: (document.getElementById("snipe_interval") || {value:"1"}).value.trim(),
    auto_promo_enabled: document.getElementById("auto_promo_enabled")?.checked ?? false,
    promo_choices: _collectPromoChoices(),
    crossroads_enabled: (document.getElementById("crossroads_enabled")||{checked:false}).checked,
    crossroads_selection: (document.getElementById("crossroads_selection")||{value:"current"}).value,
    war_mode_enabled: (document.getElementById("war_mode_enabled")||{checked:false}).checked,
    war_mode_mode: (document.getElementById("war_mode_mode")||{value:"local"}).value,
    war_mode_checking_enabled: (document.getElementById("war_mode_checking_enabled")||{checked:false}).checked,
    war_mode_skip_pin: (document.getElementById("war_mode_skip_pin")||{checked:false}).checked,
    war_mode_discord_webhook_url: (document.getElementById("war_mode_discord_webhook_url")||{value:""}).value.trim(),
    jail_enabled: document.getElementById("jail_enabled").checked,
    jail_duty: document.getElementById("jail_duty").value,
    jail_duty_mode: (document.getElementById("jail_duty_mode") || {value: "auto"}).value,
    jail_action: document.getElementById("jail_action").value,
    jail_use_consumables: document.getElementById("jail_use_consumables").checked,
    auto_jail_time: document.getElementById("auto_jail_time")?.value ?? "off",
    use_warrants: document.getElementById("use_warrants")?.value === "true",
    auto_warrant_handling: document.getElementById("auto_warrant_handling")?.value ?? "none",
    auto_jail_partner: document.getElementById("auto_jail_partner")?.value ?? "",
    show_scheduler: (document.getElementById("show_scheduler")||{checked:false}).checked,
    debug_logging: (document.getElementById("debug_logging")||{checked:false}).checked,
    screenshot_errors: (document.getElementById("screenshot_errors")||{checked:false}).checked,
    show_timers_row: (document.getElementById("show_timers_row")||{checked:true}).checked,
    headless: document.getElementById("headless").checked,
    domain: document.getElementById("game_domain")?.value,
    comms_enabled: (document.getElementById("comms_enabled")||{checked:false}).checked,
    event_boss_enabled: (document.getElementById("event_boss_enabled")||{checked:false}).checked,
    logout_on_stop: document.getElementById("logout_on_stop").checked,
    relog_on_session_expire: document.getElementById("relog_on_session_expire").checked,
    auto_hire_lawyer: (document.getElementById("auto_hire_lawyer")||{checked:true}).checked,
    scheduled_browser_restart: (document.getElementById("scheduled_browser_restart")||{checked:true}).checked,
    browser_restart_hours: parseInt((document.getElementById("browser_restart_hours")||{value:"24"}).value) || 24,
    min_cash_on_hand: parseInt(document.getElementById("min_cash_on_hand").value) || 0,
    char_history_enabled: document.getElementById("char_history_enabled").checked,
    char_history_interval: parseInt(document.getElementById("char_history_interval").value) || 30,
    laundering_enabled: (document.getElementById("laundering_enabled")||{checked:false}).checked,
    launder_amount: parseInt((document.getElementById("launder_amount")||{value:"0"}).value)||0,
    laundering_preferred_contacts: _getLaunderContacts(),
    case_work_enabled: document.getElementById("case_work_enabled").checked,
    hospital_poll_interval: parseInt(document.getElementById("hospital_poll_interval").value) || 31,
    fire_poll_interval: parseInt(document.getElementById("fire_poll_interval").value) || 31,
    banking_poll_interval: parseInt(document.getElementById("banking_poll_interval")?.value) || 60,
    law_poll_interval: parseInt(document.getElementById("law_poll_interval")?.value) || 31,
    law_auto_weed: (document.getElementById("law_auto_weed")||{checked:false}).checked,
    law_weed_queue_threshold: (document.getElementById("law_weed_queue_threshold")||{value:1}).value,
    law_prioritize_friendly: (document.getElementById("law_prioritize_friendly")||{checked:false}).checked,
    law_priority_targets: _getLawPriorityTargets(),
    law_client_skip: _lawClientList("skip"),
    law_client_skip_jail: _lawClientList("skipJail"),
    law_travel_guard: (document.getElementById("law_travel_guard")||{checked:false}).checked,
    law_auto_travel: (document.getElementById("law_auto_travel")||{checked:false}).checked,
    hospital_tasks: _serializePriorityTable("hospital-priority-body"),
    engineering_tasks: _serializePriorityTable("engineering-priority-body"),
    fire_tasks: _serializePriorityTable("fire-priority-body"),
    player_list_enabled: document.getElementById("player_list_enabled").checked,
    player_refresh_interval: parseInt(document.getElementById("player_refresh_interval").value) || 30,
    consume_timer_limit: document.getElementById("consume_timer_limit").value || "00:00",
    auto_consume: document.getElementById("auto_consume").checked,
    auto_consumable: document.getElementById("auto_consumable").value,
    consumable_limit: parseInt(document.getElementById("consumable_limit").value) || 33,
    consumable_buffer: parseInt(document.getElementById("consumable_buffer").value) || 0,
    smart_consumables: document.getElementById("smart_consumables").checked,
    auto_detect_consumable_limit: document.getElementById("auto_detect_consumable_limit").checked,
    autobuy_enabled: (document.getElementById("autobuy_enabled") || {checked:false}).checked,
    autobuy_price_marijuana: parseInt((document.getElementById("autobuy_price_marijuana")||{value:0}).value)||0,
    autobuy_qty_marijuana:   parseInt((document.getElementById("autobuy_qty_marijuana")||{value:0}).value)||0,
    autobuy_price_ecstasy:   parseInt((document.getElementById("autobuy_price_ecstasy")||{value:0}).value)||0,
    autobuy_qty_ecstasy:     parseInt((document.getElementById("autobuy_qty_ecstasy")||{value:0}).value)||0,
    autobuy_price_acid:      parseInt((document.getElementById("autobuy_price_acid")||{value:0}).value)||0,
    autobuy_qty_acid:        parseInt((document.getElementById("autobuy_qty_acid")||{value:0}).value)||0,
    autobuy_price_speed:     parseInt((document.getElementById("autobuy_price_speed")||{value:0}).value)||0,
    autobuy_qty_speed:       parseInt((document.getElementById("autobuy_qty_speed")||{value:0}).value)||0,
    autobuy_price_pice:      parseInt((document.getElementById("autobuy_price_pice")||{value:0}).value)||0,
    autobuy_qty_pice:        parseInt((document.getElementById("autobuy_qty_pice")||{value:0}).value)||0,
    autobuy_price_heroin:    parseInt((document.getElementById("autobuy_price_heroin")||{value:0}).value)||0,
    autobuy_qty_heroin:      parseInt((document.getElementById("autobuy_qty_heroin")||{value:0}).value)||0,
    autobuy_price_cocaine:   parseInt((document.getElementById("autobuy_price_cocaine")||{value:0}).value)||0,
    autobuy_qty_cocaine:     parseInt((document.getElementById("autobuy_qty_cocaine")||{value:0}).value)||0,
    middling_enabled: (document.getElementById("middling_enabled")||{checked:false}).checked,
    middling_friendly_only: (document.getElementById("middling_friendly_only")||{checked:false}).checked,
    drug_house_allow_travel: (document.getElementById("drug_house_allow_travel")||{checked:false}).checked,
    drug_house_default_prices: _drugHouseDefaults(),
    middling_max_on_hand: parseInt((document.getElementById("middling_max_on_hand")||{value:500}).value)||500,
    middling_accept_timeout_mins: parseInt((document.getElementById("middling_accept_timeout_mins")||{value:30}).value)||30,
    middling_price_marijuana: parseInt((document.getElementById("middling_price_marijuana")||{value:0}).value)||0,
    middling_price_ecstasy:   parseInt((document.getElementById("middling_price_ecstasy")||{value:0}).value)||0,
    middling_price_acid:      parseInt((document.getElementById("middling_price_acid")||{value:0}).value)||0,
    middling_price_speed:     parseInt((document.getElementById("middling_price_speed")||{value:0}).value)||0,
    middling_price_ice:       parseInt((document.getElementById("middling_price_ice")||{value:0}).value)||0,
    middling_price_heroin:    parseInt((document.getElementById("middling_price_heroin")||{value:0}).value)||0,
    middling_price_cocaine:   parseInt((document.getElementById("middling_price_cocaine")||{value:0}).value)||0,
    bionics_enabled: (document.getElementById("bionics_enabled")||{checked:false}).checked,
    bionics_wanted_items: ["arms","legs","eyes","brain","heart"].filter(i => (document.getElementById("bionics_want_"+i)||{checked:false}).checked),
    bionics_priority_order: _serializePriorityItems("bionics-priority-body"),
    bionics_interval_window: parseInt((document.getElementById("bionics_interval_window")||{value:5}).value)||5,
    bionics_interval_no_window: parseInt((document.getElementById("bionics_interval_no_window")||{value:16}).value)||16,
    bionics_use_time_window: (document.getElementById("bionics_use_time_window")||{checked:false}).checked,
    bionics_window_start: (document.getElementById("bionics_window_start")||{value:"00:00"}).value,
    bionics_window_end:   (document.getElementById("bionics_window_end")||{value:"23:59"}).value,
    bionics_auto_restock: (document.getElementById("bionics_auto_restock")||{checked:false}).checked,
    bionics_share_restocks_hub: (document.getElementById("bionics_share_restocks_hub")||{checked:true}).checked,
    bionics_use_hub_restocks: (document.getElementById("bionics_use_hub_restocks")||{checked:false}).checked,
    weapon_store_enabled: (document.getElementById("weapon_store_enabled")||{checked:false}).checked,
    weapon_store_wanted_items: _wsCheckedItems(),
    weapon_store_priority_order: _serializePriorityItems("weapon-store-priority-body"),
    weapon_store_interval_window: parseInt((document.getElementById("weapon_store_interval_window")||{value:5}).value)||5,
    weapon_store_interval_no_window: parseInt((document.getElementById("weapon_store_interval_no_window")||{value:16}).value)||16,
    weapon_store_use_time_window: (document.getElementById("weapon_store_use_time_window")||{checked:false}).checked,
    weapon_store_window_start: (document.getElementById("weapon_store_window_start")||{value:"00:00"}).value,
    weapon_store_window_end:   (document.getElementById("weapon_store_window_end")||{value:"23:59"}).value,
    weapon_store_auto_restock: (document.getElementById("weapon_store_auto_restock")||{checked:false}).checked,
    weapon_store_share_restocks_hub: (document.getElementById("weapon_store_share_restocks_hub")||{checked:true}).checked,
    weapon_store_use_hub_restocks: (document.getElementById("weapon_store_use_hub_restocks")||{checked:false}).checked,
    drug_store_enabled: (document.getElementById("drug_store_enabled")||{checked:false}).checked,
    drug_store_wanted_items: _dsCheckedItems(),
    drug_store_priority_order: _serializePriorityItems("drug-store-priority-body"),
    drug_store_interval_minutes: parseInt((document.getElementById("drug_store_interval_minutes")||{value:5}).value)||0,
    drug_store_interval_seconds: parseInt((document.getElementById("drug_store_interval_seconds")||{value:0}).value)||0,
    gym_enabled:    (document.getElementById("gym_enabled")||{checked:false}).checked,
    gym_activity:   (document.getElementById("gym_activity")||{value:"weights"}).value,
    gym_auto_travel:(document.getElementById("gym_auto_travel")||{checked:false}).checked,
    casino_enabled:     (document.getElementById("casino_enabled")||{checked:false}).checked,
    casino_activity:    (document.getElementById("casino_activity")||{value:"slots"}).value,
    casino_bet_amount:  parseInt((document.getElementById("casino_bet_amount")||{value:"100"}).value)||100,
    casino_auto_travel: (document.getElementById("casino_auto_travel")||{checked:false}).checked,
    banking_auto_invest_enabled: (document.getElementById("banking_auto_invest_enabled")||{checked:false}).checked,
    banking_investment_term: (document.getElementById("banking_investment_term")||{value:"3,2.25"}).value,
    banking_invest_amount: (document.getElementById("banking_invest_amount")||{value:0}).value,
    banking_auto_weed: (document.getElementById("banking_auto_weed")||{checked:false}).checked,
    banking_weed_queue_threshold: (document.getElementById("banking_weed_queue_threshold")||{value:5}).value,
    travel_ignore_closed:        (document.getElementById("travel_ignore_closed")||{checked:false}).checked,
    travel_halt_all:             (document.getElementById("travel_halt_all")||{checked:false}).checked,
    bm_check_enabled:      (document.getElementById("bm_check_enabled")||{checked:true}).checked,
    bm_check_interval_min: parseInt((document.getElementById("bm_check_interval_min")||{value:"15"}).value)||15,
    bm_trading_enabled:    (document.getElementById("bm_trading_enabled")||{checked:false}).checked,
    bm_min_profit_pct:     parseFloat((document.getElementById("bm_min_profit_pct")||{value:"10"}).value),
    bm_max_data_age_min:   parseInt((document.getElementById("bm_max_data_age_min")||{value:"60"}).value)||60,
    bm_max_spend:          parseInt((document.getElementById("bm_max_spend")||{value:"0"}).value)||0,
    bm_keep_cash:          parseInt((document.getElementById("bm_keep_cash")||{value:"0"}).value)||0,
    smart_travel_enabled:        (document.getElementById("smart_travel_enabled")||{checked:false}).checked,
    smart_travel_priority_order: _serializePriorityItems("smart-travel-priority-body"),
    smart_travel_home:           (document.getElementById("smart_travel_home")||{value:"home_city"}).value,
    sync_enabled:       (document.getElementById("sync_enabled")||{checked:false}).checked,
    sync_server_url:    (document.getElementById("sync_server_url")||{value:""}).value.trim(),
    sync_api_key:       (document.getElementById("sync_api_key")||{value:""}).value.trim(),
    sync_client_id:     (document.getElementById("sync_client_id")||{value:""}).value.trim(),
    sync_interval:      parseInt((document.getElementById("player_refresh_interval")||{value:"30"}).value)||30,
    sync_online_time:   (document.getElementById("sync_online_time")||{checked:true}).checked,
    sync_lists:         (document.getElementById("sync_lists")||{checked:true}).checked,
    sync_groups:        (document.getElementById("sync_groups")||{checked:true}).checked,
    sync_share_crash_reports: (document.getElementById("sync_share_crash_reports")||{checked:false}).checked,
    remote_enabled:     (document.getElementById("remote_enabled")||{checked:false}).checked,
    remote_share_actions: (document.getElementById("remote_share_actions")||{checked:true}).checked,
    remote_forward_comms: (document.getElementById("remote_forward_comms")||{checked:false}).checked,
    remote_allow_plugins: (document.getElementById("remote_allow_plugins")||{checked:false}).checked,
    remote_allow_discord: (document.getElementById("remote_allow_discord")||{checked:false}).checked,
    // Absent when using the bot through the hub — then the server leaves it alone.
    remote_password:    document.getElementById("remote_password")?.value,
    skill_travel_expert_enabled: (document.getElementById("skill_travel_expert_enabled")||{checked:false}).checked,
    skill_travel_expert_threshold: parseInt((document.getElementById("skill_travel_expert_threshold")||{value:"2"}).value)||2,
    skill_all_seeing_eye_enabled: (document.getElementById("skill_all_seeing_eye_enabled")||{checked:false}).checked,
    ..._collectEventConsume(),
    ..._collectNotifSettings(),
  };
}

const _EVENT_EFFECTS = ["case","launder","travel","action","agg_strength","agg_pro","earn","random"];
function _collectEventConsume() {
  const o = {};
  _EVENT_EFFECTS.forEach(n => {
    const el = document.getElementById("event_consume_" + n);
    o["event_consume_" + n] = el ? el.checked : false;
  });
  return o;
}

function toggleEventConsumeSettings() {
  const on = (document.getElementById("event_boss_enabled") || {checked:false}).checked;
  const el = document.getElementById("event-consume-settings");
  if (el) el.style.display = on ? "" : "none";
}

function toggleWarModeLink() {
  const on = (document.getElementById("war_mode_enabled") || {checked:false}).checked;
  const el = document.getElementById("war-mode-link-row");
  if (el) el.style.display = on ? "" : "none";
  toggleWarModeFields();
}

function toggleWarModeFields() {
  const mode = (document.getElementById("war_mode_mode") || {value:"local"}).value;
  const local = document.getElementById("war-local-settings");
  if (local) local.style.display = mode === "local" ? "" : "none";
  const server = document.getElementById("war-server-settings");
  if (server) server.style.display = mode === "server" ? "" : "none";
  const note = document.getElementById("war-mode-note");
  if (note) note.textContent = mode === "server"
    ? "Server mode: bot scrapes and reports to the hub. Visit the hub to view war data."
    : "Local mode: war data is stored and displayed locally.";
  const linkBtn = document.getElementById("war-mode-link-btn");
  if (linkBtn) {
    if (mode === "server") {
      const syncUrl = (document.getElementById("sync_server_url") || {value:""}).value.trim().replace(/\/+$/, "");
      linkBtn.textContent = "Open Hub War Page ↗";
      linkBtn.onclick = function() { window.open(syncUrl + "/war", "_blank"); };
    } else {
      linkBtn.textContent = "Open War Mode ↗";
      linkBtn.onclick = function() { window.open("/war", "_blank"); };
    }
  }
}

function warTestWebhook() {
  const url = (document.getElementById("war_mode_discord_webhook_url") || {value:""}).value.trim();
  const msg = document.getElementById("war-webhook-msg");
  if (!url) { msg.textContent = "Enter a webhook URL first."; msg.style.color = "var(--red)"; return; }
  msg.textContent = "Sending…"; msg.style.color = "var(--muted)";
  fetch("/api/war/test_webhook", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({url})}).then(r => r.json()).then(d => {
      msg.textContent = d.ok ? "Test sent!" : (d.message || "Failed.");
      msg.style.color = d.ok ? "var(--success)" : "var(--red)";
    }).catch(() => { msg.textContent = "Request failed."; msg.style.color = "var(--red)"; });
}

function toggleTimersRow() {
  const on = (document.getElementById("show_timers_row") || {checked:true}).checked;
  const el = document.getElementById("stat-timers-grid");
  if (el) el.style.display = on ? "" : "none";
}

// Snapshot of the last config this tab synced with the server. Saves send only
// the fields that differ from it, so one tab can't clobber another tab's — or
// the bot's background — changes. `null` until the first baseline capture.
let _savedConfig = null;
let _knownSettingsRev = 0;
let _settingsRevInit = false;
let _foreignChangePending = false;

// ── Save status note ("Saved" / "Couldn't save, retrying") ─────────────────
// Settings save on their own, so confirm each save and, when one fails (e.g.
// while the UI restarts), keep retrying with the latest values until it lands.

let _saveRetryTimer = null;
let _saveRetryDelay = 0;
let _saveNoteHideTimer = null;

function _setSaveNote(kind) {
  let el = document.getElementById("save-note");
  if (!el) {
    el = document.createElement("div");
    el.id = "save-note";
    el.className = "save-note";
    el.setAttribute("role", "status");
    el.setAttribute("aria-live", "polite");
    document.body.appendChild(el);
  }
  clearTimeout(_saveNoteHideTimer);
  el.className = "save-note show " + kind;
  el.textContent = kind === "error" ? "Couldn't save, retrying…" : "Saved";
  if (kind === "ok") {
    _saveNoteHideTimer = setTimeout(() => el.classList.remove("show"), 1500);
  }
}

function _scheduleSaveRetry() {
  if (_saveRetryTimer) return;
  _saveRetryDelay = Math.min(_saveRetryDelay ? _saveRetryDelay * 2 : 2000, 30000);
  _saveRetryTimer = setTimeout(() => {
    _saveRetryTimer = null;
    _doSave().catch(() => {});
  }, _saveRetryDelay);
}

function _doSave() {
  const data = _buildPayload();
  const body = _savedConfig ? Object.assign({ _base: _savedConfig }, data) : data;
  return fetch("/save", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  }).then(r => {
    if (!r.ok) throw new Error("save failed: HTTP " + r.status);
    return r.json();
  }).then(res => {
    _savedConfig = data;
    if (res && res.settings_rev != null) {
      _knownSettingsRev = Math.max(_knownSettingsRev, res.settings_rev);
    }
    _saveRetryDelay = 0;
    clearTimeout(_saveRetryTimer);
    _saveRetryTimer = null;
    // Everything on the page went out in this save, so clear the unsaved-field
    // highlight — unless another edit is still waiting on the debounce timer.
    if (!_saveTimer) {
      document.querySelectorAll(".input-unsaved").forEach(el => el.classList.remove("input-unsaved"));
    }
    _setSaveNote("ok");
    return res;
  }).catch(err => {
    _setSaveNote("error");
    _scheduleSaveRetry();
    throw err;
  });
}

// ── Cross-tab settings sync (Option 3) ───────────────────────────────────────

function _onForeignSettingsChange() {
  if (_foreignChangePending) return;
  const ae = document.activeElement;
  const editing = ae && /^(INPUT|SELECT|TEXTAREA)$/.test(ae.tagName || "");
  // If the user isn't mid-edit, just re-sync by reloading; otherwise show a
  // non-destructive banner so we don't wipe an in-progress edit.
  if (!editing) { location.reload(); return; }
  _foreignChangePending = true;
  if (document.getElementById("settings-sync-banner")) return;
  const bar = document.createElement("div");
  bar.id = "settings-sync-banner";
  bar.className = "settings-sync-banner";
  bar.innerHTML =
    "Settings were changed in another window." +
    ' <button type="button" onclick="location.reload()">Reload</button>' +
    ' <button type="button" class="dismiss" onclick="this.parentNode.remove()">✕</button>';
  document.body.appendChild(bar);
}

// Store buy window from a known restock time (in-game). Matches the
// window: restock + 10:15 to + 13:30.
function setWindowFromRestock(prefix) {
  const input = document.getElementById(prefix + "_last_restock");
  if (!input || !input.value) { if (input) input.focus(); return; }
  const [h, m] = input.value.split(":").map(Number);
  const fmt = mins => {
    mins = ((mins % 1440) + 1440) % 1440;
    return String(Math.floor(mins / 60)).padStart(2, "0") + ":" + String(mins % 60).padStart(2, "0");
  };
  const t = h * 60 + m;
  document.getElementById(prefix + "_window_start").value = fmt(t + 10 * 60 + 15);
  document.getElementById(prefix + "_window_end").value   = fmt(t + 13 * 60 + 30);
  document.getElementById(prefix + "_use_time_window").checked = true;
  autoSave();
}

function autoSave() {
  // Immediate save for checkboxes/selects. A failure shows a note and retries.
  _doSave().catch(() => {});
  _updateIncomePills();
  _updateIncomeTabColors();
}

// Some toggles (War Mode, Scheduler) gate a server-rendered main tab/section
// behind a Jinja {% if %} — the nav button and its section simply aren't in
// the DOM until the page re-renders, so a plain autoSave() leaves the tab
// missing until a manual refresh. Use this instead for those toggles.
function autoSaveAndReload() {
  _doSave().then(() => location.reload());
}

// ── Debounced save (3s) for free-text/number inputs; also flushed on blur ─────

let _saveTimer = null;

function debouncedSave() {
  clearTimeout(_saveTimer);
  _saveTimer = setTimeout(flushSave, 3000);
}

function flushSave() {
  if (!_saveTimer) return;
  clearTimeout(_saveTimer);
  _saveTimer = null;
  // _doSave clears the unsaved-field highlight once the save succeeds, and
  // keeps it (and retries) when it fails.
  _doSave().catch(() => {});
  _updateIncomePills();
  _updateIncomeTabColors();
}

// Commit any pending edit as soon as the field loses focus.
document.addEventListener("focusout", () => { if (_saveTimer) flushSave(); });

function markCredsDirty() {
  document.getElementById("email")?.classList.add("input-unsaved");
  document.getElementById("password")?.classList.add("input-unsaved");
  debouncedSave();
}

function enableHideCredentials(el) {
  if (!confirm("Hide your email and password from the UI?\n\nAfter this they can only be viewed and edited in the .env file. "
             + "To undo, set UI_HIDE_CREDENTIALS=false in .env and reload this page.")) {
    el.checked = false;
    return;
  }
  autoSaveAndReload();
}

function markNumDirty(el) {
  el.classList.add("input-unsaved");
  debouncedSave();
}

function autobuyMarkDirty() {
  debouncedSave();
}

// ── Drugs tab: smuggling, contacts, deals ─────────────────────────────────────

const _DRUG_TRADE_RANKS = new Set(["piciotto", "enforcer", "dealer", "giovane d'honore"]);
const _DRUG_HOUSE_RANKS = new Set(["sgarrista", "capodecima", "caporegime", "boss", "don",
  "godfather", "capo di tutti capi"]);
const _GANGSTER_RANKS = new Set(["dealer", "giovane d'honore", "enforcer", "piciotto", "sgarrista",
  "capodecima", "caporegime", "boss", "don", "godfather", "capo di tutti capi"]);
let _drugPlayersAt = 0;
let _drugStockLink = "";
let _drugCarrying = null;     // {drug: units carrying} from the last Refresh Stock
let _drugLocalPlayers = new Set();   // lower-cased names online in our city (from the status poll)

function _drugNormRank(r) { return String(r || "").trim().toLowerCase().replace(/`/g, "'"); }
function _drugMoney(n) { return "$" + (n || 0).toLocaleString(); }
function _drugInt(el) { return parseInt(el.value, 10) || 0; }

function _drugPost(url, body, btn) {
  if (btn) btn.disabled = true;
  return fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})})
    .then(r => r.json())
    .catch(() => ({ok: false, message: "Request failed — is the UI still running?"}))
    .finally(() => { if (btn) btn.disabled = false; });
}

function _drugResult(id, d) {
  _setSellHint(id, d.message || (d.ok ? "Done." : "Failed."), d.ok ? "good" : "bad");
}

function _drugFillSelect(id, names, emptyText, label, pickPrompt) {
  const sel = document.getElementById(id);
  if (!sel) return;
  const keep = sel.value;
  const opts = names.map(n => new Option(label ? label(n) : n, n));
  if (pickPrompt && names.length) opts.unshift(new Option("Pick a player…", ""));
  sel.replaceChildren(...(opts.length ? opts : [new Option(emptyText, "")]));
  if (names.includes(keep)) sel.value = keep;
}

// Show Smuggling to gangsters and Middling/Drug Trade to dealing ranks; called on each status poll.
function updateDrugsTab(d) {
  const trade = document.getElementById("drugs-trade");
  if (!trade) return;
  const rank = _drugNormRank(d.rank);
  const canTrade = _DRUG_TRADE_RANKS.has(rank);
  const gangster = /gangster/i.test(d.occupation || "") || _GANGSTER_RANKS.has(rank);
  const canHouse = _DRUG_HOUSE_RANKS.has(rank);
  trade.hidden = !canTrade;
  document.getElementById("drugs-house").hidden = !canHouse;
  _drugLocalPlayers = new Set((d.local_players || []).map(n => String(n).toLowerCase()));
  _drugMarkLocalContacts();
  document.getElementById("drugs-middling").hidden = !canTrade;
  document.getElementById("drugs-smuggling").hidden = !gangster;
  const note = document.getElementById("drugs-rank-note");
  note.hidden = canTrade || canHouse;
  note.textContent = "Drug Middling and Drug Trade need rank Piciotto, Enforcer, Dealer or Giovane D'Honore;"
    + ` the Drug House needs Sgarrista or above (current: ${d.rank || "unknown"}).`;
  if ((canTrade || gangster) && Date.now() - _drugPlayersAt > 5 * 60 * 1000) drugsLoadPlayers();
}

function drugsLoadPlayers() {
  _drugPlayersAt = Date.now();
  fetch("/drugs/players").then(r => r.json()).then(d => {
    _drugFillSelect("smuggle_official", d.customs || [], "No customs officials in the player database",
      n => (d.home_cities || {})[n.toLowerCase()] ? `${n} (${d.home_cities[n.toLowerCase()]})` : n);
    _drugFillSelect("deal_customer_local", d.local_online || [], "No local players online");
    document.getElementById("deal-customers").replaceChildren(
      ...(d.all_alive || []).map(n => Object.assign(document.createElement("option"), {value: n})));
    _midContacts = new Set((d.contacts || []).map(n => n.toLowerCase()));
    _drugFillSelect("house_new_contact", d.dealers || [], "No dealers in the player database",
      n => (d.home_cities || {})[n.toLowerCase()] ? `${n} (${d.home_cities[n.toLowerCase()]})` : n, true);
  }).catch(() => { _drugPlayersAt = 0; });
}

function drugsSmugglePriceHint() {
  const v = _drugInt(document.getElementById("smuggle_price"));
  if (!v) _setSellHint("smuggle-price-hint", "$1,000 – $99,999", "");
  else if (v < 1000 || v > 99999) _setSellHint("smuggle-price-hint", `${_drugMoney(v)} — must be $1,000 – $99,999`, "bad");
  else _setSellHint("smuggle-price-hint", _drugMoney(v), "good");
}

function drugsSendBlindEye(btn) {
  const target = document.getElementById("smuggle_official").value;
  const price = _drugInt(document.getElementById("smuggle_price"));
  if (!target) return _setSellHint("smuggle-result", "Pick a customs official.", "bad");
  if (price < 1000 || price > 99999) return _setSellHint("smuggle-result", "Price must be $1,000 – $99,999.", "bad");
  _setSellHint("smuggle-result", `Bribing ${target} with ${_drugMoney(price)}…`, "");
  _drugPost("/drugs/blind-eye", {target, price}, btn).then(d => _drugResult("smuggle-result", d));
}

// Green-highlight contacts who are online in our current city.
function _drugMarkLocalContacts() {
  document.querySelectorAll("#drug-contact-list li[data-name]").forEach(li =>
    li.classList.toggle("in-city", _drugLocalPlayers.has(li.dataset.name.toLowerCase())));
}

function _drugRenderContacts(contacts) {
  const list = document.getElementById("drug-contact-list");
  if (!contacts.length) {
    const li = document.createElement("li");
    li.className = "drug-contact-empty";
    li.textContent = "No saved contacts — reload to fetch them";
    return list.replaceChildren(li);
  }
  list.replaceChildren(...contacts.map(c => {
    const li = document.createElement("li");
    li.dataset.name = c.name;
    li.dataset.link = c.link;
    const name = Object.assign(document.createElement("span"), {className: "drug-contact-name", textContent: c.name});
    const btn = Object.assign(document.createElement("button"), {className: "btn btn-sm", textContent: "Check Stock"});
    btn.onclick = () => drugsLoadStock(btn);
    li.append(name, btn);
    return li;
  }));
  _drugMarkLocalContacts();
}

function drugsLoadContacts(btn) {
  _setSellHint("drug-contacts-result", "Reloading contacts…", "");
  _drugPost("/drugs/contacts", {}, btn).then(d => {
    if (d.ok) _drugRenderContacts(d.contacts || []);
    _drugResult("drug-contacts-result", d);
  });
}

function drugsLoadStock(btn) {
  const li = btn.closest("li");
  const link = li.dataset.link;
  const name = li.dataset.name;
  _setSellHint("drug-contacts-result", `Loading ${name}'s drugs…`, "");
  _drugPost("/drugs/stock", {link}, btn).then(d => {
    if (!d.ok) return _drugResult("drug-contacts-result", d);
    _setSellHint("drug-contacts-result", "", "");
    _drugStockLink = link;
    document.getElementById("drug-stock-title").textContent = `${name}'s drugs`;
    document.getElementById("drug-stock-rows").replaceChildren(...(d.stock || []).map(s => {
      const tr = document.createElement("tr");
      tr.dataset.drug = s.key;
      tr.dataset.price = s.price;
      [s.name, _drugMoney(s.price), s.available, s.owned].forEach((v, i) => {
        const td = document.createElement("td");
        td.textContent = v;
        if (i === 0) td.className = "apt-drug-name";
        tr.append(td);
      });
      const qty = Object.assign(document.createElement("input"), {
        type: "number", min: 0, max: Math.min(s.available, 999), step: 1, value: 0,
        className: "input-narrow", disabled: s.available <= 0, oninput: drugsStockCost,
      });
      const td = document.createElement("td");
      td.append(qty);
      tr.append(td);
      return tr;
    }));
    drugsStockCost();
    _setSellHint("drug-stock-result", "", "");
    document.getElementById("drug-stock-panel").hidden = false;
  });
}

function drugsStockCost() {
  let units = 0, cost = 0;
  document.querySelectorAll("#drug-stock-rows tr").forEach(tr => {
    const q = _drugInt(tr.querySelector("input"));
    units += q;
    cost += q * (parseInt(tr.dataset.price, 10) || 0);
  });
  _setSellHint("drug-stock-cost", units ? `${units} unit(s) — ${_drugMoney(cost)}` : "Enter quantities to buy.", "");
}

function drugsCloseStock() {
  document.getElementById("drug-stock-panel").hidden = true;
}

function drugsBuy(btn) {
  const drugs = [...document.querySelectorAll("#drug-stock-rows tr")]
    .map(tr => ({drug: tr.dataset.drug, qty: _drugInt(tr.querySelector("input"))}))
    .filter(r => r.qty > 0);
  if (!drugs.length) return _setSellHint("drug-stock-result", "Enter at least one quantity.", "bad");
  _setSellHint("drug-stock-result", "Buying…", "");
  _drugPost("/drugs/buy", {link: _drugStockLink, drugs}, btn).then(d => _drugResult("drug-stock-result", d));
}

// ── Drug house (Sgarrista and up) ──
function _drugHouseRender(stock) {
  document.getElementById("drug-house-rows").replaceChildren(...stock.map(s => {
    const tr = document.createElement("tr");
    tr.dataset.drug = s.key;
    tr.dataset.price = s.price;
    [s.name, _drugMoney(s.price), s.available, s.owned].forEach((v, i) => {
      const td = document.createElement("td");
      td.textContent = v;
      if (i === 0) td.className = "apt-drug-name";
      tr.append(td);
    });
    const max = Math.min(s.available, 999);
    const qty = Object.assign(document.createElement("input"), {
      type: "number", min: 0, max, step: 1, value: 0, placeholder: `Max ${max}`,
      className: "input-narrow", disabled: max <= 0, oninput: drugsHouseCost,
    });
    qty.title = `Max ${max}`;
    const td = document.createElement("td");
    td.append(qty);
    tr.append(td);
    return tr;
  }));
  drugsHouseCost();
}

function drugsHouseCost() {
  let units = 0, cost = 0, over = false;
  document.querySelectorAll("#drug-house-rows tr[data-drug]").forEach(tr => {
    const inp = tr.querySelector("input");
    const q = _drugInt(inp);
    const bad = q > (parseInt(inp.max, 10) || 0);
    inp.style.color = bad ? "#f08c8c" : "";
    over = over || bad;
    units += q;
    cost += q * (parseInt(tr.dataset.price, 10) || 0);
  });
  if (over) return _setSellHint("drug-house-cost", "More than the drug house has in stock.", "bad");
  _setSellHint("drug-house-cost", units ? `${units} unit(s) — ${_drugMoney(cost)}` : "", "");
}

function drugsHouseLoad(btn) {
  _setSellHint("drug-house-hint", "Checking the drug house…", "");
  _drugPost("/drugs/house/stock", {}, btn).then(d => {
    if (!d.ok) return _drugResult("drug-house-hint", d);
    _drugHouseRender(d.stock || []);
    const at = new Date().toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
    _setSellHint("drug-house-hint", `${d.message} · updated ${at}`, "good");
  });
}

function drugsHouseBuy(btn) {
  const rows = [...document.querySelectorAll("#drug-house-rows tr[data-drug]")];
  const over = rows.find(tr => { const i = tr.querySelector("input"); return _drugInt(i) > (parseInt(i.max, 10) || 0); });
  if (over) return _setSellHint("drug-house-result", `Only ${over.querySelector("input").max} ${over.dataset.drug} in stock.`, "bad");
  const drugs = rows.map(tr => ({drug: tr.dataset.drug, qty: _drugInt(tr.querySelector("input"))})).filter(r => r.qty > 0);
  if (!drugs.length) return _setSellHint("drug-house-result", "Enter at least one amount.", "bad");
  _setSellHint("drug-house-result", "Buying…", "");
  _drugPost("/drugs/house/buy", {drugs}, btn).then(d => {
    if (d.stock) _drugHouseRender(d.stock);
    _drugResult("drug-house-result", d);
  });
}

function drugsHouseAddContact(btn) {
  const input = document.getElementById("house_new_contact");
  const name = input.value.trim();
  if (!name) return _setSellHint("drug-house-contact-result", "Pick a dealer.", "bad");
  _setSellHint("drug-house-contact-result", `Asking ${name} to partner…`, "");
  _drugPost("/drugs/house/contact", {name}, btn).then(d => {
    _drugResult("drug-house-contact-result", d);
    if (d.ok) { input.value = ""; drugsLoadPlayers(); }
    if (d.contacts) _drugHouseRenderContacts(d.contacts);
  });
}

// ── Dealer contacts and their prices (drug house ranks) ──
let _dealerPricesLink = "";

function _drugHouseDefaults() {
  const out = {};
  document.querySelectorAll(".dh-default-price").forEach(i => {
    const v = parseInt(i.value, 10);
    if (v > 0) out[i.dataset.drug] = v;
  });
  return out;
}

function _drugHouseRenderContacts(contacts) {
  const list = document.getElementById("dealer-contact-list");
  if (!contacts.length) {
    const li = Object.assign(document.createElement("li"), {className: "drug-contact-empty", textContent: "No contacts yet"});
    return list.replaceChildren(li);
  }
  list.replaceChildren(...contacts.map(c => {
    const li = document.createElement("li");
    li.dataset.name = c.name;
    li.dataset.link = c.link;
    const name = Object.assign(document.createElement("span"), {className: "drug-contact-name", textContent: c.name + " "});
    name.append(Object.assign(document.createElement("span"), {className: "muted", textContent: `· ${c.deals || 0} deal(s)`}));
    const btn = Object.assign(document.createElement("button"), {className: "btn btn-sm", textContent: "Prices"});
    btn.onclick = () => drugsHouseOpenPrices(btn);
    li.append(name, btn);
    return li;
  }));
}

function drugsHouseLoadContacts(btn) {
  _setSellHint("dealer-contacts-result", "Checking contacts…", "");
  _drugPost("/drugs/house/contacts", {}, btn).then(d => {
    if (d.ok) _drugHouseRenderContacts(d.contacts || []);
    _drugResult("dealer-contacts-result", d);
  });
}

function _drugHouseRenderPrices(rows) {
  document.getElementById("contact-prices-rows").replaceChildren(...rows.map(r => {
    const tr = document.createElement("tr");
    tr.dataset.drug = r.key;
    tr.dataset.min = r.min;
    tr.dataset.max = r.max;
    const name = Object.assign(document.createElement("td"), {className: "apt-drug-name", textContent: r.name});
    const owned = Object.assign(document.createElement("td"), {textContent: r.owned});
    const inp = Object.assign(document.createElement("input"), {
      type: "number", min: r.min, max: r.max || 99999, step: 1, value: r.price,
      className: "input-narrow", oninput: _drugHousePriceCheck,
    });
    inp.style.width = "100px";
    const priceTd = document.createElement("td");
    priceTd.append(inp);
    const range = Object.assign(document.createElement("td"), {
      className: "muted", textContent: r.max ? `${_drugMoney(r.min)} – ${_drugMoney(r.max)}` : "—"});
    tr.append(name, owned, priceTd, range);
    return tr;
  }));
  _drugHousePriceCheck();
}

function _drugHousePriceRows() {
  return [...document.querySelectorAll("#contact-prices-rows tr[data-drug]")].map(tr => ({
    tr, drug: tr.dataset.drug, price: _drugInt(tr.querySelector("input")),
    min: parseInt(tr.dataset.min, 10) || 0, max: parseInt(tr.dataset.max, 10) || 0,
  }));
}

function _drugHouseOutOfRange(r) { return r.max > 0 && (r.price < r.min || r.price > r.max); }

function _drugHousePriceCheck() {
  _drugHousePriceRows().forEach(r => {
    r.tr.querySelector("input").style.color = _drugHouseOutOfRange(r) ? "#f08c8c" : "";
  });
}

function drugsHouseOpenPrices(btn) {
  const li = btn.closest("li");
  const name = li.dataset.name;
  _setSellHint("dealer-contacts-result", `Loading ${name}'s prices…`, "");
  _drugPost("/drugs/house/prices", {link: li.dataset.link}, btn).then(d => {
    if (!d.ok) return _drugResult("dealer-contacts-result", d);
    _setSellHint("dealer-contacts-result", "", "");
    _dealerPricesLink = li.dataset.link;
    document.getElementById("contact-prices-title").textContent = `Drug prices for ${name}`;
    _drugHouseRenderPrices(d.prices || []);
    _drugDefaultRanges(d.prices || []);
    _setSellHint("contact-prices-result", "", "");
    document.getElementById("contact-prices-panel").hidden = false;
  });
}

function drugsHouseClosePrices() {
  document.getElementById("contact-prices-panel").hidden = true;
}

// Default Prices: show each drug's allowed range (from a contact's price page) and
// flag defaults outside it.
function _drugDefaultRanges(rows) {
  rows.forEach(r => {
    if (!r.max) return;
    const tr = document.querySelector(`.dh-default-price[data-drug="${r.key}"]`)?.closest("tr");
    if (!tr) return;
    tr.dataset.min = r.min;
    tr.dataset.max = r.max;
    tr.querySelector(".dh-range").textContent = `${_drugMoney(r.min)} – ${_drugMoney(r.max)}`;
  });
  drugsDefaultPriceCheck();
}

function drugsDefaultPriceCheck() {
  document.querySelectorAll(".dh-default-price").forEach(inp => {
    const tr = inp.closest("tr");
    const min = parseInt(tr.dataset.min, 10) || 0, max = parseInt(tr.dataset.max, 10) || 0;
    const v = _drugInt(inp);
    inp.style.color = max && v && (v < min || v > max) ? "#f08c8c" : "";
  });
}

function drugsHouseUseDefaults() {
  const defs = _drugHouseDefaults();
  if (!Object.keys(defs).length) return _setSellHint("contact-prices-result", "No default prices set.", "bad");
  _drugHousePriceRows().forEach(r => {
    if (defs[r.drug]) r.tr.querySelector("input").value = defs[r.drug];
  });
  _drugHousePriceCheck();
  _setSellHint("contact-prices-result", "Defaults filled in — press Update Prices to save them.", "");
}

function drugsHouseSavePrices(btn) {
  const rows = _drugHousePriceRows();
  const bad = rows.find(_drugHouseOutOfRange);
  if (bad) return _setSellHint("contact-prices-result", `${bad.drug} must be ${_drugMoney(bad.min)} – ${_drugMoney(bad.max)}.`, "bad");
  const prices = rows.map(({drug, price}) => ({drug, price}));
  _setSellHint("contact-prices-result", "Updating prices…", "");
  _drugPost("/drugs/house/set-prices", {link: _dealerPricesLink, prices}, btn).then(d => {
    if (d.prices) _drugHouseRenderPrices(d.prices);
    _drugResult("contact-prices-result", d);
  });
}

function drugsHouseUpdateAll(btn) {
  const defs = _drugHouseDefaults();
  const prices = Object.entries(defs).map(([drug, price]) => ({drug, price}));
  if (!prices.length) return _setSellHint("dealer-update-all-result", "Set at least one default price.", "bad");
  const first = document.querySelector("#dealer-contact-list li[data-link]");
  _setSellHint("dealer-update-all-result", "Updating prices for all contacts…", "");
  _drugPost("/drugs/house/set-prices", {link: first ? first.dataset.link : "", prices, everyone: true}, btn)
    .then(d => _drugResult("dealer-update-all-result", d));
}

function drugsDealCustomerMode() {
  const local = document.getElementById("deal_local_only").checked;
  document.getElementById("deal_customer").hidden = local;
  document.getElementById("deal_customer_local").hidden = !local;
  if (local) drugsLoadPlayers();
}

function drugsRefreshCarrying(btn) {
  _setSellHint("deal-stock-hint", "Checking the sell page…", "");
  _drugPost("/drugs/carrying", {}, btn).then(d => {
    if (!d.ok) return _drugResult("deal-stock-hint", d);
    _drugCarrying = d.carrying || {};
    _drugDealRows().forEach(r => {
      const n = _drugCarrying[r.drug] || 0;
      r.tr.querySelector(".deal-carry").textContent = n;
      r.tr.querySelector(".deal-qty").max = Math.min(n, 999);
    });
    const at = new Date().toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
    _setSellHint("deal-stock-hint", `${d.message} · updated ${at}`, "good");
    drugsDealTotal();
  });
}

function _drugOverCarrying(r) {
  return _drugCarrying !== null && r.qty > (_drugCarrying[r.drug] || 0);
}

function _drugDealRows() {
  return [...document.querySelectorAll("#drugs-trade tr[data-drug]")].map(tr => ({
    tr,
    drug: tr.dataset.drug,
    qty: _drugInt(tr.querySelector(".deal-qty")),
    price: _drugInt(tr.querySelector(".deal-price")),
  }));
}

function drugsDealTotal() {
  let total = 0;
  _drugDealRows().forEach(r => {
    r.tr.querySelector(".deal-line").textContent = _drugMoney(r.qty * r.price);
    r.tr.querySelector(".deal-carry").style.color = _drugOverCarrying(r) ? "#f08c8c" : "";
    total += r.qty * r.price;
  });
  document.getElementById("deal-total").textContent = _drugMoney(total);
  return total;
}

// Run Middle Command: runner/buyer autocomplete over living players, like Transfer Money
// (the runner list puts saved drug contacts first).
let _midContacts = new Set();
const _midAcIdx = {runner: -1, buyer: -1};

function _midHits(field) {
  const v = document.getElementById(`middle_${field}`).value.trim().toLowerCase();
  if (!v) return [];
  let hits = _sellPlayers.filter(p => p.username.toLowerCase().startsWith(v));
  if (field === "runner") {
    hits = hits.slice().sort((a, b) =>
      _midContacts.has(b.username.toLowerCase()) - _midContacts.has(a.username.toLowerCase()));
  }
  return hits.slice(0, 8);
}

function _midMatch(field) {
  const v = document.getElementById(`middle_${field}`).value.trim().toLowerCase();
  return v ? _sellPlayers.find(p => p.username.toLowerCase() === v) || null : null;
}

function _midValidate(field) {
  const el = document.getElementById(`middle_${field}`);
  const ok = !!_midMatch(field);
  el.classList.toggle("input-good", ok);
  el.classList.toggle("input-bad", !!el.value.trim() && !ok && _sellPlayers.length > 0);
  return ok;
}

function _renderMidAc(field) {
  const ac = document.getElementById(`middle_${field}_ac`);
  const v = document.getElementById(`middle_${field}`).value.trim().toLowerCase();
  const hits = _midHits(field);
  if (!hits.length || (hits.length === 1 && hits[0].username.toLowerCase() === v)) { ac.hidden = true; _midAcIdx[field] = -1; return; }
  if (_midAcIdx[field] >= hits.length) _midAcIdx[field] = hits.length - 1;
  ac.innerHTML = hits.map((p, i) => {
    const info = [field === "runner" && _midContacts.has(p.username.toLowerCase()) ? "contact" : "",
                  p.rank, p.homecity].filter(Boolean).join(" · ");
    return `<div class="sell-ac-item${i === _midAcIdx[field] ? " sel" : ""}" data-name="${escHtml(p.username)}" ` +
      `onmousedown="event.preventDefault();midPickName('${field}', this.dataset.name)">` +
      `<span>${escHtml(p.username)}</span><small>${escHtml(info)}</small></div>`;
  }).join("");
  ac.hidden = false;
}

function midNameInput(field) {
  _midAcIdx[field] = -1; _renderMidAc(field); _midValidate(field);
  _loadSellPlayers().then(() => {
    if (document.activeElement && document.activeElement.id === `middle_${field}`) _renderMidAc(field);
    _midValidate(field);
  });
}

function midPickName(field, name) {
  document.getElementById(`middle_${field}`).value = name;
  midHideAc(field);
  _midValidate(field);
  if (field === "runner") document.getElementById("middle_buyer").focus();
  if (field === "blacklist") midBlacklistAdd();
}

function midNameKey(e, field) {
  const ac = document.getElementById(`middle_${field}_ac`);
  const items = ac.hidden ? [] : ac.querySelectorAll(".sell-ac-item");
  if (items.length && e.key === "ArrowDown") { _midAcIdx[field] = (_midAcIdx[field] + 1) % items.length; _renderMidAc(field); e.preventDefault(); }
  else if (items.length && e.key === "ArrowUp") { _midAcIdx[field] = (_midAcIdx[field] - 1 + items.length) % items.length; _renderMidAc(field); e.preventDefault(); }
  else if (items.length && (e.key === "Enter" || e.key === "Tab") && _midAcIdx[field] >= 0) { midPickName(field, items[_midAcIdx[field]].dataset.name); e.preventDefault(); }
  else if (e.key === "Escape") { midHideAc(field); }
  else if (field === "blacklist" && e.key === "Enter") { midBlacklistAdd(); e.preventDefault(); }
}

function midHideAc(field) {
  const ac = document.getElementById(`middle_${field}_ac`);
  if (ac) ac.hidden = true;
  _midAcIdx[field] = -1;
}

// Middling blacklist: !middle commands from these players are ignored.
function _renderMidBlacklist(names) {
  const ul = document.getElementById("middle_blacklist_list");
  if (!ul) return;
  ul.innerHTML = names.map(n =>
    `<li data-name="${escHtml(n)}">${escHtml(n)} <button type="button" class="btn btn-sm" onclick="midBlacklistRemove(this)">Remove</button></li>`
  ).join("");
  const empty = document.getElementById("middle_blacklist_empty");
  if (empty) empty.hidden = names.length > 0;
}

function midBlacklistAdd(btn) {
  const el = document.getElementById("middle_blacklist");
  const name = el.value.trim();
  if (!name) return _setSellHint("middle-blacklist-result", "Enter a player to blacklist.", "bad");
  if (_sellPlayers.length && !_midMatch("blacklist"))
    return _setSellHint("middle-blacklist-result", `Not a living player in the player database: ${name} — pick from the suggestions.`, "bad");
  _drugPost("/drugs/middle-blacklist", {action: "add", name}, btn).then(d => {
    _drugResult("middle-blacklist-result", d);
    if (d.ok) {
      _renderMidBlacklist(d.blacklist || []);
      el.value = "";
      el.classList.remove("input-good", "input-bad");
    }
  });
}

function midBlacklistRemove(btn) {
  const li = btn.closest("li");
  const name = li ? li.dataset.name : "";
  if (!name) return;
  _drugPost("/drugs/middle-blacklist", {action: "remove", name}, btn).then(d => {
    _drugResult("middle-blacklist-result", d);
    if (d.ok) _renderMidBlacklist(d.blacklist || []);
  });
}

function drugsRunMiddle(btn) {
  const runner = document.getElementById("middle_runner").value.trim();
  const buyer = document.getElementById("middle_buyer").value.trim();
  const drugs = [...document.querySelectorAll(".middle-drug:checked")].map(c => c.value);
  const all = document.getElementById("middle_all").checked;
  if (!runner || !buyer) return _setSellHint("middle-result", "Enter a runner and a buyer.", "bad");
  const unknown = ["runner", "buyer"].filter(f => _sellPlayers.length && !_midMatch(f))
    .map(f => document.getElementById(`middle_${f}`).value.trim());
  if (unknown.length) return _setSellHint("middle-result", `Not a living player in the player database: ${unknown.join(", ")} — pick from the suggestions.`, "bad");
  _setSellHint("middle-result", "Queuing…", "");
  _drugPost("/drugs/middle", {runner, buyer, drugs, all}, btn).then(d => _drugResult("middle-result", d));
}

function drugsCreateOffer(btn) {
  const local = document.getElementById("deal_local_only").checked;
  const target = document.getElementById(local ? "deal_customer_local" : "deal_customer").value.trim();
  const drugs = _drugDealRows().filter(r => r.qty > 0).map(({drug, qty, price}) => ({drug, qty, price}));
  if (!target) return _setSellHint("deal-result", "Pick a customer.", "bad");
  if (!drugs.length) return _setSellHint("deal-result", "Enter at least one drug quantity.", "bad");
  const over = _drugDealRows().find(_drugOverCarrying);
  if (over) return _setSellHint("deal-result", `Only carrying ${_drugCarrying[over.drug] || 0} ${over.drug} — refresh stock or lower the quantity.`, "bad");
  const total = drugsDealTotal();
  if (total <= 0) return _setSellHint("deal-result", "Set prices so the total is above $0.", "bad");
  _setSellHint("deal-result", `Offering to ${target} for ${_drugMoney(total)}…`, "");
  _drugPost("/drugs/offer", {target, drugs}, btn).then(d => _drugResult("deal-result", d));
}

// ── Collapse ──────────────────────────────────────────────────────────────────

function showMainSection(sectionId) {
  document.querySelectorAll('main > section.main-section').forEach(s => s.classList.remove('main-active'));
  document.querySelectorAll('.main-tab').forEach(b => b.classList.remove('active'));
  const section = document.getElementById(sectionId);
  if (section) section.classList.add('main-active');
  if (sectionId === 's-notifications') notifTabLoad();
  const btn = document.querySelector(`.main-tab[data-section="${sectionId}"]`);
  if (btn) {
    btn.classList.add('active');
    btn.scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'nearest' });
  }
  localStorage.setItem('mm_active_tab', sectionId);
}

function initMainTabs() {
  document.querySelectorAll('.main-tab').forEach(btn => {
    btn.addEventListener('click', () => showMainSection(btn.dataset.section));
  });
  const saved = localStorage.getItem('mm_active_tab') || 's-character';
  const target = document.getElementById(saved) ? saved : 's-character';
  showMainSection(target);
}

// ── Section pills ─────────────────────────────────────────────────────────────

function _pill(text) {
  return `<span class="pill">${escHtml(text)}</span>`;
}

function _selText(id) {
  const sel = document.getElementById(id);
  if (!sel || sel.selectedIndex < 0) return "";
  const opt = sel.options[sel.selectedIndex];
  return opt ? opt.text : "";
}

function _updateCrimePills() {
  const el = document.getElementById("pills-income-crimes");
  if (!el) return;
  const enabled = document.getElementById("crimes_enabled")?.checked;
  if (!enabled) { el.innerHTML = _pill("Aggravated Crimes: Disabled"); return; }
  const crime = document.getElementById("primary_crime").value;
  const thresh = parseFloat(document.getElementById("primary_threshold").value);
  const pills = [_pill(`${_selText("primary_crime")} // ${thresh}%`)];
  if (crime === "hack") {
    const at = parseFloat(document.getElementById("away_threshold").value);
    pills.push(_pill(`${_selText("away_crime")} // ${at}%`));
  }
  el.innerHTML = pills.join("");
}

function _updateEarnsPills() {
  const el = document.getElementById("pills-income-earns");
  if (!el) return;
  const enabled = document.getElementById("earns_enabled")?.checked;
  if (!enabled) { el.innerHTML = _pill("Earns: Disabled"); return; }
  const mode = document.getElementById("earn_mode")?.value || "auto";
  const label = _selText("earn_type");
  const suffix = mode === "manual" ? " (Manual)" : "";
  el.innerHTML = label ? _pill(label + suffix) : "";
}

function _updateActionsPills() {
  const el = document.getElementById("pills-income-actions");
  if (!el) return;
  const enabled = document.getElementById("action_enabled")?.checked;
  if (!enabled) { el.innerHTML = _pill("Actions: Disabled"); return; }
  el.innerHTML = _pill(_selText("action_type")) + _pill(_selText("away_action_type"));
}

function _updateIncomePills() {
  _updateEarnsPills();
  _updateCrimePills();
  _updateActionsPills();
}

// Tabs whose feature is switched off get a calm "off" style (dimmed label and
// a small grey dot). A tab is off when every listed toggle is unchecked.
const _TAB_ENABLE_TOGGLES = {
  "income-earns":    ["earns_enabled"],
  "income-crimes":   ["crimes_enabled"],
  "income-actions":  ["action_enabled"],
  "income-casework": ["case_work_enabled"],
  "income-banking":  ["banking_auto_invest_enabled", "laundering_enabled"],
  "income-skills":   ["skill_travel_expert_enabled", "skill_all_seeing_eye_enabled"],
  "income-drugs":    ["middling_enabled"],
  "income-blackmarket": ["bm_check_enabled", "bm_trading_enabled"],
  "city-bionics":    ["bionics_enabled"],
  "city-weapons":    ["weapon_store_enabled"],
  "city-drugs":      ["drug_store_enabled"],
  "city-gym":        ["gym_enabled"],
  "city-casino":     ["casino_enabled"],
};

function _updateIncomeTabColors() {
  for (const [panelId, toggleIds] of Object.entries(_TAB_ENABLE_TOGGLES)) {
    const tab = document.querySelector(`.tab-btn[onclick*="showTab('${panelId}'"]`);
    const toggles = toggleIds.map(id => document.getElementById(id)).filter(Boolean);
    if (!tab || !toggles.length) continue;
    const off = toggles.every(t => !t.checked);
    tab.classList.toggle("tab-disabled", off);
    tab.title = off ? "Turned off" : "";
  }
}
document.addEventListener("change", e => {
  if (e.target && e.target.type === "checkbox") _updateIncomeTabColors();
});
document.addEventListener("DOMContentLoaded", _updateIncomeTabColors);

// Settings selects carry a fixed inline width (e.g. 110px) that cuts off longer
// options ("Hack Bank A…"). Keep that width as a minimum and let the select
// grow to fit its longest option, capped at the row's width.
function _fitSelectWidths(root) {
  (root || document).querySelectorAll('select[style*="width"]').forEach(sel => {
    const w = sel.style.width;
    if (!w || !w.endsWith("px")) return;
    sel.style.minWidth = w;
    sel.style.width = "auto";
    sel.style.maxWidth = "100%";
  });
}
document.addEventListener("DOMContentLoaded", () => _fitSelectWidths());

let _lastEnergy = null;
let _respectPct = null;

function _updateCharPills() {
  const el = document.getElementById("pills-s-character");
  if (!el) return;
  const pills = [];
  if (_lastEnergy != null) pills.push(_pill(`⚡ ${_lastEnergy}%`));
  const now = Date.now();
  if (_jailReleaseEndMs != null) {
    const secs = Math.max(0, Math.floor((_jailReleaseEndMs - now) / 1000));
    if (secs > 0) pills.push(_pill(`Release: ${_fmtCountdown(secs)}`));
  }
  for (const [key, t] of Object.entries(_activeTimers)) {
    const secs = Math.max(0, Math.floor((t.endMs - now) / 1000));
    if (secs > 0) pills.push(_pill(`${t.label}: ${_fmtCountdown(secs)}`));
  }
  if (_aggProActive && !_activeTimers["aggpro"]) pills.push(_pill("AggPro: Active"));
  el.innerHTML = pills.join("");
}

function openRespectOverlay() {
  const ov = document.getElementById("respect-overlay");
  if (ov) {
    document.getElementById("respect-overlay-pct").textContent = _respectPct != null ? _respectPct : "—";
    ov.style.display = "flex";
  }
}

function closeRespectOverlay() {
  const ov = document.getElementById("respect-overlay");
  if (ov) ov.style.display = "none";
}

// ---------------------------------------------------------------------------
// Weapon / vehicle sale dialog (buyer autocomplete from the player database)
// ---------------------------------------------------------------------------

let _sellCtx = null;          // {kind: "weapon"|"vehicle", name, url?, id?}
let _sellPlayers = [];        // [{username, rank, homecity}]
let _sellPlayersAt = 0;
let _sellAcIdx = -1;

function _loadSellPlayers() {
  if (_sellPlayers.length && Date.now() - _sellPlayersAt < 5 * 60 * 1000) return Promise.resolve();
  return fetch("/api/players/names")
    .then(r => r.json())
    .then(d => { _sellPlayers = d.players || []; _sellPlayersAt = Date.now(); sellValidate(); })
    .catch(() => {});
}

function _parseSellPrice(s) {
  const m = String(s || "").trim().toLowerCase().replace(/[$,\s]/g, "").match(/^(\d+(?:\.\d+)?)([km]?)$/);
  if (!m) return null;
  const n = Math.round(parseFloat(m[1]) * (m[2] === "k" ? 1e3 : m[2] === "m" ? 1e6 : 1));
  return n > 0 ? n : null;
}

function _sellBuyerMatch() {
  const v = document.getElementById("sell-buyer").value.trim().toLowerCase();
  return v ? _sellPlayers.find(p => p.username.toLowerCase() === v) || null : null;
}

function _setSellHint(id, text, kind) {
  const el = document.getElementById(id);
  el.textContent = text || " ";
  el.className = "sell-hint" + (kind ? " " + kind : "");
}

function sellValidate() {
  if (!_sellCtx) return;
  const buyerEl = document.getElementById("sell-buyer");
  const priceEl = document.getElementById("sell-price");
  const p = _sellBuyerMatch();
  const n = _parseSellPrice(priceEl.value);
  if (!buyerEl.value.trim()) _setSellHint("sell-buyer-hint", "Must be a living player in the player database.", "");
  else if (p) _setSellHint("sell-buyer-hint", `✓ ${p.username}${p.rank ? " · " + p.rank : ""}${p.homecity ? " · " + p.homecity : ""}`, "good");
  else _setSellHint("sell-buyer-hint", "Not found in the player database.", "bad");
  if (!priceEl.value.trim()) _setSellHint("sell-price-hint", "", "");
  else if (n) _setSellHint("sell-price-hint", "$" + n.toLocaleString("en-US"), "good");
  else _setSellHint("sell-price-hint", "Enter an amount above 0 (250000, 250k, 1.5m).", "bad");
  buyerEl.classList.toggle("input-good", !!p);
  buyerEl.classList.toggle("input-bad", !!buyerEl.value.trim() && !p);
  priceEl.classList.toggle("input-good", !!n);
  priceEl.classList.toggle("input-bad", !!priceEl.value.trim() && !n);
  _setSellHint("sell-confirm", p && n ? `Sell ${_sellCtx.name} to ${p.username} for $${n.toLocaleString("en-US")}?` : "", "");
  document.getElementById("sell-submit").disabled = !(p && n);
}

function _renderSellAc() {
  const ac = document.getElementById("sell-ac");
  const v = document.getElementById("sell-buyer").value.trim().toLowerCase();
  const hits = v ? _sellPlayers.filter(p => p.username.toLowerCase().startsWith(v)).slice(0, 8) : [];
  if (!hits.length || (hits.length === 1 && hits[0].username.toLowerCase() === v)) { ac.hidden = true; _sellAcIdx = -1; return; }
  if (_sellAcIdx >= hits.length) _sellAcIdx = hits.length - 1;
  ac.innerHTML = hits.map((p, i) =>
    `<div class="sell-ac-item${i === _sellAcIdx ? " sel" : ""}" data-name="${escHtml(p.username)}" onmousedown="event.preventDefault();sellPickBuyer(this.dataset.name)">` +
    `<span>${escHtml(p.username)}</span><small>${escHtml([p.rank, p.homecity].filter(Boolean).join(" · "))}</small></div>`
  ).join("");
  ac.hidden = false;
}

function sellPickBuyer(name) {
  document.getElementById("sell-buyer").value = name;
  document.getElementById("sell-ac").hidden = true;
  _sellAcIdx = -1;
  sellValidate();
  document.getElementById("sell-price").focus();
}

function sellBuyerInput() { _sellAcIdx = -1; _renderSellAc(); sellValidate(); }

function sellBuyerKey(e) {
  const ac = document.getElementById("sell-ac");
  const items = ac.hidden ? [] : ac.querySelectorAll(".sell-ac-item");
  if (!items.length) return;
  if (e.key === "ArrowDown") { _sellAcIdx = (_sellAcIdx + 1) % items.length; _renderSellAc(); e.preventDefault(); }
  else if (e.key === "ArrowUp") { _sellAcIdx = (_sellAcIdx - 1 + items.length) % items.length; _renderSellAc(); e.preventDefault(); }
  else if ((e.key === "Enter" || e.key === "Tab") && _sellAcIdx >= 0) { sellPickBuyer(items[_sellAcIdx].dataset.name); e.preventDefault(); }
  else if (e.key === "Escape") { ac.hidden = true; e.stopPropagation(); }
}

function sellHideAc() { document.getElementById("sell-ac").hidden = true; }

// ---------------------------------------------------------------------------
// Banking → Transfer Money (recipient autocomplete shares the Sell dialog's
// player list; the transfer itself runs on the bot thread via /api/interact)
// ---------------------------------------------------------------------------

let _txAcIdx = -1;
const TX_FEE_RATE = 0.02;  // the game charges a 2% fee on top of the amount sent
let _txSending = false;

function _txPlayerMatch() {
  const v = document.getElementById("tx-name").value.trim().toLowerCase();
  return v ? _sellPlayers.find(p => p.username.toLowerCase() === v) || null : null;
}

function _syncTransferEnabled() {
  const off = !_botRunning || _txSending;
  ["tx-name", "tx-amount"].forEach(id => { const el = document.getElementById(id); if (el) el.disabled = off; });
  if (!_botRunning) { txHideAc(); closeTxConfirm(); }
  txValidate();
}

function txValidate() {
  const nameEl = document.getElementById("tx-name");
  const amtEl = document.getElementById("tx-amount");
  if (!nameEl) return false;
  const n = _parseSellPrice(amtEl.value);
  const p = _txPlayerMatch();  // only living (active=1) players can receive transfers
  nameEl.classList.toggle("input-good", !!p);
  nameEl.classList.toggle("input-bad", !!nameEl.value.trim() && !p && _sellPlayers.length > 0);
  amtEl.classList.toggle("input-good", !!n);
  amtEl.classList.toggle("input-bad", !!amtEl.value.trim() && !n);
  const ok = _botRunning && !_txSending && !!p && !!n;
  document.getElementById("tx-send").disabled = !ok;
  return ok;
}

function _renderTxAc() {
  const ac = document.getElementById("tx-ac");
  const v = document.getElementById("tx-name").value.trim().toLowerCase();
  const hits = v ? _sellPlayers.filter(p => p.username.toLowerCase().startsWith(v)).slice(0, 8) : [];
  if (!hits.length || (hits.length === 1 && hits[0].username.toLowerCase() === v)) { ac.hidden = true; _txAcIdx = -1; return; }
  if (_txAcIdx >= hits.length) _txAcIdx = hits.length - 1;
  ac.innerHTML = hits.map((p, i) =>
    `<div class="sell-ac-item${i === _txAcIdx ? " sel" : ""}" data-name="${escHtml(p.username)}" onmousedown="event.preventDefault();txPickName(this.dataset.name)">` +
    `<span>${escHtml(p.username)}</span><small>${escHtml([p.rank, p.homecity].filter(Boolean).join(" · "))}</small></div>`
  ).join("");
  ac.hidden = false;
}

function txNameInput() {
  _txAcIdx = -1; _renderTxAc(); txValidate();
  _loadSellPlayers().then(() => {
    if (document.activeElement && document.activeElement.id === "tx-name") _renderTxAc();
    txValidate();
  });
}

function txPickName(name) {
  document.getElementById("tx-name").value = name;
  txHideAc();
  txValidate();
  document.getElementById("tx-amount").focus();
}

function txNameKey(e) {
  const ac = document.getElementById("tx-ac");
  const items = ac.hidden ? [] : ac.querySelectorAll(".sell-ac-item");
  if (items.length && e.key === "ArrowDown") { _txAcIdx = (_txAcIdx + 1) % items.length; _renderTxAc(); e.preventDefault(); }
  else if (items.length && e.key === "ArrowUp") { _txAcIdx = (_txAcIdx - 1 + items.length) % items.length; _renderTxAc(); e.preventDefault(); }
  else if (items.length && (e.key === "Enter" || e.key === "Tab") && _txAcIdx >= 0) { txPickName(items[_txAcIdx].dataset.name); e.preventDefault(); }
  else if (e.key === "Escape") { txHideAc(); }
  else if (e.key === "Enter") { e.preventDefault(); txHideAc(); document.getElementById("tx-amount").focus(); }
}

function txHideAc() { const ac = document.getElementById("tx-ac"); if (ac) ac.hidden = true; _txAcIdx = -1; }

function openTxConfirm() {
  if (!txValidate()) return;
  const name = _txPlayerMatch().username;
  const amount = _parseSellPrice(document.getElementById("tx-amount").value);
  const fee = Math.ceil(amount * TX_FEE_RATE);
  document.getElementById("tx-confirm-amount").textContent = "$" + amount.toLocaleString("en-US");
  document.getElementById("tx-confirm-fee").textContent = "$" + fee.toLocaleString("en-US");
  document.getElementById("tx-confirm-total").textContent = "$" + (amount + fee).toLocaleString("en-US");
  document.getElementById("tx-confirm-name").textContent = name;
  document.getElementById("tx-confirm-btn").disabled = false;
  document.getElementById("tx-confirm").classList.add("active");
}

function closeTxConfirm() {
  const ov = document.getElementById("tx-confirm");
  if (ov) ov.classList.remove("active");
}

function _showTxResult(ok, message) {
  const el = document.getElementById("tx-result");
  el.textContent = message || (ok ? "Transfer sent." : "Transfer failed.");
  el.className = "profile-sale-msg " + (ok ? "ok" : "bad");
  el.hidden = false;
}

function submitTransfer() {
  if (!txValidate()) { closeTxConfirm(); return; }
  const target = _txPlayerMatch().username;
  const amount = _parseSellPrice(document.getElementById("tx-amount").value);
  document.getElementById("tx-confirm-btn").disabled = true;
  closeTxConfirm();
  _txSending = true;
  const send = document.getElementById("tx-send");
  send.textContent = "Sending…";
  _syncTransferEnabled();
  fetch("/api/interact", {method: "POST", headers: {"Content-Type": "application/json"},
                          body: JSON.stringify({crime: "transfer", target, amount, active_only: true})})
    .then(r => r.json())
    .catch(e => ({ok: false, message: String(e)}))
    .then(d => {
      _showTxResult(!!d.ok, d.message);
      if (d.ok) { document.getElementById("tx-name").value = ""; document.getElementById("tx-amount").value = ""; }
    })
    .finally(() => {
      _txSending = false;
      send.textContent = "Send";
      _syncTransferEnabled();
    });
}

document.addEventListener("keydown", e => {
  if (e.key === "Escape" && document.getElementById("tx-confirm")?.classList.contains("active")) closeTxConfirm();
});

function openSellOverlay(ctx) {
  _sellCtx = ctx;
  document.getElementById("sell-overlay-title").textContent = `Sell ${ctx.kind}: ${ctx.name}`;
  document.getElementById("sell-buyer").value = "";
  document.getElementById("sell-price").value = "";
  document.getElementById("sell-ac").hidden = true;
  document.getElementById("sell-submit").textContent = "Sell";
  _loadSellPlayers();
  sellValidate();
  document.getElementById("sell-overlay").classList.add("active");
  document.getElementById("sell-buyer").focus();
}

function closeSellOverlay() {
  document.getElementById("sell-overlay").classList.remove("active");
  _sellCtx = null;
}

function _showSaleResult(d) {
  const el = document.getElementById("profile-sale-msg");
  if (!el) return;
  el.textContent = d.message || (d.ok ? "Done." : "Failed.");
  el.className = "profile-sale-msg " + (d.ok ? "ok" : "bad");
  el.hidden = false;
}

function clearSaleResult() {
  const el = document.getElementById("profile-sale-msg");
  if (el) { el.hidden = true; el.textContent = ""; }
}

function _postSale(url, body) {
  return fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})})
    .then(r => r.json())
    .catch(e => ({ok: false, message: String(e)}))
    .then(d => { _showSaleResult(d); _applyProfileResult(d); return d; });
}

// Render the profile a task returned (parsed from the page the game landed on);
// fall back to a fresh fetch when the task couldn't include one.
function _applyProfileResult(d) {
  const el = document.getElementById("profile-content");
  if (d && d.profile && el) el.innerHTML = _renderProfile(d.profile);
  else loadProfile();
}

// ── Weapon dispose confirmation (mirrors weapons.asp?action=dispose…) ──────
let _disposeCtx = null;   // {url, weapon, id}

function openDisposeOverlay(a) {
  _disposeCtx = null;
  const body = document.getElementById("dispose-body");
  const sel = document.getElementById("dispose-select");
  document.getElementById("dispose-loading").hidden = false;
  document.getElementById("dispose-loading").textContent = `Opening the dispose page for ${a.weapon}…`;
  body.hidden = true;
  sel.innerHTML = "";
  document.getElementById("dispose-submit").disabled = true;
  document.getElementById("dispose-overlay").classList.add("active");
  _postJson("/weapon_dispose_form", {url: a.url}).then(d => {
    if (!d.ok || !d.form) {
      document.getElementById("dispose-loading").textContent = d.message || "Could not open the dispose page.";
      return;
    }
    const f = d.form;
    _disposeCtx = {url: a.url, weapon: f.weapon, id: f.id};
    document.getElementById("dispose-weapon").textContent = f.weapon;
    document.getElementById("dispose-id").textContent = f.id ? `#${f.id}` : "";
    sel.innerHTML = (f.options || []).map(o => `<option value="${escHtml(o.value)}">${escHtml(o.label)}</option>`).join("");
    document.getElementById("dispose-loading").hidden = true;
    body.hidden = false;
    disposeSelectChanged();
  });
}

function disposeSelectChanged() {
  const v = document.getElementById("dispose-select").value;
  document.getElementById("dispose-submit").disabled = !(v === "Yes" || v === "No");
}

function closeDisposeOverlay() {
  document.getElementById("dispose-overlay").classList.remove("active");
  _disposeCtx = null;
}

function submitDispose(e) {
  e.preventDefault();
  const v = document.getElementById("dispose-select").value;
  const ctx = _disposeCtx;
  if (!ctx || v !== "Yes") { closeDisposeOverlay(); return; }
  const btn = document.getElementById("dispose-submit");
  btn.disabled = true;
  btn.textContent = "Disposing…";
  _postSale("/dispose_weapon", {url: ctx.url, weapon: ctx.weapon, weapon_id: ctx.id})
    .then(() => { btn.textContent = "Submit"; closeDisposeOverlay(); });
}

function _postJson(url, body) {
  return fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})})
    .then(r => r.json())
    .catch(e => ({ok: false, message: String(e)}));
}

function _runWeaponLink(a) {
  const el = document.getElementById("profile-content");
  if (el) el.classList.add("profile-refreshing");
  _postSale("/weapon_action", {url: a.url, label: a.label, weapon: a.weapon})
    .then(() => { if (el) el.classList.remove("profile-refreshing"); });
}

function submitSell(e) {
  e.preventDefault();
  const p = _sellBuyerMatch();
  const n = _parseSellPrice(document.getElementById("sell-price").value);
  if (!_sellCtx || !p || !n) return;
  const ctx = _sellCtx;
  const btn = document.getElementById("sell-submit");
  btn.disabled = true;
  btn.textContent = "Selling…";
  const req = ctx.kind === "weapon"
    ? _postSale("/sell_weapon", {url: ctx.url, weapon: ctx.name, buyer: p.username, price: n})
    : _postSale("/sell_vehicle", {vehicle_id: ctx.id, vehicle: ctx.name, buyer: p.username, price: n});
  req.then(() => closeSellOverlay());
}

function cancelWeaponSales(btn) {
  btn.disabled = true;
  _postSale("/cancel_weapon_sale").then(() => { btn.disabled = false; });
}

// ---------------------------------------------------------------------------
// Apartment overlay — stash/grab dirty money and drugs (profile/dirty.asp)
// ---------------------------------------------------------------------------

let _apt = null;        // parsed dirty.asp data
let _aptBusy = false;

function _aptMoney(n) { return "$" + (n || 0).toLocaleString("en-US"); }

function _parseAptAmount(s) {
  const m = String(s || "").trim().toLowerCase().replace(/[$,\s]/g, "").match(/^(\d+(?:\.\d+)?)([km]?)$/);
  if (!m) return null;
  const n = Math.round(parseFloat(m[1]) * (m[2] === "k" ? 1e3 : m[2] === "m" ? 1e6 : 1));
  return n > 0 && n <= 99999999 ? n : null;
}

function _aptBanner(d) {
  const el = document.getElementById("apt-banner");
  if (!d || !d.message) { el.hidden = true; return; }
  el.textContent = d.message;
  el.className = "profile-sale-msg " + (d.ok ? "ok" : "bad");
  el.hidden = false;
}

function _aptSetBusy(busy) {
  _aptBusy = busy;
  document.getElementById("apt-body").classList.toggle("profile-refreshing", busy);
  if (!busy) { aptValidateMoney(); aptValidateDrugs(); }
}

function openApartmentOverlay() {
  _apt = null;
  _aptBanner(null);
  document.getElementById("apt-amount").value = "";
  document.getElementById("apt-body").hidden = true;
  document.getElementById("apt-loading").hidden = false;
  document.getElementById("apt-loading").textContent = "Loading apartment…";
  document.getElementById("apartment-overlay").classList.add("active");
  fetch("/apartment")
    .then(r => r.json())
    .then(d => {
      if (!d.ok || !d.apartment) { document.getElementById("apt-loading").textContent = d.message || "Could not load the apartment."; return; }
      _renderApartment(d.apartment);
    })
    .catch(e => { document.getElementById("apt-loading").textContent = String(e); });
}

function closeApartmentOverlay() {
  document.getElementById("apartment-overlay").classList.remove("active");
  _aptBanner(null);
  // Close the bot's apartment tab first, then refresh the profile.
  fetch("/apartment/close", {method: "POST"}).catch(() => {}).then(() => loadProfile());
}

function _renderApartment(a) {
  _apt = a;
  document.getElementById("apt-loading").hidden = true;
  document.getElementById("apt-body").hidden = false;
  const room = Math.max(0, a.money_max - a.money_stashed);
  document.getElementById("apt-money-stashed").textContent = _aptMoney(a.money_stashed);
  document.getElementById("apt-money-max").textContent = _aptMoney(a.money_max);
  document.getElementById("apt-money-bar").style.width = (a.money_max ? 100 * a.money_stashed / a.money_max : 0) + "%";
  document.getElementById("apt-onhand").textContent = _aptMoney(a.dirty_on_hand);
  document.getElementById("apt-room").textContent = _aptMoney(room);

  const drugStashed = a.drugs.reduce((t, d) => t + d.stashed, 0);
  document.getElementById("apt-drug-stashed").textContent = drugStashed.toLocaleString("en-US");
  document.getElementById("apt-drug-max").textContent = (a.drug_max || 0).toLocaleString("en-US");
  document.getElementById("apt-drug-bar").style.width = (a.drug_max ? 100 * drugStashed / a.drug_max : 0) + "%";

  const tb = document.getElementById("apt-drugs");
  tb.innerHTML = a.drugs.map(d => {
    const img = d.img ? `<img src="/api/item_image/${encodeURIComponent(d.img)}" alt="" onerror="this.remove()">` : "";
    return `<tr>
      <td class="apt-drug-name"><span class="apt-drug-img">${img}</span>${escHtml(d.name)}</td>
      <td class="${d.carrying ? "" : "muted"}">${d.carrying}</td>
      <td class="${d.stashed ? "" : "muted"}">${d.stashed}</td>
      <td><input type="text" inputmode="numeric" value="0" data-name="${escHtml(d.stash_input)}" data-limit="${d.carrying}" data-kind="s" maxlength="${d.stash_max}" aria-label="Stash ${escHtml(d.name)}" oninput="aptValidateDrugs()" onfocus="this.select()"></td>
      <td><input type="text" inputmode="numeric" value="0" data-name="${escHtml(d.grab_input)}" data-limit="${d.stashed}" data-kind="g" maxlength="${d.grab_max}" aria-label="Grab ${escHtml(d.name)}" oninput="aptValidateDrugs()" onfocus="this.select()"></td>
    </tr>`;
  }).join("");
  aptValidateMoney();
  aptValidateDrugs();
}

function _aptHint(id, text, bad) {
  const el = document.getElementById(id);
  el.textContent = text || " ";
  el.className = "sell-hint" + (bad ? " bad" : "");
}

function aptValidateMoney() {
  if (!_apt) return;
  const raw = document.getElementById("apt-amount").value;
  const n = _parseAptAmount(raw);
  const room = Math.max(0, _apt.money_max - _apt.money_stashed);
  const canStash = !!n && n <= _apt.dirty_on_hand && n <= room;
  const canGrab = !!n && n <= _apt.money_stashed;
  document.getElementById("apt-stash").disabled = _aptBusy || !canStash;
  document.getElementById("apt-grab").disabled = _aptBusy || !canGrab;
  if (!raw.trim()) return _aptHint("apt-money-hint", "");
  if (!n) return _aptHint("apt-money-hint", "Enter an amount above 0 (500000, 500k, 1.2m).", true);
  const bits = [_aptMoney(n)];
  if (!canStash) bits.push(n > _apt.dirty_on_hand ? "more than you have on hand" : "over the stash limit");
  if (!canGrab) bits.push(_apt.money_stashed ? "more than is stashed" : "nothing stashed to grab");
  _aptHint("apt-money-hint", bits.join(" · "), !canStash && !canGrab);
}

function aptMax(mode) {
  if (!_apt) return;
  const n = mode === "stash"
    ? Math.min(_apt.dirty_on_hand, Math.max(0, _apt.money_max - _apt.money_stashed))
    : _apt.money_stashed;
  document.getElementById("apt-amount").value = n ? n.toLocaleString("en-US") : "";
  aptValidateMoney();
}

function aptSubmitMoney(mode) {
  const n = _parseAptAmount(document.getElementById("apt-amount").value);
  if (!n || _aptBusy) return;
  _aptSetBusy(true);
  _aptPost("/apartment/money", {mode, amount: n}, () => { document.getElementById("apt-amount").value = ""; });
}

function aptValidateDrugs() {
  if (!_apt) return;
  let any = false, bad = false, stashTotal = 0;
  document.querySelectorAll("#apt-drugs input").forEach(i => {
    i.value = i.value.replace(/\D/g, "");
    const v = +i.value || 0;
    const over = v > +i.dataset.limit;
    if (v) any = true;
    if (over) bad = true;
    if (i.dataset.kind === "s") stashTotal += v;
    i.className = over ? "input-bad" : v ? "input-set" : "";
  });
  if (stashTotal > _apt.drug_room) {
    bad = true;
    _aptHint("apt-drug-hint", `Stashing ${stashTotal} units, but only ${_apt.drug_room} units of room left.`, true);
  } else if (bad) {
    _aptHint("apt-drug-hint", "A red box is more than you're carrying or have stashed.", true);
  } else if (any) {
    _aptHint("apt-drug-hint", `Stash ${stashTotal} units · room left ${_apt.drug_room}.`);
  } else {
    _aptHint("apt-drug-hint", "Enter amounts to stash or grab, then submit.");
  }
  document.getElementById("apt-drug-submit").disabled = _aptBusy || !any || bad;
}

function aptClearDrugs() {
  document.querySelectorAll("#apt-drugs input").forEach(i => { i.value = "0"; });
  aptValidateDrugs();
}

function aptSubmitDrugs() {
  if (_aptBusy) return;
  const values = {};
  document.querySelectorAll("#apt-drugs input").forEach(i => { const v = +i.value || 0; if (v) values[i.dataset.name] = v; });
  if (!Object.keys(values).length) return;
  _aptSetBusy(true);
  _aptPost("/apartment/drugs", {values});
}

function _aptPost(url, body, onDone) {
  fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)})
    .then(r => r.json())
    .catch(e => ({ok: false, message: String(e)}))
    .then(d => {
      _aptBanner(d);
      if (d.apartment) _renderApartment(d.apartment);
      if (onDone) onDone();
      _aptSetBusy(false);
    });
}

// ── City → Hospital ────────────────────────────────────────────────────────
let _hospBusy = false;
let _hospBionics = null;   // last check result {mode, options, cost}
let _hospSexCd = {at: null, secs: null, anchorMs: 0};

function _hospMsg(id, d) {
  const el = document.getElementById(id);
  if (!d) { el.hidden = true; return; }
  el.hidden = false;
  el.textContent = d.message || (d.ok ? "Done." : "Failed — see the log.");
  el.className = "profile-sale-msg hosp-msg " + (d.ok ? "ok" : "bad");
}

function _hospPost(url, body) {
  return fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})})
    .then(r => r.json())
    .catch(e => ({ok: false, message: String(e)}));
}

function _hospSetBusy(busy) {
  _hospBusy = busy;
  document.getElementById("hosp-check-btn").disabled = busy;
  const b = _hospBionics;
  document.getElementById("hosp-bionic-btn").disabled = busy || !b || b.mode === "none";
  _hospRenderSexCooldown();
}

function _hospRenderBionics() {
  const wrap = document.getElementById("hosp-bionic-wrap");
  const b = _hospBionics;
  if (!b) wrap.innerHTML = '<span class="stat-value">--</span>';
  else if (b.mode === "choice")
    wrap.innerHTML = '<select id="hosp_bionic_choice" class="dropdown">' +
      b.options.map(o => `<option value="${escHtml(o.value)}">${escHtml(o.label)}</option>`).join("") + "</select>";
  else if (b.mode === "single") wrap.innerHTML = `<span class="stat-value">${escHtml(b.options[0].label)}</span>`;
  else wrap.innerHTML = '<span class="stat-value" style="color:var(--muted)">No bionics available to fit</span>';
  document.getElementById("hosp-bionic-cost").textContent = (b && b.cost) || "--";
}

function hospCheck() {
  if (_hospBusy) return;
  _hospSetBusy(true);
  _hospMsg("hosp-bionic-msg", null);
  _hospPost("/hospital/check").then(d => {
    _hospBionics = d.ok ? {mode: d.mode, options: d.options || [], cost: d.cost || ""} : null;
    if (!d.ok) _hospMsg("hosp-bionic-msg", d);
    _hospRenderBionics();
    _hospSetBusy(false);
  });
}

function hospInstallBionic() {
  const b = _hospBionics;
  if (_hospBusy || !b || b.mode === "none") return;
  const sel = document.getElementById("hosp_bionic_choice");
  const value = sel ? sel.value : b.options[0].value;
  const label = (b.options.find(o => o.value === value) || {}).label || value;
  if (!confirm(`Apply for bionic ${label} fitting?\n\nThe ${b.cost || "fitting"} fee is paid immediately and you'll be put on the hospital waiting list.`)) return;
  _hospSetBusy(true);
  _hospPost("/hospital/bionics_install", {bionic: value}).then(d => {
    _hospMsg("hosp-bionic-msg", d);
    _hospSetBusy(false);
  });
}

function hospSexChange() {
  if (_hospBusy) return;
  if (!confirm("Apply for a sex change?\n\nThe fee is paid immediately. There's a 12-hour cooldown between sex changes.")) return;
  _hospSetBusy(true);
  _hospPost("/hospital/sex_change").then(d => {
    _hospMsg("hosp-sex-msg", d);
    _hospSetBusy(false);
  });
}

function _hospSyncSexCooldown(at, secs) {
  _hospSexCd = {at: at || null, secs: secs, anchorMs: Date.now()};
  _hospRenderSexCooldown();
}

function _hospRenderSexCooldown() {
  const el  = document.getElementById("hosp-sex-cooldown");
  const btn = document.getElementById("hosp-sex-btn");
  if (!el) return;
  const cd = _hospSexCd;
  let left = 0;
  if (cd.at && cd.secs != null) left = Math.max(0, cd.secs - Math.floor((Date.now() - cd.anchorMs) / 1000));
  if (cd.at && (left > 0 || cd.secs == null)) {
    let txt = cd.at;
    if (left > 0) {
      const h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60);
      txt += ` (in ${h ? h + "h " : ""}${m}m)`;
    }
    el.textContent = txt;
    el.style.color = "";
  } else {
    el.textContent = "Ready";
    el.style.color = "var(--success)";
  }
  btn.disabled = _hospBusy;
}

function hospClearMsgs() {
  _hospMsg("hosp-bionic-msg", null);
  _hospMsg("hosp-sex-msg", null);
}

setInterval(_hospRenderSexCooldown, 1000);

function openRepairOverlay(condition) {
  document.getElementById("repair-overlay-condition").textContent = condition || "Unknown";
  document.getElementById("repair-overlay").classList.add("active");
}
function closeRepairOverlay() {
  document.getElementById("repair-overlay").classList.remove("active");
}
function submitRepair() {
  closeRepairOverlay();
  const el = document.getElementById("profile-content");
  if (el) el.classList.add("profile-refreshing");
  _postSale("/repair_vehicle").then(() => { if (el) el.classList.remove("profile-refreshing"); });
}

// ---------------------------------------------------------------------------
// Earn catalog overlay — collapsible category groups
// ---------------------------------------------------------------------------

let _ecCollapsed = {};
let _ecEmptyCategories = new Set();
let _ecRenamingCat = null;

function openEarnCatalog() {
  const ov = document.getElementById("earn-catalog-overlay");
  if (!ov) return;
  ov.style.display = "flex";
  const groups = document.getElementById("earn-cat-groups");
  if (groups) groups.innerHTML = '<div class="earn-cat-loading">Loading…</div>';
  fetch("/earn_catalog")
    .then(r => r.json())
    .then(data => {
      _earnCatalog = data;
      _ecEmptyCategories = new Set();
      _ecRenamingCat = null;
      _renderEarnCatGroups();
    })
    .catch(() => {
      if (groups) groups.innerHTML = '<div class="earn-cat-loading">Failed to load earn catalog.</div>';
    });
}

function closeEarnCatalog() {
  const ov = document.getElementById("earn-catalog-overlay");
  if (ov) ov.style.display = "none";
}

function _earnCategoryList() {
  const seen = new Set(), cats = [];
  _earnCatalog.forEach(e => {
    if (e.label === "__placeholder__") return;
    const c = e.category || "Uncategorized";
    if (!seen.has(c)) { seen.add(c); cats.push(c); }
  });
  _ecEmptyCategories.forEach(c => { if (!seen.has(c)) { seen.add(c); cats.push(c); } });
  return cats;
}

function _renderEarnCatGroups() {
  const container = document.getElementById("earn-cat-groups");
  if (!container) return;
  container.innerHTML = "";

  const allCats = _earnCategoryList();
  const realEarns = _earnCatalog.filter(e => e.label !== "__placeholder__");
  const grouped = {};
  allCats.forEach(c => { grouped[c] = []; });
  realEarns.forEach(e => {
    const c = e.category || "Uncategorized";
    if (!grouped[c]) grouped[c] = [];
    grouped[c].push(e);
  });
  for (const c of allCats) {
    grouped[c].sort((a, b) => a.label.localeCompare(b.label));
  }

  const catOptions = allCats.map(c => escHtml(c));

  for (const cat of allCats) {
    const earns = grouped[cat];
    const isOpen = !_ecCollapsed[cat];
    const group = document.createElement("div");
    group.className = "earn-cat-group" + (isOpen ? " open" : "");
    group.dataset.cat = cat;

    const header = document.createElement("div");
    header.className = "earn-cat-header";

    if (_ecRenamingCat === cat) {
      header.innerHTML = `
        <span class="earn-cat-arrow">▶</span>
        <input class="earn-cat-rename-input" value="${escHtml(cat)}" data-orig="${escHtml(cat)}"
               onkeydown="if(event.key==='Enter')_ecFinishRename(this);if(event.key==='Escape')_ecCancelRename()">
        <button class="action-btn" onclick="_ecFinishRename(this.previousElementSibling)">OK</button>
        <button class="action-btn" onclick="_ecCancelRename()">Cancel</button>`;
      header.querySelector(".earn-cat-arrow").onclick = function(ev) {
        ev.stopPropagation(); _ecToggleGroup(cat);
      };
    } else {
      header.innerHTML = `
        <span class="earn-cat-arrow">▶</span>
        <span class="earn-cat-name">${escHtml(cat)}</span>
        <span class="earn-cat-count">(${earns.length})</span>
        <span class="earn-cat-actions">
          <button onclick="event.stopPropagation();_ecStartRename(${escJsStr(cat)})">Rename</button>
          <button class="ec-del" onclick="event.stopPropagation();_ecDeleteCategory(${escJsStr(cat)})">Delete</button>
        </span>`;
      header.onclick = function() { _ecToggleGroup(cat); };
    }

    const items = document.createElement("div");
    items.className = "earn-cat-items";
    if (!earns.length) {
      items.innerHTML = '<div style="color:var(--muted);font-size:0.82rem;padding:6px 8px;">No earns in this category</div>';
    } else {
      for (const e of earns) {
        const opts = catOptions.map(c =>
          `<option value="${c}"${c === escHtml(e.category || "Uncategorized") ? " selected" : ""}>${c}</option>`
        ).join("");
        const row = document.createElement("div");
        row.className = "earn-cat-row";
        row.innerHTML = `
          <span class="earn-cat-row-label">${escHtml(e.label)}</span>
          <select class="earn-cat-row-select" onchange="_ecSetCategory(${escJsStr(e.label)}, this.value)">${opts}</select>`;
        items.appendChild(row);
      }
    }

    group.appendChild(header);
    group.appendChild(items);
    container.appendChild(group);
  }
}

function _ecToggleGroup(cat) {
  _ecCollapsed[cat] = !_ecCollapsed[cat];
  const g = document.querySelector(`.earn-cat-group[data-cat="${CSS.escape(cat)}"]`);
  if (g) g.classList.toggle("open");
}

function _ecSetCategory(label, newCat) {
  const entry = _earnCatalog.find(e => e.label === label);
  if (entry) entry.category = newCat;
}

function _ecStartRename(cat) {
  _ecRenamingCat = cat;
  _renderEarnCatGroups();
  const input = document.querySelector(".earn-cat-rename-input");
  if (input) { input.focus(); input.select(); }
}

function _ecCancelRename() {
  _ecRenamingCat = null;
  _renderEarnCatGroups();
}

function _ecFinishRename(input) {
  const orig = input.dataset.orig;
  const next = input.value.trim();
  if (!next || next === orig) { _ecCancelRename(); return; }
  if (_earnCategoryList().includes(next)) { _ecCancelRename(); return; }
  _earnCatalog.forEach(e => { if (e.category === orig) e.category = next; });
  if (_ecEmptyCategories.has(orig)) {
    _ecEmptyCategories.delete(orig);
    _ecEmptyCategories.add(next);
  }
  if (_ecCollapsed[orig] !== undefined) {
    _ecCollapsed[next] = _ecCollapsed[orig];
    delete _ecCollapsed[orig];
  }
  _ecRenamingCat = null;
  _renderEarnCatGroups();
}

function _ecDeleteCategory(cat) {
  if (cat === "Uncategorized") return;
  const count = _earnCatalog.filter(e => e.label !== "__placeholder__" && e.category === cat).length;
  const msg = count
    ? `Delete "${cat}"? Its ${count} earn(s) will move to Uncategorized.`
    : `Delete empty category "${cat}"?`;
  if (!confirm(msg)) return;
  _earnCatalog.forEach(e => { if (e.category === cat) e.category = "Uncategorized"; });
  _ecEmptyCategories.delete(cat);
  _renderEarnCatGroups();
}

function addEarnCategory() {
  const input = document.getElementById("earn-cat-new-name");
  const name = input.value.trim();
  if (!name) return;
  if (_earnCategoryList().includes(name)) { input.value = ""; return; }
  _ecEmptyCategories.add(name);
  _ecCollapsed[name] = false;
  input.value = "";
  _renderEarnCatGroups();
}

async function saveEarnCatalog() {
  const updated = _earnCatalog.filter(e => e.label !== "__placeholder__");
  _ecEmptyCategories.forEach(cat => {
    if (!updated.some(e => e.category === cat)) {
      updated.push({ label: "__placeholder__", schedule_value: "", category: cat, available: false });
    }
  });
  try {
    await fetch("/earn_catalog", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(updated),
    });
    _earnCatalog = updated;
    closeEarnCatalog();
    _populateEarnCategories();
  } catch (e) {
    alert("Failed to save earn categories.");
  }
}

function refreshRespect() {
  const btn = document.getElementById("respect-refresh-btn");
  if (btn) { btn.disabled = true; btn.textContent = "Refreshing…"; }
  fetch("/respect/refresh", {method: "POST"})
    .then(r => r.json())
    .then(d => {
      if (btn) { btn.disabled = false; btn.textContent = "Refresh Now"; }
      if (d.error) { alert(d.error); return; }
    })
    .catch(() => { if (btn) { btn.disabled = false; btn.textContent = "Refresh Now"; } });
}

let _botRunning = false;
let _botPaused = false;
let _prevEarnsEnabled = null;

function cancelSnipe() {
  fetch("/cancel-snipe", {method: "POST"}).catch(() => {});
  const btn = document.getElementById("cancel-snipe-btn");
  if (btn) btn.style.display = "none";
}

function startSnipe() {
  fetch("/start-snipe", {method: "POST"}).catch(() => {});
}

function cancelAggTab() {
  fetch("/cancel-agg-tab", {method: "POST"}).catch(() => {});
  const btn = document.getElementById("cancel-agg-btn");
  if (btn) btn.style.display = "none";
}

function toggleBot() {
  if (_botRunning) {
    // Stop is queued on the bot thread — don't change UI now; let pollStatus
    // reflect the real state once the stop task actually runs.
    fetch("/stop", {method: "POST"}).catch(() => {});
  } else {
    _doSave().then(() =>
      fetch("/start", {method: "POST"})
        .then(r => r.json())
        .then(d => updateBotState(d.running, d.paused))
    );
  }
}

function togglePause() {
  const endpoint = _botPaused ? "/resume" : "/pause";
  fetch(endpoint, {method: "POST"})
    .then(r => r.json())
    .then(d => updateBotState(d.running, d.paused));
}

function openCloseBotModal() {
  document.getElementById("close-bot-overlay").style.display = "flex";
}
function closeCloseBotModal() {
  document.getElementById("close-bot-overlay").style.display = "none";
}
function closeBot() {
  closeCloseBotModal();
  fetch("/api/shutdown", {method: "POST"}).catch(() => {});
}

function updateBotState(running, paused) {
  _botRunning = running;
  _botPaused = paused;

  const toggleBtn = document.getElementById("toggle-btn");
  const pauseBtn = document.getElementById("pause-btn");
  const dot = document.getElementById("status-dot");
  const txt = document.getElementById("status-text");

  toggleBtn.textContent = running ? "Stop Bot" : "Start Bot";
  toggleBtn.className = running ? "running" : "";

  pauseBtn.disabled = !running;
  pauseBtn.textContent = paused ? "Resume" : "Pause";
  pauseBtn.className = paused ? "paused" : "";

  dot.className = "dot " + (running ? (paused ? "paused" : "running") : "stopped");
  txt.textContent = running ? (paused ? "Paused" : "Running") : "Stopped";
  _syncTransferEnabled();
}

let _gameClockSecs = null;
let _gameClockAnchorMs = 0;

function _renderGameClock() {
  const el = document.getElementById("game-time-value");
  if (!el) return;
  if (_gameClockSecs === null) { el.textContent = "--:--:--"; return; }
  const t = (_gameClockSecs + Math.floor((Date.now() - _gameClockAnchorMs) / 1000)) % 86400;
  const p = n => String(n).padStart(2, "0");
  el.textContent = `${p(Math.floor(t / 3600))}:${p(Math.floor((t % 3600) / 60))}:${p(t % 60)}`;
}

function syncGameClock(hms) {
  if (!hms) {
    _gameClockSecs = null;
  } else {
    const [h, m, s] = hms.split(":").map(Number);
    _gameClockSecs = h * 3600 + m * 60 + s;
    _gameClockAnchorMs = Date.now();
  }
  _renderGameClock();
}

setInterval(_renderGameClock, 1000);

const CONSUMABLE_LABELS = {
  marijuana: "Weed", cocaine: "Cocaine", ecstasy: "Ecstasy",
  acid: "Acid", speed: "Speed", heroin: "Heroin", pice: "P/Ice",
};

const REMOTE_STATUS_TEXT = {
  off: "Off",
  connecting: "Connecting…",
  unpaired: "Connected — not paired yet. Click Pair with hub",
  paired: "Paired",
  error: "Problem",
};

function _renderHubPlugins(hp) {
  const el = document.getElementById("remote-plugins-text");
  if (!el) return;
  const items = (hp && hp.plugins) || [];
  const removed = (hp && hp.removed) || [];
  if (!items.length && !removed.length) { el.style.display = "none"; return; }
  const label = { running: "running", restart: "restart to load", error: "problem" };
  const parts = items.map(p => `${p.name} v${p.version} (${p.state === "error" ? p.error : label[p.state] || p.state})`);
  if (removed.length) parts.push(`removed: ${removed.join(", ")} (restart to unload)`);
  el.textContent = "Hub plugins: " + parts.join(" · ") + (hp.restart_needed ? ". Restart the bot to apply changes." : "");
  el.style.display = "";
}

function _renderRemoteStatus(r) {
  const el = document.getElementById("remote-status-text");
  if (!el || !r) return;
  let text = REMOTE_STATUS_TEXT[r.status] || r.status;
  if (r.status === "paired") {
    text = "Paired with " + (r.owner || "a hub user");
    if (r.shared) text += ` and shared with ${r.shared} other${r.shared === 1 ? "" : "s"}`;
  }
  if (r.detail) text = r.status === "error" ? r.detail : text + " — " + r.detail;
  el.textContent = text;
  _renderHubPlugins(r.hub_plugins);

  const box = document.getElementById("remote-pair-box");
  if (!box) return;   // using the bot through the hub: no pairing controls
  const p = r.pairing || {};
  box.style.display = p.code ? "" : "none";
  if (p.code) {
    document.getElementById("remote-pair-code").textContent = p.code;
    const m = Math.ceil((p.expires_in || 0) / 60);
    document.getElementById("remote-pair-expiry").textContent = `Expires in ${m} min`;
  }
  const on = r.status !== "off";
  document.getElementById("remote-pair-btn").style.display = on && !p.code ? "" : "none";
  document.getElementById("remote-pair-btn").textContent = r.status === "paired" ? "Pair with a different hub user" : "Pair with hub";
  document.getElementById("remote-unpair-btn").style.display = r.status === "paired" ? "" : "none";
}

function remotePair() {
  fetch("/remote/pair", {method: "POST"}).then(r => r.json()).then(d => {
    if (d.error) { alert(d.error); return; }
    _renderRemoteStatus(Object.assign({}, window._lastStatus?.remote || {status: "unpaired"}, {pairing: d}));
  });
}

function remotePairCancel() {
  fetch("/remote/pair/cancel", {method: "POST"}).then(() => {
    const box = document.getElementById("remote-pair-box");
    if (box) box.style.display = "none";
  });
}

function remoteUnpair() {
  if (!confirm("Unpair this bot from Player Hub? Nobody will be able to open it from the hub until you pair it again.")) return;
  fetch("/remote/unpair", {method: "POST"});
}

function pollStatus() {
  fetch("/status")
    .then(r => r.json())
    .then(d => {
      window._lastStatus = d;
      updateBotState(d.running, d.paused);
      _renderRemoteStatus(d.remote);
      syncGameClock(d.server_time_now);
      _hospSyncSexCooldown(d.sex_change_available_at, d.sex_change_cooldown_secs);

      // Cross-tab settings sync: a higher revision than we've seen means a
      // different tab (or the bot) changed the config — re-sync this tab.
      if (d.settings_rev != null) {
        if (!_settingsRevInit) {
          _knownSettingsRev = d.settings_rev;
          _settingsRevInit = true;
        } else if (d.settings_rev > _knownSettingsRev) {
          _knownSettingsRev = d.settings_rev;
          _onForeignSettingsChange();
        }
      }

      const taskEl = document.getElementById("status-task");
      if (taskEl) taskEl.textContent = (d.running && !d.paused && d.current_task) ? d.current_task : "";

      const cancelBtn = document.getElementById("cancel-snipe-btn");
      if (cancelBtn) cancelBtn.style.display = (d.running && !d.paused && (d.snipe_active || d.current_task === "Snipe Top Job")) ? "inline-block" : "none";

      _filterAggSelects(d.aggs_home, d.aggs_away);

      const cancelAggBtn = document.getElementById("cancel-agg-btn");
      if (cancelAggBtn) {
        cancelAggBtn.style.display = (d.running && !d.paused && d.agg_tab_active) ? "inline-block" : "none";
        cancelAggBtn.title = d.agg_tab_crime ? `Stop the '${d.agg_tab_crime}' crime tab` : "Stop the crime tab";
      }

      // Only uncheck earns if the bot just disabled it (true→false transition)
      if (d.earns_enabled != null) {
        if (_prevEarnsEnabled === true && d.earns_enabled === false) {
          document.getElementById("earns_enabled").checked = false;
        }
        _prevEarnsEnabled = d.earns_enabled;
      }

      // Character stats
      // Status card title reads "Status · <name>" once the name is known.
      document.getElementById("stat-name").textContent = d.own_name || "";
      document.getElementById("stat-name-wrap").style.display = d.own_name ? "" : "none";
      _commsOwnName = d.own_name || "";
      _updateDocTitle();
      document.getElementById("stat-next-rank").textContent = d.next_rank || "--";
      // Until the character page has been read (no name yet), energy, health
      // and rank progress are just State defaults (0 / 100 / 0): show them as
      // unknown rather than in alarm colours.
      const _known = !!d.own_name;
      _applyProgress(document.getElementById("stat-progress-bg"), document.getElementById("stat-rank-progress"), _known ? d.rank_progress : null);
      document.getElementById("stat-city").textContent = d.city || "--";
      document.getElementById("stat-home-city").textContent = d.home_city || "--";

      // Jail: show jail_rank in rank pill, hide occupation pill
      const rankLabel = document.getElementById("stat-rank-label");
      const occupationItem = document.getElementById("stat-occupation-item");
      if (d.in_jail) {
        document.getElementById("stat-rank").textContent = d.jail_rank || "--";
        if (rankLabel) rankLabel.textContent = "Jail Rank";
        if (occupationItem) occupationItem.style.display = "none";
      } else {
        document.getElementById("stat-rank").textContent = d.rank || "--";
        document.getElementById("stat-occupation").textContent = d.occupation || "--";
        if (rankLabel) rankLabel.textContent = "Rank";
        if (occupationItem) occupationItem.style.display = "";
      }
      // Vitals — HP, Respect, Energy with progress fills
      const hp = _known ? d.health : null;
      document.getElementById("stat-health").textContent = hp != null ? hp + "%" : "--";
      _applyProgress(document.getElementById("stat-hp-bg"), document.getElementById("stat-hp-pct"), hp);

      _currentEnergy = d.energy;
      _energyThreshold = d.energy_threshold;
      const ePct = (_known && d.energy != null) ? Math.round(d.energy) : null;
      const eThr = d.energy_threshold != null ? ` [${Math.round(d.energy_threshold)}%]` : "";
      document.getElementById("stat-energy").textContent = ePct != null ? ePct + "%" + eThr : "--";
      _applyProgress(document.getElementById("stat-energy-bg"), document.getElementById("stat-energy-pct"), ePct);
      document.getElementById("stat-earns").textContent = d.earns_24h != null ? d.earns_24h : "--";
      const consLim = d.consumable_limit != null ? ` [${d.consumable_limit}]` : "";
      document.getElementById("stat-cons-24h").textContent = d.consumables_24h != null ? d.consumables_24h + consLim : "--";

      const fmt = n => "$" + (n ?? 0).toLocaleString();
      document.getElementById("stat-clean").textContent = d.clean_money != null ? fmt(d.clean_money) : "--";
      document.getElementById("stat-dirty").textContent = d.dirty_money != null ? fmt(d.dirty_money) : "--";
      document.getElementById("stat-bank").textContent = d.bank_balance ? fmt(d.bank_balance) : "--";

      // Move the jail General controls into the income "Jail" tab while in jail.

      // Jail badge and status card tint
      const jailBadge = document.getElementById("stat-jail-badge");
      const statusCard = document.getElementById("s-character");
      const clearQueueBtn = document.getElementById("jail-clear-queue-btn");
      if (d.in_jail) {
        if (jailBadge) jailBadge.style.display = "";
        if (statusCard) { statusCard.classList.add("in-jail"); statusCard.classList.remove("in-hospital"); }
        if (clearQueueBtn) clearQueueBtn.disabled = false;
      } else if (d.in_hospital) {
        if (jailBadge) jailBadge.style.display = "none";
        if (statusCard) { statusCard.classList.remove("in-jail"); statusCard.classList.add("in-hospital"); }
        if (clearQueueBtn) clearQueueBtn.disabled = true;
      } else {
        if (jailBadge) jailBadge.style.display = "none";
        if (statusCard) { statusCard.classList.remove("in-jail"); statusCard.classList.remove("in-hospital"); }
        if (clearQueueBtn) clearQueueBtn.disabled = true;
      }

      // Consumables — show jail consumables if in jail, normal consumables otherwise
      if (d.in_jail) {
        const jcons = d.jail_consumables || {};
        const JAIL_CONS_LABELS = { cigarettes: "Cigarettes", booze: "Booze", porn: "Porn", shanks: "Shanks" };
        document.getElementById("stat-consumables").innerHTML =
          Object.entries(JAIL_CONS_LABELS).filter(([k]) => (jcons[k] ?? 0) > 0).map(([k, label]) =>
            `<div class="consumable-item"><span class="consumable-name">${label}</span><span class="consumable-qty">${jcons[k]}</span></div>`
          ).join("") || '<span class="placeholder">No jail consumables</span>';
      } else {
        const cons = d.consumables || {};
        document.getElementById("stat-consumables").innerHTML =
          Object.entries(CONSUMABLE_LABELS).filter(([k]) => (cons[k] ?? 0) > 0).map(([k, label]) =>
            `<div class="consumable-item"><span class="consumable-name">${label}</span><span class="consumable-qty ${_botRunning ? 'consumable-link' : ''}" onclick="${_botRunning ? `consumeItem('${k}')` : ''}">${cons[k]}</span></div>`
          ).join("") || '<span class="placeholder">No consumables</span>';
      }

      // Event-boss collected items (display only; click does nothing).
      const evWrap = document.getElementById("stat-event-consumables-wrap");
      if (evWrap) {
        const evc = d.event_consumables || {};
        const evNames = Object.keys(evc).sort().filter(n => (evc[n].qty ?? 0) > 0);
        if (d.event_boss_enabled && evNames.length) {
          evWrap.style.display = "";
          document.getElementById("stat-event-consumables").innerHTML =
            evNames.map(n =>
              `<div class="consumable-item"><span class="consumable-name">${n}</span><span class="consumable-qty ${_botRunning ? 'consumable-link' : ''}" onclick="${_botRunning ? `consumeEventItem('${n}')` : ''}">${evc[n].qty}</span></div>`
            ).join("");
        } else {
          evWrap.style.display = "none";
        }
      }

      // Timers
      _lastEnergy = d.energy;
      if (d.respect_pct !== undefined) {
        _respectPct = d.respect_pct;
        const respectVal = document.getElementById("stat-respect");
        if (respectVal) {
          respectVal.textContent = _respectPct != null ? _respectPct : "--";
        }
        const rPct = typeof _respectPct === "string" ? parseInt(_respectPct) : _respectPct;
        _applyProgress(document.getElementById("stat-respect-bg"), document.getElementById("stat-respect-pct"), isNaN(rPct) ? null : rPct);
      }
      updateTimers(d.timers || {}, d.server_time, d.agg_pro_active, d.in_jail ? d.jail_release_secs : null, d.flight_departs_at || null, d.hospital_release_at || null, d.blind_eyes || []);
      if (document.getElementById("city-airport")?.classList.contains("active")) apRender(d.airport_task);
      // On login (transition to logged_in), refresh the auto-jail partner list
      // now that own occupation/home city are known.
      if (d.logged_in && !_botState.logged_in) loadAutoJailPartners();
      renderActionHold(d.action_hold_secs || 0, !!d.hold_action_timer);
      _botState = {
        logged_in: !!d.logged_in, in_jail: !!d.in_jail, in_hospital: !!d.in_hospital,
        action_ready: !!d.action_ready, hold_action_timer: !!d.hold_action_timer,
        city: d.city || "", home_city: d.home_city || "",
        occupation: d.occupation || "", rank: d.rank || "",
        cs_sentence: d.cs_sentence || 0, agg_fail_count: d.agg_fail_count || 0,
        online_players: new Set(d.online_players || []),
        local_players: new Set(d.local_players || []),
        jail_players: new Set(d.jail_players || []),
      };
      _updateStatPanel();
      _updateCharPills();
      _updatePlayerPills();
      updateActionWarnings();
      if (!_actMenuEl && document.getElementById("pl-tab-active")?.classList.contains("active")) {
        plRenderActive();
      }

      // Show check-for-updates row only when running inside a git repo
      const updateRow = document.getElementById("update-row");
      if (updateRow) updateRow.style.display = d.is_git_repo ? "" : "none";

      // Gym timer
      const gymTimerEl = document.getElementById("gym-timer");
      if (gymTimerEl) {
        if (d.last_gym_use && d.last_gym_use > 0) {
          const nextGym = d.last_gym_use + 12 * 3600;
          const secsLeft = Math.round(nextGym - Date.now() / 1000);
          if (secsLeft <= 0) {
            gymTimerEl.textContent = "Ready";
          } else {
            const h = Math.floor(secsLeft / 3600);
            const m = Math.floor((secsLeft % 3600) / 60);
            const s = secsLeft % 60;
            gymTimerEl.textContent = h + "h " + String(m).padStart(2,"0") + "m " + String(s).padStart(2,"0") + "s";
          }
        } else {
          gymTimerEl.textContent = "Ready";
        }
      }

      // Casino timer
      const casinoTimerEl = document.getElementById("casino-timer");
      if (casinoTimerEl) {
        const releaseAt = d.casino_release_at || 0;
        const secsLeft = Math.round(releaseAt - Date.now() / 1000);
        if (releaseAt <= 0 || secsLeft <= 0) {
          casinoTimerEl.textContent = "Ready";
        } else {
          const h = Math.floor(secsLeft / 3600);
          const m = Math.floor((secsLeft % 3600) / 60);
          const s = secsLeft % 60;
          casinoTimerEl.textContent = h + "h " + String(m).padStart(2,"0") + "m " + String(s).padStart(2,"0") + "s";
        }
      }

      // Banking mature date
      const matureEl = document.getElementById("banking-mature-date");
      if (matureEl) {
        const matureAt = d.banking_mature_at || 0;
        if (matureAt <= 0) {
          matureEl.textContent = "N/A";
        } else {
          const dt = new Date(matureAt * 1000);
          matureEl.textContent = dt.toLocaleString();
        }
      }

      // Bionics store visits + next check
      const bionicsViewsEl = document.getElementById("bionics-views");
      const bionicsNextEl  = document.getElementById("bionics-next-check");
      if (bionicsViewsEl) {
        bionicsViewsEl.textContent = d.bionics_views ? `${d.bionics_views.current} / ${d.bionics_views.max}` : "--";
      }
      if (bionicsNextEl) {
        if (d.bionics_next_check_at) {
          const secsLeft = Math.max(0, Math.round(d.bionics_next_check_at - Date.now() / 1000));
          if (secsLeft <= 0) {
            bionicsNextEl.textContent = "Ready";
          } else {
            const h = Math.floor(secsLeft / 3600), m = Math.floor((secsLeft % 3600) / 60), s = secsLeft % 60;
            bionicsNextEl.textContent = (h ? h + "h " : "") + String(m).padStart(2, "0") + "m " + String(s).padStart(2, "0") + "s";
          }
        } else {
          bionicsNextEl.textContent = "--";
        }
      }

      // Case work auto-detect
      updateCaseWorkSection(d.occupation || "");
      updateDrugsTab(d);

      // Journals live feed — refresh when journals_updated_at advances.
      // Always refresh the underlying data (cjRefreshData only re-renders when no
      // filter is active, and rendering into a hidden panel is harmless), so the
      // viewer is current whether or not its tab is showing.
      if ((d.journals_updated_at || 0) > _cjLastUpdated) {
        _cjLastUpdated = d.journals_updated_at;
        cjRefreshData();
      }

      if ((d.comms_updated_at || 0) > _commsLastUpdated) {
        _commsLastUpdated = d.comms_updated_at;
        commsRefreshData();
      }

      if ((d.earns_updated_at || 0) > _earnsLastUpdated) {
        _earnsLastUpdated = d.earns_updated_at;
        loadAvailableEarns();
      }

      const _crBtn = document.getElementById("comms-refresh-btn");
      if (_crBtn) _crBtn.disabled = !!d.has_new_comms;
      const _commsNotice = document.getElementById("comms-auto-off-notice");
      if (_commsNotice) _commsNotice.style.display = d.comms_enabled ? "none" : "block";

      // Launder cooldown
      const lcdBar = document.getElementById("launder-cooldown-bar");
      if (lcdBar) {
        const lcd = d.launder_cooldown || 0;
        if (lcd > 0) {
          lcdBar.style.display = "flex";
          const m = Math.ceil(lcd / 60);
          document.getElementById("launder-cooldown-text").textContent = `Cooldown: ${m} min remaining`;
        } else {
          lcdBar.style.display = "none";
        }
      }

      // Notifications
      _updateNotifIndicators(d.notifications_unread_count || 0);
      if (document.getElementById("s-notifications")?.classList.contains("main-active")) {
        notifTabLoad();
      }

      // Character history live reload — refresh when char_history_updated_at advances
      if ((d.char_history_updated_at || 0) > _chLastUpdated) {
        _chLastUpdated = d.char_history_updated_at;
        loadPlayers();
        if (document.getElementById("status-history")?.classList.contains("active")) {
          loadCharHistory();
        }
        loadEarnPlanner();
      }

      if (d.earn_mode) {
        const em = document.getElementById("earn_mode");
        if (em && em.value !== d.earn_mode && em !== document.activeElement) {
          em.value = d.earn_mode;
        }
      }

      // Action enabled/type/fallback sync — reflect fallback-driven changes
      if (typeof d.action_enabled === "boolean") {
        const ae = document.getElementById("action_enabled");
        if (ae && ae.checked !== d.action_enabled) {
          ae.checked = d.action_enabled;
          _updateIncomeTabColors();
        }
      }
      if (d.action_type) {
        const at = document.getElementById("action_type");
        if (at && at.value !== d.action_type && at !== document.activeElement) {
          at.value = d.action_type;
          populateActionSub(d.action_sub || "");
        }
      }
      if (typeof d.action_fallback === "string") {
        const af = document.getElementById("action_fallback");
        if (af && af.value !== d.action_fallback && af !== document.activeElement) {
          af.value = d.action_fallback;
        }
      }

      // Active earn sync — reflect planner-driven earn switches in the Earns tab
      if (d.earn_type) {
        const es = document.getElementById("earn_type");
        if (es && es.value !== d.earn_type && es !== document.activeElement) {
          es.dataset.current = d.earn_type;
          _populateEarnCategories(d.earn_type);
        }
      }

      // Bionics window sync — update UI fields when auto-detected window changes
      if (d.bionics_window_start) {
        const ws = document.getElementById("bionics_window_start");
        if (ws && ws !== document.activeElement) ws.value = d.bionics_window_start;
      }
      if (d.bionics_window_end) {
        const we = document.getElementById("bionics_window_end");
        if (we && we !== document.activeElement) we.value = d.bionics_window_end;
      }

      // Weapon store next check
      const wsNextEl = document.getElementById("weapon-store-next-check");
      if (wsNextEl) {
        if (d.weapon_store_next_check_at) {
          const secsLeft = Math.max(0, Math.round(d.weapon_store_next_check_at - Date.now() / 1000));
          if (secsLeft <= 0) {
            wsNextEl.textContent = "Ready";
          } else {
            const h = Math.floor(secsLeft / 3600), m = Math.floor((secsLeft % 3600) / 60), s = secsLeft % 60;
            wsNextEl.textContent = (h ? h + "h " : "") + String(m).padStart(2, "0") + "m " + String(s).padStart(2, "0") + "s";
          }
        } else {
          wsNextEl.textContent = "--";
        }
      }

      // Weapon store window sync
      if (d.weapon_store_window_start) {
        const ws = document.getElementById("weapon_store_window_start");
        if (ws && ws !== document.activeElement) ws.value = d.weapon_store_window_start;
      }
      if (d.weapon_store_window_end) {
        const we = document.getElementById("weapon_store_window_end");
        if (we && we !== document.activeElement) we.value = d.weapon_store_window_end;
      }

      // Drug store next check
      const dsNextEl = document.getElementById("drug-store-next-check");
      if (dsNextEl) {
        if (d.drug_store_next_check_at) {
          const secsLeft = Math.max(0, Math.round(d.drug_store_next_check_at - Date.now() / 1000));
          if (secsLeft <= 0) {
            dsNextEl.textContent = "Ready";
          } else {
            const h = Math.floor(secsLeft / 3600), m = Math.floor((secsLeft % 3600) / 60), s = secsLeft % 60;
            dsNextEl.textContent = (h ? h + "h " : "") + String(m).padStart(2, "0") + "m " + String(s).padStart(2, "0") + "s";
          }
        } else {
          dsNextEl.textContent = "--";
        }
      }

      const dsRestockEl = document.getElementById("drug-store-last-restock");
      if (dsRestockEl && d.drug_store_last_restock_at) {
        dsRestockEl.textContent = d.drug_store_last_restock_at;
      }

      // Log — only update live view; switch back to live if first log file matches
      const logSel = document.getElementById("log-file-select");
      if (logSel && logSel.options.length && logSel.options[0].value === _logCurrentFile) {
        _logLiveMode = true;
      }
      // Activity Log database / Bot History tables refresh in place when
      // the action log changes (actions.js decides when it's safe to).
      if (window.ahOnActionsRev) window.ahOnActionsRev(d.actions_rev);
      const drugLogBox = document.getElementById("drug-log-box");
      if (drugLogBox && d.drug_log) {
        drugLogBox.innerHTML = [...d.drug_log].reverse()
          .map(l => `<div class="log-line">${escHtml(l)}</div>`)
          .join("");
      }
      if (_logLiveMode) {
        const box = document.getElementById("log-box");
        box.innerHTML = [...d.log].reverse()
          .map(l => `<div class="log-line">${escHtml(l)}</div>`)
          .join("");
      }

      // Scheduler visualization
      const schedBody = document.getElementById("scheduler-body");
      if (d.available_skills) {
        const SKILL_NAMES = {
          skill_combatmedic: "Combat Medic",
          skill_destroybionics: "Biometric Virus",
          skill_jetsetter: "Travel Expert",
          skill_allseeingeye: "All Seeing Eye",
          skill_newseditor: "News Editor",
        };
        const listEl = document.getElementById("skills-list-items");
        const listWrap = document.getElementById("skills-list");
        const skillMsg = document.getElementById("skills-none-msg");
        if (d.available_skills.length > 0) {
          if (listWrap) listWrap.style.display = "";
          if (skillMsg) skillMsg.style.display = "none";
          if (listEl) {
            listEl.innerHTML = "";
            d.available_skills.forEach(sid => {
              const name = SKILL_NAMES[sid] || sid;
              const btn = document.createElement("button");
              btn.type = "button";
              btn.className = "action-btn";
              btn.style.cssText = "width:auto;white-space:nowrap;text-align:left;padding:8px 12px";
              btn.textContent = name;
              btn.onclick = () => openSkillOverlay(sid, name);
              listEl.appendChild(btn);
            });
          }
        } else {
          if (listWrap) listWrap.style.display = "none";
          if (skillMsg) skillMsg.style.display = "";
        }
        const hasTravel = d.available_skills.includes("skill_jetsetter");
        const hasEye = d.available_skills.includes("skill_allseeingeye");
        const travelSec = document.getElementById("auto-travel-expert-section");
        const eyeSec = document.getElementById("auto-respect-check-section");
        const autoGroup = document.getElementById("auto-settings-group");
        const autoDivider = document.getElementById("auto-skills-divider");
        if (travelSec) travelSec.style.display = hasTravel ? "" : "none";
        if (eyeSec) eyeSec.style.display = hasEye ? "" : "none";
        if (hasEye) loadRespectTargets();
        if (autoDivider) autoDivider.style.display = (hasTravel && hasEye) ? "" : "none";
        if (autoGroup) autoGroup.style.display = (hasTravel || hasEye) ? "" : "none";
      }

      if (schedBody) {
        fetch("/api/scheduler").then(r => r.json()).then(s => {
          schedBody.innerHTML = (s.tasks || []).map(t => {
            const dot = t.ready
              ? '<span style="color:var(--accent)">● Ready</span>'
              : '<span style="color:var(--muted-text)">○ Blocked</span>';
            const reasons = (t.reasons || []).map(r => escHtml(r)).join(", ");
            return `<tr><td>${escHtml(t.label)}</td><td>${t.priority}</td><td>${dot}</td><td style="color:var(--muted-text);font-size:0.85em">${reasons}</td></tr>`;
          }).join("");
        }).catch(() => {});
      }
    })
    .catch(() => {})
    .finally(() => { setTimeout(pollStatus, 3000); });
}

loadPlayers();

const TIMER_LABELS = {
  action:   "Action",
  aggpro:   "AggPro",
  crime:    "Crime",
  earn:     "Earn",
  business: "Business",
  training: "Training",
  jail:     "Jail",
  case:     "Case",
  whack:    "Whack",
  travel:   "Travel",
  skill:    "Skill",
  launder:  "Launder",
  traffick: "Trafficking",
  event:    "Event",
};


// Each entry: { label, endMs (absolute wall-clock ms) }
let _activeTimers = {};
let _timerInterval = null;
let _lastServerTime = null;  // only recalculate anchors when server_time changes

function _parseServerTime(str) {
  if (!str) return null;
  return new Date(str);
}

function _fmtCountdown(secs) {
  if (secs <= 0) return "Ready";
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  const s = secs % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2,"0")}m ${String(s).padStart(2,"0")}s`;
  if (m > 0) return `${m}m ${String(s).padStart(2,"0")}s`;
  return `${s}s`;
}

// _aggProActive tracks latest agg_pro_active from status for always-visible tile
let _aggProActive = false;
let _currentEnergy = null;
let _energyThreshold = null;
let _jailReleaseEndMs = null;
let _flightDepartsAtMs = null;
let _hospitalReleaseAtMs = null;
// Blind eye cities: [{city, endMs}] (endMs null when server time is unknown)
let _blindEyes = [];

// Bot state flags for status chips and state panel
let _botState = {
  logged_in: false, in_jail: false, in_hospital: false,
  action_ready: false, hold_action_timer: false,
  city: "", home_city: "", cs_sentence: 0, agg_fail_count: 0,
  online_players: new Set(), local_players: new Set(), jail_players: new Set(),
};

function updateTimers(timers, serverTimeStr, aggProActive, jailReleaseSecs, flightDepartsAt, hospitalReleaseAt, blindEyes) {
  _aggProActive = aggProActive;

  // Blind eye cities — re-anchor on every poll from the remaining seconds
  const pollNow = Date.now();
  _blindEyes = (blindEyes || []).map(b => ({
    city: b.city,
    endMs: b.secs == null ? null : pollNow + b.secs * 1000,
  }));

  // Jail release timer — re-anchor on every poll since it's a raw seconds value
  if (jailReleaseSecs != null && jailReleaseSecs > 0) {
    _jailReleaseEndMs = Date.now() + jailReleaseSecs * 1000;
  } else if (jailReleaseSecs == null) {
    _jailReleaseEndMs = null;
  }

  // Flight timer — flightDepartsAt is a Unix timestamp from the server
  if (flightDepartsAt != null) {
    const msLeft = flightDepartsAt * 1000 - Date.now();
    if (msLeft > 0) {
      _flightDepartsAtMs = flightDepartsAt * 1000;
    } else {
      _flightDepartsAtMs = null;
    }
  } else {
    _flightDepartsAtMs = null;
  }

  // Hospital release timer — hospitalReleaseAt is a Unix timestamp from the server
  if (hospitalReleaseAt != null) {
    const msLeft = hospitalReleaseAt * 1000 - Date.now();
    if (msLeft > 0) {
      _hospitalReleaseAtMs = hospitalReleaseAt * 1000;
    } else {
      _hospitalReleaseAtMs = null;
    }
  } else {
    _hospitalReleaseAtMs = null;
  }

  // Only re-anchor countdowns when server_time changes (fresh state refresh).
  // Between polls the wall-clock countdowns keep ticking uninterrupted.
  if (serverTimeStr !== _lastServerTime) {
    _lastServerTime = serverTimeStr;
    const serverTime = _parseServerTime(serverTimeStr);
    if (serverTime) {
      const now = Date.now();
      const newActive = {};
      for (const [key, t] of Object.entries(timers)) {
        if (key === "aggpro") continue; // handled separately as always-visible
        if (t.ready || !t.end) continue;
        const endTime = _parseServerTime(t.end);
        if (!endTime) continue;
        const remainingSecs = Math.floor((endTime - serverTime) / 1000);
        if (remainingSecs <= 0) continue;
        newActive[key] = { label: TIMER_LABELS[key] || key, endMs: now + remainingSecs * 1000 };
      }
      // AggPro countdown
      const ap = timers["aggpro"];
      if (ap && !ap.ready && ap.end) {
        const endTime = _parseServerTime(ap.end);
        if (endTime) {
          const remainingSecs = Math.floor((endTime - serverTime) / 1000);
          if (remainingSecs > 0) {
            newActive["aggpro"] = { label: "AggPro", endMs: now + remainingSecs * 1000 };
          }
        }
      }
      _activeTimers = newActive;
    }
  }

  _renderTimers();
  if ((Object.keys(_activeTimers).length > 0 || _jailReleaseEndMs != null || _flightDepartsAtMs != null || _hospitalReleaseAtMs != null || _blindEyes.length > 0) && !_timerInterval) {
    _timerInterval = setInterval(_tickTimers, 1000);
  }
}

function _tickTimers() {
  const now = Date.now();
  for (const key of Object.keys(_activeTimers)) {
    if (key === "aggpro") continue; // never auto-remove aggpro tile
    if (Math.floor((_activeTimers[key].endMs - now) / 1000) <= 0) {
      delete _activeTimers[key];
    }
  }
  // If aggpro countdown expired, keep tile but it will show as inactive
  if (_activeTimers["aggpro"] && Math.floor((_activeTimers["aggpro"].endMs - now) / 1000) <= 0) {
    delete _activeTimers["aggpro"];
  }
  // Clear flight timer once it passes
  if (_flightDepartsAtMs != null && Date.now() >= _flightDepartsAtMs) {
    _flightDepartsAtMs = null;
  }
  // Clear hospital timer once it passes
  if (_hospitalReleaseAtMs != null && Date.now() >= _hospitalReleaseAtMs) {
    _hospitalReleaseAtMs = null;
  }
  _renderTimers();
  _updateCharPills();
  // Keep interval running as long as there are countdown timers, AggPro, jail release, flight, or hospital
  const countdownKeys = Object.keys(_activeTimers).filter(k => k !== "aggpro");
  _blindEyes = _blindEyes.filter(b => b.endMs == null || b.endMs > Date.now());
  if (countdownKeys.length === 0 && !_aggProActive && _jailReleaseEndMs == null && _flightDepartsAtMs == null && _hospitalReleaseAtMs == null && _blindEyes.length === 0) {
    clearInterval(_timerInterval);
    _timerInterval = null;
  }
}

function _renderTimers() {
  const grid = document.getElementById("stat-timers-grid");
  const now = Date.now();
  const tiles = [];

  // Jail release countdown — shown first while in jail
  if (_jailReleaseEndMs != null) {
    const secs = Math.max(0, Math.floor((_jailReleaseEndMs - now) / 1000));
    tiles.push(`<div class="stat-item stat-item-timer"><span class="stat-label">Release</span><span class="stat-value stat-timer-value">${_fmtCountdown(secs)}</span></div>`);
  }

  // Flight departure countdown
  if (_flightDepartsAtMs != null) {
    const secs = Math.max(0, Math.floor((_flightDepartsAtMs - now) / 1000));
    tiles.push(`<div class="stat-item stat-item-timer"><span class="stat-label">Flight</span><span class="stat-value stat-timer-value">${_fmtCountdown(secs)}</span></div>`);
  }

  // Hospital release countdown
  if (_hospitalReleaseAtMs != null) {
    const secs = Math.max(0, Math.floor((_hospitalReleaseAtMs - now) / 1000));
    tiles.push(`<div class="stat-item stat-item-timer"><span class="stat-label">Hospital</span><span class="stat-value stat-timer-value">${_fmtCountdown(secs)}</span></div>`);
  }

  // AggPro always shown
  if (_activeTimers["aggpro"]) {
    const secs = Math.max(0, Math.floor((_activeTimers["aggpro"].endMs - now) / 1000));
    tiles.push(`<div class="stat-item stat-item-timer"><span class="stat-label">AggPro</span><span class="stat-value stat-timer-value">${_fmtCountdown(secs)}</span></div>`);
  } else {
    const val = _aggProActive ? "Active" : "None";
    const cls = _aggProActive ? "stat-timer-value" : "";
    tiles.push(`<div class="stat-item"><span class="stat-label">AggPro</span><span class="stat-value ${cls}">${val}</span></div>`);
  }

  // Blind eye cities (12h no-heat entry), soonest to expire first
  const liveEyes = _blindEyes.filter(b => b.endMs == null || b.endMs > now);
  if (liveEyes.length) {
    const parts = liveEyes.map(b => {
      if (b.endMs == null) return escHtml(b.city);
      const secs = Math.floor((b.endMs - now) / 1000);
      const h = Math.floor(secs / 3600), m = Math.floor((secs % 3600) / 60);
      const left = h > 0 ? `${h}h ${String(m).padStart(2,"0")}m` : `${m}m ${String(secs % 60).padStart(2,"0")}s`;
      return `${escHtml(b.city)} <span class="stat-timer-value">${left}</span>`;
    });
    tiles.push(`<div class="stat-item stat-item-timer" title="Cities where you can enter without heat"><span class="stat-label">Blind eye</span><span class="stat-value">${parts.join("<br>")}</span></div>`);
  }

  // Other active countdown timers
  for (const [key, t] of Object.entries(_activeTimers)) {
    if (key === "aggpro") continue;
    const secs = Math.max(0, Math.floor((t.endMs - now) / 1000));
    tiles.push(`<div class="stat-item stat-item-timer"><span class="stat-label">${escHtml(t.label)}</span><span class="stat-value stat-timer-value">${_fmtCountdown(secs)}</span></div>`);
  }

  // State chips
  const chip = (label, active, warn) => {
    const col = warn ? "var(--danger,#e05252)" : active ? "var(--accent)" : "var(--muted-text)";
    return `<div class="stat-item"><span class="stat-label" style="color:${col}">● ${label}</span></div>`;
  };
  const b = _botState;
  if (b.city && b.home_city && b.city !== b.home_city)
                           tiles.push(chip("Away",          false, false));
  if (b.hold_action_timer) tiles.push(chip("Hold Action",   false, true));
  if (b.cs_sentence > 0)   tiles.push(chip(`CS ×${b.cs_sentence}`, false, true));
  if (b.agg_fail_count > 0) tiles.push(chip(`Agg Fails ${b.agg_fail_count}/3`, b.agg_fail_count < 3, b.agg_fail_count >= 3));

  grid.innerHTML = tiles.join("");
}

function _updateStatPanel() {
  const panel = document.getElementById("state-panel-body");
  if (!panel) return;
  const b = _botState;
  const row = (label, value, warn) => {
    const col = warn ? "var(--danger,#e05252)" : "var(--muted-text)";
    return `<tr>
      <td class="stat-label" style="padding:4px 8px">${escHtml(label)}</td>
      <td class="stat-value" style="color:${col};text-align:right;padding:4px 8px">${escHtml(String(value))}</td>
    </tr>`;
  };
  const outsideHome = !!(b.city && b.home_city && b.city !== b.home_city);
  panel.innerHTML = [
    row("In Jail",            b.in_jail ? "Yes" : "No",           b.in_jail),
    row("In Hospital",        b.in_hospital ? "Yes" : "No",       b.in_hospital),
    row("Outside Home City",  outsideHome ? "Yes" : "No",         outsideHome),
    row("Hold Action Timer",  b.hold_action_timer ? "Yes" : "No", b.hold_action_timer),
    row("CS Sentence",        b.cs_sentence,                       b.cs_sentence > 0),
    row("Agg Fail Count",     `${b.agg_fail_count} / 3`,          b.agg_fail_count >= 3),
  ].join("");
}

function clearEarnQueue() {
  const btn = document.getElementById("clear-earn-btn");
  btn.disabled = true;
  fetch("/clear_earn_queue", { method: "POST" })
    .then(r => r.json())
    .finally(() => { btn.disabled = false; });
}

// "Require PIN" is only allowed once a non-blank PIN is entered — clearing the
// PIN also turns the requirement off so nobody gets locked out.
function syncPinRequired() {
  const hasPin = document.getElementById("ui_pin").value.trim() !== "";
  const req = document.getElementById("pin_required");
  req.disabled = !hasPin;
  if (!hasPin) req.checked = false;
  document.getElementById("pin_required_hint").style.display = hasPin ? "none" : "";
}

function toggleFieldVisibility(id, btn) {
  const el = document.getElementById(id);
  const slash = btn.querySelector(".eye-slash");
  if (el.type === "password") {
    el.type = "text";
    if (slash) slash.style.display = "none";
  } else {
    el.type = "password";
    if (slash) slash.style.display = "";
  }
}

function checkForUpdates() {
  const btn = document.getElementById("check-update-btn");
  btn.disabled = true;
  btn.textContent = "Checking…";
  fetch("/check_update")
    .then(r => r.json())
    .then(d => {
      if (d.error) { alert("Update check failed: " + d.error); return; }
      if (d.up_to_date) { alert("You are up to date."); return; }
      const modal = document.getElementById("update-modal");
      document.getElementById("update-modal-title").textContent =
        `Update Available (${d.commits_behind} commit${d.commits_behind !== 1 ? "s" : ""} behind)`;
      document.getElementById("update-modal-body").textContent = d.log || "";
      document.getElementById("update-modal-note").textContent = _botRunning
        ? "Installing stops the bot, updates, restarts and starts the bot again."
        : "Installing updates and restarts. The bot stays stopped.";
      modal.style.display = "flex";
    })
    .catch(() => alert("Could not reach server."))
    .finally(() => { btn.disabled = false; btn.textContent = "Check for Updates"; });
}

function applyUpdate() {
  const applyBtn = document.getElementById("apply-update-btn");
  applyBtn.disabled = true;
  // The server stops a running bot, updates, then restarts (starting the bot
  // again only if it was running).
  applyBtn.textContent = _botRunning ? "Stopping bot and installing…" : "Installing…";
  let restarting = false;
  fetch("/apply_update", {method: "POST"})
    .then(r => r.json())
    .then(d => {
      if (d.error) {
        document.getElementById("update-modal").style.display = "none";
        alert("Update failed: " + d.error + (d.restarted_bot ? "\n\nThe bot was started again." : ""));
        return;
      }
      restarting = true;
      applyBtn.textContent = d.was_running ? "Restarting (bot starts again)…" : "Restarting…";
      const rb = document.getElementById("restart-btn");
      if (rb) { rb.disabled = true; rb.textContent = "Restarting…"; }
      // Give the old server a moment to go down so the first poll doesn't
      // catch it still answering.
      setTimeout(_pollUntilBack, 1500);
    })
    .catch(() => alert("Could not reach server."))
    .finally(() => {
      if (!restarting) { applyBtn.disabled = false; applyBtn.textContent = "Install Update"; }
    });
}

function restartBot() {
  const btn = document.getElementById("restart-btn");
  if (btn) { btn.disabled = true; btn.textContent = "Restarting…"; }
  fetch("/restart", {method: "POST"})
    .then(() => _pollUntilBack())
    .catch(() => _pollUntilBack());
}

function _pollUntilBack() {
  const MAX = 120;  // restart waits up to 60s for the bot to stop first
  let attempts = 0;
  const interval = setInterval(() => {
    attempts++;
    fetch("/status")
      .then(r => { if (r.ok) { clearInterval(interval); location.reload(); } })
      .catch(() => {});
    if (attempts >= MAX) {
      clearInterval(interval);
      const btn = document.getElementById("restart-btn");
      if (btn) { btn.disabled = false; btn.textContent = "Restart"; }
      alert("Server did not come back after 2 minutes.");
    }
  }, 1000);
}

function consumeItem(type) {
  fetch("/consume", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({type}),
  });
}

function consumeEventItem(name) {
  fetch("/consume-event", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({name}),
  });
}

function clearLaunderCooldown() {
  fetch("/clear-launder-cooldown", {method: "POST"});
}

function escHtml(s) {
  return String(s ?? "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/'/g,"&#39;").replace(/"/g,"&quot;");
}

// Use escJsStr (not escHtml) when embedding a value as a string argument inside an
// inline onclick/onchange attribute.  JSON.stringify produces a valid JS double-quoted
// string literal; replacing the outer " with &quot; keeps it safe in the HTML context.
// The browser decodes &quot; → " before the JS engine parses it, so the result is a
// properly-escaped JS string regardless of apostrophes or other special characters.
function escJsStr(s) {
  return JSON.stringify(s == null ? "" : String(s)).replace(/&/g,"&amp;").replace(/"/g,"&quot;");
}

function loadLogFiles() {
  fetch("/logs/list")
    .then(r => r.json())
    .then(d => {
      const sel = document.getElementById("log-file-select");
      const files = d.files || [];
      sel.innerHTML = files.length
        ? files.map(f => `<option value="${escHtml(f)}">${escHtml(f)}</option>`).join("")
        : `<option value="">No logs</option>`;
      _logCurrentFile = files.length ? files[0] : "";
    })
    .catch(() => {});
}

let _logLiveMode = true;
let _logCurrentFile = "";

function onLogFileChange() {
  const sel = document.getElementById("log-file-select");
  _logCurrentFile = sel.value;
  if (!_logCurrentFile) return;
  // If the user picks the first (latest) file, restore live mode
  const isLatest = sel.selectedIndex === 0;
  _logLiveMode = isLatest;
  if (!isLatest) _loadLogFile(_logCurrentFile);
}

function openFullLog() {
  if (_logCurrentFile) {
    window.open("/logs/" + encodeURIComponent(_logCurrentFile), "_blank");
  } else {
    window.open("/logs", "_blank");
  }
}

function _loadLogFile(filename) {
  fetch("/logs/lines/" + encodeURIComponent(filename))
    .then(r => r.json())
    .then(d => {
      const box = document.getElementById("log-box");
      box.innerHTML = [...(d.lines || [])].reverse()
        .map(l => `<div class="log-line">${escHtml(l)}</div>`)
        .join("");
    })
    .catch(() => {});
}

loadLogFiles();

// ---------------------------------------------------------------------------
// Case Work
// ---------------------------------------------------------------------------

const CW_HOSPITAL_OCCUPATIONS = new Set(["Nurse", "Doctor", "Surgeon", "Hospital Director"]);
const CW_FIRE_OCCUPATIONS = new Set(["Volunteer Fire Fighter", "Fire Fighter", "Fire Chief"]);
const CW_ENGINEERING_OCCUPATIONS = new Set(["Mechanic", "Technician", "Engineer", "Chief Engineer"]);
const CW_BANKING_OCCUPATIONS = new Set(["Bank Teller", "Loan Officer", "Bank Manager"]);
const CW_LAW_OCCUPATIONS = new Set(["Lawyer"]);

function updateCaseWorkSection(occupation) {
  const isHospital = CW_HOSPITAL_OCCUPATIONS.has(occupation);
  const isFire = CW_FIRE_OCCUPATIONS.has(occupation);
  const isEngineering = CW_ENGINEERING_OCCUPATIONS.has(occupation);
  const isBanking = CW_BANKING_OCCUPATIONS.has(occupation);
  const isLaw = CW_LAW_OCCUPATIONS.has(occupation);
  const hasWork = isHospital || isFire || isEngineering || isBanking || isLaw;

  document.getElementById("cw-none").style.display = hasWork ? "none" : "";
  document.getElementById("cw-hospital").style.display = isHospital ? "" : "none";
  document.getElementById("cw-fire").style.display = isFire ? "" : "none";
  document.getElementById("cw-engineering").style.display = isEngineering ? "" : "none";
  document.getElementById("cw-banking").style.display = isBanking ? "" : "none";
  document.getElementById("cw-law").style.display = isLaw ? "" : "none";
  document.getElementById("cw-law-summary").style.display = isLaw && _lawSub === "settings" ? "" : "none";
  if (isLaw) renderLawyerCaseSummary();
  var lcRow = document.querySelector('#smart-travel-priority-body tr[data-item="lawyer_cases"]');
  if (lcRow) lcRow.style.display = isLaw ? "" : "none";
  if (isHospital)    renderCwHospitalHistory();
  if (isEngineering) renderCwEngineeringHistory();
}

function renderLawyerCaseSummary() {
  const container = document.getElementById("lawyer-case-summary");
  if (!container) return;
  const details = window._lastStatus && window._lastStatus.lawyer_case_details;
  if (!details || details.length === 0) {
    container.textContent = "No case data yet.";
    return;
  }
  const cities = new Set();
  const charMap = {};
  details.forEach(c => {
    cities.add(c.location);
    if (!charMap[c.suspect]) charMap[c.suspect] = {};
    charMap[c.suspect][c.location] = (charMap[c.suspect][c.location] || 0) + 1;
  });
  const cityList = Array.from(cities).sort();
  let html = '<table style="width:100%;border-collapse:collapse;font-size:0.82rem;margin-top:4px">';
  html += '<tr><th style="text-align:left;padding:2px 6px;border-bottom:1px solid var(--border)">Character</th>';
  cityList.forEach(city => {
    html += '<th style="text-align:center;padding:2px 6px;border-bottom:1px solid var(--border)">' + city + '</th>';
  });
  html += '</tr>';
  Object.keys(charMap).sort().forEach(suspect => {
    html += '<tr><td style="padding:2px 6px">' + suspect + '</td>';
    cityList.forEach(city => {
      const count = charMap[suspect][city] || 0;
      html += '<td style="text-align:center;padding:2px 6px">' + (count || '-') + '</td>';
    });
    html += '</tr>';
  });
  html += '</table>';
  container.innerHTML = html;
}

function bulkAddLaunderContacts() {
  const btn = document.getElementById("bulk-launder-btn");
  const status = document.getElementById("bulk-launder-status");
  if (btn) btn.disabled = true;
  if (status) status.textContent = "Starting…";
  fetch("/banklaunder/bulk_add", {method: "POST"})
    .then(r => r.json())
    .then(d => {
      if (status) status.textContent = d.ok ? "Started — see activity log." : (d.error || "Failed.");
    })
    .catch(() => { if (status) status.textContent = "Request failed."; })
    .finally(() => { setTimeout(() => { if (btn) btn.disabled = false; }, 2000); });
}

function addLaunderContact() {
  const input = document.getElementById("add-launder-name");
  const btn = document.getElementById("add-launder-btn");
  const status = document.getElementById("add-launder-status");
  const name = (input && input.value || "").trim();
  if (!name) { if (input) input.focus(); return; }
  if (btn) btn.disabled = true;
  if (status) status.textContent = "Starting…";
  fetch("/banklaunder/add_one", {method: "POST", headers: {"Content-Type": "application/json"},
                                 body: JSON.stringify({username: name})})
    .then(r => r.json())
    .then(d => {
      if (status) status.textContent = d.ok ? "Queued — see activity log." : (d.error || "Failed.");
      if (d.ok && input) input.value = "";
    })
    .catch(() => { if (status) status.textContent = "Request failed."; })
    .finally(() => { setTimeout(() => { if (btn) btn.disabled = false; }, 2000); });
}

// ── Laundering preferred contacts ─────────────────────────────────────────────

const _LAUNDER_OCCUPATIONS = ["Bank Teller", "Loan Officer", "Bank Manager"];

function populateLaunderContactSelect() {
  const sel = document.getElementById("launder_contact_select");
  if (!sel || !_plData) return;
  const existing = _getLaunderContacts();
  const existingLower = new Set(existing.map(n => n.toLowerCase()));
  const candidates = _plData
    .filter(p => _LAUNDER_OCCUPATIONS.includes(p.occupation) && p.active && !existingLower.has(p.username.toLowerCase()))
    .sort((a, b) => a.username.localeCompare(b.username));
  sel.innerHTML = '<option value="">-- select --</option>';
  candidates.forEach(p => {
    const opt = document.createElement("option");
    opt.value = p.username;
    opt.textContent = p.username;
    sel.appendChild(opt);
  });
}

function addLaunderContact() {
  const sel = document.getElementById("launder_contact_select");
  if (!sel || !sel.value) return;
  const name = sel.value;
  _appendLaunderContactItem(name);
  populateLaunderContactSelect();
  autoSave();
}

function fastAddLaunderContacts() {
  const sel = document.getElementById("launder_contact_select");
  if (!sel) return;
  const friendlyGroups = new Set(_plGroups.filter(g => g.type === "friendly").map(g => g.name));
  const opts = Array.from(sel.options).filter(o => {
    if (!o.value) return false;
    const p = _plData.find(pl => pl.username === o.value);
    return p && p.group && friendlyGroups.has(p.group);
  }).map(o => o.value);
  opts.forEach(name => _appendLaunderContactItem(name));
  populateLaunderContactSelect();
  autoSave();
}

function removeLaunderContact(btn) {
  const item = btn.closest(".launder-contact-item");
  if (item) item.remove();
  populateLaunderContactSelect();
  autoSave();
}

function _appendLaunderContactItem(name) {
  const list = document.getElementById("launder_contacts_list");
  if (!list) return;
  const existing = _getLaunderContacts();
  if (existing.some(n => n.toLowerCase() === name.toLowerCase())) return;
  const tr = document.createElement("tr");
  tr.className = "launder-contact-item";
  tr.dataset.name = name;
  tr.innerHTML = `<td style="padding:3px 12px 3px 0">${name}</td><td style="padding:3px 0"><button type="button" class="btn-danger-sm" onclick="removeLaunderContact(this)" style="font-size:0.75rem;padding:1px 6px">✕</button></td>`;
  list.appendChild(tr);
}

function _getLaunderContacts() {
  const list = document.getElementById("launder_contacts_list");
  if (!list) return [];
  return Array.from(list.querySelectorAll(".launder-contact-item")).map(el => el.dataset.name);
}

// ── Lawyer priority targets ──────────────────────────────────────────────────

// Name box autocompletes over living players, like the Sell dialog's buyer.
let _lawPriAcIdx = -1;

function _lawPriHits() {
  const v = document.getElementById("law_priority_name").value.trim().toLowerCase();
  if (!v) return [];
  const have = new Set(_getLawPriorityTargets().map(n => n.toLowerCase()));
  return _sellPlayers.filter(p => p.username.toLowerCase().startsWith(v) && !have.has(p.username.toLowerCase())).slice(0, 8);
}

function _lawPriMatch() {
  const v = document.getElementById("law_priority_name").value.trim().toLowerCase();
  return v ? _sellPlayers.find(p => p.username.toLowerCase() === v) || null : null;
}

function _lawPriValidate() {
  const el = document.getElementById("law_priority_name");
  const ok = !!_lawPriMatch();
  el.classList.toggle("input-good", ok);
  el.classList.toggle("input-bad", !!el.value.trim() && !ok && _sellPlayers.length > 0);
  return ok;
}

function _renderLawPriAc() {
  const ac = document.getElementById("law_priority_ac");
  const v = document.getElementById("law_priority_name").value.trim().toLowerCase();
  const hits = _lawPriHits();
  if (!hits.length || (hits.length === 1 && hits[0].username.toLowerCase() === v)) { ac.hidden = true; _lawPriAcIdx = -1; return; }
  if (_lawPriAcIdx >= hits.length) _lawPriAcIdx = hits.length - 1;
  ac.innerHTML = hits.map((p, i) =>
    `<div class="sell-ac-item${i === _lawPriAcIdx ? " sel" : ""}" data-name="${escHtml(p.username)}" onmousedown="event.preventDefault();lawPriPick(this.dataset.name)">` +
    `<span>${escHtml(p.username)}</span><small>${escHtml([p.rank, p.homecity].filter(Boolean).join(" · "))}</small></div>`
  ).join("");
  ac.hidden = false;
}

function lawPriInput() {
  _lawPriAcIdx = -1; _renderLawPriAc(); _lawPriValidate();
  _setSellHint("law_priority_hint", "", "");
  _loadSellPlayers().then(() => {
    if (document.activeElement && document.activeElement.id === "law_priority_name") _renderLawPriAc();
    _lawPriValidate();
  });
}

function lawPriPick(name) {
  document.getElementById("law_priority_name").value = name;
  lawPriHideAc();
  addLawPriorityTarget();
}

function lawPriKey(e) {
  const ac = document.getElementById("law_priority_ac");
  const items = ac.hidden ? [] : ac.querySelectorAll(".sell-ac-item");
  if (items.length && e.key === "ArrowDown") { _lawPriAcIdx = (_lawPriAcIdx + 1) % items.length; _renderLawPriAc(); e.preventDefault(); }
  else if (items.length && e.key === "ArrowUp") { _lawPriAcIdx = (_lawPriAcIdx - 1 + items.length) % items.length; _renderLawPriAc(); e.preventDefault(); }
  else if (items.length && (e.key === "Enter" || e.key === "Tab") && _lawPriAcIdx >= 0) { lawPriPick(items[_lawPriAcIdx].dataset.name); e.preventDefault(); }
  else if (e.key === "Escape") { lawPriHideAc(); }
  else if (e.key === "Enter") { addLawPriorityTarget(); e.preventDefault(); }
}

function lawPriHideAc() {
  const ac = document.getElementById("law_priority_ac");
  if (ac) ac.hidden = true;
  _lawPriAcIdx = -1;
}

function _appendLawPriorityRow(name) {
  const list = document.getElementById("law_priority_list");
  if (!list) return;
  const tr = document.createElement("tr");
  tr.className = "law-priority-item";
  tr.dataset.name = name;
  const td1 = document.createElement("td");
  td1.style.padding = "3px 12px 3px 0";
  td1.textContent = name;
  const td2 = document.createElement("td");
  td2.style.padding = "3px 0";
  td2.innerHTML = '<button type="button" class="btn-danger-sm" onclick="removeLawPriorityTarget(this)" style="font-size:0.75rem;padding:1px 6px">✕</button>';
  tr.append(td1, td2);
  list.appendChild(tr);
}

function addLawPriorityTarget() {
  const inp = document.getElementById("law_priority_name");
  if (!inp) return;
  const raw = inp.value.trim();
  if (!raw) return _setSellHint("law_priority_hint", "Enter a player name.", "bad");
  const match = _lawPriMatch();
  if (_sellPlayers.length && !match)
    return _setSellHint("law_priority_hint", `Not a living player in the player database: ${raw}. Pick from the suggestions.`, "bad");
  const name = match ? match.username : raw;
  inp.value = "";
  inp.classList.remove("input-good", "input-bad");
  lawPriHideAc();
  if (_getLawPriorityTargets().some(n => n.toLowerCase() === name.toLowerCase())) {
    return _setSellHint("law_priority_hint", `${name} is already a priority target.`, "");
  }
  _appendLawPriorityRow(name);
  _setSellHint("law_priority_hint", "", "");
  autoSave();
}

function removeLawPriorityTarget(btn) {
  const item = btn.closest(".law-priority-item");
  if (item) item.remove();
  autoSave();
}

// ── Lawyer clients sub tab ───────────────────────────────────────────────────

var _lawSub = "settings";
let _lawClientRules = null;   // {skip: [names], skipJail: [names]} from config, kept in step with toggles
let _lawClientsData = null;   // last /api/lawyer/clients answer
let _lawClientsPoll = null;

function _lawClientRulesInit() {
  if (_lawClientRules) return _lawClientRules;
  const el = document.getElementById("cw-law-clients");
  const read = k => { try { return JSON.parse(el && el.dataset[k] || "[]") || []; } catch (e) { return []; } };
  _lawClientRules = {skip: read("skip"), skipJail: read("skipJail")};
  return _lawClientRules;
}

function _lawClientList(kind) {
  return _lawClientRulesInit()[kind].slice();
}

function _lawHas(list, name) {
  const n = name.toLowerCase();
  return list.some(x => x.toLowerCase() === n);
}

function lawSubTab(tab) {
  _lawSub = tab;
  document.getElementById("cw-law-sub-settings").classList.toggle("active", tab === "settings");
  document.getElementById("cw-law-sub-clients").classList.toggle("active", tab === "clients");
  document.getElementById("cw-law-settings").style.display = tab === "settings" ? "" : "none";
  document.getElementById("cw-law-clients").style.display = tab === "clients" ? "" : "none";
  const law = document.getElementById("cw-law");
  const summary = document.getElementById("cw-law-summary");
  if (summary) summary.style.display = tab === "settings" && law && law.style.display !== "none" ? "" : "none";
  if (tab === "clients") lawClientsLoad();
}

function lawClientsLoad() {
  return fetch("/api/lawyer/clients").then(r => r.json()).then(d => {
    _lawClientsData = d;
    renderLawClients();
    return d;
  }).catch(() => {
    const body = document.getElementById("law-clients-body");
    if (body && !_lawClientsData) body.innerHTML = '<tr><td colspan="6" style="color:var(--muted)">Could not load the client list.</td></tr>';
  });
}

function _lawToggleCell(kind, name, checked, disabled, title) {
  return `<td class="law-cl-toggle"><label class="toggle-label" title="${escHtml(title)}"><input type="checkbox" data-kind="${kind}" data-name="${escHtml(name)}"` +
    `${checked ? " checked" : ""}${disabled ? " disabled" : ""} onchange="lawClientToggle(this)"><span class="toggle"></span></label></td>`;
}

function renderLawClients() {
  const body = document.getElementById("law-clients-body");
  const upd = document.getElementById("law-clients-updated");
  if (!body || !_lawClientsData) return;
  const d = _lawClientsData;
  if (upd) upd.textContent = d.updated_at ? "Updated " + new Date(d.updated_at * 1000).toLocaleString() : "";
  const clients = d.clients || [];
  if (!clients.length) {
    body.innerHTML = `<tr><td colspan="6" style="color:var(--muted)">${d.updated_at ? "No clients have added you." :
      "No client list yet. It is read the next time the bot checks lawyer cases" + (d.running ? "." : " (start the bot, or press Refresh while it runs).")}</td></tr>`;
    return;
  }
  const rules = _lawClientRulesInit();
  const pri = _getLawPriorityTargets();
  body.innerHTML = clients.map(c => {
    const skip = _lawHas(rules.skip, c.name);
    return `<tr${skip ? ' class="law-cl-off"' : ""}><td>${escHtml(c.name)}</td><td>${escHtml(c.fee || "")}</td>` +
      `<td style="text-align:center">${c.cases ? c.cases : "-"}</td>` +
      _lawToggleCell("skip", c.name, skip, false, "Never defend this client's cases") +
      _lawToggleCell("skipJail", c.name, _lawHas(rules.skipJail, c.name), skip, "Skip this client's cases that carry jail time") +
      _lawToggleCell("priority", c.name, _lawHas(pri, c.name), skip, "Defend this client's cases first") + `</tr>`;
  }).join("");
}

function lawClientToggle(input) {
  const name = input.dataset.name;
  const kind = input.dataset.kind;
  if (kind === "priority") {
    if (input.checked) {
      if (!_lawHas(_getLawPriorityTargets(), name)) _appendLawPriorityRow(name);
    } else {
      document.querySelectorAll("#law_priority_list .law-priority-item").forEach(tr => {
        if (tr.dataset.name.toLowerCase() === name.toLowerCase()) tr.remove();
      });
    }
  } else {
    const rules = _lawClientRulesInit();
    const list = rules[kind].filter(x => x.toLowerCase() !== name.toLowerCase());
    if (input.checked) list.push(name);
    rules[kind] = list;
  }
  autoSave();
  renderLawClients();
}

function lawClientsRefresh() {
  const btn = document.getElementById("law-clients-refresh");
  if (btn) btn.disabled = true;
  const before = _lawClientsData ? _lawClientsData.updated_at : 0;
  fetch("/api/lawyer/clients/refresh", {method: "POST"}).then(r => r.json()).then(d => {
    if (!d.running) {
      _setSellHint("law-clients-hint", "The bot is stopped. The list is read the next time it checks lawyer cases.", "");
      if (btn) btn.disabled = false;
      return;
    }
    _setSellHint("law-clients-hint", "Asked the bot to read the client list on its next lawyer check…", "");
    let tries = 0;
    clearInterval(_lawClientsPoll);
    _lawClientsPoll = setInterval(() => {
      tries++;
      lawClientsLoad().then(d2 => {
        const done = d2 && d2.updated_at && d2.updated_at !== before;
        if (done || tries >= 12) {
          clearInterval(_lawClientsPoll);
          if (btn) btn.disabled = false;
          _setSellHint("law-clients-hint", done ? "" : "The bot hasn't read the list yet. It will on its next lawyer check.", "");
        }
      });
    }, 10000);
  }).catch(() => {
    _setSellHint("law-clients-hint", "Request failed.", "bad");
    if (btn) btn.disabled = false;
  });
}

function _getLawPriorityTargets() {
  const list = document.getElementById("law_priority_list");
  if (!list) return [];
  return Array.from(list.querySelectorAll(".law-priority-item")).map(el => el.dataset.name);
}

// Keep a collapsed career block's "current picks" line in step with its radios.
function promoPickChanged(radio) {
  const slug = radio.name.replace(/^promo_/, "");
  const pick = document.querySelector(`.promo-pick[data-slug="${slug}"]`);
  if (pick) pick.textContent = pick.textContent.replace(/ [AB]$/, " " + radio.value);
}

function _collectPromoChoices() {
  const choices = {};
  document.querySelectorAll('input[type="radio"][name^="promo_"]').forEach(radio => {
    if (radio.checked) choices[radio.name.replace(/^promo_/, "")] = radio.value;
  });
  return choices;
}

function _serializePriorityTable(tbodyId) {
  const rows = document.querySelectorAll(`#${tbodyId} tr`);
  const tasks = [];
  rows.forEach(row => {
    const type = row.dataset.type;
    if (!type) return;
    const targetSel = row.querySelector(".cw-select");
    const toggle = row.querySelector('input[type="checkbox"]');
    const task = { type };
    if (targetSel) task.target = targetSel.value;
    if (toggle) task.enabled = toggle.checked;
    tasks.push(task);
  });
  return tasks;
}

// ── Priority list helpers for bionics + weapon store ──────────────────────────

const DS_ITEMS = ["Pseudoephedrine", "Epipen", "Medipack"];

const WS_ITEMS = [
  "Baseball Bat","Colt .45 Revolver","Pistol","Hand Grenade","Assault Rifle","Shotgun",
  "Sniper Rifle","Omega Death Laser","Plasma Rifle","RPG",
  "Protection Vest","Kevlar Bullet Proof Vest","Riot Shield"
];

const BIONIC_ITEMS = ["arms","legs","eyes","brain","heart"];

function _serializePriorityItems(tbodyId) {
  return [...document.querySelectorAll(`#${tbodyId} tr`)].map(r => r.dataset.item).filter(Boolean);
}

function _wsCheckedItems() {
  return WS_ITEMS.filter(item => {
    const el = document.getElementById("ws_want_" + item.replace(/ /g, "_"));
    return el && el.checked;
  });
}

function _syncPriorityList(tbodyId, checkedItems) {
  const tbody = document.getElementById(tbodyId);
  if (!tbody) return;
  // Remove rows for unchecked items
  [...tbody.querySelectorAll("tr")].forEach(row => {
    if (!checkedItems.includes(row.dataset.item)) row.remove();
  });
  // Append newly checked items not already present
  const existing = [...tbody.querySelectorAll("tr")].map(r => r.dataset.item);
  checkedItems.forEach(item => {
    if (!existing.includes(item)) {
      const tr = document.createElement("tr");
      tr.dataset.item = item;
      tr.setAttribute("draggable", "true");
      tr.innerHTML =
        `<td class="priority-num"></td>` +
        `<td>${escHtml(item)}</td>` +
        `<td><div class="priority-move">` +
        `<button type="button" onclick="_moveRow(this,-1)">▲</button>` +
        `<button type="button" onclick="_moveRow(this,1)">▼</button>` +
        `</div></td>`;
      tbody.appendChild(tr);
    }
  });
  _renumberTable(tbodyId);
}

function bionicsOnBuyListChange() {
  const checked = BIONIC_ITEMS.filter(item => {
    const el = document.getElementById("bionics_want_" + item);
    return el && el.checked;
  });
  _syncPriorityList("bionics-priority-body", checked);
  _renderBuyListSummary("bionics-priority-body", "bionics-buylist-summary");
  autoSave();
}

function wsOnBuyListChange() {
  _syncPriorityList("weapon-store-priority-body", _wsCheckedItems());
  _renderBuyListSummary("weapon-store-priority-body", "weapon-store-buylist-summary");
  autoSave();
}

// Comma-delimited summary of the priority list (wanted items in priority order).
function _renderBuyListSummary(tbodyId, spanId) {
  const span = document.getElementById(spanId);
  if (!span) return;
  const tbody = document.getElementById(tbodyId);
  const items = tbody ? [...tbody.querySelectorAll("tr[data-item]")].map(r => r.dataset.item) : [];
  span.textContent = items.length ? items.join(", ") : "None";
}

function openBionicsBuyList() {
  const ov = document.getElementById("bionics-buylist-overlay");
  if (ov) ov.style.display = "flex";
}
function closeBionicsBuyList() {
  const ov = document.getElementById("bionics-buylist-overlay");
  if (ov) ov.style.display = "none";
  _renderBuyListSummary("bionics-priority-body", "bionics-buylist-summary");
}
function openWeaponBuyList() {
  const ov = document.getElementById("weapon-buylist-overlay");
  if (ov) ov.style.display = "flex";
}
function closeWeaponBuyList() {
  const ov = document.getElementById("weapon-buylist-overlay");
  if (ov) ov.style.display = "none";
  _renderBuyListSummary("weapon-store-priority-body", "weapon-store-buylist-summary");
}

function _dsCheckedItems() {
  return DS_ITEMS.filter(item => {
    const el = document.getElementById("ds_want_" + item.replace(/ /g, "_"));
    return el && el.checked;
  });
}

function dsOnBuyListChange() {
  _syncPriorityList("drug-store-priority-body", _dsCheckedItems());
  _renderBuyListSummary("drug-store-priority-body", "drug-store-buylist-summary");
  autoSave();
}

function openDrugBuyList() {
  const ov = document.getElementById("drug-buylist-overlay");
  if (ov) ov.style.display = "flex";
}
function closeDrugBuyList() {
  const ov = document.getElementById("drug-buylist-overlay");
  if (ov) ov.style.display = "none";
  _renderBuyListSummary("drug-store-priority-body", "drug-store-buylist-summary");
}

function _initPriorityDrag(tbodyId) {
  const tbody = document.getElementById(tbodyId);
  if (!tbody) return;
  let dragSrc = null;

  tbody.addEventListener("dragstart", e => {
    const row = e.target.closest("tr[draggable]");
    if (!row) return;
    dragSrc = row;
    row.classList.add("dragging");
    e.dataTransfer.effectAllowed = "move";
  });
  function _clearDropIndicators() {
    tbody.querySelectorAll(".drop-before,.drop-after").forEach(r => {
      r.classList.remove("drop-before", "drop-after");
    });
  }
  function _getDropTarget(e) {
    const row = e.target.closest("tr[draggable]");
    if (!row || row === dragSrc) return null;
    const rect = row.getBoundingClientRect();
    const after = e.clientY > rect.top + rect.height / 2;
    return { row, after };
  }
  tbody.addEventListener("dragend", () => {
    if (dragSrc) dragSrc.classList.remove("dragging");
    _clearDropIndicators();
    dragSrc = null;
  });
  tbody.addEventListener("dragover", e => {
    e.preventDefault();
    e.dataTransfer.dropEffect = "move";
    _clearDropIndicators();
    const dt = _getDropTarget(e);
    if (dt) dt.row.classList.add(dt.after ? "drop-after" : "drop-before");
  });
  tbody.addEventListener("dragleave", e => {
    if (!tbody.contains(e.relatedTarget)) _clearDropIndicators();
  });
  tbody.addEventListener("drop", e => {
    e.preventDefault();
    _clearDropIndicators();
    const dt = _getDropTarget(e);
    if (!dt || !dragSrc) return;
    const { row: target, after } = dt;
    tbody.insertBefore(dragSrc, after ? target.nextSibling : target);
    _renumberTable(tbodyId);
    autoSave();
  });
}

document.addEventListener("DOMContentLoaded", () => {
  _initPriorityDrag("bionics-priority-body");
  _initPriorityDrag("weapon-store-priority-body");
  _initPriorityDrag("drug-store-priority-body");
  _initPriorityDrag("smart-travel-priority-body");
  _renderBuyListSummary("bionics-priority-body", "bionics-buylist-summary");
  _renderBuyListSummary("weapon-store-priority-body", "weapon-store-buylist-summary");
  _renderBuyListSummary("drug-store-priority-body", "drug-store-buylist-summary");
  toggleEventConsumeSettings();
  toggleWarModeLink();
  syncAutoDetectLimitState();
  loadEarnPlanner();
  loadRespectTargets();
  commsInit();
  // Capture the baseline the diff-based save compares against, once dynamic
  // tables/summaries have populated from the server-rendered values.
  // Delay must be long enough for loadEarnPlanner fetch to complete.
  setTimeout(() => { _savedConfig = _buildPayload(); }, 2500);
});

// Up/down reorder for priority tables
function _moveRow(btn, dir) {
  const row = btn.closest("tr");
  const tbody = row.parentElement;
  if (dir === -1) {
    const prev = row.previousElementSibling;
    if (prev) tbody.insertBefore(row, prev);
  } else {
    const next = row.nextElementSibling;
    if (next) tbody.insertBefore(next, row);
  }
  _renumberTable(tbody.id);
  autoSave();
}

const _BUYLIST_SUMMARY = {
  "bionics-priority-body": "bionics-buylist-summary",
  "weapon-store-priority-body": "weapon-store-buylist-summary",
};

function _renumberTable(tbodyId) {
  document.querySelectorAll(`#${tbodyId} tr`).forEach((row, i) => {
    const num = row.querySelector(".priority-num");
    if (num) num.textContent = i + 1;
  });
  if (_BUYLIST_SUMMARY[tbodyId]) _renderBuyListSummary(tbodyId, _BUYLIST_SUMMARY[tbodyId]);
  if (tbodyId === "earn-planner-tbody") _syncEarnPlannerOrder();
}

function _syncEarnPlannerOrder() {
  const tbody = document.getElementById("earn-planner-tbody");
  if (!tbody) return;
  const ordered = {};
  tbody.querySelectorAll("tr").forEach(tr => {
    const v = tr.dataset.item;
    if (v && _earnPlannerLimits[v] != null) ordered[v] = _earnPlannerLimits[v];
  });
  _earnPlannerLimits = ordered;
}

function _fmtCheckedAt(ts) {
  if (!ts) return "never";
  const d = new Date(ts);
  if (isNaN(d)) return ts;
  const days = Math.floor((Date.now() - d.getTime()) / 86400000);
  return days < 1 ? "today" : days === 1 ? "1 day ago" : `${days} days ago`;
}

// Auto Respect Check: show the hub's respect targets, or explain the hub is needed.
function loadRespectTargets() {
  const on = document.getElementById("ase-hub-on");
  const off = document.getElementById("ase-hub-off");
  const tbody = document.getElementById("ase-targets-tbody");
  if (!on || !off || !tbody) return;
  fetch("/api/respect_targets").then(r => r.json()).then(d => {
    on.style.display = d.hub ? "" : "none";
    off.style.display = d.hub ? "none" : "";
    if (!d.hub) return;
    if (d.error) {
      tbody.innerHTML = `<tr><td colspan="5" style="padding:8px;color:var(--muted)">${escHtml(d.error)}</td></tr>`;
      return;
    }
    if (!d.targets.length) {
      tbody.innerHTML = `<tr><td colspan="5" style="padding:8px;color:var(--muted)">No targets yet — add them on Player Hub's Respect page.</td></tr>`;
      return;
    }
    tbody.innerHTML = d.targets.map(t => {
      const status = t.active === 0 ? "Dead"
        : t.claimed_by ? `Checking (${escHtml(t.claimed_by)})`
        : t.due ? "Due" : "Checked";
      return `<tr>
        <td>${escHtml(t.username)}</td>
        <td>${t.respect !== "" && t.respect != null ? escHtml(t.respect) : "—"}</td>
        <td>${escHtml(_fmtCheckedAt(t.respect_checked_at))}</td>
        <td>${escHtml(t.current_city || "—")}</td>
        <td>${status}</td>
      </tr>`;
    }).join("");
  }).catch(() => {});
}

function openSkillOverlay(skillId, skillName) {
  const SKILL_KEY = {
    skill_combatmedic: "combat_medic",
    skill_destroybionics: "biometric_virus",
    skill_jetsetter: "travel_expert",
    skill_allseeingeye: "all_seeing_eye",
    skill_newseditor: "news_editor",
  };
  const key = SKILL_KEY[skillId] || skillId;
  const overlay = document.getElementById("skill-overlay");
  const title = document.getElementById("skill-overlay-title");
  const body = document.getElementById("skill-overlay-body");
  title.textContent = skillName;
  body.innerHTML = "";

  const textField = (label, id, opts) => {
    const tag = opts && opts.textarea ? "textarea" : "input";
    const extra = opts && opts.placeholder ? ' placeholder="' + opts.placeholder + '"' : "";
    const maxlen = opts && opts.maxlength ? ' maxlength="' + opts.maxlength + '"' : "";
    const rows = opts && opts.rows ? ' rows="' + opts.rows + '"' : "";
    return '<div style="display:flex;flex-direction:column;gap:4px">'
      + '<label style="font-size:13px;color:var(--text)">' + label + '</label>'
      + '<' + tag + ' type="text" id="' + id + '" style="width:100%"' + extra + maxlen + rows + '>'
      + (tag === "textarea" ? '</' + tag + '>' : '')
      + '</div>';
  };

  const targetSelector = () => {
    return '<div style="display:flex;flex-direction:column;gap:4px">'
      + '<div style="display:flex;align-items:center;gap:8px">'
      + '<label style="font-size:13px;color:var(--text);flex:none">Target Player</label>'
      + '<button type="button" class="btn-secondary" style="padding:2px 6px;line-height:1;min-width:unset" onclick="refreshSkillTargets()" title="Refresh local players">'
      + '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
      + '<path d="M1 4v6h6"/><path d="M23 20v-6h-6"/>'
      + '<path d="M20.49 9A9 9 0 0 0 5.64 5.64L1 10m22 4l-4.64 4.36A9 9 0 0 1 3.51 15"/>'
      + '</svg></button></div>'
      + '<select id="skill-overlay-target-select" style="width:100%" onchange="skillTargetChanged()"></select>'
      + '<input type="text" id="skill-overlay-target" style="width:100%;display:none" placeholder="Enter player name">'
      + '</div>';
  };

  const warn = (key === "combat_medic" || key === "biometric_virus");
  let html = "";
  if (warn) {
    html += '<p style="color:var(--danger);font-size:13px;margin:0">⚠ Protection must be dropped to use this skill.</p>';
  }

  if (key === "news_editor") {
    html += targetSelector()
      + textField("Event Title", "skill-overlay-title-input", {maxlength: 30})
      + textField("Event Description", "skill-overlay-event", {textarea: true, maxlength: 1000, rows: 3})
      + '<button type="button" class="action-btn" style="width:100%" onclick="submitSkillOverlay()">Send</button>';
  } else {
    html += targetSelector()
      + '<button type="button" class="action-btn" style="width:100%" onclick="submitSkillOverlay()">Submit</button>';
  }
  body.innerHTML = html;
  _populateSkillTargets(key === "travel_expert");

  overlay.dataset.skillKey = key;
  overlay.dataset.skillId = skillId;
  overlay.dataset.skillName = skillName;
  overlay.classList.add("active");
}

function _populateSkillTargets(includeSelf) {
  const sel = document.getElementById("skill-overlay-target-select");
  if (!sel) return;
  sel.innerHTML = "";
  const def = document.createElement("option");
  def.value = "";
  def.textContent = "-- select --";
  sel.appendChild(def);
  if (includeSelf && _commsOwnName) {
    const self = document.createElement("option");
    self.value = _commsOwnName;
    self.textContent = _commsOwnName + " (self)";
    sel.appendChild(self);
  }
  const players = _botState.local_players ? [..._botState.local_players].sort() : [];
  players.forEach(name => {
    if (includeSelf && name === _commsOwnName) return;
    const opt = document.createElement("option");
    opt.value = name;
    opt.textContent = name;
    sel.appendChild(opt);
  });
  const other = document.createElement("option");
  other.value = "__other__";
  other.textContent = "Other...";
  sel.appendChild(other);
  const inp = document.getElementById("skill-overlay-target");
  if (inp) { inp.style.display = "none"; inp.value = ""; }
}

function skillTargetChanged() {
  const sel = document.getElementById("skill-overlay-target-select");
  const inp = document.getElementById("skill-overlay-target");
  if (!sel || !inp) return;
  if (sel.value === "__other__") {
    inp.style.display = "";
    inp.focus();
  } else {
    inp.style.display = "none";
    inp.value = "";
  }
}

function refreshSkillTargets() {
  fetch("/status").then(r => r.json()).then(d => {
    _botState.local_players = new Set(d.local_players || []);
    const overlay = document.getElementById("skill-overlay");
    _populateSkillTargets(overlay && overlay.dataset.skillKey === "travel_expert");
  }).catch(() => {});
}

function closeSkillOverlay() {
  document.getElementById("skill-overlay").classList.remove("active");
}

function _getSkillTarget() {
  const sel = document.getElementById("skill-overlay-target-select");
  if (sel && sel.value === "__other__") {
    return (document.getElementById("skill-overlay-target") || {}).value || "";
  }
  return sel ? sel.value : "";
}

function submitSkillOverlay() {
  const overlay = document.getElementById("skill-overlay");
  const key = overlay.dataset.skillKey;
  const skillName = overlay.dataset.skillName;
  const target = _getSkillTarget().trim();

  if (key === "news_editor") {
    const title = (document.getElementById("skill-overlay-title-input")||{}).value||"";
    const event = (document.getElementById("skill-overlay-event")||{}).value||"";
    if (!target || !title.trim() || !event.trim()) {
      alert("All three fields (target, title, event) are required.");
      return;
    }
    fetch("/api/use_skill", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({skill: "news_editor", target: target, title: title.trim(), event: event.trim()})
    }).then(r => r.json()).then(d => {
      if (d.error) alert(d.error);
      else closeSkillOverlay();
    }).catch(e => alert("Error: " + e));
  } else {
    if (!target) { alert("Select a target player first."); return; }
    fetch("/api/use_skill", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({skill: key, target: target, skill_name: skillName})
    }).then(r => r.json()).then(d => {
      if (d.error) alert(d.error);
      else closeSkillOverlay();
    }).catch(e => alert("Error: " + e));
  }
}

function findThreadId() {
  const overlay = document.getElementById("thread-overlay");
  const content = document.getElementById("thread-overlay-content");
  overlay.style.display = "flex";
  content.innerHTML = "<p style='color:#888;'>Loading…</p>";
  fetch("/promo/bar_threads")
    .then(r => r.json())
    .then(data => {
      if (data.error) {
        content.innerHTML = `<p style='color:#f38ba8;'>${data.error}</p>`;
        return;
      }
      const threads = data.threads || [];
      if (!threads.length) {
        content.innerHTML = "<p style='color:#888;'>No threads found.</p>";
        return;
      }
      content.innerHTML = threads.map(t =>
        `<div class="thread-option" onclick="selectThread('${t.id}')" style="padding:8px 10px;cursor:pointer;border-radius:5px;margin-bottom:4px;background:#313244;color:#cdd6f4;">${t.title} <span style='color:#888;font-size:.85em'>#${t.id}</span></div>`
      ).join("");
    })
    .catch(() => {
      content.innerHTML = "<p style='color:#f38ba8;'>Failed to fetch threads.</p>";
    });
}

function selectThread(id) {
  const input = document.getElementById("promo_thread_id");
  if (input) { input.value = id; autoSave(); }
  closeThreadOverlay();
}

function closeThreadOverlay(event) {
  if (event && event.target !== document.getElementById("thread-overlay")) return;
  const overlay = document.getElementById("thread-overlay");
  overlay.style.opacity = "1";
  let op = 1;
  const fade = setInterval(() => {
    op -= 0.1;
    overlay.style.opacity = op;
    if (op <= 0) { clearInterval(fade); overlay.style.display = "none"; overlay.style.opacity = "1"; }
  }, 20);
}

// ── Cash overlay ──────────────────────────────────────────────────────────────

let _cashOpenedAt = 0;

function openCashOverlay() {
  _cashOpenedAt = Date.now();
  document.getElementById("cash-step-action").style.display = "";
  document.getElementById("cash-step-withdraw").style.display = "none";
  document.getElementById("cash-custom-input").style.display = "none";
  document.getElementById("cash-custom-input").value = "";
  document.querySelectorAll("input[name='wamt']").forEach(r => r.checked = false);
  const ov = document.getElementById("cash-overlay");
  ov.style.display = "flex";
}

function closeCashOverlay(event) {
  if (event && event.target !== document.getElementById("cash-overlay")) return;
  if (Date.now() - _cashOpenedAt < 300) return; // ignore tap-delay ghost click on iOS
  document.getElementById("cash-overlay").style.display = "none";
}

function cashDoDeposit() {
  document.getElementById("cash-overlay").style.display = "none";
  fetch("/deposit", { method: "POST" })
    .then(r => r.json())
    .then(d => { if (d.error) alert(d.error); });
}

function cashShowWithdraw() {
  document.getElementById("cash-step-action").style.display = "none";
  document.getElementById("cash-step-withdraw").style.display = "";
}

function cashToggleCustom(radio) {
  const inp = document.getElementById("cash-custom-input");
  inp.style.display = radio.checked && radio.value === "x" ? "" : "none";
  if (inp.style.display !== "none") inp.focus();
}

function cashSubmitWithdraw() {
  const selected = document.querySelector("input[name='wamt']:checked");
  if (!selected) return;
  let amount;
  if (selected.value === "x") {
    amount = parseInt(document.getElementById("cash-custom-input").value, 10);
    if (!amount || amount <= 0) return;
  } else {
    amount = parseInt(selected.value, 10);
  }
  document.getElementById("cash-overlay").style.display = "none";
  fetch("/withdraw", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({amount}),
  }).then(r => r.json()).then(d => { if (d.error) alert(d.error); });
}

function requestWithdraw() {
  const raw = prompt("Withdraw amount ($):");
  if (!raw) return;
  const amount = parseInt(raw.replace(/[^0-9]/g, ""), 10);
  if (!amount || amount <= 0) return;
  fetch("/withdraw", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({amount}),
  }).then(r => r.json()).then(d => { if (d.error) alert(d.error); });
}

// ── Tasks ─────────────────────────────────────────────────────────────────────

function onTaskChange() {
  const val = document.getElementById("task-selector").value;
  document.querySelectorAll(".task-panel").forEach(p => p.style.display = "none");
  const hint = document.getElementById("task-empty-hint");
  if (hint) hint.style.display = val ? "none" : "";
  if (val === "travel") {
    document.getElementById("task-travel").style.display = "";
    onTravelMethodChange();
  }
  if (val === "jailbreak") {
    document.getElementById("task-jailbreak").style.display = "";
    loadJbPopulation();
  }
  if (val === "archive-journals") {
    document.getElementById("task-archive-journals").style.display = "";
  }
  if (val === "warrants") {
    document.getElementById("task-warrants").style.display = "";
  }
}

// ── Travel ────────────────────────────────────────────────────────────────────

let _travelDests = [];

function onTravelMethodChange() {
  const method = document.getElementById("travel-method").value;
  const destSel = document.getElementById("travel-destination");
  destSel.innerHTML = '<option value="">— Loading... —</option>';
  document.getElementById("travel-dest-meta").textContent = "";
  document.getElementById("travel-error").style.display = "none";
  fetch("/tasks/travel_destinations?method=" + method)
    .then(r => r.json())
    .then(d => {
      if (d.error) {
        document.getElementById("travel-error").textContent = d.error;
        document.getElementById("travel-error").style.display = "";
        destSel.innerHTML = '<option value="">— Unavailable —</option>';
        return;
      }
      _travelDests = d.destinations || [];
      const ignoreClosed = (document.getElementById("travel_ignore_closed") || {checked: false}).checked;
      destSel.innerHTML = '<option value="">— Select destination —</option>' +
        _travelDests.map(o => `<option value="${escHtml(o.value)}"${o.open === false && !ignoreClosed ? " disabled" : ""}>${escHtml(o.label)}</option>`).join("");
      destSel.onchange = _onTravelDestChange;
      _onTravelDestChange();
    })
    .catch(() => {
      destSel.innerHTML = '<option value="">— Error —</option>';
    });
}

function _onTravelDestChange() {
  const val = document.getElementById("travel-destination").value;
  const dest = _travelDests.find(o => o.value === val);
  const meta = document.getElementById("travel-dest-meta");
  if (dest && dest.costs) {
    meta.textContent = dest.costs + (dest.minutes ? "  ·  " + dest.minutes + " min" : "");
  } else {
    meta.textContent = "";
  }
}

function submitTravel() {
  const method = document.getElementById("travel-method").value;
  const target = document.getElementById("travel-destination").value;
  const errEl = document.getElementById("travel-error");
  errEl.style.display = "none";
  if (!target) { errEl.textContent = "Select a destination."; errEl.style.display = ""; return; }
  const btn = event.target;
  btn.disabled = true;
  fetch("/tasks/travel", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({target_city: target, method}),
  })
    .then(r => r.json())
    .then(d => {
      if (d.error) { errEl.textContent = d.error; errEl.style.display = ""; }
    })
    .catch(() => { errEl.textContent = "Request failed."; errEl.style.display = ""; })
    .finally(() => { btn.disabled = false; });
}

// ── City > Airport tab ───────────────────────────────────────────────────────

let _apDests = [];

function apOpen() {
  apLoadDests();
  fetch("/tasks/airport").then(r => r.json()).then(d => apRender(d.task)).catch(() => {});
}

function apLoadDests() {
  const method = document.getElementById("ap-method").value;
  const sel = document.getElementById("ap-dest");
  const prev = sel.value;
  document.getElementById("ap-retry-row").style.display = method === "airport" ? "" : "none";
  sel.innerHTML = '<option value="">— Loading... —</option>';
  document.getElementById("ap-dest-meta").textContent = "--";
  fetch("/tasks/travel_destinations?method=" + method)
    .then(r => r.json())
    .then(d => {
      if (d.error) {
        sel.innerHTML = '<option value="">— Unavailable —</option>';
        _apMsg(d.error, false);
        return;
      }
      _apDests = d.destinations || [];
      const ignoreClosed = (document.getElementById("travel_ignore_closed") || {checked: false}).checked;
      sel.innerHTML = '<option value="">— Select destination —</option>' +
        _apDests.map(o => `<option value="${escHtml(o.value)}"${o.open === false && !ignoreClosed ? " disabled" : ""}>${escHtml(o.label)}</option>`).join("");
      if (_apDests.some(o => o.value === prev)) sel.value = prev;
      if (!_apDests.length && method === "airport") {
        _apMsg("No flights listed — the airport may be unavailable. You can still start a trip with retry on.", false);
      }
      apDestChanged();
    })
    .catch(() => { sel.innerHTML = '<option value="">— Error —</option>'; });
}

function apDestChanged() {
  const val = document.getElementById("ap-dest").value;
  const dest = _apDests.find(o => o.value === val);
  document.getElementById("ap-dest-meta").textContent =
    dest && dest.costs ? dest.costs + (dest.minutes ? " · " + dest.minutes + " min" : "") : "--";
}

function _apMsg(text, ok) {
  const el = document.getElementById("ap-msg");
  el.textContent = text;
  el.className = "profile-sale-msg hosp-msg " + (ok === null ? "" : ok ? "ok" : "bad");
  el.hidden = !text;
}

function apRender(t) {
  const cancelBtn = document.getElementById("ap-cancel-btn");
  if (!t || !t.status) { cancelBtn.hidden = true; return; }
  const where = t.target_city + (t.method === "airport" ? " (flight)" : " (own vehicle)");
  let text = "", ok = null;
  if (t.status === "queued") text = `Travel to ${where}: starting…`;
  else if (t.status === "done") { text = `Travel to ${where}: ${t.message}`; ok = true; }
  else if (t.status === "deferred") text = `Travel to ${where}: ${t.message}`;
  else if (t.status === "cancelled") text = `Travel to ${where}: retry cancelled.`;
  else if (t.status === "retrying") {
    const mins = Math.max(0, Math.ceil((t.next_retry_at - Date.now() / 1000) / 60));
    text = `Travel to ${where}: ${t.message} Retrying in ${mins} min (attempt ${t.attempts}).`;
    ok = false;
  } else { text = `Travel to ${where}: ${t.message}`; ok = false; }
  cancelBtn.hidden = t.status !== "retrying";
  _apMsg(text, ok);
}

function apSubmit() {
  const method = document.getElementById("ap-method").value;
  const target = document.getElementById("ap-dest").value;
  const retry = document.getElementById("ap-retry").checked;
  if (!target) { _apMsg("Select a destination.", false); return; }
  const btn = document.getElementById("ap-submit-btn");
  btn.disabled = true;
  fetch("/tasks/airport", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({target_city: target, method, retry}),
  })
    .then(r => r.json())
    .then(d => { if (d.error) _apMsg(d.error, false); else apRender(d.task); })
    .catch(() => _apMsg("Request failed.", false))
    .finally(() => { btn.disabled = false; });
}

function apCancel() {
  fetch("/tasks/airport/cancel", {method: "POST"})
    .then(r => r.json()).then(d => apRender(d.task)).catch(() => {});
}

// ── Quick Travel Overlay ──────────────────────────────────────────────────────

const _TRAVEL_CITIES = ["Auckland", "Beirut", "Chicago"];

function openTravelOverlay() {
  const current = _botState.city || "";
  const container = document.getElementById("travel-overlay-buttons");
  const status = document.getElementById("travel-overlay-status");
  status.textContent = "";
  container.innerHTML = _TRAVEL_CITIES
    .filter(c => c !== current)
    .map(c => `<button class="btn-primary" onclick="doQuickTravel('${c}')">${c}</button>`)
    .join("");
  document.getElementById("travel-overlay").style.display = "flex";
}

function closeTravelOverlay() {
  document.getElementById("travel-overlay").style.display = "none";
}

function doQuickTravel(city) {
  const status = document.getElementById("travel-overlay-status");
  status.textContent = "Travelling...";
  document.querySelectorAll("#travel-overlay-buttons button").forEach(b => b.disabled = true);
  fetch("/tasks/travel", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({target_city: city, method: "own_vehicle"}),
  })
    .then(r => r.json())
    .then(d => {
      if (d.error) { status.textContent = d.error; }
      else { status.textContent = "Travel to " + city + " initiated."; }
    })
    .catch(() => { status.textContent = "Request failed."; })
    .finally(() => {
      document.querySelectorAll("#travel-overlay-buttons button").forEach(b => b.disabled = false);
    });
}

function checkWarrants() {
  const btn = event.target;
  btn.disabled = true;
  btn.textContent = "Checking...";
  const out = document.getElementById("warrants-result");
  out.innerHTML = "";
  fetch("/tasks/check_warrants", { method: "POST" })
    .then(r => r.json())
    .then(d => {
      if (d.error) { out.innerHTML = `<p class="task-hint-block" style="color:var(--red)">${escHtml(d.error)}</p>`; return; }
      const ws = d.warrants;
      if (!ws.length) { out.innerHTML = `<p class="task-hint-block">No active warrants.</p>`; return; }
      let html = `<div style="overflow-x:auto"><table class="warrant-table">
        <thead><tr>
          <th>Case #</th><th>Crime</th><th>Victim</th><th>Fine</th>
          <th>Jail Time</th><th>CS's</th><th>Defense</th><th></th>
        </tr></thead><tbody>`;
      for (const w of ws) {
        html += `<tr>
          <td>${escHtml(w.case_id)}</td>
          <td>${escHtml(w.crime)}</td>
          <td>${escHtml(w.victim)}</td>
          <td>${escHtml(w.fine)}</td>
          <td>${escHtml(w.jail_time)}</td>
          <td>${escHtml(w.css)}</td>
          <td>${escHtml(w.defense)}</td>
          <td><button class="btn-secondary" style="white-space:nowrap;padding:4px 10px" onclick="turnInWarrant(this,${escJsStr(w.turn_in_url)},${escJsStr(w.case_id)})">Turn In</button></td>
        </tr>`;
      }
      html += `</tbody></table></div>`;
      out.innerHTML = html;
    })
    .catch(e => { out.innerHTML = `<p class="task-hint-block" style="color:var(--red)">${escHtml(String(e))}</p>`; })
    .finally(() => { btn.disabled = false; btn.textContent = "Check Warrants"; });
}

function turnInWarrant(btn, url, caseId) {
  btn.disabled = true;
  btn.textContent = "...";
  fetch("/tasks/turn_in_warrant", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url, case_id: caseId }),
  })
    .then(r => r.json())
    .then(d => {
      if (d.error) { alert("Turn in failed: " + d.error); btn.disabled = false; btn.textContent = "Turn In"; return; }
      btn.textContent = "Queued";
    })
    .catch(e => { alert("Error: " + e); btn.disabled = false; btn.textContent = "Turn In"; });
}

function submitArchiveJournals(all) {
  const pages = all ? null : parseInt(document.getElementById("aj-pages").value, 10);
  if (!all && (!pages || pages < 1)) { alert("Enter a valid page count."); return; }
  fetch("/tasks/archive_journals", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ pages: all ? null : pages }),
  }).then(r => r.json()).then(d => {
    if (d.error) alert("Error: " + d.error);
    else alert("Archive task queued.");
  });
}

function onJbActionChange() {
  const val = document.getElementById("jb-action").value;
  ["jb-plan-form", "jb-execute-form", "jb-calloff-form"].forEach(id => {
    document.getElementById(id).style.display = "none";
  });
  if (val === "plan") document.getElementById("jb-plan-form").style.display = "";
  if (val === "execute") document.getElementById("jb-execute-form").style.display = "";
  if (val === "calloff") document.getElementById("jb-calloff-form").style.display = "";
}

function clearJailDutyQueue(e) {
  if (e) e.preventDefault();
  fetch("/clear_jail_duty_queue", { method: "POST" })
    .then(r => r.json())
    .then(d => { if (d.error) alert(d.error); });
}

function loadJbPopulation() {
  fetch("/tasks/online_population")
    .then(r => r.json())
    .then(d => {
      _populateSelect("jb-target", d.jail_inmates, "— Select target —");
      const partnerRow = document.getElementById("jb-partner-row");
      const partnerSel = document.getElementById("jb-partner");
      if (partnerSel) {
        partnerSel.innerHTML = `<option value="">— Select partner —</option>` +
          (d.partners || []).map(n => `<option value="${n}">${n}</option>`).join("") +
          `<option value="__other__">Other…</option>`;
      }
      partnerRow.style.display = "";
    });
}

function checkJailOffline() {
  const btn = document.getElementById("jb-check-btn");
  btn.textContent = "Checking…";
  btn.disabled = true;
  fetch("/tasks/jail_inmates_check")
    .then(r => r.json())
    .then(d => {
      btn.textContent = "Check Offline";
      btn.disabled = false;
      if (d.error) { alert(d.error); return; }
      _populateSelect("jb-target", d.inmates, "— Select target —");
    })
    .catch(() => { btn.textContent = "Check Offline"; btn.disabled = false; });
}

function _populateSelect(id, items, placeholder) {
  const sel = document.getElementById(id);
  if (!sel) return;
  sel.innerHTML = `<option value="">${placeholder}</option>` +
    items.map(n => `<option value="${n}">${n}</option>`).join("");
}

function _taskFeedback(feedbackId, msg, isError) {
  const el = document.getElementById(feedbackId);
  if (!el) return;
  el.textContent = msg;
  el.style.display = msg ? "" : "none";
  el.className = "task-feedback " + (isError ? "task-feedback-error" : "task-feedback-ok");
}

function onJbPartnerChange() {
  const sel = document.getElementById("jb-partner");
  const other = document.getElementById("jb-partner-other");
  if (!sel || !other) return;
  other.style.display = sel.value === "__other__" ? "" : "none";
}

function submitJbPlan() {
  const target = document.getElementById("jb-target").value;
  const partnerSel = document.getElementById("jb-partner");
  let partner = partnerSel ? partnerSel.value : "";
  if (partner === "__other__") {
    partner = (document.getElementById("jb-partner-other") || {}).value || "";
  }
  const hold = document.getElementById("jb-hold-timer").checked;
  if (!target) { alert("Please select a target."); return; }
  if (document.getElementById("jb-partner-row").style.display !== "none" && !partner) {
    alert("Please select or enter a partner."); return;
  }
  fetch("/tasks/jailbreak_plan", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({target, partner, hold_action_timer: hold}),
  }).then(r => r.json()).then(d => {
    if (d.error) alert(d.error);
  });
}

let _actionHoldSecs = 0;

function renderActionHold(secs, held) {
  _actionHoldSecs = secs || 0;
  const status = document.getElementById("action-hold-status");
  const btn = document.getElementById("action-hold-btn");
  if (!status || !btn) return;
  if (_actionHoldSecs > 0) {
    const m = Math.floor(_actionHoldSecs / 60), s = _actionHoldSecs % 60;
    status.textContent = `Actions held, ${m}m ${String(s).padStart(2, "0")}s left`;
    btn.textContent = "Resume";
  } else {
    status.textContent = held ? "Action timer held (jail break)" : "Actions running";
    btn.textContent = "Hold 30 min";
  }
}

function toggleActionHold() {
  const url = _actionHoldSecs > 0 ? "/tasks/action_resume" : "/tasks/action_hold";
  fetch(url, {method: "POST"}).then(r => r.json()).then(d => {
    if (d.error) { alert(d.error); return; }
    renderActionHold(url.endsWith("hold") ? 1800 : 0, url.endsWith("hold"));
  });
}

function submitJbExecute() {
  fetch("/tasks/jailbreak_execute", {method: "POST"})
    .then(r => r.json())
    .then(d => { if (d.error) alert(d.error); });
}

function submitJbCalloff() {
  fetch("/tasks/jailbreak_calloff", {method: "POST"})
    .then(r => r.json())
    .then(d => { if (d.error) alert(d.error); });
}

// ── Character History ────────────────────────────────────────────────────────

let _chData = null;
let _chReqs = null;

function toggleCharHistoryTab() {
  const enabled = document.getElementById("char_history_enabled").checked;
  _syncEarnPlannerHistory(enabled);
  const btn = document.getElementById("status-tab-history-btn");
  if (btn) btn.style.display = enabled ? "" : "none";
  const panel = document.getElementById("status-history");
  if (enabled) {
    loadCharHistory();
  } else if (panel && panel.classList.contains("active")) {
    // History tab was open but is now disabled → fall back to Stats
    const statsBtn = document.querySelector("#s-character .tab-bar .tab-btn");
    if (statsBtn) statsBtn.click();
  }
  syncAutoDetectLimitState();
}

function syncAutoDetectLimitState() {
  const chEnabled = document.getElementById("char_history_enabled").checked;
  const adToggle = document.getElementById("auto_detect_consumable_limit");
  const limitSel = document.getElementById("consumable_limit");
  if (!chEnabled) {
    adToggle.checked = false;
    adToggle.disabled = true;
    limitSel.disabled = false;
  } else {
    adToggle.disabled = false;
    if (adToggle.checked) {
      limitSel.disabled = true;
      fetchDetectedLimit();
    } else {
      limitSel.disabled = false;
    }
  }
}

function onAutoDetectLimitToggle() {
  syncAutoDetectLimitState();
}

function fetchDetectedLimit() {
  fetch("/consumable_limit/detect")
    .then(r => r.json())
    .then(d => {
      if (d.limit != null) {
        const sel = document.getElementById("consumable_limit");
        let found = false;
        for (const opt of sel.options) {
          if (parseInt(opt.value) === d.limit) { found = true; break; }
        }
        if (!found) {
          const opt = document.createElement("option");
          opt.value = d.limit;
          opt.textContent = d.limit;
          sel.appendChild(opt);
        }
        sel.value = d.limit;
      }
    })
    .catch(() => {});
}

function refreshCharHistory() {
  fetch("/character_history/refresh", {method: "POST"})
    .then(r => r.json())
    .then(d => {
      if (d.error) { alert(d.error); return; }
      setTimeout(loadCharHistory, 3000);
    });
}

let _chViewing = "";  // "" = current character

function loadCharHistory(name) {
  if (name === undefined) name = _chViewing;
  _chViewing = name || "";
  const q = _chViewing ? "?char=" + encodeURIComponent(_chViewing) : "";
  _populateCharHistorySelect();
  Promise.all([
    fetch("/character_history" + q).then(r => r.json()),
    fetch("/trait_requirements" + q).then(r => r.json()),
  ]).then(([data, reqs]) => {
    _chData = data;
    _chReqs = reqs;
    renderCharHistory(data, reqs);
  });
}

function _populateCharHistorySelect() {
  const sel = document.getElementById("char-history-select");
  if (!sel) return;
  fetch("/character_history/list").then(r => r.json()).then(d => {
    const names = d.characters || [];
    const current = d.current || "";
    const opts = [];
    if (current) opts.push(`<option value="">${escHtml(current)} (current)</option>`);
    names.filter(n => n !== current).forEach(n => opts.push(`<option value="${escHtml(n)}">${escHtml(n)}</option>`));
    sel.innerHTML = opts.join("") || '<option value="">(none saved)</option>';
    sel.value = _chViewing;
  }).catch(() => {});
}

function onCharHistorySelect() {
  const sel = document.getElementById("char-history-select");
  if (sel) loadCharHistory(sel.value);
}

// ── Helpers ───────────────────────────────────────────────────────────────────

function _isZero(val) {
  if (val === null || val === undefined) return true;
  const s = String(val).trim();
  // "0", "$0", "0/0", "0 successful out of 0" all count as zero
  return /^[\$\s]*0[\s,]*$/.test(s) || /^0\s+successful\s+out\s+of\s+0$/.test(s);
}

function _hzKey(title) {
  return "ch-hz-" + title.replace(/[^a-zA-Z0-9]/g, "_");
}

function _isHideZeros(title) {
  const stored = localStorage.getItem(_hzKey(title));
  return stored === null ? true : stored === "true";
}

function _setHideZeros(title, val) {
  localStorage.setItem(_hzKey(title), val ? "true" : "false");
}

function toggleHideZeros(title) {
  _setHideZeros(title, !_isHideZeros(title));
  reRenderCharHistory();
}

// Global toggle: hide entire subsections whose values are all zero.
function _isChHideEmpty() {
  return localStorage.getItem("ch-hide-empty") === "true";
}

function toggleChHideEmpty() {
  localStorage.setItem("ch-hide-empty", _isChHideEmpty() ? "false" : "true");
  reRenderCharHistory();
}

function _isSectionAllZero(sec) {
  const rows = sec && sec.rows ? sec.rows : [];
  return rows.length > 0 && rows.every(r => _isZero(r.value));
}

function _fmtVal(val) {
  if (typeof val === "string" && val.startsWith("$")) {
    return `<span class="ch-money">${val}</span>`;
  }
  return val;
}

// ── Section builders ──────────────────────────────────────────────────────────

function _buildStatSection(sec) {
  const hideZeros = _isHideZeros(sec.title);
  const rows = hideZeros ? sec.rows.filter(r => !_isZero(r.value)) : sec.rows;
  const toggle = _hzToggle(sec.title, hideZeros);
  if (!rows.length && hideZeros) return `<div class="ch-section ch-section-empty">
    <div class="ch-section-head"><span class="ch-section-title">${sec.title}</span>${toggle}</div>
    <p class="ch-empty-note">All values zero</p></div>`;

  let html = `<div class="ch-section">
    <div class="ch-section-head"><span class="ch-section-title">${sec.title}</span>${toggle}</div>
    <table class="ch-table">`;
  for (const row of rows) {
    html += `<tr><td class="ch-key">${row.key}</td><td class="ch-val">${_fmtVal(row.value)}</td></tr>`;
  }
  return html + "</table></div>";
}

function _hzToggle(title, hideZeros) {
  const checked = hideZeros ? "checked" : "";
  const escaped = title.replace(/'/g, "\\'");
  return `<label class="toggle-label ch-hz-toggle" title="Hide zero values">
    <input type="checkbox" ${checked} onchange="toggleHideZeros('${escaped}')">
    <span class="toggle"></span>
  </label>`;
}

function reRenderCharHistory() {
  if (_chData) renderCharHistory(_chData, _chReqs);
}

// Collect same-origin stylesheet rules so the exported image is fully styled.
function _collectAppCss() {
  let css = "";
  for (const sheet of document.styleSheets) {
    let rules;
    try { rules = sheet.cssRules; } catch (e) { continue; }
    if (!rules) continue;
    for (const rule of rules) css += rule.cssText + "\n";
  }
  return css;
}

// Render the character-history content to a downloadable PNG (no external libs).
function saveCharHistoryImage() {
  const src = document.getElementById("char-history-body");
  if (!src || !_chData) { alert("No character history to save yet."); return; }

  const pad = 20, scale = 2;
  const w = Math.max(src.scrollWidth, src.getBoundingClientRect().width);
  const h = Math.max(src.scrollHeight, src.getBoundingClientRect().height);
  const totalW = Math.ceil(w + pad * 2);
  const totalH = Math.ceil(h + pad * 2);

  const bgRaw = getComputedStyle(document.body).getPropertyValue("--surface").trim();
  const bg = bgRaw || "#232f42";

  const wrapper = document.createElement("div");
  wrapper.setAttribute("xmlns", "http://www.w3.org/1999/xhtml");
  wrapper.style.cssText =
    `width:${Math.ceil(w)}px;padding:${pad}px;background:${bg};box-sizing:content-box;`;
  const styleEl = document.createElement("style");
  styleEl.textContent = _collectAppCss();
  wrapper.appendChild(styleEl);
  wrapper.appendChild(src.cloneNode(true));

  let xhtml;
  try { xhtml = new XMLSerializer().serializeToString(wrapper); }
  catch (e) { alert("Could not serialize content for image export."); return; }

  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${totalW}" height="${totalH}">` +
    `<foreignObject x="0" y="0" width="${totalW}" height="${totalH}">${xhtml}</foreignObject></svg>`;
  const url = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);

  const img = new Image();
  img.onload = () => {
    const canvas = document.createElement("canvas");
    canvas.width = totalW * scale;
    canvas.height = totalH * scale;
    const ctx = canvas.getContext("2d");
    ctx.scale(scale, scale);
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, totalW, totalH);
    ctx.drawImage(img, 0, 0);
    try {
      canvas.toBlob(blob => {
        if (!blob) { alert("Could not generate image."); return; }
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        const name = String(_chViewing || "character").replace(/[^a-zA-Z0-9_-]/g, "_");
        a.download = `char_history_${name}.png`;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(a.href), 2000);
      }, "image/png");
    } catch (e) {
      alert("Could not export image: " + e.message);
    }
  };
  img.onerror = () => alert("Could not render image (browser limitation).");
  img.src = url;
}

function renderCwEngineeringHistory() {
  const container = document.getElementById("cw-eng-history");
  if (!container) return;
  const enabled = document.getElementById("char_history_enabled")?.checked;
  if (!enabled) { container.innerHTML = ""; return; }

  if (!_chData || !_chData.stat_sections) {
    container.innerHTML = `<p style="color:var(--muted);font-size:0.9rem">No character history data yet.</p>`;
    return;
  }
  const sec = (_chData.stat_sections || []).find(s => s.title === "Engineering");
  if (!sec) { container.innerHTML = ""; return; }

  const REFRESH_BTN = `<button class="btn-secondary icon-btn" onclick="refreshCharHistory()" title="Refresh character history" style="margin-left:4px;padding:2px 5px">
    <svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>
  </button>`;

  const hideZeros = _isHideZeros(sec.title);
  const rows = hideZeros ? sec.rows.filter(r => !_isZero(r.value)) : sec.rows;
  const toggle = _hzToggle(sec.title, hideZeros);

  let html = `<div class="ch-section">
    <div class="ch-section-head"><span class="ch-section-title">${sec.title}</span>${toggle}${REFRESH_BTN}</div>`;
  if (!rows.length && hideZeros) {
    html += `<p class="ch-empty-note">All values zero</p>`;
  } else {
    html += `<table class="ch-table">`;
    for (const row of rows) {
      html += `<tr><td class="ch-key">${row.key}</td><td class="ch-val">${_fmtVal(row.value)}</td></tr>`;
    }
    html += `</table>`;
  }
  html += `</div>`;
  container.innerHTML = html;
}

function renderCwHospitalHistory() {
  const container = document.getElementById("cw-hosp-history");
  if (!container) return;
  const enabled = document.getElementById("char_history_enabled")?.checked;
  if (!enabled) { container.innerHTML = ""; return; }

  if (!_chData || !_chData.stat_sections) {
    container.innerHTML = `<p style="color:var(--muted);font-size:0.9rem">No character history data yet.</p>`;
    return;
  }
  const sec = (_chData.stat_sections || []).find(s => s.title === "Medical Work");
  if (!sec) { container.innerHTML = ""; return; }

  const REFRESH_BTN = `<button class="btn-secondary icon-btn" onclick="refreshCharHistory()" title="Refresh character history" style="margin-left:4px;padding:2px 5px">
    <svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>
  </button>`;

  const hideZeros = _isHideZeros(sec.title);
  const rows = hideZeros ? sec.rows.filter(r => !_isZero(r.value)) : sec.rows;
  const toggle = _hzToggle(sec.title, hideZeros);

  let html = `<div class="ch-section">
    <div class="ch-section-head"><span class="ch-section-title">${sec.title}</span>${toggle}${REFRESH_BTN}</div>`;
  if (!rows.length && hideZeros) {
    html += `<p class="ch-empty-note">All values zero</p>`;
  } else {
    html += `<table class="ch-table">`;
    for (const row of rows) {
      html += `<tr><td class="ch-key">${row.key}</td><td class="ch-val">${_fmtVal(row.value)}</td></tr>`;
    }
    html += `</table>`;
  }
  html += `</div>`;
  container.innerHTML = html;
}

const _AGG_CRIME_KEYS = new Set([
  "Pickpocketing", "Muggings", "GTAs", "Break & Enters",
  "Torches", "Armed Robberies", "Bank Robberies", "Hacking",
]);

function _buildCrimesSection(sec) {
  const hideZeros = _isHideZeros(sec.title);
  const toggle = _hzToggle(sec.title, hideZeros);
  const rows = hideZeros ? sec.rows.filter(r => !_isZero(r.value)) : sec.rows;

  let aggTotal = 0;
  for (const r of sec.rows) {
    if (_AGG_CRIME_KEYS.has(r.key)) {
      const n = parseInt(String(r.value).replace(/,/g, ""), 10);
      if (!isNaN(n)) aggTotal += n;
    }
  }

  if (!rows.length && hideZeros) return `<div class="ch-section ch-section-empty">
    <div class="ch-section-head"><span class="ch-section-title">${sec.title}</span>${toggle}</div>
    <p class="ch-empty-note">All values zero</p></div>`;

  let html = `<div class="ch-section">
    <div class="ch-section-head"><span class="ch-section-title">${sec.title}</span>${toggle}</div>
    <table class="ch-table">`;
  for (const row of rows) {
    html += `<tr><td class="ch-key">${row.key}</td><td class="ch-val">${_fmtVal(row.value)}</td></tr>`;
  }
  html += `<tr style="border-top:1px solid var(--border)"><td class="ch-key" style="font-weight:600">Total Aggravated</td><td class="ch-val" style="font-weight:600">${aggTotal.toLocaleString()}</td></tr>`;
  return html + "</table></div>";
}

// ── Main render ───────────────────────────────────────────────────────────────

function renderCharHistory(data, reqs) {
  const body = document.getElementById("char-history-body");
  const updEl = document.getElementById("char-history-updated");
  if (!data || !data.stat_sections) {
    body.innerHTML = "<p style='color:#888;font-size:0.9rem;'>No data yet. Enable Character History and start the bot to fetch stats.</p>";
    return;
  }

  updEl.textContent = data.last_updated ? "Updated: " + data.last_updated : "";

  const hideEmptyToggle = document.getElementById("ch-hide-empty-toggle");
  if (hideEmptyToggle) hideEmptyToggle.checked = _isChHideEmpty();

  const byTitle = {};
  for (const sec of (data.stat_sections || [])) byTitle[sec.title] = sec;

  let html = "";

  // ── Stat sections ─────────────────────────────────────────────────────────
  const SECTION_ORDER = [
    "Character Information",
    "Crimes Committed", "Gambling",
    "Whacking Info",
    // Career sections — show all, each gets hide-zeros
    "Mayor", "Funeral Work", "Banking Work", "Customs Work",
    "Medical Work", "Law Work", "Police Work", "Engineering", "Fire Fighter",
  ];

  // Two-column grid for sections
  const hideEmpty = _isChHideEmpty();
  const secs = SECTION_ORDER.map(t => byTitle[t]).filter(Boolean)
    .filter(sec => !(hideEmpty && sec.title !== "Character Information" && _isSectionAllZero(sec)));
  html += `<div class="ch-grid">`;
  for (const sec of secs) {
    const built = sec.title === "Crimes Committed" ? _buildCrimesSection(sec) : _buildStatSection(sec);
    html += `<div class="ch-grid-item">${built}</div>`;
  }
  html += `</div>`;

  // ── Earn History ──────────────────────────────────────────────────────────
  if (data.earn_history && data.earn_history.length) {
    const hideZeros = _isHideZeros("earn_history");

    html += `<div class="ch-section ch-section-full">
      <div class="ch-section-head">
        <span class="ch-section-title">Earn History</span>
        ${_hzToggle("earn_history", hideZeros)}
      </div>
      <table class="ch-earn-table">`;
    for (const cat of data.earn_history) {
      const entries = hideZeros ? cat.entries.filter(e => e.count > 0) : cat.entries;
      if (!entries.length) continue;
      const isSummary = cat.category.toLowerCase() === "summary";
      html += `<tr>
        <td class="ch-earn-cat">${cat.category}</td>
        <td class="ch-earn-entries">`;
      for (const e of entries) {
        html += `<div class="ch-earn-entry${isSummary ? " ch-earn-summary" : ""}"><span class="ch-earn-label">${e.type}</span><span class="ch-earn-count">${e.count.toLocaleString()}</span></div>`;
      }
      html += `</td></tr>`;
    }
    html += `</table></div>`;
  }

  // ── Promotion History ─────────────────────────────────────────────────────
  if (data.promotion_history && data.promotion_history.length) {
    html += `<div class="ch-section ch-section-full">
      <div class="ch-section-head"><span class="ch-section-title">Promotion History</span></div>
      <div class="ch-table-scroll"><table class="ch-table ch-promo-table">
        <thead><tr><th>City</th><th>Rank</th><th>Occupation</th><th>Date</th></tr></thead><tbody>`;
    for (const p of data.promotion_history) {
      html += `<tr><td>${p.city}</td><td>${p.rank}</td><td>${p.occupation}</td><td class="ch-date">${p.date}</td></tr>`;
    }
    html += `</tbody></table></div></div>`;
  }

  // ── Skills & Traits (unlocked only, single column) ────────────────────────
  const _HIDDEN_SKILLS = new Set(["Throw Snowball", "Diligent Worker", "Bloodlust"]);
  const allUnlocked = (data.skills_traits || []).filter(s =>
    !_HIDDEN_SKILLS.has(s.name) && (s.status === "Unlocked" || s.status === "Active")
  );
  const lockedTraits = (data.skills_traits || []).filter(s =>
    !_HIDDEN_SKILLS.has(s.name) &&
    s.status !== "Unlocked" && s.status !== "Active" &&
    s.type === "Trait"
  );
  const lockedSkills = (data.skills_traits || []).filter(s =>
    !_HIDDEN_SKILLS.has(s.name) &&
    s.status !== "Unlocked" && s.status !== "Active" &&
    s.type === "Skill"
  );

  if (allUnlocked.length || lockedTraits.length || lockedSkills.length) {
    html += `<div class="ch-section ch-section-full">
      <div class="ch-section-head"><span class="ch-section-title">Skills &amp; Traits</span>`;
    if (lockedTraits.length || lockedSkills.length) {
      html += `<button class="ch-locked-btn" onclick="toggleLockedTraits()">Show Locked</button>`;
    }
    html += `</div>`;

    // Unlocked — single column list
    if (allUnlocked.length) {
      html += `<ul class="ch-unlocked-list">`;
      for (const s of allUnlocked) {
        const rankStr = s.max_rank > 1 ? ` <span class="ch-rank-badge">${s.rank}/${s.max_rank}</span>` : "";
        html += `<li class="ch-unlocked-item">
          <span class="ch-st-type">${s.type}</span>
          <span class="ch-st-name">${s.name}</span>${rankStr}
        </li>`;
      }
      html += `</ul>`;
    } else {
      html += `<p class="ch-empty-note">No unlocked skills or traits yet.</p>`;
    }

    // Locked panel (hidden by default)
    html += `<div id="ch-locked-panel" style="display:none">`;
    html += `<div class="ch-locked-divider">Locked — not yet unlocked</div>`;
    const allLocked = [...lockedTraits, ...lockedSkills];
    for (const s of allLocked) {
      const reqData = reqs && reqs[s.name];
      const progress = reqData && reqData.progress && reqData.progress.length
        ? reqData.progress
        : null;
      const desc = reqData ? reqData.description : "";
      html += `<div class="ch-locked-item">
        <div class="ch-locked-row">
          <span class="ch-st-type">${s.type}</span>
          <span class="ch-locked-name">${s.name}</span>
          <span class="ch-rank-badge">${s.rank}/${s.max_rank}</span>
        </div>`;
      if (desc) html += `<div class="ch-locked-desc">${desc}</div>`;
      if (progress) {
        for (const p of progress) {
          const pct = p.pct;
          html += `<div class="ch-req">
            <div class="ch-req-label">${p.label} <span class="ch-req-counts">${p.current.toLocaleString()} / ${p.target.toLocaleString()}</span></div>
            <div class="ch-req-bar"><div class="ch-req-fill" style="width:${pct}%"></div></div>
          </div>`;
        }
      } else if (reqData && reqData.progress !== undefined) {
        html += `<div class="ch-locked-desc ch-req-unknown">Requirements not yet configured.</div>`;
      }
      html += `</div>`;
    }
    html += `</div>`; // #ch-locked-panel
    html += `</div>`; // .ch-section
  }

  body.innerHTML = html;
  renderCwHospitalHistory();
  renderCwEngineeringHistory();
}

function toggleLockedTraits() {
  const panel = document.getElementById("ch-locked-panel");
  if (!panel) return;
  const btn = document.querySelector(".ch-locked-btn");
  const hidden = panel.style.display === "none";
  panel.style.display = hidden ? "" : "none";
  if (btn) btn.textContent = hidden ? "Hide Locked" : "Show Locked";
}

// ── Communications & Journals ────────────────────────────────────────────────

let _cjData = [];         // full sorted journal list
let _cjFiltered = [];     // after search filter
let _cjPage = 1;
let _cjSubTab = "events"; // "events" or "requests"
let _cjShowInactive = false;
let _cjLastUpdated = 0;   // last journals_updated_at seen from /status
let _chLastUpdated = 0;   // last char_history_updated_at seen from /status
const CJ_PAGE_SIZE = 10;

function cjSwitchSub(tab, btn) {
  _cjSubTab = tab;
  document.querySelectorAll(".cj-journal-subtabs .tab-btn").forEach(b => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  const toggle = document.getElementById("cj-inactive-toggle");
  if (toggle) toggle.style.display = tab === "requests" ? "flex" : "none";
  cjSearch();
}

function _cjFilterByTab(entries) {
  return entries.filter(e => {
    if ((e.type || "events") !== _cjSubTab) return false;
    if (_cjSubTab === "requests" && !_cjShowInactive && e.status === "inactive") return false;
    return true;
  });
}

function cjToggleInactive() {
  _cjShowInactive = !_cjShowInactive;
  cjSearch();
}

function cjRefresh() {
  fetch("/refresh-journals", {method: "POST"})
    .then(r => r.json())
    .catch(() => {});
}

function cjInit() {
  fetch("/journals")
    .then(r => r.json())
    .then(data => {
      _cjData = Object.values(data).sort((a, b) => new Date(b.time) - new Date(a.time));
      _cjFiltered = _cjFilterByTab(_cjData);
      _cjPage = 1;
      cjRender();
    })
    .catch(() => {});
}

// Refresh underlying data without disturbing an active filter/view.
// Called when has_new_journals fires while the tab is open.
function cjRefreshData() {
  fetch("/journals")
    .then(r => r.json())
    .then(data => {
      _cjData = Object.values(data).sort((a, b) => new Date(b.time) - new Date(a.time));
      const q = (document.getElementById("cj-search")?.value || "").toLowerCase().trim();
      if (!q) {
        _cjFiltered = _cjFilterByTab(_cjData);
        cjRender();
      }
      // Filter active — _cjData is updated silently.
      // cjSearch() will pick it up the moment the user clears the box.
    })
    .catch(() => {});
}

function cjSearch() {
  const q = (document.getElementById("cj-search").value || "").toLowerCase().trim();
  let base = _cjFilterByTab(_cjData);
  if (!q) {
    _cjFiltered = base;
  } else {
    const words = q.split(/\s+/).filter(Boolean);
    _cjFiltered = base.filter(e => {
      const haystack = [(e.title || ""), (e.text || ""), (e.time || "")].join(" ").toLowerCase();
      return words.every(w => haystack.includes(w));
    });
  }
  _cjPage = 1;
  cjRender();
}

function cjRender() {
  const list = document.getElementById("cj-list");
  const pager = document.getElementById("cj-pagination");
  const pagerTop = document.getElementById("cj-pagination-top");
  if (!list || !pager) return;

  if (_cjFiltered.length === 0) {
    list.innerHTML = '<p class="cj-empty">No journals found.</p>';
    pager.innerHTML = "";
    if (pagerTop) pagerTop.innerHTML = "";
    return;
  }

  const totalPages = Math.ceil(_cjFiltered.length / CJ_PAGE_SIZE);
  if (_cjPage > totalPages) _cjPage = totalPages;
  const start = (_cjPage - 1) * CJ_PAGE_SIZE;
  const slice = _cjFiltered.slice(start, start + CJ_PAGE_SIZE);

  list.innerHTML = slice.map(e => {
    const inactive = e.status === "inactive";
    let actions = "";
    if (_cjSubTab === "requests" && !inactive) {
      if (e.accept_url) actions += `<button class="action-btn" onclick="cjDoAction('${escHtml(e.id)}','${escHtml(e.accept_url)}','accept')">Accept</button>`;
      if (e.decline_url) actions += `<button class="btn-secondary" onclick="cjDoAction('${escHtml(e.id)}','${escHtml(e.decline_url)}','decline')">Decline</button>`;
    }
    return `<div class="cj-entry${inactive ? ' cj-inactive' : ''}" id="cje-${escHtml(e.id || '')}">
      <span class="cj-entry-title">${escHtml(e.title || "")}${inactive ? ' <em style="font-size:0.8em;opacity:0.6">(inactive)</em>' : ''}</span>
      <span class="cj-entry-time">${escHtml(e.time || "")}</span>
      <div class="cj-entry-text">${escHtml(e.text || "")}</div>
      ${actions ? `<div class="cj-entry-actions" style="margin-top:4px;display:flex;gap:6px">${actions}</div>` : ""}
    </div>`;
  }).join("");

  // Pagination buttons
  let btns = "";
  if (totalPages <= 7) {
    for (let i = 1; i <= totalPages; i++) {
      btns += `<button onclick="cjGoPage(${i})" class="${i === _cjPage ? 'active' : ''}">${i}</button>`;
    }
  } else {
    const pages = new Set([1, totalPages, _cjPage, _cjPage - 1, _cjPage + 1].filter(p => p >= 1 && p <= totalPages));
    let prev = 0;
    [...pages].sort((a,b) => a-b).forEach(p => {
      if (prev && p - prev > 1) btns += `<button disabled>…</button>`;
      btns += `<button onclick="cjGoPage(${p})" class="${p === _cjPage ? 'active' : ''}">${p}</button>`;
      prev = p;
    });
  }
  pager.innerHTML = btns;
  if (pagerTop) pagerTop.innerHTML = btns;
}

function cjGoPage(n) {
  _cjPage = n;
  cjRender();
}

function cjDoAction(entryId, url, actionType) {
  const row = document.getElementById("cje-" + entryId);
  const btns = row ? row.querySelectorAll(".cj-entry-actions button") : [];
  btns.forEach(b => b.disabled = true);
  fetch("/journal-action", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({entry_id: entryId, action_url: url, action_type: actionType}),
  })
    .then(r => r.json())
    .then(d => {
      if (row) {
        const act = row.querySelector(".cj-entry-actions");
        if (act) act.innerHTML = `<span style="color:var(--muted);font-size:0.8rem">${escHtml(actionType)} sent</span>`;
      }
    })
    .catch(() => { btns.forEach(b => b.disabled = false); });
}

// =============================================================================
// Player Section
// =============================================================================

const PL_SWATCH_COLORS = ["#e74c3c","#e67e22","#f1c40f","#2ecc71","#3498db","#9b59b6","#e91e8c","#1abc9c","#aaaaaa","#555555"];

let _plData     = [];
let _plExpanded = {};
let _plGroups   = [];
let _plHubManaged = false;  // bot mirrors Player Hub: groups and assignments are read-only

// ── Helpers ──────────────────────────────────────────────────────────────────

function _plGroupColorMap() {
  const m = {};
  _plGroups.forEach(g => { m[g.name] = g.color; });
  return m;
}

function _fmtAge(mins) {
  if (!mins) return "—";
  const h = Math.floor(mins / 60), m = mins % 60;
  return h ? `${h}h ${m}m` : `${m}m`;
}

const _CAREER_GROUPS = {
  "Gangster":   ["gangster"],
  "Law":        ["legal secretary", "lawyer", "judge", "supreme court judge"],
  "Police":     ["police officer"],
  "Customs":    ["customs"],
  "Hospital":   ["nurse", "doctor", "surgeon", "hospital director"],
  "Engineering":["mechanic", "technician", "engineer", "chief engineer"],
  "Fire":       ["volunteer fire fighter", "fire fighter", "fire chief"],
  "Bank":       ["bank teller", "bank manager", "loan officer"],
  "Funeral":    ["mortician assistant", "mortician", "undertaker", "funeral director"],
  "Mayor":      ["mayor"],
  "Unemployed": ["unemployed"],
};
const _OCC_TO_CAREER = {};
Object.entries(_CAREER_GROUPS).forEach(([grp, occs]) => {
  occs.forEach(o => { _OCC_TO_CAREER[o] = grp; });
});

function _careerGroup(occupation) {
  return _OCC_TO_CAREER[(occupation || "").toLowerCase()] || "Other";
}

// Collapsed-header pills for the Player Lists section: active count (👥) plus
// live totals for online / local-online / jail populations.
function _updatePlayerPills() {
  const pill = document.getElementById("pills-s-players");
  if (!pill) return;
  const active = (_plData || []).filter(p => p.active).length;
  const online = _botState.online_players ? _botState.online_players.size : 0;
  const local  = _botState.local_players  ? _botState.local_players.size  : 0;
  const jail   = _botState.jail_players   ? _botState.jail_players.size   : 0;
  const spec = [
    { n: active, color: "",        label: "Total players" },
    { n: online, color: "#ffffff", label: "Total online" },
    { n: local,  color: "#eab308", label: "Total local online" },
    { n: jail,   color: "#3fae5a", label: "In jail" },
  ];
  pill.innerHTML = spec.map(s => _peoplePill(s.n, s.color, s.label)).join("");
}

// A count pill styled like the default section pill, with a "people" glyph
// tinted to encode its category. `label` is exposed as tooltip + accessible text.
function _peoplePill(count, color, label) {
  const fill = color || "currentColor";
  const icon = `<svg viewBox="0 0 640 512" width="14" height="12" style="vertical-align:-1px" fill="${fill}" aria-hidden="true"><path d="M144 0a80 80 0 1 1 0 160A80 80 0 1 1 144 0zM512 0a80 80 0 1 1 0 160A80 80 0 1 1 512 0zM0 298.7C0 239.8 47.8 192 106.7 192l42.7 0c15.9 0 31 3.5 44.6 9.7c-1.3 7.2-1.9 14.7-1.9 22.3c0 38.2 16.8 72.5 43.3 96c-.2 0-.4 0-.7 0L21.3 320C9.6 320 0 310.4 0 298.7zM405.3 320c-.2 0-.4 0-.7 0c26.6-23.5 43.3-57.8 43.3-96c0-7.6-.7-15-1.9-22.3c13.6-6.3 28.7-9.7 44.6-9.7l42.7 0C592.2 192 640 239.8 640 298.7c0 11.8-9.6 21.3-21.3 21.3l-213.3 0zM224 224a96 96 0 1 1 192 0 96 96 0 1 1 -192 0zM128 485.3C128 411.7 187.7 352 261.3 352l117.3 0C452.3 352 512 411.7 512 485.3c0 14.7-11.9 26.7-26.7 26.7l-330.7 0c-14.7 0-26.7-11.9-26.7-26.7z"/></svg>`;
  return `<span class="pill" title="${escHtml(label)}" aria-label="${escHtml(label)}: ${count}">${icon} ${count}</span>`;
}

// ── Active players tab (live online / local / jail + quick interactions) ──────
// Career colours taken verbatim from the game's own `.colored .*` CSS classes.
// (Gangster = the game's "Crime", Mayor = "Politics".)
const _CAREER_COLORS = {
  "Gangster":    "#E8E68F",              // .crime
  "Police":      "#33C4ff",              // .police
  "Law":         "#D256FF",              // .law
  "Customs":     "#05D5A4",              // .customs
  "Hospital":    "#FFA4A4",              // .hospital
  "Engineering": "#FFA455",              // .engineering
  "Fire":        "#FF7745",              // .fire
  "Bank":        "#1cfb3d",              // .bank
  "Funeral":     "rgba(255,255,255,0.58)", // .funeral
  "Mayor":       "#FFFFFF",              // .politics / .mayor
  "Unemployed":  "#C0C0C0",              // .colored .none
  "Other":       "#C0C0C0",
};

function _careerColor(occupation) {
  return _CAREER_COLORS[_careerGroup(occupation)] || _CAREER_COLORS["Other"];
}

function _plOccByName() {
  const m = {};
  (_plData || []).forEach(p => { if (p.username) m[p.username.toLowerCase()] = p; });
  return m;
}

let _activeCareerFilter = "All";
let _activeWhere = localStorage.getItem("plActiveWhere") === "local" ? "local" : "all";
let _activeView  = localStorage.getItem("plActiveView") === "grouped" ? "grouped" : "all";
let _activeSort  = { key: "name", dir: 1 };
let _plRelations = {};   // lowercase name -> "friendly" | "opps" (war lists + group types)

const _ACTIVE_WHERE_LABEL = { local: "Local", online: "Online", jail: "Jail" };
const _ACTIVE_WHERE_ORDER = { local: 0, jail: 1, online: 2 };
const _ACTIVE_REL_ORDER   = { opps: 0, friendly: 1 };

function plFilterCareer(career) {
  _activeCareerFilter = career;
  plRenderActive();
}

function plSetActiveWhere(where) {
  _activeWhere = where === "local" ? "local" : "all";
  localStorage.setItem("plActiveWhere", _activeWhere);
  plRenderActive();
}

function plSetActiveView(view) {
  _activeView = view === "grouped" ? "grouped" : "all";
  localStorage.setItem("plActiveView", _activeView);
  plRenderActive();
}

function plSortActive(key) {
  _activeSort = _activeSort.key === key ? { key, dir: -_activeSort.dir } : { key, dir: 1 };
  plRenderActive();
}

// Everyone online, one row each. Jailed players sit in the same list with a
// Jail badge; "Local" means the * same-city list (jailed or not).
function _plActiveRows() {
  const occ    = _plOccByName();
  const online = _botState.online_players || new Set();
  const local  = _botState.local_players  || new Set();
  const jail   = _botState.jail_players   || new Set();
  const names  = new Set([...online, ...local, ...jail]);
  return [...names].map(n => {
    const p = occ[n.toLowerCase()];
    const where = jail.has(n) ? "jail" : local.has(n) ? "local" : "online";
    return {
      name: n, p, where, local: local.has(n),
      career: p ? _careerGroup(p.occupation) : "Other",
      rel: _plRelations[n.toLowerCase()] || "",
    };
  });
}

function _plActiveActions(r) {
  // Crimes only for local players who aren't in jail; same rules as the popup.
  const btn = (kind, label, title) =>
    `<button type="button" class="pl-act-mini" title="${escHtml(title || label)}"
       onclick="event.stopPropagation(); plQuickInteract(event, '${kind}', ${escJsStr(r.name)}, '${r.where}')">${escHtml(label)}</button>`;
  const out = [];
  if (r.where === "local") {
    const home = r.p ? (r.p.homecity || "") : "";
    const eq = (a, b) => !!a && !!b && a.toLowerCase() === b.toLowerCase();
    const canBreak = eq(home, _botState.city || "");
    const canHack  = canBreak && eq(home, _botState.home_city || "");
    out.push(btn("pickpocket", "PP", "Pickpocket"), btn("mugging", "Mug"));
    if (canHack)  out.push(btn("hack", "Hack"));
    if (canBreak) out.push(btn("breaking", "B&E", "Break & Enter"));
  }
  out.push(btn("transfer", "$", "Transfer money"));
  out.push(`<button type="button" class="pl-act-mini" title="Send message"
       onclick="event.stopPropagation(); plMessage(${escJsStr(r.name)})">Msg</button>`);
  return out.join("");
}

function _plActiveRowHtml(r) {
  const color = _CAREER_COLORS[r.career] || _CAREER_COLORS["Other"];
  const mayor = r.career === "Mayor" ? " pl-active-mayor" : "";
  const tag = r.rel === "opps" ? `<span class="pl-rel pl-rel-opps">Opp</span>`
            : r.rel === "friendly" ? `<span class="pl-rel pl-rel-friendly">Friendly</span>` : "";
  const job  = r.p ? (r.p.occupation || "?") : "Not in player DB";
  const rank = r.p && r.p.rank ? ` · ${r.p.rank}` : "";
  return `<tr>
    <td class="pl-at-name"><button type="button" class="pl-active-name${mayor}" style="color:${color}"
        onclick="plOpenActMenu(event, ${escJsStr(r.name)}, '${r.where}', 'profile')">${escHtml(r.name)}</button>${tag}</td>
    <td><span class="pl-where pl-where-${r.where}">${_ACTIVE_WHERE_LABEL[r.where]}</span></td>
    <td class="pl-at-hide-m">${escHtml(job + rank)}</td>
    <td class="pl-at-hide-m">${escHtml(r.p ? (r.p.homecity || "?") : "?")}</td>
    <td class="pl-at-acts"><span class="pl-at-acts-full">${_plActiveActions(r)}</span>
      <button type="button" class="pl-act-mini pl-at-acts-m"
        onclick="plOpenActMenu(event, ${escJsStr(r.name)}, '${r.where}', 'actions')">Act ▾</button></td>
  </tr>`;
}

function plRenderActive() {
  const content = document.getElementById("pl-active-content");
  if (!content) return;

  const all = _plActiveRows();
  const nLocal = all.filter(r => r.local).length;
  const setN = (id, n) => { const el = document.getElementById(id); if (el) el.textContent = n; };
  setN("pl-active-n-local", nLocal);
  setN("pl-active-n-all", all.length);
  document.querySelectorAll("#pl-active-where button").forEach(b =>
    b.classList.toggle("on", b.dataset.where === _activeWhere));
  document.querySelectorAll("#pl-active-view button").forEach(b =>
    b.classList.toggle("on", b.dataset.view === _activeView));

  const q = (document.getElementById("pl-active-search")?.value || "").trim().toLowerCase();
  let rows = all.filter(r => (_activeWhere === "all" || r.local) &&
                             (!q || r.name.toLowerCase().includes(q)));

  // Career pills count what's left after Local/All and search.
  const pills = document.getElementById("pl-career-tabs");
  if (pills) {
    const counts = {};
    rows.forEach(r => { counts[r.career] = (counts[r.career] || 0) + 1; });
    const careers = Object.keys(_CAREER_COLORS).filter(c => counts[c] || c === _activeCareerFilter);
    pills.innerHTML =
      `<button type="button" class="pl-career-tab${_activeCareerFilter === "All" ? " active" : ""}"
         onclick="plFilterCareer('All')">All <i>${rows.length}</i></button>` +
      careers.map(c => `<button type="button" class="pl-career-tab${_activeCareerFilter === c ? " active" : ""}"
         onclick="plFilterCareer('${c}')"><span class="pl-legend-dot" style="background:${_CAREER_COLORS[c]}"></span>${c} <i>${counts[c] || 0}</i></button>`).join("");
  }
  if (_activeCareerFilter !== "All") rows = rows.filter(r => r.career === _activeCareerFilter);

  const k = _activeSort.key, dir = _activeSort.dir;
  const val = r => k === "where"  ? _ACTIVE_WHERE_ORDER[r.where]
                 : k === "career" ? `${r.career} ${r.p ? r.p.occupation || "" : ""} ${r.p ? r.p.rank || "" : ""}`.toLowerCase()
                 : k === "home"   ? (r.p ? (r.p.homecity || "") : "~").toLowerCase()
                 : k === "rel"    ? (_ACTIVE_REL_ORDER[r.rel] ?? 2)
                 : r.name.toLowerCase();
  rows.sort((a, b) => {
    const va = val(a), vb = val(b);
    if (va < vb) return -dir;
    if (va > vb) return dir;
    return a.name.localeCompare(b.name);
  });

  if (!rows.length) {
    content.innerHTML = `<span class="pl-active-empty">${all.length ? "No players match." : "No one online yet."}</span>`;
    return;
  }

  const arrow = key => _activeSort.key === key ? (dir > 0 ? " ▲" : " ▼") : "";
  const th = (key, label, cls) =>
    `<th class="pl-th pl-th-sort${cls ? " " + cls : ""}" onclick="plSortActive('${key}')">${label}${arrow(key)}</th>`;
  const head = `<thead><tr>${th("name", "Name")}${th("where", "Where")}${th("career", "Career · Rank", "pl-at-hide-m")}${th("home", "Home", "pl-at-hide-m")}<th class="pl-th">Actions</th></tr></thead>`;

  let body;
  if (_activeView === "grouped") {
    const order = Object.keys(_CAREER_COLORS);
    const byCareer = {};
    rows.forEach(r => (byCareer[r.career] = byCareer[r.career] || []).push(r));
    body = order.filter(c => byCareer[c]).map(c =>
      `<tbody><tr class="pl-at-group"><td colspan="5"><span class="pl-legend-dot" style="background:${_CAREER_COLORS[c]}"></span>${c} <i>${byCareer[c].length}</i></td></tr>` +
      byCareer[c].map(_plActiveRowHtml).join("") + `</tbody>`).join("");
  } else {
    body = `<tbody>${rows.map(_plActiveRowHtml).join("")}</tbody>`;
  }
  content.innerHTML = `<div class="pl-at-wrap"><table class="pl-at">${head}${body}</table></div>`;
}

// Inline row buttons: same requests as the popup's, result shown in a small toast.
function plQuickInteract(ev, crime, username, where) {
  plOpenActMenu(ev, username, where, "actions");
  plDoInteract(crime, username);
}

let _actMenuEl = null;

// mode "actions": just the action buttons (Act button, inline row buttons).
// mode "profile": avatar and player details, no actions (tapping a name).
function plOpenActMenu(ev, username, groupKey, mode) {
  ev.stopPropagation();
  plCloseActMenu();

  const actions = [];
  if (groupKey === "local") {
    // Hack / B&E require residency confirmation from the player DB:
    //   B&E  → target's home city matches the bot's CURRENT city
    //   Hack → the above AND target's home city matches the bot's HOME city
    const p       = _plOccByName()[username.toLowerCase()];
    const homeCity = p ? (p.homecity || "") : "";
    const eq = (a, b) => !!a && !!b && a.toLowerCase() === b.toLowerCase();
    const canBreak = eq(homeCity, _botState.city || "");
    const canHack  = canBreak && eq(homeCity, _botState.home_city || "");

    actions.push(["pickpocket", "Pickpocket"], ["mugging", "Mug"]);
    if (canHack)  actions.push(["hack", "Hack"]);
    if (canBreak) actions.push(["breaking", "Break & Enter"]);
  }
  actions.push(["transfer", "Transfer Money"], ["message", "Send Message"]);

  const p       = _plOccByName()[username.toLowerCase()];
  const nameCol = p ? _careerColor(p.occupation) : _CAREER_COLORS["Other"];
  const el = document.createElement("div");
  if (mode === "profile") {
    const row = (k, v) => v ? `<div class="pl-act-row"><span>${k}</span><b>${escHtml(v)}</b></div>` : "";
    const rel = _plRelations[username.toLowerCase()];
    const relHtml = rel === "opps" ? `<span class="pl-rel pl-rel-opps">Opp</span>`
                  : rel === "friendly" ? `<span class="pl-rel pl-rel-friendly">Friendly</span>` : "";
    const rowsHtml = p
      ? row("City", p.homecity || "?") + row("Job", p.occupation || "?") + row("Rank", p.rank || "?") +
        row("Crew", p.crew_name) + row("Group", p.group_name || p.group) +
        row("Where", _ACTIVE_WHERE_LABEL[groupKey])
      : `<div class="pl-act-row pl-act-unknown">Not in player DB</div>`;
    const avatarHtml = (p && p.pic_url)
      ? `<img class="pl-act-avatar" src="/api/player_image/${encodeURIComponent(username)}" alt=""
              onerror="this.style.display='none'">`
      : "";
    el.className = "pl-act-menu pl-profile-box";
    el.innerHTML =
      `<div class="pl-act-menu-top">${avatarHtml}<div class="pl-act-menu-head" style="color:${nameCol}">${escHtml(username)}</div>${relHtml}</div>` +
      `<div class="pl-act-details">${rowsHtml}</div>`;
  } else {
    el.className = "pl-act-menu pl-act-dropdown";
    el.innerHTML =
      actions.map(([kind, label]) =>
        `<button class="pl-act-btn" onclick="plDoInteract('${kind}', ${escJsStr(username)})">${escHtml(label)}</button>`
      ).join("") +
      `<div class="pl-act-result" style="display:none"></div>`;
  }
  document.body.appendChild(el);
  _actMenuEl = el;

  const pad  = 8;
  const rect = el.getBoundingClientRect();
  let x = ev.clientX, y = ev.clientY + 6;
  // Actions drop down from the Act button itself, right edges lined up.
  const anchor = mode === "actions" && ev.currentTarget && ev.currentTarget.getBoundingClientRect
    ? ev.currentTarget.getBoundingClientRect() : null;
  if (anchor && anchor.width) {
    x = anchor.right - rect.width;
    y = anchor.bottom + 4;
    if (y + rect.height + pad > window.innerHeight) y = anchor.top - rect.height - 4;
  }
  if (x + rect.width  + pad > window.innerWidth)  x = window.innerWidth  - rect.width  - pad;
  if (y + rect.height + pad > window.innerHeight) y = ev.clientY - rect.height - 6;
  el.style.left = Math.max(pad, x) + "px";
  el.style.top  = Math.max(pad, y) + "px";
}

function plCloseActMenu() {
  if (_actMenuEl) { _actMenuEl.remove(); _actMenuEl = null; }
}

document.addEventListener("click", e => {
  if (_actMenuEl && !_actMenuEl.contains(e.target)) plCloseActMenu();
});

// Opens the Comms "New Message" box addressed to this player.
function plMessage(username) {
  plCloseActMenu();
  commsShowCompose(username);
}

function plDoInteract(crime, username) {
  if (crime === "message") { plMessage(username); return; }
  if (!_actMenuEl) return;
  let amount = 0;
  if (crime === "transfer") {
    const val = prompt(`Transfer how much to ${username}?`, "1");
    if (val === null) return;
    amount = parseInt(String(val).replace(/[^0-9]/g, ""), 10) || 0;
    if (amount <= 0) return;
  }
  const resultEl = _actMenuEl.querySelector(".pl-act-result");
  const buttons  = _actMenuEl.querySelectorAll(".pl-act-btn");
  buttons.forEach(b => b.disabled = true);
  if (resultEl) {
    resultEl.style.display = "block";
    resultEl.className = "pl-act-result";
    resultEl.textContent = "Working…";
  }

  fetch("/api/interact", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ crime, target: username, amount }),
  })
    .then(r => r.json())
    .then(d => {
      if (resultEl) {
        resultEl.textContent = d.message || (d.ok ? "Done." : "Failed.");
        resultEl.classList.add(d.ok ? "pl-act-ok" : "pl-act-fail");
      }
      buttons.forEach(b => b.disabled = false);
    })
    .catch(() => {
      if (resultEl) { resultEl.textContent = "Request failed."; resultEl.classList.add("pl-act-fail"); }
      buttons.forEach(b => b.disabled = false);
    });
}

function _onlineStatus(username) {
  if (_botState.local_players.has(username)) return "local";
  if (_botState.online_players.has(username)) return "online";
  return "offline";
}

// ── Load & rebuild filters ────────────────────────────────────────────────────

function loadPlayers() {
  fetch("/api/players")
    .then(r => r.json())
    .then(data => {
      _plData   = (data.players || []).map(p => ({ ...p, group: p.group_name ?? p.group ?? "" }));
      _plGroups = data.groups || [];
      _plRelations = data.relations || {};
      _plHubManaged = !!data.hub_managed;
      _plApplyGroupsLock();
      plFilter();
      _plRenderGroupsTab(_plGroups);
      _updatePlayerPills();
      _plUpdateSummary();
      // Keep the auto-jail partner list current with the player DB.
      loadAutoJailPartners();
      populateLaunderContactSelect();
    })
    .catch(() => {});
}

function _plUpdateSummary() {
  const MAIN_CITIES = new Set(["Auckland", "Beirut", "Chicago"]);
  const cutoff = Date.now() - 3 * 24 * 3600 * 1000;
  const data = _plData || [];
  const total = data.filter(p => p.active && MAIN_CITIES.has(p.homecity)).length;
  const newPlayers = data.filter(p => p.born_at && new Date(p.born_at).getTime() >= cutoff).length;
  const deadPlayers = data.filter(p => !p.active && p.died_at && new Date(p.died_at).getTime() >= cutoff).length;
  const el = id => document.getElementById(id);
  if (el("pl-summary-total")) el("pl-summary-total").textContent = total;
  if (el("pl-summary-new")) el("pl-summary-new").textContent = newPlayers;
  if (el("pl-summary-dead")) el("pl-summary-dead").textContent = deadPlayers;
}

// ── Players table (player-hub DataTable, client mode) ────────────────────────
// Sort, multi-value filters with counts, search, column chooser and phone cards
// all come from DataTable. Clicking a row opens its edit panel underneath.

const _PL_STATUS_LABEL = { local: "Online (local)", online: "Online", offline: "Offline" };
const _PL_STATUS_ORDER = { local: 0, online: 1, offline: 2 };
let _plTable = null;

function _plStatusDot(username) {
  const st = _onlineStatus(username);
  if (st === "offline") return "";
  const color = st === "local" ? "#32cd32" : "#f0c040";
  return `<span class="pl-online-dot" title="${_PL_STATUS_LABEL[st]}" style="background:${color}"></span>`;
}

function _plEnsureTable() {
  if (_plTable) return _plTable;
  const host = document.getElementById("pl-dt");
  if (!host || typeof DataTable === "undefined") return null;
  _plTable = new DataTable(host, {
    id: "players",
    columns: [
      {key: "online_status", label: "Online", cls: "pl-col-dot",
       value: p => _onlineStatus(p.username), filterLabel: v => _PL_STATUS_LABEL[v] || v,
       sortValue: p => _PL_STATUS_ORDER[_onlineStatus(p.username)], search: false,
       render: p => _plStatusDot(p.username)},
      {key: "username", label: "Name", title: true, filter: false,
       render: p => `<span class="pl-chevron">${_plExpanded[p.username] ? "▾" : "▸"}</span> ${escHtml(p.username)}`},
      {key: "alias", label: "Alias"},
      {key: "rank", label: "Rank"},
      {key: "occupation", label: "Occupation"},
      {key: "career_group", label: "Career", value: p => _careerGroup(p.occupation)},
      {key: "homecity", label: "City"},
      {key: "group", label: "Group",
       render: p => {
         if (!p.group) return "";
         const color = _plGroupColorMap()[p.group] || "#888";
         return `<span class="pl-group-badge" style="background:${color}">${escHtml(p.group)}</span>`;
       }},
      {key: "tags", label: "Tags", hidden: true, value: p => (p.tags || []).join(", "),
       render: p => (p.tags || []).map(t => `<span class="pl-tag">${escHtml(t)}</span>`).join(" ")},
      {key: "character_age", label: "Age", type: "number", filter: false, search: false,
       value: p => p.character_age || null, render: p => p.character_age ? _fmtAge(p.character_age) : ""},
      {key: "jail_age", label: "Jail Age", type: "number", filter: false, search: false,
       value: p => p.jail_age || null, render: p => p.jail_age ? _fmtAge(p.jail_age) : ""},
    ],
    noun: "players", nounOne: "player",
    searchPlaceholder: "Search name, alias, rank, city…",
    defaultSort: [{key: "username", dir: "asc"}],
    columnChooser: true,
    perPage: 100,
    emptyText: "No players yet. Use Refresh to load the player list.",
    rowClass: p => _plExpanded[p.username] ? "pl-row-expanded" : "",
    onRowClick: p => plToggleRow(p.username),
    afterRender: rows => {
      // Put each open player's edit panel directly under its row.
      const span = _plTable ? _plTable._orderedCols().length : 1;
      rows.forEach((p, i) => {
        if (!_plExpanded[p.username]) return;
        const tr = host.querySelector(`tbody tr[data-i="${i}"]`);
        if (tr) tr.insertAdjacentHTML("afterend",
          `<tr class="pl-detail-row"><td colspan="${span}"><div class="pl-detail" id="pldetail-${escHtml(p.username)}">${_plDetailHtml(p)}</div></td></tr>`);
      });
    },
  });
  return _plTable;
}

function plFilter() {
  const t = _plEnsureTable();
  if (!t) return;
  const activeOnly = document.getElementById("pl-filter-active")?.checked ?? true;
  t.setRows(activeOnly ? _plData.filter(p => p.active) : _plData);
}

function _plRenderTable() {
  if (_plTable) _plTable.render();
}

function plToggleRow(username) {
  _plExpanded[username] = !_plExpanded[username];
  _plRenderTable();
}

function _plDetailHtml(p) {
  const histId    = `plhist-${p.username}`;
  const groupOpts = _plGroups.map(g =>
    `<option value="${escHtml(g.name)}" ${p.group===g.name?'selected':''}>${escHtml(g.name)}</option>`
  ).join("");
  return `
<div class="pl-detail-grid">
  <div class="pl-detail-item"><span class="pl-detail-label">Status</span>${p.active?"Active":"Inactive"}</div>
  <div class="pl-detail-item">
    <span class="pl-detail-label">Alias</span>
    <input type="text" value="${escHtml(p.alias||'')}" onchange="plSetField(${escJsStr(p.username)}, 'alias', this.value)" onclick="event.stopPropagation()" style="width:120px" class="pl-filter-input" ${_plHubManaged ? 'disabled title="Managed on Player Hub"' : ''}>
  </div>
  <div class="pl-detail-item"><span class="pl-detail-label">Character Age</span>${_fmtAge(p.character_age||0)}</div>
  <div class="pl-detail-item"><span class="pl-detail-label">Jail Age</span>${_fmtAge(p.jail_age||0)}</div>
  <div class="pl-detail-item">
    <span class="pl-detail-label">Group</span>
    <select onchange="plSetGroup(${escJsStr(p.username)}, this.value, this)" onclick="event.stopPropagation()"
      ${_plHubManaged ? 'disabled title="Managed on Player Hub"' : ''}>
      <option value="">— none —</option>${groupOpts}
    </select>
  </div>
</div>
${p.scraped_at ? `<div class="pl-detail-grid" style="margin-top:6px">
  <div class="pl-detail-item"><span class="pl-detail-label">Sex</span>${escHtml(p.sex||"—")}</div>
  <div class="pl-detail-item"><span class="pl-detail-label">Wealth</span>${escHtml(p.wealth||"—")}</div>
  <div class="pl-detail-item"><span class="pl-detail-label">Scripting</span>${escHtml(p.scripting||"—")}</div>
</div>` : ''}
<button class="btn-secondary" id="plupdate-${escHtml(p.username)}" style="margin-top:6px"
        onclick="plUpdatePlayer(${escJsStr(p.username)}, this); event.stopPropagation()">Update</button>
<div class="pl-detail-item" style="margin-top:6px">
  <span class="pl-detail-label">Notes</span>
  <textarea rows="3" style="max-width:400px;width:100%;resize:vertical;font-size:0.85rem" class="pl-filter-input"
    onclick="event.stopPropagation()"
    onchange="plSetField(${escJsStr(p.username)}, 'notes', this.value)" ${_plHubManaged ? 'disabled title="Managed on Player Hub"' : ''}>${escHtml(p.notes||'')}</textarea>
</div>
<div class="pl-history-toggle" onclick="plLoadHistory(${escJsStr(p.username)}, '${histId}', this); event.stopPropagation()">
  ▸ Show Career History
</div>
<div id="${histId}" style="display:none"></div>`;
}

function plUpdatePlayer(username, btn) {
  if (!_botRunning) { alert("Bot is not running."); return; }
  const prevScrapedAt = (_plData.find(p => p.username === username) || {}).scraped_at;
  if (btn) { btn.disabled = true; btn.textContent = "Updating…"; }
  fetch(`/players/${encodeURIComponent(username)}/scrape`, {method: "POST"})
    .then(r => r.json())
    .then(d => {
      if (d.error) {
        alert(d.error);
        if (btn) { btn.disabled = false; btn.textContent = "Update"; }
        return;
      }
      _plPollForScrapeUpdate(username, prevScrapedAt, btn, 0);
    })
    .catch(() => { if (btn) { btn.disabled = false; btn.textContent = "Update"; } });
}

function _plPollForScrapeUpdate(username, prevScrapedAt, btn, attempt) {
  fetch("/api/players").then(r => r.json()).then(d => {
    const players = d.players || [];
    const p = players.find(pl => pl.username === username);
    const updated = p && p.scraped_at && p.scraped_at !== prevScrapedAt;
    if (updated || attempt >= 15) {
      loadPlayers();
      return;
    }
    setTimeout(() => _plPollForScrapeUpdate(username, prevScrapedAt, btn, attempt + 1), 2000);
  }).catch(() => {
    if (btn) { btn.disabled = false; btn.textContent = "Update"; }
  });
}

function plLoadHistory(username, containerId, toggleEl) {
  const container = document.getElementById(containerId);
  if (!container) return;
  if (container.style.display !== "none") {
    container.style.display = "none";
    if (toggleEl) toggleEl.textContent = "▸ Show Career History";
    return;
  }
  if (container.dataset.loaded) {
    container.style.display = "block";
    if (toggleEl) toggleEl.textContent = "▾ Hide Career History";
    return;
  }
  container.innerHTML = '<p style="color:var(--muted);padding:8px">Loading…</p>';
  container.style.display = "block";
  if (toggleEl) toggleEl.textContent = "▾ Hide Career History";
  fetch(`/api/players/${encodeURIComponent(username)}/history`)
    .then(r => r.json())
    .then(resp => {
      const rows = resp.history ?? resp;
      if (!rows.length) {
        container.innerHTML = '<p style="color:var(--muted);padding:8px">No history.</p>';
        return;
      }
      container.innerHTML = `
<table class="pl-history-table">
  <thead><tr><th>Occupation</th><th>Rank</th><th>City</th><th>Date</th></tr></thead>
  <tbody>${rows.map(r => `<tr>
    <td>${escHtml(r.occupation||"")}</td><td>${escHtml(r.rank||"")}</td>
    <td>${escHtml(r.homecity||"")}</td><td>${escHtml((r.ts||"").replace(/^\d{4}-/,"").replace(/T/," ").replace(/:\d{2}Z$/,""))}</td>
  </tr>`).join("")}</tbody>
</table>`;
      container.dataset.loaded = "1";
    })
    .catch(() => { container.innerHTML = '<p style="color:var(--muted);padding:8px">Failed to load.</p>'; });
}

// ── Births and Deaths ─────────────────────────────────────────────────────────

let _plBDSort = { col: "event_date", asc: false };
let _plBDExpanded = {};

function plBDSort(col) {
  if (_plBDSort.col === col) _plBDSort.asc = !_plBDSort.asc;
  else { _plBDSort.col = col; _plBDSort.asc = true; }
  plRenderBirthsDeaths();
}

function plRenderBirthsDeaths() {
  const tbody = document.getElementById("pl-bd-tbody");
  if (!tbody) return;
  const periodDays = parseInt(document.getElementById("pl-bd-filter-period")?.value || "0", 10);
  const cutoff = periodDays > 0 ? Date.now() - periodDays * 24 * 3600 * 1000 : 0;

  const search = (document.getElementById("pl-bd-search")?.value || "").toLowerCase();
  const rankF  = document.getElementById("pl-bd-filter-rank")?.value || "";
  const occF   = document.getElementById("pl-bd-filter-occupation")?.value || "";
  const cityF  = document.getElementById("pl-bd-filter-homecity")?.value || "";
  const typeF  = document.getElementById("pl-bd-filter-type")?.value || "";

  let rows = [];
  (_plData || []).forEach(p => {
    if (search && !p.username.toLowerCase().includes(search)) return;
    if (rankF && p.rank !== rankF) return;
    if (occF  && p.occupation !== occF) return;
    if (cityF && p.homecity !== cityF) return;

    const isDead = !p.active && p.died_at && new Date(p.died_at).getTime() >= cutoff;
    const isBorn = p.born_at && new Date(p.born_at).getTime() >= cutoff;

    if (isDead && typeF !== "birth") {
      rows.push({ ...p, _type: "death", _event_date: p.died_at });
    }
    if (isBorn && typeF !== "death") {
      rows.push({ ...p, _type: "birth", _event_date: p.born_at });
    }
  });

  _plPopulateBDFilters(rows);

  const { col, asc } = _plBDSort;
  rows.sort((a, b) => {
    let av, bv;
    if (col === "event_date") { av = new Date(a._event_date).getTime(); bv = new Date(b._event_date).getTime(); }
    else if (col === "character_age") { av = a.character_age || 0; bv = b.character_age || 0; }
    else { av = (a[col] || "").toLowerCase(); bv = (b[col] || "").toLowerCase(); }
    if (typeof av === "number") return asc ? av - bv : bv - av;
    return asc ? av.localeCompare(bv) : bv.localeCompare(av);
  });

  document.querySelectorAll("#pl-bd-table .pl-sort-icon").forEach(el => { el.textContent = "↕"; el.classList.remove("pl-th-sorted"); });
  const icon = document.getElementById(`pl-bd-icon-${col}`);
  if (icon) { icon.textContent = asc ? "▲" : "▼"; icon.classList.add("pl-th-sorted"); }

  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="6" style="padding:12px;color:var(--text-muted);text-align:center">No births or deaths${periodDays > 0 ? ` in the last ${periodDays} days` : ""}.</td></tr>`;
    return;
  }

  const colorMap = _plGroupColorMap();
  tbody.innerHTML = rows.map(p => {
    const isDeath = p._type === "death";
    const eventDate = new Date(p._event_date).toLocaleString();
    const eventLabel = isDeath ? "Died" : "Born";
    const rowKey = p.username + "_" + p._type;
    const expanded = _plBDExpanded[rowKey];
    const groupCell = p.group
      ? `<span class="pl-group-badge" style="background:${colorMap[p.group]||'#888'}">${escHtml(p.group)}</span>`
      : "";
    const rowStyle = isDeath ? 'color:#f87171' : '';
    const rows2 = [`<tr class="pl-data-row${expanded?' pl-row-expanded':''}" onclick="_plBDToggle(${escJsStr(rowKey)})" style="cursor:pointer;${rowStyle}">
      <td><span class="pl-chevron">${expanded?'▾':'▸'}</span> ${escHtml(p.username)} ${groupCell}</td>
      <td>${escHtml(p.rank||"—")}</td>
      <td>${escHtml(p.occupation||"—")}</td>
      <td>${escHtml(p.homecity||"—")}</td>
      <td style="white-space:nowrap;font-size:11px">${p.character_age ? _fmtAge(p.character_age) : "—"}</td>
      <td style="white-space:nowrap">${escHtml(eventLabel)}: ${escHtml(eventDate)}</td>
    </tr>`];
    if (expanded) rows2.push(`<tr class="pl-detail-row"><td colspan="6"><div class="pl-detail">${_plDetailHtml(p)}</div></td></tr>`);
    return rows2.join("");
  }).join("");
}

function _plBDToggle(key) {
  _plBDExpanded[key] = !_plBDExpanded[key];
  plRenderBirthsDeaths();
}

function _plPopulateBDFilters(source) {
  const uniq = col => [...new Set(source.map(p => p[col] || "").filter(Boolean))].sort();
  [
    { id: "pl-bd-filter-rank",       col: "rank" },
    { id: "pl-bd-filter-occupation", col: "occupation" },
    { id: "pl-bd-filter-homecity",   col: "homecity" },
  ].forEach(({ id, col }) => {
    const sel = document.getElementById(id);
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = `<option value="">All</option>` + uniq(col).map(v => `<option value="${escHtml(v)}">${escHtml(v)}</option>`).join("");
    if (cur && [...sel.options].some(o => o.value === cur)) sel.value = cur;
  });
}

function plRenderRecentDead() { plRenderBirthsDeaths(); }
function plRenderRecentBorn() { plRenderBirthsDeaths(); }

// ── Top Jobs tab ─────────────────────────────────────────────────────────────

function plLoadTopJobs() {
  const container = document.getElementById("pl-topjobs-content");
  if (!container) return;
  container.innerHTML = '<p style="padding:12px;color:var(--text-muted);text-align:center">Loading…</p>';
  fetch("/api/players/top_jobs")
    .then(r => r.json())
    .then(data => {
      const holders = data.holders || [];
      const jobs = data.jobs || [];
      // Group by city
      const cities = {};
      holders.forEach(h => {
        const city = h.homecity || "Unknown";
        if (!cities[city]) cities[city] = {};
        cities[city][h.occupation] = h;
      });
      const cityNames = Object.keys(cities).sort();
      if (!cityNames.length) {
        container.innerHTML = '<p style="padding:12px;color:var(--text-muted);text-align:center">No top job holders found in player database.</p>';
        return;
      }
      let html = '<div style="display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(340px,1fr))">';
      cityNames.forEach(city => {
        html += `<div style="background:var(--surface2);border:1px solid var(--border);border-radius:8px;padding:12px 16px">
          <h3 style="margin:0 0 10px;font-size:1rem;color:var(--accent)">${escHtml(city)}</h3>
          <table style="width:100%;font-size:0.85rem;border-collapse:collapse">
            <thead><tr style="border-bottom:1px solid var(--border)">
              <th style="text-align:left;padding:4px 6px;color:var(--text-muted);font-weight:500">Job</th>
              <th style="text-align:left;padding:4px 6px;color:var(--text-muted);font-weight:500">Holder</th>
              <th style="text-align:left;padding:4px 6px;color:var(--text-muted);font-weight:500">Duration</th>
            </tr></thead><tbody>`;
        jobs.forEach(job => {
          const h = cities[city][job];
          const expandId = `tjexp-${escHtml(city)}-${escHtml(job)}`.replace(/\s+/g, '_');
          if (h) {
            const since = h.duration_secs != null ? _topJobDuration(h.duration_secs) : "—";
            html += `<tr style="border-bottom:1px solid var(--border);cursor:pointer" onclick="_tjToggleCareer('${expandId}', ${escJsStr(job)}, ${escJsStr(city)})">
              <td style="padding:4px 6px">${escHtml(job)}</td>
              <td style="padding:4px 6px;font-weight:500">${escHtml(h.username)}</td>
              <td style="padding:4px 6px;color:var(--text-muted);white-space:nowrap">${since}</td>
            </tr>
            <tr id="${expandId}" style="display:none"><td colspan="3" style="padding:0"></td></tr>`;
          } else {
            html += `<tr style="border-bottom:1px solid var(--border)">
              <td style="padding:4px 6px">${escHtml(job)}</td>
              <td style="padding:4px 6px;color:var(--text-muted)">Vacant</td>
              <td style="padding:4px 6px"></td>
            </tr>`;
          }
        });
        html += '</tbody></table></div>';
      });
      html += '</div>';
      container.innerHTML = html;
    })
    .catch(() => {
      container.innerHTML = '<p style="padding:12px;color:var(--error);text-align:center">Failed to load top jobs.</p>';
    });
}

function _topJobDuration(secs) {
  if (secs == null || secs < 0) return "—";
  const days = Math.floor(secs / 86400);
  const hours = Math.floor((secs % 86400) / 3600);
  if (days < 1) return hours + "h";
  return days + "d " + hours + "h";
}

function _tjToggleCareer(expandId, occupation, city) {
  const row = document.getElementById(expandId);
  if (!row) return;
  if (row.style.display !== 'none') { row.style.display = 'none'; return; }
  const cell = row.querySelector('td');
  cell.innerHTML = '<div style="padding:4px 6px 8px;color:var(--text-muted);font-size:0.8rem">Loading…</div>';
  row.style.display = '';
  fetch(`/api/players/career_group?occupation=${encodeURIComponent(occupation)}&city=${encodeURIComponent(city)}`)
    .then(r => r.json())
    .then(data => {
      const players = data.players || [];
      if (!players.length) {
        cell.innerHTML = '<div style="padding:4px 6px 8px 20px;color:var(--text-muted);font-size:0.8rem">No other players in this career path.</div>';
        return;
      }
      let html = '<div style="padding:2px 6px 8px 20px;font-size:0.8rem">';
      players.forEach(p => {
        html += `<div style="padding:2px 0"><span style="color:var(--text-muted)">${escHtml(p.occupation)}</span> — <span style="font-weight:500">${escHtml(p.username)}</span></div>`;
      });
      html += '</div>';
      cell.innerHTML = html;
    })
    .catch(() => { cell.innerHTML = '<div style="padding:4px 6px 8px 20px;color:var(--error);font-size:0.8rem">Failed to load.</div>'; });
}

// ── Assignments & groups ──────────────────────────────────────────────────────

function plSetField(username, field, value) {
  fetch("/players/set_field", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({username, field, value}),
  }).then(() => {
    const p = _plData.find(x => x.username === username);
    if (p) p[field] = value;
    _plRenderTable();
  }).catch(() => {});
}

function plSetGroup(username, group, el) {
  fetch("/players/set_group", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({username, group}),
  }).then(() => {
    const p = _plData.find(x => x.username === username);
    if (p) p.group = group;
    _plRenderTable();
  }).catch(() => {});
}

// ── Refresh & import ──────────────────────────────────────────────────────────

function loadAutoJailPartners() {
  const sel = document.getElementById("auto_jail_partner");
  if (!sel) return;
  const current = sel.dataset.current || sel.value || "";
  fetch("/jail/partner_candidates")
    .then(r => r.json())
    .then(d => {
      const names = d.partners || [];
      // Keep the saved partner selectable even if not in the current candidate list.
      if (current && !names.includes(current)) names.unshift(current);
      const opts = ['<option value="">— none —</option>']
        .concat(names.map(n => `<option value="${escHtml(n)}"${n === current ? " selected" : ""}>${escHtml(n)}</option>`));
      sel.innerHTML = opts.join("");
      sel.value = current;
    })
    .catch(() => {});
}

function triggerAutoJailCheck() {
  const btn = document.getElementById("auto-jail-check-btn");
  const status = document.getElementById("auto-jail-check-status");
  if (btn) btn.disabled = true;
  if (status) status.textContent = "Checking…";
  fetch("/jail/auto_jail_check", {method: "POST"})
    .then(r => r.json())
    .then(d => {
      if (status) status.textContent = d.ok ? "Triggered — see activity log." : (d.error || "Failed.");
    })
    .catch(() => { if (status) status.textContent = "Request failed."; })
    .finally(() => { setTimeout(() => { if (btn) btn.disabled = false; }, 2000); });
}

function plRefresh() {
  const btn    = document.getElementById("pl-refresh-btn");
  const status = document.getElementById("pl-refresh-status");
  if (btn) { btn.disabled = true; btn.textContent = "Refreshing…"; }
  if (status) status.textContent = "";
  fetch("/players/refresh", {method: "POST"})
    .then(r => r.json())
    .then(d => {
      if (btn) { btn.disabled = false; btn.textContent = "Refresh"; }
      if (d.error) { if (status) status.textContent = d.error; return; }
      loadPlayers();
    })
    .catch(() => {
      if (btn) { btn.disabled = false; btn.textContent = "Refresh"; }
      if (status) status.textContent = "Refresh failed.";
    });
}

// ── Groups tab ────────────────────────────────────────────────────────────────

let _plGroupExpanded = {};

function _plColorSelect(selected, onchange) {
  const opts = [
    ["#e74c3c","Red"],["#e67e22","Orange"],["#f1c40f","Yellow"],
    ["#2ecc71","Green"],["#3498db","Blue"],["#9b59b6","Purple"],
    ["#e91e8c","Pink"],["#1abc9c","Teal"],["#aaaaaa","Light Grey"],["#555555","Dark Grey"],
  ].map(([v,l]) => `<option value="${v}" ${selected===v?'selected':''}>&#9679; ${l}</option>`).join("");
  return `<select class="pl-filter-input pl-color-select" style="--pl-sel-color:${selected||'#3498db'}"
    onchange="${onchange};this.style.setProperty('--pl-sel-color',this.value)">${opts}</select>`;
}

function _plRenderGroupsTab(groups) {
  const tbody = document.getElementById("pl-groups-tbody");
  if (!tbody) return;
  if (!groups || !groups.length) {
    tbody.innerHTML = `<tr><td colspan="5" style="padding:12px;color:var(--muted);text-align:center">No groups yet.</td></tr>`;
    return;
  }

  const TRASH = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4h6v2"/></svg>`;
  const EDIT  = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/></svg>`;

  const rows = [];
  groups.forEach(g => {
    const typeSel = ["neutral","friendly","enemy"].map(v =>
      `<option value="${v}" ${g.type===v?'selected':''}>${v.charAt(0).toUpperCase()+v.slice(1)}</option>`).join("");
    const colorSel = _plColorSelect(g.color, `plUpdateGroupColor(${escJsStr(g.name)}, this.value)`);
    const expanded = _plGroupExpanded[g.name];

    rows.push(`<tr class="pl-data-row${expanded?' pl-row-expanded':''}" onclick="plToggleGroup(${escJsStr(g.name)})" style="cursor:pointer">
      <td><span class="pl-chevron">${expanded?'▾':'▸'}</span> ${escHtml(g.name)}</td>
      <td onclick="event.stopPropagation()">
        <select class="pl-filter-input" onchange="plUpdateGroupType(${escJsStr(g.name)}, this.value)">${typeSel}</select>
      </td>
      <td onclick="event.stopPropagation()">${colorSel}</td>
      <td>${g.member_count||0}</td>
      <td style="white-space:nowrap">${_plHubManaged ? "" : `
        <button class="pl-icon-btn" title="Edit group" onclick="event.stopPropagation();plOpenEditGroupModal(${escJsStr(g.name)})">${EDIT}</button>
        <button class="pl-icon-btn pl-icon-btn-danger" title="Delete group" onclick="event.stopPropagation();plOpenDeleteModal(${escJsStr(g.name)})">${TRASH}</button>`}
      </td>
    </tr>`);

    if (expanded) {
      rows.push(`<tr class="pl-detail-row"><td colspan="5">
        <div class="pl-detail" id="plgdetail-${escHtml(g.name)}">
          <div id="plgmembers-${escHtml(g.name)}" style="color:var(--muted);font-size:0.83rem">Loading…</div>
        </div>
      </td></tr>`);
    }
  });
  tbody.innerHTML = rows.join("");
  if (_plHubManaged) {
    tbody.querySelectorAll("select").forEach(el => {
      el.disabled = true;
      el.title = "Managed on Player Hub";
    });
  }
  groups.forEach(g => { if (_plGroupExpanded[g.name]) _plLoadGroupMembers(g.name); });
}



function _plApplyGroupsLock() {
  const toolbar = document.getElementById("pl-group-create-toolbar");
  const note = document.getElementById("pl-groups-locked-note");
  if (toolbar) toolbar.style.display = _plHubManaged ? "none" : "";
  if (note) note.style.display = _plHubManaged ? "" : "none";
}

function plToggleGroup(name) {
  _plGroupExpanded[name] = !_plGroupExpanded[name];
  _plRenderGroupsTab(_plGroups);
}

function _plLoadGroupMembers(groupName) {
  const container = document.getElementById(`plgmembers-${groupName}`);
  if (!container) return;
  fetch(`/api/players/group/${encodeURIComponent(groupName)}`)
    .then(r => r.json())
    .then(data => {
      // Re-query — table may have been re-rendered while fetch was in flight
      const el = document.getElementById(`plgmembers-${groupName}`);
      if (!el) return;
      const members = (data.players || []).map(p => ({ ...p, group: p.group_name ?? "" }));
      if (!members.length) {
        el.innerHTML = '<p style="color:var(--muted);padding:4px 0">No members.</p>';
        return;
      }
      const colorMap = _plGroupColorMap();
      el.innerHTML = `<table class="pl-history-table" style="width:100%">
        <thead><tr>
          <th>Name</th><th>Rank</th><th>Occupation</th><th>City</th>
        </tr></thead>
        <tbody>${members.map(p => {
          return `<tr>
            <td>${escHtml(p.username)}</td>
            <td>${escHtml(p.rank||"—")}</td>
            <td>${escHtml(p.occupation||"—")}</td>
            <td>${escHtml(p.homecity||"—")}</td>
          </tr>`;
        }).join("")}</tbody>
      </table>`;
    })
    .catch(() => {
      const el = document.getElementById(`plgmembers-${groupName}`);
      if (el) el.innerHTML = '<p style="color:var(--muted)">Failed to load.</p>';
    });
}

function plCreateGroup() {
  const nameEl  = document.getElementById("pl-new-group-name");
  const typeEl  = document.getElementById("pl-new-group-type");
  const colorEl = document.getElementById("pl-new-group-color");
  const errEl   = document.getElementById("pl-group-create-error");
  const name    = nameEl?.value.trim();
  const color   = colorEl?.value || "#3498db";
  const type    = typeEl?.value || "neutral";
  if (!name) return;
  fetch("/players/groups/create", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({name, color, group_type: type}),
  }).then(r => r.json())
    .then(d => {
      if (!d.ok) { if (errEl) errEl.textContent = d.error || "Error"; return; }
      if (errEl) errEl.textContent = "";
      if (nameEl) nameEl.value = "";
      loadPlayers();
    })
    .catch(() => {});
}

// ── Delete modal ──────────────────────────────────────────────────────────────
function plOpenDeleteModal(name) {
  const modal = document.getElementById("pl-delete-modal");
  const msg   = document.getElementById("pl-delete-modal-msg");
  const btn   = document.getElementById("pl-delete-modal-confirm");
  if (!modal) return;
  msg.textContent = `Are you sure you want to delete "${name}"? This cannot be undone.`;
  btn.onclick = () => {
    fetch("/players/groups/delete", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({name}),
    }).then(() => { plCloseDeleteModal(); loadPlayers(); }).catch(() => {});
  };
  modal.style.display = "flex";
}
function plCloseDeleteModal() {
  const m = document.getElementById("pl-delete-modal");
  if (m) m.style.display = "none";
}

// ── Edit group modal ──────────────────────────────────────────────────────────
let _plEditGroupOriginalName = "";

function plOpenEditGroupModal(groupName) {
  const modal   = document.getElementById("pl-editgroup-modal");
  const nameEl  = document.getElementById("pl-editgroup-name");
  const colorEl = document.getElementById("pl-editgroup-color");
  const membersEl = document.getElementById("pl-editgroup-members");
  const resultEl  = document.getElementById("pl-editgroup-result");
  const btn     = document.getElementById("pl-editgroup-confirm");
  if (!modal) return;

  _plEditGroupOriginalName = groupName;
  const g = _plGroups.find(x => x.name === groupName);
  if (nameEl) nameEl.value = groupName;
  if (colorEl && g) {
    colorEl.value = g.color || "#3498db";
    colorEl.style.setProperty("--pl-sel-color", colorEl.value);
  }
  if (membersEl) membersEl.value = "Loading…";
  if (resultEl) resultEl.textContent = "";
  if (btn) btn.onclick = () => _plDoEditGroup(_plEditGroupOriginalName);

  modal.style.display = "flex";

  // Pre-fill members
  fetch(`/api/players/group/${encodeURIComponent(groupName)}`)
    .then(r => r.json())
    .then(data => {
      const names = (data.players || []).map(p => p.username);
      if (membersEl) membersEl.value = names.join("\n");
      setTimeout(() => nameEl?.select(), 50);
    })
    .catch(() => { if (membersEl) membersEl.value = ""; });
}

function plCloseEditGroupModal() {
  const m = document.getElementById("pl-editgroup-modal");
  if (m) m.style.display = "none";
}

function _plDoEditGroup(originalName) {
  const nameEl    = document.getElementById("pl-editgroup-name");
  const colorEl   = document.getElementById("pl-editgroup-color");
  const membersEl = document.getElementById("pl-editgroup-members");
  const resultEl  = document.getElementById("pl-editgroup-result");
  const btn       = document.getElementById("pl-editgroup-confirm");

  const newName = (nameEl?.value || "").trim();
  const newColor = colorEl?.value || "#3498db";
  const names = (membersEl?.value || "").split("\n").map(s => s.trim()).filter(Boolean);

  if (!newName) { if (resultEl) resultEl.textContent = "Name cannot be empty."; return; }
  if (btn) { btn.disabled = true; btn.textContent = "Saving…"; }

  const steps = [];

  // Rename if changed
  if (newName !== originalName) {
    steps.push(fetch("/players/groups/rename", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({old_name: originalName, new_name: newName}),
    }).then(r => {
      if (!r.ok) throw new Error("Rename failed (server " + r.status + ")");
      return r.json();
    }).then(d => {
      if (!d.ok) throw new Error(d.error || "Rename failed");
    }));
  }

  // Colour update
  const g = _plGroups.find(x => x.name === originalName);
  if (!g || newColor !== g.color) {
    steps.push(fetch("/players/groups/update_color", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({name: newName !== originalName ? newName : originalName, color: newColor}),
    }));
  }

  Promise.all(steps)
    .then(() => {
      // Set members — set everyone in textarea to this group; remove anyone currently in group but not in textarea
      const targetGroupName = newName !== originalName ? newName : originalName;
      const knownLower = new Map(_plData.map(p => [p.username.toLowerCase(), p.username]));
      const wantedLower = new Set(names.map(n => n.toLowerCase()));

      const g2 = _plGroups.find(x => x.name === originalName);
      // Current members come from _plData
      const currentMembers = _plData.filter(p => p.group === originalName).map(p => p.username);

      const toAdd    = names.map(n => knownLower.get(n.toLowerCase())).filter(Boolean);
      const toRemove = currentMembers.filter(u => !wantedLower.has(u.toLowerCase()));

      const memberOps = [
        ...toAdd.map(username => fetch("/players/set_group", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({username, group: targetGroupName}),
        })),
        ...toRemove.map(username => fetch("/players/set_group", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({username, group: ""}),
        })),
      ];
      return Promise.all(memberOps);
    })
    .then(() => {
      if (btn) { btn.disabled = false; btn.textContent = "Save"; }
      plCloseEditGroupModal();
      loadPlayers();
    })
    .catch(e => {
      if (btn) { btn.disabled = false; btn.textContent = "Save"; }
      if (resultEl) resultEl.textContent = String(e);
    });
}



function plUpdateGroupColor(name, color) {
  fetch("/players/groups/update_color", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({name, color}),
  }).then(() => {
    const g = _plGroups.find(x => x.name === name);
    if (g) g.color = color;
    _plRenderGroupsTab(_plGroups);
  }).catch(() => {});
}

function plUpdateGroupType(name, group_type) {
  fetch("/players/groups/update_type", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({name, group_type}),
  }).then(() => {
    const g = _plGroups.find(x => x.name === name);
    if (g) g.type = group_type;
  }).catch(() => {});
}

// ── Notifications tab ────────────────────────────────────────────────────────

let _notifList = [];

function notifTabLoad() {
  fetch("/api/notifications")
    .then(r => r.json())
    .then(notifs => { _notifList = notifs; notifRender(); })
    .catch(() => {});
}

function notifRender() {
  const list = document.getElementById("notif-tab-list");
  const markAllBtn = document.getElementById("notif-mark-all-btn");
  if (!list) return;
  const unreadCount = _notifList.filter(n => n.status === "unread").length;
  if (markAllBtn) markAllBtn.disabled = unreadCount === 0;
  if (!_notifList.length) {
    list.innerHTML = '<p class="cj-empty">No notifications.</p>';
    return;
  }
  list.innerHTML = _notifList.map(n => {
    const unread = n.status === "unread";
    const extra = n.event_type === "warrants_outstanding"
      ? `<button class="btn-secondary" style="font-size:11px;padding:2px 8px;margin-top:6px" onclick="notifClearWarrantCooldown('${escHtml(n.id)}')">Clear Cooldown</button>`
      : "";
    return `
    <div class="notif-tab-item${unread ? " notif-tab-item-unread" : ""}">
      <div class="notif-tab-item-body">
        <span class="notif-tab-ts">${escHtml(n.ts)}</span>
        <span class="notif-tab-msg">${escHtml(n.message)}</span>
        ${extra}
      </div>
      <div class="notif-tab-item-actions">
        <button class="action-btn icon-btn" onclick="notifToggleRead('${escHtml(n.id)}')" title="${unread ? "Mark read" : "Mark unread"}">
          ${unread
            ? '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg>'
            : '<svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor" stroke="none"><circle cx="12" cy="12" r="6"/></svg>'}
        </button>
        <button class="action-btn icon-btn" onclick="notifDelete('${escHtml(n.id)}')" title="Delete">✕</button>
      </div>
    </div>`;
  }).join("");
}

function notifToggleRead(id) {
  fetch("/api/notifications/toggle_read", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({id}),
  }).then(() => notifTabLoad()).catch(() => {});
}

function notifDelete(id) {
  fetch("/api/notifications/delete", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({id}),
  }).then(() => notifTabLoad()).catch(() => {});
}

function notifMarkAllRead() {
  fetch("/api/notifications/mark_all_read", {method: "POST"})
    .then(() => notifTabLoad()).catch(() => {});
}

function notifClearWarrantCooldown(notifId) {
  fetch("/travel/clear-warrant-cooldown", {method: "POST"}).catch(() => {});
  notifDelete(notifId);
}

function _updateNotifIndicators(count) {
  const tabBtn = document.querySelector('.main-tab[data-section="s-notifications"]');
  if (tabBtn) {
    tabBtn.title = count > 0 ? `Notifications (${count})` : "Notifications";
    let mobileBadge = tabBtn.querySelector(".notif-count-badge");
    if (!mobileBadge) {
      mobileBadge = document.createElement("span");
      mobileBadge.className = "notif-count-badge";
      tabBtn.querySelector(".main-tab-icon")?.insertAdjacentElement("afterend", mobileBadge);
    }
    mobileBadge.textContent = count > 4 ? "5+" : String(count);
    mobileBadge.classList.toggle("has-count", count > 0);
  }
  _notifTitleCount = count;
  _updateDocTitle();
}

// Browser title: "(unread) Character · OpenBot".
let _notifTitleCount = 0;
function _updateDocTitle() {
  const base = _commsOwnName ? `${_commsOwnName} · OpenBot` : "OpenBot";
  document.title = _notifTitleCount > 0 ? `(${_notifTitleCount}) ${base}` : base;
}

// Notification settings: folding groups with an "N of M on" count and an
// All on / All off button in each header.
function _notifGroupRefresh(group) {
  const boxes = [...group.querySelectorAll('input[id^="notif_"]')];
  const on = boxes.filter(b => b.checked).length;
  group.querySelector(".nf-count").textContent = `${on} of ${boxes.length} on`;
  group.querySelector(".nf-all").textContent = on === boxes.length ? "All off" : "All on";
}

function notifGroupChanged(el) {
  const group = el.closest(".nf-group");
  if (group) _notifGroupRefresh(group);
  autoSave();
}

function notifGroupAll(ev, btn) {
  ev.preventDefault();   // don't fold/unfold the group
  ev.stopPropagation();
  const group = btn.closest(".nf-group");
  const boxes = [...group.querySelectorAll('input[id^="notif_"]')];
  const target = !boxes.every(b => b.checked);
  boxes.forEach(b => { b.checked = target; });
  _notifGroupRefresh(group);
  autoSave();
}

document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".nf-group").forEach(_notifGroupRefresh);
});

function _collectNotifSettings() {
  const out = {};
  document.querySelectorAll('input[id^="notif_"]').forEach(el => {
    out[el.id] = el.checked;
  });
  return out;
}

function navigateTo(url) {
  fetch("/navigate", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({url}),
  })
    .then(r => r.json())
    .then(d => { if (d.error) alert(d.error); })
    .catch(e => alert(String(e)));
}

let _profileLoading = false;
function loadProfile() {
  const el = document.getElementById("profile-content");
  if (!el || _profileLoading) return;
  _profileLoading = true;
  el.classList.add("profile-refreshing");
  fetch("/profile")
    .then(r => r.json())
    .then(d => {
      _profileLoading = false;
      el.classList.remove("profile-refreshing");
      if (d.error) { el.innerHTML = `<span class="error">${escHtml(d.error)}</span>`; return; }
      el.innerHTML = _renderProfile(d);
    })
    .catch(e => {
      _profileLoading = false;
      el.classList.remove("profile-refreshing");
      el.innerHTML = `<span class="error">${escHtml(String(e))}</span>`;
    });
}

let _profileActions = [];

function profileAction(i) {
  const a = _profileActions[i];
  if (!a) return;
  if (a.type === "sell") openSellOverlay(a.ctx);
  else if (a.type === "repair") openRepairOverlay(a.condition);
  else if (a.type === "apartment") openApartmentOverlay();
  else if (a.type === "dispose") openDisposeOverlay(a);
  else if (a.type === "weapon_link") _runWeaponLink(a);
  else { navigateTo(a.url); loadProfile(); }
}

function _profileBtn(label, action, cls) {
  _profileActions.push(action);
  return `<button class="profile-btn${cls ? " " + cls : ""}" onclick="profileAction(${_profileActions.length - 1})">${escHtml(label)}</button>`;
}

function _profileImg(key) {
  const img = key ? `<img src="/api/item_image/${encodeURIComponent(key)}" alt="" onerror="this.remove()">` : "";
  return `<div class="profile-item-img">${img}</div>`;
}

function _profileBar(pct, warn) {
  if (pct == null || isNaN(pct)) return "";
  const w = Math.max(0, Math.min(100, pct));
  return `<div class="profile-bar"><i class="${warn ? "warn" : ""}" style="width:${w}%"></i></div>`;
}

function _profileSection(title, extra) {
  return `<div class="profile-section-title profile-section-row"><span>${escHtml(title)}</span>${extra || ""}</div>`;
}

function _renderProfile(d) {
  const h = [];
  _profileActions = [];
  const row = (label, val) => `<div class="stat-item"><span class="stat-label">${escHtml(label)}</span><span class="stat-value">${escHtml(String(val || "—"))}</span></div>`;

  // Basic info
  h.push('<div class="stats-grid">');
  for (const k of ["Username","Occupation","Status","Current rank","Age","Creation time"]) {
    if (d[k] != null) h.push(row(k, d[k]));
  }
  h.push('</div>');

  // Bionics — one slot per body part, installed vs empty
  if (d.bionics && d.bionics.length) {
    const n = d.bionics.filter(b => b.installed).length;
    h.push('<hr class="stat-divider">');
    h.push(_profileSection("Bionics", `<span class="profile-count">${n} of ${d.bionics.length} installed</span>`));
    h.push('<div class="profile-bionics">');
    d.bionics.forEach(b => {
      const state = b.installed ? "Installed" : "Empty";
      h.push(`<div class="profile-bionic ${b.installed ? "installed" : "empty"}" title="Bionic ${escHtml(b.slot)}: ${b.installed ? "installed" : "not installed"}">`);
      h.push(_profileImg(b.img));
      h.push(`<span class="profile-bionic-name">${escHtml(b.slot)}</span><span class="profile-bionic-chip">${state}</span></div>`);
    });
    h.push('</div>');
  }

  // Weapons — grouped by slot type; Sell opens the sale dialog
  h.push('<hr class="stat-divider">');
  h.push(_profileSection("Weapons", `<button class="profile-btn danger" onclick="cancelWeaponSales(this)">Cancel sales</button>`));
  const weapons = d.weapons || [];
  if (!weapons.length) h.push('<div class="muted profile-empty">No weapons.</div>');
  const wgroups = {"On Hand": [], "Stash": [], "Vault": []};
  weapons.forEach(w => {
    const s = (w.slot || "").toLowerCase();
    if (s.includes("hand"))       wgroups["On Hand"].push(w);
    else if (s.includes("stash")) wgroups["Stash"].push(w);
    else                          wgroups["Vault"].push(w);
  });
  ["On Hand", "Stash", "Vault"].forEach(group => {
    if (!wgroups[group].length) return;
    h.push(`<div class="profile-weapon-group">${escHtml(group)}</div>`);
    wgroups[group].forEach(w => {
      const dm = String(w.durability || "").match(/(\d+)\s*\/\s*(\d+)/);
      const pct = dm && +dm[2] ? (100 * +dm[1] / +dm[2]) : null;
      h.push('<div class="profile-item-row">');
      h.push(_profileImg(w.img));
      h.push('<div class="profile-item-meta">');
      h.push(`<span class="profile-item-name">${escHtml(w.item || "")}`);
      if (w.slot) h.push(` <span class="profile-badge">${escHtml(w.slot)}</span>`);
      if (w.serial) h.push(` <span class="profile-badge">#${escHtml(w.serial)}</span>`);
      h.push('</span>');
      if (w.durability) h.push(`<span class="muted">Durability ${escHtml(w.durability)}</span>${_profileBar(pct, pct != null && pct < 40)}`);
      h.push('</div>');
      if (group !== "Vault" && w.actions && w.actions.length) {
        h.push('<div class="profile-item-actions">');
        w.actions.forEach(a => {
          if (a.label.toLowerCase() === "sell") {
            h.push(_profileBtn("Sell", {type: "sell", ctx: {kind: "weapon", name: w.item || "", url: a.url}}, "primary"));
          } else if (/action=dispose/i.test(a.url)) {
            h.push(_profileBtn(a.label, {type: "dispose", url: a.url, weapon: w.item || ""}));
          } else {
            h.push(_profileBtn(a.label, {type: "weapon_link", url: a.url, label: a.label, weapon: w.item || ""}));
          }
        });
        h.push('</div>');
      }
      h.push('</div>');
    });
  });

  // Vehicles
  if (d.vehicles && d.vehicles.length) {
    h.push('<hr class="stat-divider">');
    h.push(_profileSection(d.vehicles.length > 1 ? "Vehicles" : "Vehicle"));
    d.vehicles.forEach(v => {
      const cm = String(v.Condition || "").match(/(\d+)%/);
      const pct = cm ? +cm[1] : null;
      const status = String(v.Condition || "").replace(/\s*\[\d+%\]\s*/, "").trim();
      const bits = [status, pct != null ? pct + "%" : "", v.Location, v["Parking/security"] ? "Parking: " + v["Parking/security"] : ""].filter(Boolean);
      h.push('<div class="profile-item-row">');
      h.push(_profileImg(v.img));
      h.push(`<div class="profile-item-meta"><span class="profile-item-name">${escHtml(v.Type)}</span>`);
      h.push(`<span class="muted">${escHtml(bits.join(" · "))}</span>${_profileBar(pct, pct != null && pct < 60)}</div>`);
      h.push('<div class="profile-item-actions">');
      if (v.Condition) h.push(_profileBtn("Repair", {type: "repair", condition: v.Condition}));
      (v.actions || []).forEach(a => {
        if (a.label.toLowerCase() === "sell") {
          if (v.id) h.push(_profileBtn("Sell", {type: "sell", ctx: {kind: "vehicle", name: v.Type, id: v.id}}, "primary"));
        } else {
          h.push(_profileBtn(a.label, {type: "nav", url: a.url}));
        }
      });
      h.push('</div></div>');
    });
  }

  // Apartment
  if (d.apartment && d.apartment.Apartment) {
    const a = d.apartment;
    const bits = [a.Status, a.Storage ? "Storage: " + a.Storage : ""].filter(Boolean);
    h.push('<hr class="stat-divider">');
    h.push(_profileSection("Apartment"));
    h.push('<div class="profile-item-row">');
    h.push(_profileImg(a.img));
    h.push(`<div class="profile-item-meta"><span class="profile-item-name">${escHtml(a.Apartment)}</span><span class="muted">${escHtml(bits.join(" · "))}</span></div>`);
    // The apartment can only be managed in the home city.
    if (a.action_url && !(/dirty\.asp/i.test(a.action_url) && d.in_home_city === false)) {
      const act = /dirty\.asp/i.test(a.action_url) ? {type: "apartment"} : {type: "nav", url: a.action_url};
      h.push(`<div class="profile-item-actions">${_profileBtn(a.action_label || "Enter/Manage", act)}</div>`);
    }
    h.push('</div>');
  }

  // Pets
  if (d.pets && d.pets.length) {
    h.push('<hr class="stat-divider"><div class="profile-section-title">Pets</div>');
    d.pets.forEach(p => {
      h.push('<div class="stats-grid">');
      for (const k of ["slot","Name","Breed","Age","Fights won","Fights lost"]) {
        if (p[k]) h.push(row(k === "slot" ? "Status" : k, p[k]));
      }
      h.push('</div>');
    });
  }

  // Businesses
  if (d.businesses && d.businesses.length) {
    h.push('<hr class="stat-divider"><div class="profile-section-title">Businesses</div>');
    h.push('<div class="profile-tags">');
    d.businesses.forEach(b => {
      const restock = b.next_restock && b.next_restock !== "N/A" ? ` <span class="muted">· restock ${escHtml(b.next_restock)}</span>` : "";
      h.push(`<span class="profile-tag">${escHtml(b.name)}${restock}</span>`);
    });
    h.push('</div>');
  }

  // Misc
  if (d.misc && d.misc.length) {
    h.push('<hr class="stat-divider"><div class="profile-section-title">Misc Items</div>');
    h.push('<div class="profile-tags">');
    d.misc.forEach(m => h.push(`<span class="profile-tag">${escHtml(m)}</span>`));
    h.push('</div>');
  }

  return h.join("");
}

// ── Communications ──────────────────────────────────────────────────────────

let _commsData = [];
let _commsFiltered = [];
let _commsPage = 1;
let _commsLastUpdated = 0;
let _commsActiveConvId = null;
let _commsOwnName = "";
const COMMS_PAGE_SIZE = 10;

function commsInit() {
  fetch("/communications")
    .then(r => r.json())
    .then(data => {
      _commsData = Object.values(data).sort((a, b) => {
        const ta = Date.parse(a.last_message_time || "0") || 0;
        const tb = Date.parse(b.last_message_time || "0") || 0;
        return tb - ta;
      });
      _commsFiltered = _commsData;
      _commsPage = 1;
      commsRender();
    })
    .catch(() => {});
}

function commsRefreshData() {
  fetch("/communications")
    .then(r => r.json())
    .then(data => {
      _commsData = Object.values(data).sort((a, b) => {
        const ta = Date.parse(a.last_message_time || "0") || 0;
        const tb = Date.parse(b.last_message_time || "0") || 0;
        return tb - ta;
      });
      const q = (document.getElementById("comms-search")?.value || "").toLowerCase().trim();
      if (!q) {
        _commsFiltered = _commsData;
        commsRender();
      }
      if (_commsActiveConvId) commsOpenThread(_commsActiveConvId);
    })
    .catch(() => {});
}

function commsRefresh() {
  const btn = document.getElementById("comms-refresh-btn");
  if (btn) btn.disabled = true;
  fetch("/communications/refresh", {method: "POST"}).then(r => r.json()).catch(() => { if (btn) btn.disabled = false; });
}

function commsSearch() {
  const q = (document.getElementById("comms-search").value || "").toLowerCase().trim();
  if (!q) {
    _commsFiltered = _commsData;
  } else {
    const words = q.split(/\s+/).filter(Boolean);
    _commsFiltered = _commsData.filter(c => {
      const haystack = [c.other_player || "", c.subject || "", c.excerpt || ""].join(" ").toLowerCase();
      return words.every(w => haystack.includes(w));
    });
  }
  _commsPage = 1;
  commsRender();
}

function commsRender() {
  const list = document.getElementById("comms-inbox-list");
  const pager = document.getElementById("comms-pagination");
  if (!list || !pager) return;

  if (_commsFiltered.length === 0) {
    list.innerHTML = '<p class="cj-empty">No conversations found.</p>';
    pager.innerHTML = "";
    return;
  }

  const totalPages = Math.ceil(_commsFiltered.length / COMMS_PAGE_SIZE);
  if (_commsPage > totalPages) _commsPage = totalPages;
  const start = (_commsPage - 1) * COMMS_PAGE_SIZE;
  const slice = _commsFiltered.slice(start, start + COMMS_PAGE_SIZE);

  list.innerHTML = slice.map(c => `<div class="comms-row" onclick="commsOpenThread('${escHtml(c.conv_id)}')">
    <div class="comms-row-header">
      <span class="comms-row-player">${escHtml(c.other_player || "Unknown")}</span>
      <span class="comms-row-count">(${c.message_count || 0})</span>
      <span class="comms-row-time">${escHtml(c.last_message_time || "")}</span>
    </div>
    <div class="comms-row-subject">${escHtml(c.subject || "(no subject)")}</div>
    <div class="comms-row-excerpt">${escHtml((() => { const msgs = c.messages || []; if (!msgs.length) return c.excerpt || ""; const last = msgs[msgs.length - 1]; const body = last.body || ""; return body.length > 50 ? body.slice(0, 50) + "…" : body; })())}</div>
  </div>`).join("");

  let btns = "";
  if (totalPages <= 7) {
    for (let i = 1; i <= totalPages; i++)
      btns += `<button onclick="commsGoPage(${i})" class="${i === _commsPage ? 'active' : ''}">${i}</button>`;
  } else {
    const pages = new Set([1, totalPages, _commsPage, _commsPage - 1, _commsPage + 1].filter(p => p >= 1 && p <= totalPages));
    let prev = 0;
    [...pages].sort((a,b) => a-b).forEach(p => {
      if (prev && p - prev > 1) btns += `<button disabled>…</button>`;
      btns += `<button onclick="commsGoPage(${p})" class="${p === _commsPage ? 'active' : ''}">${p}</button>`;
      prev = p;
    });
  }
  pager.innerHTML = btns;
}

function commsGoPage(n) { _commsPage = n; commsRender(); }

function commsOpenThread(convId) {
  _commsActiveConvId = convId;
  fetch("/communications/" + encodeURIComponent(convId))
    .then(r => r.json())
    .then(data => {
      document.getElementById("comms-thread-subject").innerHTML =
        `Conversation between ${escHtml(_commsOwnName || "You")} and ${escHtml(data.other_player || "Unknown")}` +
        `<div style="font-weight:normal;font-size:0.85em;color:var(--muted);margin-top:2px">Subject: ${escHtml(data.subject || "(no subject)")}</div>`;
      const container = document.getElementById("comms-thread-messages");
      if (!data.messages || data.messages.length === 0) {
        container.innerHTML = '<p class="cj-empty">No messages.</p>';
      } else {
        container.innerHTML = data.messages.map(m => `<div class="comms-message">
          <div class="comms-msg-time">${escHtml(m.time || "")}</div>
          <span class="comms-msg-from">${escHtml(m.from || "Unknown")}</span>: ${escHtml(m.body || "")}
        </div>`).join("");
      }
      document.getElementById("comms-reply-body").value = "";
      document.getElementById("comms-inbox-list").parentElement.querySelector(".comms-search-row").style.display = "none";
      document.getElementById("comms-inbox-list").style.display = "none";
      document.getElementById("comms-pagination").style.display = "none";
      document.getElementById("comms-thread-view").style.display = "";
    })
    .catch(() => {});
}

function commsBackToInbox() {
  _commsActiveConvId = null;
  document.getElementById("comms-thread-view").style.display = "none";
  document.getElementById("comms-inbox-list").parentElement.querySelector(".comms-search-row").style.display = "";
  document.getElementById("comms-inbox-list").style.display = "";
  document.getElementById("comms-pagination").style.display = "";
}

function commsSendReply() {
  if (!_commsActiveConvId) return;
  const body = document.getElementById("comms-reply-body").value.trim();
  if (!body) return;
  fetch("/communications/reply", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({conv_id: _commsActiveConvId, body: body}),
  }).then(r => r.json()).then(d => {
    if (d.ok) document.getElementById("comms-reply-body").value = "";
  }).catch(() => {});
}

function commsShowCompose(to) {
  const ov = document.getElementById("comms-compose-overlay");
  // Lift the overlay to <body> so it also opens from other sections (Players
  // > Active) while the Comms tab is hidden.
  if (ov.parentElement !== document.body) document.body.appendChild(ov);
  ov.style.display = "flex";
  document.getElementById("comms-compose-to").value = typeof to === "string" ? to : "";
  document.getElementById("comms-compose-subject").value = "";
  document.getElementById("comms-compose-body").value = "";
  document.getElementById("comms-compose-to-status").textContent = "";
  document.getElementById("comms-compose-send-btn").disabled = true;
  if (typeof to === "string" && to) {
    commsValidatePlayer();
    document.getElementById("comms-compose-subject").focus();
  }
}

function commsHideCompose() {
  document.getElementById("comms-compose-overlay").style.display = "none";
}

function commsValidatePlayer() {
  const name = document.getElementById("comms-compose-to").value.trim();
  const status = document.getElementById("comms-compose-to-status");
  const btn = document.getElementById("comms-compose-send-btn");
  if (!name) { status.textContent = ""; btn.disabled = true; return; }
  status.textContent = "checking…";
  status.style.color = "var(--muted)";
  fetch("/communications/validate-player/" + encodeURIComponent(name))
    .then(r => r.json())
    .then(d => {
      if (d.valid) {
        status.textContent = "✓ valid";
        status.style.color = "var(--success)";
        btn.disabled = false;
      } else {
        status.textContent = d.reason || "not found";
        status.style.color = "var(--red)";
        btn.disabled = true;
      }
    })
    .catch(() => { status.textContent = "error"; status.style.color = "var(--red)"; btn.disabled = true; });
}

function commsSendNew() {
  const to = document.getElementById("comms-compose-to").value.trim();
  const subject = document.getElementById("comms-compose-subject").value.trim();
  const body = document.getElementById("comms-compose-body").value.trim();
  if (!to || !body) return;
  const btn = document.getElementById("comms-compose-send-btn");
  btn.disabled = true;
  fetch("/communications/send", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({to, subject, body}),
  }).then(r => r.json()).then(d => {
    if (d.ok) commsHideCompose();
    else { btn.disabled = false; alert(d.error || "Send failed"); }
  }).catch(() => { btn.disabled = false; });
}


// ---------------------------------------------------------------------------
// Status → Game Settings sub-tab (in-game options + quit career/study/crew)
// ---------------------------------------------------------------------------

const GS_FIELDS = ["lawyer", "fee", "aggvalue"];
const GS_QUIT = {
  career:   { title: "Quit career?",            text: "You'll lose your current legitimate career. This can't be undone from the bot.",          btn: "Yes, quit career" },
  training: { title: "Quit study / training?",  text: "All degree progress and police, army or customs training (including role-change training) will be reset.", btn: "Yes, quit studying" },
  crew:     { title: "Leave crew?",             text: "Your family may look on this unfavourably. Made men can't leave this way.",               btn: "Yes, leave crew" },
};
let _gsOriginal = null;   // last values loaded from / confirmed by the game
let _gsWarnings = {};
let _gsBusy = false;
let _gsPendingQuit = null;

function _gsSetMsg(id, text, kind) {
  const el = document.getElementById(id);
  if (!el) return;
  el.textContent = text || "";
  el.className = "gs-msg" + (id === "gs-quit-result" ? " gs-quit-result" : "") + (kind ? " " + kind : "");
}

let _gsLawyers = [];   // usernames of living Lawyers from the player DB

// Personal Lawyer selector: "None", every known lawyer, plus the current value
// if it isn't in the player list (so loading never silently changes it).
function _gsFillLawyers(current) {
  const sel = document.getElementById("gs_lawyer");
  if (!sel) return;
  const opts = ['<option value="">None</option>'];
  const names = new Set();
  _gsLawyers.forEach(name => {
    names.add(name.toLowerCase());
    // Keep the game's spelling for the current lawyer so it stays selected.
    const value = current && current.toLowerCase() === name.toLowerCase() ? current : name;
    opts.push(`<option value="${escHtml(value)}">${escHtml(name)}</option>`);
  });
  if (current && !names.has(current.toLowerCase())) {
    opts.splice(1, 0, `<option value="${escHtml(current)}">${escHtml(current)} (not a known lawyer)</option>`);
  }
  sel.innerHTML = opts.join("");
}

function _gsSetInputs(options) {
  _gsFillLawyers(options ? options.lawyer || "" : "");
  GS_FIELDS.forEach(k => {
    const el = document.getElementById("gs_" + k);
    if (!el) return;
    el.value = options && options[k] != null ? options[k] : "";
    el.disabled = !options;
  });
}

function _gsStamp() {
  const el = document.getElementById("gs-updated");
  if (el) el.textContent = "Loaded from game at " + new Date().toLocaleTimeString();
}

function gsOpen() {
  if (_gsOriginal === null && !_gsBusy) gsLoad();
}

function gsLoad() {
  if (_gsBusy) return;
  _gsBusy = true;
  const updated = document.getElementById("gs-updated");
  if (updated) updated.textContent = "Loading from game…";
  _gsSetMsg("gs-msg", "");
  fetch("/game-options")
    .then(r => r.json())
    .then(d => {
      if (d.error) throw new Error(d.error);
      _gsOriginal = d.options || {};
      _gsWarnings = d.warnings || {};
      _gsLawyers = d.lawyers || [];
      _gsSetInputs(_gsOriginal);
      _gsStamp();
      gsDirty();
    })
    .catch(e => {
      if (updated) updated.textContent = "Not loaded";
      _gsSetMsg("gs-msg", e.message, "err");
    })
    .finally(() => { _gsBusy = false; });
}

function _gsChanged() {
  if (!_gsOriginal) return false;
  return GS_FIELDS.some(k => (document.getElementById("gs_" + k).value || "") !== (_gsOriginal[k] || ""));
}

function gsDirty() {
  const changed = _gsChanged();
  document.getElementById("gs-save").disabled = !changed || _gsBusy;
  document.getElementById("gs-revert").disabled = !changed || _gsBusy;
  if (changed) _gsSetMsg("gs-msg", "Unsaved changes");
  else if (document.getElementById("gs-msg").textContent === "Unsaved changes") _gsSetMsg("gs-msg", "");
}

function gsRevert() {
  _gsSetInputs(_gsOriginal);
  gsDirty();
}

function gsSave() {
  if (_gsBusy || !_gsChanged()) return;
  const body = {};
  GS_FIELDS.forEach(k => { body[k] = document.getElementById("gs_" + k).value; });
  _gsBusy = true;
  document.getElementById("gs-save").disabled = true;
  document.getElementById("gs-revert").disabled = true;
  _gsSetMsg("gs-msg", "Saving to game…");
  fetch("/game-options", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
    .then(r => r.json())
    .then(d => {
      if (d.error) throw new Error(d.error);
      _gsOriginal = d.options || body;
      _gsSetInputs(_gsOriginal);
      _gsStamp();
      const kind = d.success === false ? "err" : "ok";
      _gsSetMsg("gs-msg", d.message ? "Game: " + d.message : "Saved.", kind);
    })
    .catch(e => _gsSetMsg("gs-msg", e.message, "err"))
    .finally(() => {
      _gsBusy = false;
      if (_gsChanged()) gsDirty();
    });
}

function gsAskQuit(what) {
  const q = GS_QUIT[what];
  if (!q) return;
  _gsPendingQuit = what;
  document.getElementById("gs-confirm-title").textContent = q.title;
  document.getElementById("gs-confirm-text").textContent = q.text;
  const warn = document.getElementById("gs-confirm-warning");
  warn.textContent = _gsWarnings[what] || "";
  warn.style.display = _gsWarnings[what] ? "" : "none";
  const btn = document.getElementById("gs-confirm-btn");
  btn.textContent = q.btn;
  btn.disabled = false;
  document.getElementById("gs-confirm").classList.add("active");
}

function gsCloseQuit() {
  document.getElementById("gs-confirm").classList.remove("active");
  _gsPendingQuit = null;
}

function gsDoQuit() {
  const what = _gsPendingQuit;
  if (!what) return;
  document.getElementById("gs-confirm-btn").disabled = true;
  gsCloseQuit();
  _gsSetMsg("gs-quit-result", "Sending to game…");
  fetch("/game-options/quit", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ what, confirm: true }) })
    .then(r => r.json())
    .then(d => {
      if (d.error) throw new Error(d.error);
      _gsSetMsg("gs-quit-result", "Game: " + (d.message || "submitted."), d.success === false ? "err" : "ok");
    })
    .catch(e => _gsSetMsg("gs-quit-result", e.message, "err"));
}

// ── Theme picker (Settings → General → Appearance) ─────────────────────────────
// The <head> of every page applies the saved theme before first paint.
function _currentTheme() {
  try { return localStorage.getItem('ob-theme') || 'refined'; } catch (e) { return 'refined'; }
}
function _markThemeOpts() {
  const cur = _currentTheme();
  document.querySelectorAll('.theme-opt').forEach(b => {
    const on = b.dataset.themeOpt === cur;
    b.classList.toggle('active', on);
    b.setAttribute('aria-checked', on ? 'true' : 'false');
  });
}
function setTheme(name) {
  try { localStorage.setItem('ob-theme', name); } catch (e) {}
  if (name === 'refined') document.documentElement.removeAttribute('data-theme');
  else document.documentElement.setAttribute('data-theme', name);
  _markThemeOpts();
}
document.addEventListener('DOMContentLoaded', _markThemeOpts);

// Aggravated crimes: hack blacklist (players with no money in their account).
function hackBlacklistRemove(btn) {
  const li = btn.closest("li");
  const name = li ? li.dataset.name : "";
  if (!name) return;
  btn.disabled = true;
  fetch("/agg/hack-blacklist/remove", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({name}),
  }).then(r => r.json()).then(d => {
    if (!d.ok) { btn.disabled = false; return; }
    li.remove();
    const c = document.getElementById("hack_blacklist_count");
    if (c) c.textContent = d.count;
  }).catch(() => { btn.disabled = false; });
}

// Settings → Players & Hub: the hub and remote control groups only show in server mode.
function togglePlayerHubFields() {
  const on = !!document.getElementById("sync_enabled")?.checked;
  document.querySelectorAll("#player-lists .player-hub-only").forEach(el => { el.style.display = on ? "" : "none"; });
}

// Earns tab: re-read the game's earns page into the catalogue.
function refreshEarnCatalog() {
  const btn = document.getElementById("refresh-earn-catalog-btn");
  if (!btn) return;
  const label = "Refresh Earns List";
  btn.disabled = true;
  fetch("/earns/refresh-catalog", {method: "POST"})
    .then(r => r.json())
    .then(d => { btn.textContent = d.ok ? "Refreshing…" : (d.message || "Failed"); })
    .catch(() => { btn.textContent = "Failed"; })
    .finally(() => { setTimeout(() => { btn.disabled = false; btn.textContent = label; }, 4000); });
}

// Comms → New Message: "To" autocomplete over living players (same as the Sell dialog).
let _commsToAcIdx = -1;

function _renderCommsToAc() {
  const ac = document.getElementById("comms-compose-to-ac");
  const v = document.getElementById("comms-compose-to").value.trim().toLowerCase();
  const hits = v ? _sellPlayers.filter(p => p.username.toLowerCase().startsWith(v)).slice(0, 8) : [];
  if (!hits.length || (hits.length === 1 && hits[0].username.toLowerCase() === v)) { ac.hidden = true; _commsToAcIdx = -1; return; }
  if (_commsToAcIdx >= hits.length) _commsToAcIdx = hits.length - 1;
  ac.innerHTML = hits.map((p, i) =>
    `<div class="sell-ac-item${i === _commsToAcIdx ? " sel" : ""}" data-name="${escHtml(p.username)}" onmousedown="event.preventDefault();commsPickTo(this.dataset.name)">` +
    `<span>${escHtml(p.username)}</span><small>${escHtml([p.rank, p.homecity].filter(Boolean).join(" · "))}</small></div>`
  ).join("");
  ac.hidden = false;
}

function commsToInput() {
  _commsToAcIdx = -1;
  _renderCommsToAc();
  _loadSellPlayers().then(() => {
    if (document.activeElement && document.activeElement.id === "comms-compose-to") _renderCommsToAc();
  });
}

function commsPickTo(name) {
  document.getElementById("comms-compose-to").value = name;
  commsHideToAc();
  commsValidatePlayer();
  document.getElementById("comms-compose-subject").focus();
}

function commsToKey(e) {
  const ac = document.getElementById("comms-compose-to-ac");
  const items = ac.hidden ? [] : ac.querySelectorAll(".sell-ac-item");
  if (!items.length) return;
  if (e.key === "ArrowDown") { _commsToAcIdx = (_commsToAcIdx + 1) % items.length; _renderCommsToAc(); e.preventDefault(); }
  else if (e.key === "ArrowUp") { _commsToAcIdx = (_commsToAcIdx - 1 + items.length) % items.length; _renderCommsToAc(); e.preventDefault(); }
  else if ((e.key === "Enter" || e.key === "Tab") && _commsToAcIdx >= 0) { commsPickTo(items[_commsToAcIdx].dataset.name); e.preventDefault(); }
  else if (e.key === "Escape") { commsHideToAc(); e.stopPropagation(); }
}

function commsHideToAc() {
  const ac = document.getElementById("comms-compose-to-ac");
  if (ac) ac.hidden = true;
  _commsToAcIdx = -1;
}


// ── Case Work: Check target ─────────────────────────────────────────────────
// Shows whether a player counts as Friendly / Opps (War Mode lists, group
// type) and which case work and payback settings would act on them.
function cwCheckTarget() {
  const input = document.getElementById("cw-check-name");
  const out = document.getElementById("cw-check-result");
  const name = (input && input.value || "").trim();
  if (!out) return;
  if (!name) { out.innerHTML = ""; return; }
  out.innerHTML = '<span class="cw-check-muted">Checking…</span>';
  fetch("/api/case_work/check_target?name=" + encodeURIComponent(name))
    .then(r => r.json())
    .then(d => {
      const rel = d.relation === "friendly" ? '<span class="cw-check-pill cw-check-friendly">Friendly</span>'
                : d.relation === "opps"     ? '<span class="cw-check-pill cw-check-opps">Opps</span>'
                :                              '<span class="cw-check-pill">Neither</span>';
      const why = (d.reasons || []).length ? escHtml(d.reasons.join(" · "))
                : "Not on the War Mode lists and not in a Friendly or Enemy group";
      const row = (yes, no) => r => `<tr><td>${escHtml(r.task)}</td><td class="cw-check-muted cw-check-set">${escHtml(r.setting)}</td>
        <td class="${r.allowed ? "cw-check-yes" : "cw-check-no"}">${r.allowed ? "✓ " + yes : "✕ " + no}</td></tr>`;
      const head = t => `<tr><th colspan="3">${t}</th></tr>`;
      const cw = (d.case_work || []).map(row("Does the job", "Skips"));
      const pb = (d.payback || []).map(row("Pays back", "No payback"));
      const rows = (cw.length ? head("Case work") + cw.join("") : "") + head("Payback") + pb.join("");
      out.innerHTML = `
        <div class="cw-check-head"><b>${escHtml(d.name)}</b> ${rel}
          ${d.in_db ? "" : '<span class="cw-check-muted">(not in the player database)</span>'}</div>
        <div class="cw-check-muted cw-check-why">${why}</div>
        <table class="cw-check-table"><tbody>${rows}</tbody></table>`;
    })
    .catch(() => { out.innerHTML = '<span class="cw-check-no">Check failed.</span>'; });
}

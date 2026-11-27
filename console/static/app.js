"use strict";

// Messaging console front end. Plain DOM, no build step.
// Every value from the server goes in via textContent / .value — never
// innerHTML — because names and numbers come from other people's accounts.

const DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
const NAMES = { signal: "Signal", telegram: "Telegram", local: "Server" };
const THE = { local: "the server" };   // ponytail: one host; "local" is its API id
const OTHER_PLATFORM = { signal: "telegram", telegram: "signal" };

const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];

function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "list" || k.includes("-")) el.setAttribute(k, v === true ? "" : v);
    else if (k.startsWith("on") || k in el) el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  el.append(...kids.flat().filter((x) => x != null && x !== false));
  return el;
}

let unlocked = false;          // set once a passkey opens the API (see Lock)

const ls = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};

const clone = (x) => JSON.parse(JSON.stringify(x));
const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
const noun = () => (platform === "signal" ? "group" : "recipient");

// ── State ─────────────────────────────────────────────────────────────────

let platform = ls.get("platform") || "signal";
let host = "local";
let state = null;      // the model being edited
let original = null;   // the model as loaded, for the change list
let overview = [];
let activity = {};
let sendRecord = {};   // recipient id -> { sent, failed } over the send history (~24 h)
let sets = {};
let blocked = false;   // MESSAGE.md holds content parse() can't see
let logText = "";
const selected = new Set();
let lastPicked = null;
let sendLog = [];      // recent send outcomes from the automation
let lastSent = {};     // recipient id -> Date of the latest "sent"

// What the automation on this machine supports (logs/runner.json). Controls
// for anything else stay hidden, and the server refuses them too.
const can = (f) => !!(state && state.runner && (state.runner.features || []).includes(f));

function applyGates() {
  $$("[data-gate]").forEach((el) => { el.hidden = !can(el.dataset.gate); });
  $$("[data-needs]").forEach((el) => {
    el.hidden = can(el.dataset.needs);
    el.textContent = `Per-contact controls (who each send time goes to, other versions, pauses, pacing, ` +
      `days off, Send now) need the updated ${NAMES[platform]} automation on ${THE[host]}. ` +
      "They appear here once it's running there.";
  });
}

// YYYY-MM-DD on this device's calendar (toISOString is UTC: a day behind after midnight east of it)
const isoDay = (d = new Date()) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;

function fmtDay(iso) {
  return new Date(`${iso}T12:00:00`).toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" });
}

// ── Server ────────────────────────────────────────────────────────────────

// A read that hangs (a phone waking up, Tailscale reconnecting) would block
// every later poll queued behind it, so reads give up after 20 s. Uploads and
// saves aren't cut short. A failed connection shows the offline pill until a
// request gets through again.
async function api(path, opts) {
  const read = !opts?.method || opts.method === "GET";
  let res;
  try {
    res = await fetch(path, read && !opts?.signal ? { ...opts, signal: AbortSignal.timeout(20000) } : opts);
  } catch (err) {
    setOffline(true);
    throw new Error(err.name === "TimeoutError" ? "the server took too long to answer" : "can't reach the console");
  }
  setOffline(false);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    const err = new Error(
      typeof body.detail === "string" ? body.detail : `request failed (${res.status})`,
    );
    err.status = res.status;
    // Session ended (idle or restart): reload so nothing stays on screen.
    if (res.status === 401 && unlocked) location.reload();
    err.fields = body.detail && Array.isArray(body.detail.errors) ? body.detail.errors : null;
    throw err;
  }
  return res.json();
}

function setOffline(off) {
  const el = $("#offline");
  if (el && el.hidden === off) el.hidden = !off;
}

const post = (path, body, method = "POST") => api(path, {
  method, headers: { "content-type": "application/json" }, body: JSON.stringify(body),
});
const q = (extra = "") => `platform=${platform}&host=${host}${extra}`;

// ── Feedback ──────────────────────────────────────────────────────────────

function banner(text, kind) {
  const el = $("#banner");
  el.hidden = !text;
  el.textContent = text || "";
  el.className = "banner" + (kind ? " " + kind : "");
}

function friendly(field) {
  const vm = field.match(/^variants\[(\d+)\]\.(\w+)$/);
  if (vm) {
    const which = `Version ${Number(vm[1]) + 1}`;
    return { name: `${which} needs a unique name (letters, numbers, spaces).`,
      text: `${which} is empty, or has a line starting with ##.`,
      image_paths: `${which} has a photo or video that isn't in the IMG's folder on ${THE[host]}, or more than ${MAX_MEDIA}.` }[vm[2]] || `${which} is invalid.`;
  }
  const m = field.match(/^(slots|recipients)\[(\d+)\]\.(\w+)$/);
  if (m) {
    const n = Number(m[2]) + 1;
    if (m[1] === "slots") {
      // Field paths index the saved list: the rhythm's times first, then the extras.
      const r = state && state.rhythm ? rhythmTimes(state.rhythm).length : 0;
      const it = n <= r ? "The repeating schedule" : r ? `Extra time ${n - r}` : `Send time ${n}`;
      return {
        time: `${it} needs a time like 09:30.`,
        days: `${it} needs at least one day.`,
        interval_days: `${it} needs an interval of 1 day or more.`,
        mode: `${it} can't repeat every few days on Signal.`,
        date: `${it} needs a date.`,
        variant: `${it} uses a version that no longer exists.`,
        targets: `${it} has an invalid audience.`,
      }[m[3]] || `${it} is invalid.`;
    }
    return {
      id: `Recipient ${n} has no id.`,
      type: `Recipient ${n} has an unknown type.`,
      tags: `Recipient ${n} has an empty tag.`,
      paused_until: `Recipient ${n}'s pause date isn't valid.`,
    }[m[3]] || `Recipient ${n} is invalid.`;
  }
  return {
    "message.text": "The message is empty, or has a line starting with ##.",
    "message.image_paths": `A photo or video isn't in the IMG's folder on ${THE[host]}, or there are more than ${MAX_MEDIA}.`,
    threshold: "The activity threshold must be 0 or more.",
    runner: "Some settings here (who a send time goes to, versions, several photos or videos, pauses, pacing, days off or how long chats are kept) need the updated automation on that machine. Update it there first.",
    pacing: "Pacing needs whole seconds, with the second number at least the first.",
    blackout_dates: "A day off isn't a valid date.",
    keep_hours: "Keep chat messages for 1 hour to 7 days.",
  }[field] || field;
}

// A small promise wrapper around the one shared <dialog>.
function dialog(title, body, okText = "OK", { danger = false, cancel = true } = {}) {
  const dlg = $("#dlg");
  $("#dlg-title").textContent = title;
  $("#dlg-body").replaceChildren(...[].concat(body));
  $("#dlg-ok").hidden = okText == null;
  $("#dlg-ok").textContent = okText || "";
  $("#dlg-ok").className = danger ? "danger" : "primary";
  $("#dlg-cancel").hidden = !cancel;
  dlg.returnValue = "";
  dlg.showModal();
  const first = $("#dlg-body").querySelector("input, select, textarea");
  (first || $("#dlg-ok")).focus();
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"), { once: true });
  });
}

// ── Change list (used by Review and by backup comparisons) ────────────────

function targetsLabel(t) {
  if (!t || !((t.tags || []).length || (t.ids || []).length)) return "everyone on";
  const parts = [...(t.tags || [])];
  if ((t.ids || []).length) parts.push(plural(t.ids.length, "picked recipient"));
  return parts.join(", ");
}

function slotSummary(s) {
  if (!s) return "";
  const when = s.mode === "interval"
    ? `every ${plural(s.interval_days, "day")}${s.start ? ` from ${s.start}` : ""}`
    : s.mode === "once" ? `once on ${s.date || "?"}`
      : (s.days || []).map((d) => d.slice(0, 3)).join(", ") || "no days";
  let out = `${s.time} ${when}`;
  if (s.variant) out += `, version "${s.variant}"`;
  if (s.targets && targetsLabel(s.targets) !== "everyone on") out += `, to ${targetsLabel(s.targets)}`;
  return out + (s.enabled ? "" : " (paused)");
}

const everyLabel = (r) => (r.every === 0.25 ? "every 15 minutes" : r.every === 0.5 ? "every half hour" : r.every === 1 ? "every hour" : `every ${r.every} hours`);

function daysLabel(days) {
  const set = new Set(days || []);
  if (set.size === 7) return "every day";
  if (set.size === 5 && !set.has("saturday") && !set.has("sunday")) return "weekdays";
  if (set.size === 2 && set.has("saturday") && set.has("sunday")) return "weekends";
  return DAYS.filter((d) => set.has(d)).map((d) => d[0].toUpperCase() + d.slice(1, 3)).join(", ") || "no days";
}

function rhythmSummary(r) {
  if (!r) return "";
  let out = `${everyLabel(r)}, ${r.from} to ${r.to}, ${daysLabel(r.days)}`;
  if (r.variant) out += `, version "${r.variant}"`;
  if (r.targets && targetsLabel(r.targets) !== "everyone on") out += `, to ${targetsLabel(r.targets)}`;
  return out + (r.enabled ? "" : " (paused)");
}

// A model as the server sends it -> the rhythm pulled out of its send times.
// Each remaining slot remembers its saved position (idx) for Send now and labels.
function splitSchedule(model) {
  model.slots.forEach((s, i) => { s.idx = i; });
  const { rhythm, rest } = detectRhythm(model.slots);
  return Object.assign(model, { rhythm, slots: rest });
}

// ...and back: what /api/apply takes.
function toModel(s) {
  const { rhythm, ...rest } = s;
  return { ...rest, slots: [...expandRhythm(rhythm), ...extras(s)] };
}

const extras = (s) => s.slots.filter((x) => !coveredBy(s.rhythm, x));

const allSlots = () => toModel(state).slots;
const scheduleItems = () => [state.rhythm, ...state.slots].filter(Boolean);

// How the hero and timeline name a send, by its saved position (so from
// `original`: unsaved edits don't move what the automation will do).
function slotName(plat, i) {
  if (plat !== platform || !original) return `time ${i + 1}`;
  if (original.rhythm && (original.rhythm.idx || []).includes(i)) return everyLabel(original.rhythm);
  const k = original.slots.findIndex((s) => s.idx === i);
  return k >= 0 ? `extra time ${k + 1}` : `time ${i + 1}`;
}

// 24 -> "24 hours", 48 -> "2 days": how long chat messages are kept
const keepLabel = (n) => (n % 24 || n === 24 ? plural(n, "hour") : plural(n / 24, "day"));
const paceLabel = (p) => (p && (p.min_seconds || p.max_seconds) ? `${p.min_seconds}–${p.max_seconds} s` : "off");

function keyed(recipients) {
  const seen = {};
  return new Map(recipients.map((r) => {
    const base = String(r.id);
    seen[base] = (seen[base] || 0) + 1;
    return [`${base}#${seen[base]}`, r];
  }));
}

function names(list) {
  const shown = list.slice(0, 5).map((r) => r.name || String(r.id)).join(", ");
  return list.length > 5 ? `${shown} and ${list.length - 5} more` : shown;
}

function describeChanges(a, b, { message = true } = {}) {
  const out = [];
  if (message && a.message && b.message) {
    if (a.message.text !== b.message.text) {
      out.push(`Message text edited (${a.message.text.length} → ${b.message.text.length} characters)`);
    }
    const files = (m) => (m.image_paths || []).map(baseName).join(", ") || "none";
    if (files(a.message) !== files(b.message)) out.push(`Photos and videos: ${files(a.message)} → ${files(b.message)}`);
    const va = new Map((a.message.variants || []).map((v) => [v.name, v]));
    const vb = new Map((b.message.variants || []).map((v) => [v.name, v]));
    for (const [n, v] of vb) {
      if (!va.has(n)) out.push(`Version "${n}" added`);
      else if (JSON.stringify(va.get(n)) !== JSON.stringify(v)) out.push(`Version "${n}" edited`);
    }
    for (const n of va.keys()) if (!vb.has(n)) out.push(`Version "${n}" removed`);
  }
  const ra = rhythmSummary(a.rhythm), rb = rhythmSummary(b.rhythm);
  if (ra !== rb) out.push(!ra ? `Repeating added: ${rb}` : !rb ? `Repeating removed: ${ra}` : `Repeating: ${ra} → ${rb}`);
  const xa = extras(a), xb = extras(b);
  const n = Math.max(xa.length, xb.length);
  const word = a.rhythm || b.rhythm ? "Extra time" : "Send time";
  for (let i = 0; i < n; i++) {
    const x = slotSummary(xa[i]), y = slotSummary(xb[i]);
    if (!x) out.push(`${word} ${i + 1} added: ${y}`);
    else if (!y) out.push(`${word} ${i + 1} removed: ${x}`);
    else if (x !== y) out.push(`${word} ${i + 1}: ${x} → ${y}`);
  }
  const busy = (t) => (t > 0 ? `${t} new messages` : "off");
  if (a.threshold !== b.threshold) out.push(`Only busy groups: ${busy(a.threshold)} → ${busy(b.threshold)}`);
  if (paceLabel(a.pacing) !== paceLabel(b.pacing)) out.push(`Pacing: ${paceLabel(a.pacing)} → ${paceLabel(b.pacing)}`);
  const ka0 = a.keep_hours || 24, kb0 = b.keep_hours || 24;
  if (ka0 !== kb0) out.push(`Keep chat messages: ${keepLabel(ka0)} → ${keepLabel(kb0)}`);
  const ba = new Set(a.blackout_dates || []), bb = new Set(b.blackout_dates || []);
  const addedDays = [...bb].filter((d) => !ba.has(d)), removedDays = [...ba].filter((d) => !bb.has(d));
  if (addedDays.length) out.push(`Days off added: ${addedDays.map(fmtDay).join(", ")}`);
  if (removedDays.length) out.push(`Days off removed: ${removedDays.map(fmtDay).join(", ")}`);

  const ka = keyed(a.recipients), kb = keyed(b.recipients);
  const added = [], removed = [], on = [], off = [], renamed = [], retagged = [], pausedL = [], always = [];
  for (const [k, r] of kb) {
    const old = ka.get(k);
    if (!old) { added.push(r); continue; }
    if (old.enabled !== r.enabled) (r.enabled ? on : off).push(r);
    if ((old.name || "") !== (r.name || "")) renamed.push(r);
    if ((old.tags || []).join("\u0000") !== (r.tags || []).join("\u0000")) retagged.push(r);
    if ((old.paused_until || "") !== (r.paused_until || "")) pausedL.push(r);
    if (!!old.bypass_threshold !== !!r.bypass_threshold) always.push(r);
  }
  for (const [k, r] of ka) if (!kb.has(k)) removed.push(r);
  if (on.length) out.push(`Turned on: ${names(on)}`);
  if (off.length) out.push(`Turned off: ${names(off)}`);
  if (added.length) out.push(`Added: ${names(added)}`);
  if (removed.length) out.push(`Removed: ${names(removed)}`);
  if (renamed.length) out.push(`Renamed: ${names(renamed)}`);
  if (retagged.length) out.push(`Tags changed: ${names(retagged)}`);
  if (pausedL.length) out.push(`Pause changed: ${names(pausedL)}`);
  if (always.length) out.push(`"Always send" changed: ${names(always)}`);
  return out;
}

function changed() {
  if (!state || !original) return;
  const n = describeChanges(original, state).length;
  $("#savebar").hidden = n === 0;
  $("#changes").textContent = plural(n, "unsaved change");
  $("#apply").disabled = $("#save-only").disabled = blocked;
  renderCounts();
}

const isDirty = () => state && original && describeChanges(original, state).length > 0;

// ── Loading ───────────────────────────────────────────────────────────────

async function loadOverview() {
  try {
    overview = await api("/api/overview");
  } catch {
    overview = [];
  }
  renderBoard();
  renderTimeline();
  renderHero();
}

async function load() {
  banner("");
  document.body.dataset.platform = platform;
  ls.set("platform", platform);
  renderBoard();
  renderHero();
  selected.clear();
  try {
    state = await api(`/api/state?${q()}`);
  } catch (err) {
    state = original = null;
    $("#savebar").hidden = true;
    banner(`Can't reach ${THE[host]}: ${err.message}`, "err");
    return;
  }
  splitSchedule(state);
  for (const r of state.recipients) r.tags = r.tags || [];
  state.message.variants = state.message.variants || [];
  state.message.image_paths = state.message.image_paths || [];
  state.blackout_dates = state.blackout_dates || [];
  original = clone(state);
  activity = {};
  renderAll();
  changed();
  loadImages();
  loadBackups();
  loadChats();
  loadSets();
  loadHistory();
  loadHealth();
  api(`/api/activity?${q()}`).then((a) => { activity = a || {}; renderRecipients(); renderHero(); renderBusy(); })
    .catch(() => {});
  loadGroupList();
}

// Every group the account is in (the automation's hourly list), with why it
// can't be posted in, for the Recipients tab. A group on the list that isn't in
// it has been left or removed.
// Without post_known (an automation from before it recorded reasons) the list
// shows no status rather than a wrong "can send". Re-read on every visit to the
// tab, so a page left open doesn't keep an old answer.
let groupList = null;   // { byId: Map(id -> chat), all: [chat], known } or null when unknown
let groupListFor = "";
async function loadGroupList() {
  const p = platform, hst = host;
  if (groupListFor !== `${p}:${hst}`) groupList = null;   // another app or machine: don't show the old one
  const data = await api(`/api/chats?${q()}`).catch(() => null);
  if (p !== platform || hst !== host) return;
  groupListFor = `${p}:${hst}`;
  const all = data?.updated_at ? data.chats.filter((c) => c.type === "group" && !c.broadcast) : null;
  groupList = all && { byId: new Map(all.map((c) => [String(c.id), c])), all, known: data.post_known };
  renderRecipients();
}
const POST_WHY = { "admins-only": "only admins can post", "not-member": "not in the group", restricted: "you're restricted from posting" };
const POST_SHORT = { "admins-only": "admins only", "not-member": "not in group", restricted: "restricted" };
// "" = can send, a reason = can't, null = not a group or not known yet
function postStatus(r) {
  if (!groupList?.known || !(platform === "signal" || r.type === "group")) return null;
  const g = groupList.byId.get(String(r.id));
  return g ? g.post || "" : "not-member";
}

function renderAll() {
  const stray = state.stray_headings || [];
  blocked = stray.length > 0;
  if (blocked) {
    banner(
      `MESSAGE.md line ${stray.join(", ")} starts with "##", which reads as a new section. ` +
      "The box below holds only part of the file, so saving is turned off. " +
      "Edit that line in MESSAGE.md, then reload.",
      "err",
    );
  }
  $("#msg").disabled = blocked;
  $("#msg").value = state.message.text;
  $("#chars").textContent = state.message.text.length;
  $("#type-seg").hidden = platform === "signal";
  applyGates();
  renderMedia();
  renderVariants();
  renderSlots();
  renderRecipients();
  renderService();
  renderHero();
}

// ── Switchboard, timeline, hero ───────────────────────────────────────────

const entry = (p, hst) => overview.find((e) => e.platform === p && e.host === hst);

function fmtWhen(iso) {
  const d = new Date(iso);
  return {
    time: d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false }),
    day: d.toLocaleDateString([], { weekday: "short" }),
    long: d.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" }),
    date: d,
  };
}

function stateWord(e) {
  if (!e) return ["", "…"];
  if (!e.reachable) return ["lost", "Unreachable"];
  if (e.error) return ["lost", "No config"];
  return e.running ? ["live", "Running"] : ["stopped", "Stopped"];
}

function renderBoard() {
  const cur = entry(platform, host);
  const [curCls, curWord] = stateWord(cur);
  $("#rail-dot").className = `dot ${curCls}`;
  $("#rail-now").textContent = NAMES[platform];
  $("#rail-toggle").title = `${NAMES[platform]}: ${curWord}. Tap to switch.`;
  const board = $("#board");
  board.replaceChildren(...["signal", "telegram"].map((p) => h("div",
    { class: "board-group", "data-platform": p },
    h("h2", {}, NAMES[p]),
    ...["local"].map((hst) => {
      const e = entry(p, hst);
      const [cls, word] = stateWord(e);
      const next = e && e.upcoming && e.upcoming[0] ? fmtWhen(e.upcoming[0].at) : null;
      let sub = "";
      if (e && e.reachable && !e.error) {
        sub = `${e.enabled} of ${e.total} on`;
        if (e.running && next) sub += `, next ${next.day} ${next.time}`;
      }
      return h("button", {
        class: "target", type: "button",
        "aria-current": p === platform && hst === host ? "true" : "false",
        onclick: () => switchTo(p, hst),
      },
      h("span", { class: `dot ${cls}`, "aria-hidden": "true" }),
      h("span", { class: "target-host" }, NAMES[hst]),
      h("span", { class: "target-state" }, word),
      sub && h("span", { class: "target-sub" }, sub));
    }),
  )));
}

function renderTimeline() {
  const list = $("#timeline");
  const live = overview.filter((e) => e.reachable && e.running && !e.error);
  const fires = live.flatMap((e) => (e.upcoming || []).map((u) => ({ ...u, platform: e.platform })))
    .sort((a, b) => a.at.localeCompare(b.at)).slice(0, 16);
  if (!fires.length) {
    list.replaceChildren(h("li", { class: "empty hint" },
      live.length ? "No sends in the next 7 days." : "Nothing is running, so nothing will send."));
    return;
  }
  const today = new Date().toDateString();
  const tomorrow = new Date(Date.now() + 864e5).toDateString();
  let lastDate = "";
  const items = [];
  for (const f of fires) {
    const w = fmtWhen(f.at);
    const ds = w.date.toDateString();
    if (ds !== lastDate) {
      lastDate = ds;
      items.push(h("li", { class: "tl-date" },
        ds === today ? "Today" : ds === tomorrow ? "Tomorrow" : w.long));
    }
    items.push(h("li", {},
      h("span", { class: "tl-day" }, w.day),
      h("span", { class: "tl-time" }, w.time),
      h("span", { class: "tl-what", style: `--c: var(--${f.platform})` },
        `${NAMES[f.platform]}, ${slotName(f.platform, f.slot)}`)));
  }
  list.replaceChildren(...items);
}

function willSkip(r) {
  if (!state || !r.enabled || r.bypass_threshold || !(state.threshold > 0)) return false;
  if (platform === "telegram" && r.type !== "group") return false;
  const a = activity[String(r.id)];
  return !!a && a.count !== null && a.count < state.threshold;
}

function countdown(date) {
  let mins = Math.max(0, Math.round((date - Date.now()) / 60000));
  const d = Math.floor(mins / 1440); mins -= d * 1440;
  const hr = Math.floor(mins / 60); mins -= hr * 60;
  if (d) return `in ${d} d ${hr} h`;
  if (hr) return `in ${hr} h ${mins} min`;
  return `in ${mins} min`;
}

function renderHero() {
  const e = entry(platform, host);
  const [, word] = stateWord(e);
  $("#hero-target").replaceChildren(
    h("strong", {}, NAMES[platform]), e ? `, ${word.toLowerCase()}` : "");
  const next = e && e.upcoming && e.upcoming[0];
  const meta = $("#hero-meta");
  if (!next) {
    $("#hero-time").textContent = "--:--";
    $("#hero-day").textContent = e && !e.reachable ? "" : "No sends scheduled";
    meta.textContent = "";
    return;
  }
  const w = fmtWhen(next.at);
  $("#hero-time").textContent = w.time;
  $("#hero-day").textContent = w.long;
  const parts = [`${countdown(w.date)}, ${slotName(platform, next.slot)}`];
  const kids = [];
  if (state) {
    const on = state.recipients.filter((r) => r.enabled);
    const skip = on.filter(willSkip).length;
    parts.push(` to ${on.length} of ${plural(state.recipients.length, noun())}.`);
    kids.push(parts.join(""));
    if (skip) kids.push(" ", h("span", { class: "skip" }, `${skip} will be skipped for low activity.`));
  } else {
    kids.push(parts.join("") + ".");
  }
  if (e && !e.running) kids.push(" The service is stopped here, so this won't send until it starts.");
  meta.replaceChildren(...kids);
}

function setRail(open) {
  $("#rail").classList.toggle("open", open);
  $("#rail-toggle").setAttribute("aria-expanded", String(open));
}
$("#rail-toggle").onclick = () => setRail(!$("#rail").classList.contains("open"));

function switchTo(p, hst) {
  setRail(false);
  if (p === platform && hst === host) return;
  if (isDirty() && !confirm("Discard your unsaved changes?")) return;
  const moved = hst !== host;
  platform = p; host = hst;
  load();
  if (moved) goLive();
}

// Dialog close buttons (no inline handlers: the page's CSP allows only these files to run)
document.querySelectorAll("[data-close]").forEach((b) => { b.onclick = () => b.closest("dialog").close(b.dataset.close); });

// ── Tabs ──────────────────────────────────────────────────────────────────

function showTab(name) {
  $$(".tabs [role=tab]").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.tab === name)));
  $$("[data-panel]").forEach((p) => { p.hidden = p.dataset.panel !== name; });
  const tab = $(`.tabs [data-tab="${name}"]`);
  if (tab) tab.scrollIntoView({ block: "nearest", inline: "nearest" });
  ls.set("tab", name);
  document.body.dataset.tab = name;
  if (name === "chats" && state) loadChats();   // don't wait up to a minute for the background poll
  if (name === "recipients" && state) loadGroupList();   // statuses change hourly; don't show a stale one
}
$$(".tabs [role=tab]").forEach((b) => { b.onclick = () => showTab(b.dataset.tab); });

// ── Message ───────────────────────────────────────────────────────────────

$("#msg").oninput = (e) => {
  state.message.text = e.target.value;
  $("#chars").textContent = e.target.value.length;
  changed();
};

// ── Photos and videos ───────────────────────────────────────────────────
// A message (and each version) carries a list of files from the IMG's
// folder, sent together with the text: an album on Telegram, one message with
// several attachments on Signal. More than one needs "multi_media".

let images = [];                 // file names in the IMG's folder
const MAX_MEDIA = 10;            // console/message.py MAX_MEDIA
const LIB = "IMG's/";
const maxMedia = () => (can("multi_media") ? MAX_MEDIA : 1);
const baseName = (p) => p.split("/").pop();
const isVideo = (p) => VIDEO.test(p);
const libSrc = (p) => `/api/image?${new URLSearchParams({ platform, host, name: baseName(p) })}`;

// One square preview. Files outside IMG's, or that aren't a photo or video,
// show their name instead of a picture.
function mediaTile(path, { small = false } = {}) {
  const shown = path.startsWith(LIB) && (PHOTO.test(path) || isVideo(path));
  const tile = h("span", { class: "tile" + (small ? " small" : ""), title: baseName(path) });
  if (!shown) tile.append(h("span", { class: "tile-name" }, baseName(path)));
  else if (isVideo(path)) {
    tile.append(h("video", { src: libSrc(path) + "#t=0.1", preload: "metadata", muted: true, playsInline: true }),
      h("span", { class: "tile-kind", "aria-hidden": "true" }, "▶"));
  } else {
    tile.append(h("img", { src: libSrc(path), alt: baseName(path), loading: "lazy" }));
  }
  return tile;
}

// What a send time will attach: its version's files, or the main message's.
function filesFor(item) {
  const v = item.variant && state.message.variants.find((x) => x.name === item.variant);
  return (v ? v.image_paths : state.message.image_paths) || [];
}

function mediaStrip(item) {
  const files = filesFor(item);
  if (!files.length) return h("span", { class: "hint" }, "text only");
  return h("span", { class: "thumbs", "aria-label": plural(files.length, "photo or video", "photos and videos") },
    ...files.map((p) => {
      const t = mediaTile(p, { small: true });
      if (PHOTO.test(p) && p.startsWith(LIB)) {
        t.classList.add("zoom");
        t.onclick = () => { $("#viewer-img").src = libSrc(p); $("#viewer-img").alt = baseName(p); $("#viewer").showModal(); };
      }
      return t;
    }));
}

// The editable grid for one list (the main message's, or a version's).
function mediaPicker(list, label) {
  const box = h("div", { class: "media-picker" });
  const draw = () => {
    const tiles = list.map((p, i) => {
      const t = mediaTile(p);
      t.append(h("button", { type: "button", class: "tile-x", "aria-label": `Remove ${baseName(p)}`, title: "Remove",
        onclick: () => { list.splice(i, 1); changed(); draw(); renderSlots(); } }, "×"));
      return t;
    });
    const room = list.length < maxMedia();
    if (room) {
      tiles.push(h("button", { type: "button", class: "tile tile-add", "aria-label": `Add photos or videos to ${label}`,
        onclick: () => pickMedia(list, label).then(() => { draw(); renderSlots(); }) }, h("span", { "aria-hidden": "true" }, "+"), "Add"));
    }
    const hints = [];
    if (!list.length) hints.push("None. This goes out as text only.");
    else hints.push(`${plural(list.length, "file")}, sent together with the text` +
      (platform === "telegram" && list.length > 1 ? " as one album." : "."));
    if (!room && can("multi_media")) hints.push(`${MAX_MEDIA} is the most one message can carry.`);
    if (!room && !can("multi_media")) hints.push(`Sending more than one needs the updated automation on ${THE[host]}.`);
    if (platform === "telegram" && list.some(isVideo) && state.recipients.some((r) => r.type === "secret")) {
      hints.push("Secret chats get the photos only.");
    }
    box.replaceChildren(h("div", { class: "media-grid" }, ...tiles), h("p", { class: "hint" }, hints.join(" ")));
  };
  draw();
  return box;
}

// The library: tick what to send, or upload new files from this device.
async function pickMedia(list, label) {
  const picked = [...list];
  const grid = h("div", { class: "lib-grid" });
  const count = h("span", { class: "hint grow" });
  const drawGrid = () => {
    const files = images.filter((n) => PHOTO.test(n) || isVideo(n)).map((n) => LIB + n);
    const max = maxMedia();
    count.textContent = `${picked.length} of ${max} picked`;
    grid.replaceChildren(...(files.length ? files.map((p) => {
      const on = picked.includes(p);
      const box = h("input", { type: "checkbox", checked: on, "aria-label": baseName(p),
        onchange: (e) => {
          if (e.target.checked) {
            if (max === 1) picked.splice(0);
            if (picked.length >= max) { e.target.checked = false; return; }
            picked.push(p);
          } else picked.splice(picked.indexOf(p), 1);
          drawGrid();
        } });
      const t = mediaTile(p);
      t.append(box, h("span", { class: "tile-order" }, on ? String(picked.indexOf(p) + 1) : ""));
      return h("label", { class: "lib-item" + (on ? " on" : "") }, t, h("span", { class: "lib-name" }, baseName(p)));
    }) : [h("p", { class: "empty" }, "Nothing here yet. Upload a photo or video.")]));
  };
  const input = h("input", { type: "file", accept: "image/*,video/*", multiple: true, hidden: true,
    onchange: async (e) => {
      const files = [...e.target.files];
      e.target.value = "";
      for (const f of files) {
        const form = new FormData();
        form.append("platform", platform); form.append("host", host); form.append("file", f);
        up.textContent = `Uploading ${f.name}…`;
        up.disabled = true;
        try {
          const res = await api("/api/images", { method: "POST", body: form });
          if (!images.includes(baseName(res.image_path))) images.push(baseName(res.image_path));
          if (maxMedia() === 1) picked.splice(0);
          if (!picked.includes(res.image_path) && picked.length < maxMedia()) picked.push(res.image_path);
        } catch (err) {
          banner(`Upload failed: ${err.message}`, "err");
        }
      }
      up.textContent = "Upload from this device"; up.disabled = false;
      drawGrid();
    } });
  const up = h("button", { type: "button", onclick: () => input.click() }, "Upload from this device");
  drawGrid();
  const body = [h("div", { class: "inline" }, count, up, input), grid,
    h("p", { class: "hint" }, "They're sent in the order you tick them.")];
  if (!await dialog(`Photos and videos for ${label}`, body, "Done")) return;
  list.splice(0, list.length, ...picked);
  changed();
}

async function loadImages() {
  images = await api(`/api/images?${q()}`).catch(() => []);
  renderMedia();
  renderVariants();
  if (state) renderSlots();
}

function renderMedia() {
  if (state) $("#media").replaceChildren(mediaPicker(state.message.image_paths, "the main message"));
}

function renderMsgUsage() {
  const total = allSlots().length;
  const own = allSlots().filter((sl) => sl.variant).length;
  $("#msg-usage").textContent = !total ? "No send times use it yet."
    : own ? `Used by ${total - own} of ${plural(total, "send time")}; the rest use another version.`
      : `Used by every send time (${total}).`;
}

function renderVariants() {
  if (!state) return;
  const box = $("#variants");
  const list = state.message.variants;
  box.replaceChildren(...list.map((v, i) => {
    v.image_paths = v.image_paths || [];
    const users = allSlots().filter((sl) => sl.variant === v.name).length;
    const name = h("input", { value: v.name, "aria-label": "Version name", class: "vname",
      onchange: (e) => {
        const next = e.target.value.trim();
        if (!next || list.some((o, j) => j !== i && o.name === next)) { e.target.value = v.name; return; }
        scheduleItems().forEach((sl) => { if (sl.variant === v.name) sl.variant = next; });
        v.name = next; changed(); renderSlots(); renderVariants();
      } });
    return h("div", { class: "variant" },
      h("div", { class: "inline" }, name,
        h("span", { class: "hint grow" }, users ? `Used by ${plural(users, "send time")}` : "Not used yet"),
        h("button", { type: "button", class: "quiet danger", onclick: () => {
          scheduleItems().forEach((sl) => { if (sl.variant === v.name) sl.variant = null; });
          list.splice(i, 1); changed(); renderVariants(); renderSlots();
        } }, "Remove")),
      h("textarea", { rows: "5", class: "sensitive", value: v.text, "aria-label": `Text of ${v.name}`,
        oninput: (e) => { v.text = e.target.value; changed(); } }),
      mediaPicker(v.image_paths, v.name));
  }));
  $("#add-variant").hidden = !can("variants");
  box.closest(".field").hidden = !can("variants") && !list.length;
  renderMsgUsage();
}

$("#add-variant").onclick = () => {
  let n = 1;
  while (state.message.variants.some((v) => v.name === `Version ${n}`)) n++;
  state.message.variants.push({ name: `Version ${n}`, text: "", image_paths: [] });
  changed(); renderVariants();
  const areas = $$("#variants textarea");
  areas[areas.length - 1].focus();
};

// ── Schedule ──────────────────────────────────────────────────────────────
// A steady rhythm ("every 2 hours, 08:00 to 22:00") plus any extra times. The
// rhythm is saved as plain send times (schedule.js), so the automations need
// nothing new.

function renderSlots() {
  renderRhythm();
  renderBusy();
  const r = state.rhythm;
  $("#extras-label").textContent = r ? "Extra send times" : "Send times";
  $("#extras-hint").textContent = "On top of the repeating ones, like one at 09:00 on Mondays.";
  $("#extras-hint").hidden = !r;
  $("#add-slot").textContent = r ? "Add an extra time" : "Add a send time";
  const box = $("#slots");
  if (state.slots.length) box.replaceChildren(...state.slots.map(slotCard));
  else box.replaceChildren(h("p", { class: "empty" }, r ? "None." : "No send times. Repeat every few hours above, or add one."));
  const other = NAMES[OTHER_PLATFORM[platform]];
  $("#copy-schedule").textContent = `Copy send times from ${other}`;
  const items = scheduleItems();
  $("#pause-all").hidden = !items.length;
  $("#pause-all").textContent = items.every((s) => !s.enabled) ? "Resume all" : "Pause all";
  const pace = state.pacing || {};
  $("#pace-min").value = pace.min_seconds || 0;
  $("#pace-max").value = pace.max_seconds || 0;
  renderBlackouts();
  renderMsgUsage();
}

function onSwitch(item, label) {
  return h("label", { class: "switch", title: item.enabled ? "On" : "Paused" },
    h("input", { type: "checkbox", checked: item.enabled, "aria-label": `${label} on`,
      onchange: (e) => { item.enabled = e.target.checked; changed(); renderSlots(); renderHero(); } }),
    h("span"));
}

function dayPicker(item) {
  return h("div", { class: "days", role: "group", "aria-label": "Days" },
    ...DAYS.map((d) => h("button", {
      type: "button", class: (item.days || []).includes(d) ? "on" : "",
      title: d[0].toUpperCase() + d.slice(1), "aria-pressed": String((item.days || []).includes(d)),
      onclick: () => {
        const days = item.days || [];
        item.days = days.includes(d) ? days.filter((x) => x !== d) : DAYS.filter((x) => x === d || days.includes(x));
        changed(); renderSlots();
      },
    }, d.slice(0, 2))));
}

// Who and what: audience, message version, Send now (saved position `at`).
function whoRow(item, label, at) {
  const who = h("div", { class: "slot-who" });
  if (can("targets") || (item.targets && targetsLabel(item.targets) !== "everyone on")) {
    who.append(h("span", { class: "hint" }, "To"),
      h("button", { type: "button", class: "quiet", disabled: !can("targets"),
        onclick: () => editTargets(item, label) }, `${targetsLabel(item.targets)} (${audience(item).length})`));
  }
  const versions = state.message.variants;
  if (versions.length || item.variant) {
    const v = h("select", { "aria-label": "Message version",
      onchange: (e) => { item.variant = e.target.value || null; changed(); renderSlots(); renderVariants(); } },
    h("option", { value: "" }, "Main message"),
    ...versions.map((x) => h("option", { value: x.name }, x.name)));
    if (item.variant && !versions.some((x) => x.name === item.variant)) {
      v.append(h("option", { value: item.variant }, `${item.variant} (missing)`));
    }
    v.value = item.variant || "";
    who.append(h("span", { class: "hint" }, "with"), v);
  }
  who.append(h("span", { class: "hint" }, versions.length || item.variant ? "and" : "Attaches"), mediaStrip(item));
  if (can("control") && at != null) {
    who.append(h("span", { class: "grow" }), h("button", { type: "button", class: "quiet",
      onclick: () => sendNow(item, at, label) }, "Send now"));
  }
  return who.childNodes.length ? who : null;
}

function renderRhythm() {
  const box = $("#rhythm");
  const r = state.rhythm;
  if (!r) {
    box.replaceChildren(h("div", { class: "rhythm" },
      h("p", { class: "hint" }, "Send at a steady pace, like every hour from 08:00 to 22:00, instead of adding each time by hand."),
      h("div", {}, h("button", { type: "button", onclick: () => {
        state.rhythm = { every: 2, from: "08:00", to: "22:00", days: [...DAYS], enabled: true, targets: null, variant: null, idx: null };
        changed(); renderSlots();
      } }, "Repeat every few hours"))));
    return;
  }
  const every = h("select", { class: "every", "aria-label": "Time between sends",
    onchange: (e) => { r.every = Number(e.target.value); changed(); renderSlots(); } },
  ...EVERY.map((n) => h("option", { value: String(n) }, n === 0.25 ? "15 minutes" : n === 0.5 ? "half hour" : n === 1 ? "hour" : `${n} hours`)));
  every.value = String(r.every);
  const time = (k, label) => h("input", { type: "time", value: r[k], "aria-label": label,
    oninput: (e) => { r[k] = e.target.value; changed(); }, onchange: () => renderSlots() });

  const times = rhythmTimes(r);
  let preview;
  if (!r.enabled) preview = "Paused.";
  else if (!times.length) preview = "Pick a start and an end time.";
  else {
    // an end before the start runs into the next morning (08:00 to 03:00)
    const late = pastMidnight(r), last = times[times.length - 1] + (late ? " the next morning" : "");
    const list = times.length <= 6 ? [...times.slice(0, -1), last].join(", ") : `${times.slice(0, 3).join(", ")} … ${last}`;
    preview = `${plural(times.length, "send")} ${daysLabel(r.days) === "every day" ? "a day" : "on each of those days"}: ${list}. ` +
      `Quiet from ${times[times.length - 1]} to ${r.from}.`;
    if (times.length < 3) preview += " With fewer than 3 a day, these show as separate times after saving.";
  }

  box.replaceChildren(h("div", { class: "rhythm" + (r.enabled ? "" : " off") },
    h("div", { class: "rhythm-head" }, onSwitch(r, "Repeating"),
      h("span", { class: "rhythm-every" }, "Every", every)),
    h("div", { class: "rhythm-window" }, "from", time("from", "First send"), "until", time("to", "Last send")),
    dayPicker(r),
    whoRow(r, "the repeating schedule", r.idx ? r.idx[0] : null),
    h("div", { class: "rhythm-foot" }, h("p", { class: "slot-preview" }, preview),
      h("button", { type: "button", class: "quiet danger", onclick: () => { state.rhythm = null; changed(); renderSlots(); } },
        "Stop repeating"))));
}

let lastThreshold = 8;

// "Only send to busy groups": the activity threshold, with what it means right now.
function renderBusy() {
  if (!state) return;
  const on = state.threshold > 0;
  if (on) lastThreshold = state.threshold;
  $("#busy-on").checked = on;
  $("#busy-body").hidden = !on;
  if (document.activeElement !== $("#threshold")) $("#threshold").value = lastThreshold;
  const groups = state.recipients.filter((r) => r.enabled && (platform === "signal" || r.type === "group"));
  const skipped = groups.filter(willSkip);
  let text;
  if (!on) text = "Every group gets every send.";
  else if (!Object.keys(activity).length) text = "A group with no sends yet always gets one.";
  else if (skipped.length) {
    text = `Right now ${groups.length - skipped.length} of ${plural(groups.length, "group")} would get the next send. ` +
      `Too quiet: ${names(skipped)}.`;
  } else text = `Right now every group would get the next send (${groups.length}).`;
  if (platform === "telegram") text += " Direct messages and secret chats always get it.";
  $("#threshold-hint").textContent = text;
}

function audience(slot) {
  const t = slot.targets;
  const tags = new Set((t && t.tags) || []), ids = new Set(((t && t.ids) || []).map(String));
  const everyone = !tags.size && !ids.size;
  return state.recipients.filter((r) => r.enabled &&
    (everyone || ids.has(String(r.id)) || (r.tags || []).some((x) => tags.has(x))));
}

function slotCard(slot, i) {
  const label = `${state.rhythm ? "Extra time" : "Send time"} ${i + 1}`;
  const time = h("input", {
    type: "time", value: slot.time, "aria-label": label,
    oninput: (e) => { slot.time = e.target.value; changed(); },
    onchange: () => renderSlots(),
  });

  const when = h("div", { class: "slot-when" });
  const modes = [["weekly", "On these days"]];
  if (platform === "telegram") modes.push(["interval", "Every few days"]);
  if (can("one_off") || slot.mode === "once") modes.push(["once", "On one date"]);
  if (modes.length > 1) {
    const mode = h("select", { "aria-label": "Repeat",
      onchange: (e) => {
        slot.mode = e.target.value;
        slot.days = slot.mode === "weekly" ? (slot.days && slot.days.length ? slot.days : ["monday"]) : null;
        slot.interval_days = slot.mode === "interval" ? slot.interval_days || 1 : null;
        slot.start = slot.mode === "interval" && can("interval_start") ? slot.start || isoDay() : null;
        slot.date = slot.mode === "once" ? slot.date || isoDay(new Date(Date.now() + 864e5)) : null;
        changed(); renderSlots();
      } }, ...modes.map(([v, l]) => h("option", { value: v }, l)));
    mode.value = slot.mode;
    when.append(mode);
  }
  if (slot.mode === "interval") {
    when.append("every", h("input", {
      type: "number", min: "1", value: slot.interval_days, "aria-label": "Days between sends",
      oninput: (e) => { slot.interval_days = parseInt(e.target.value, 10); changed(); },
    }), "days");
    // the first day it sends; then every Nth day on the calendar, whatever restarts in between
    if (can("interval_start") || slot.start) when.append(" from", h("input", { type: "date", value: slot.start || "", "aria-label": "First day",
      onchange: (e) => { slot.start = e.target.value || null; changed(); renderSlots(); } }));
  } else if (slot.mode === "once") {
    when.append(h("input", { type: "date", value: slot.date || "", "aria-label": "Date",
      onchange: (e) => { slot.date = e.target.value; changed(); renderSlots(); } }));
  } else {
    when.append(dayPicker(slot));
  }

  const remove = h("button", { type: "button", class: "quiet danger",
    onclick: () => { state.slots.splice(i, 1); changed(); renderSlots(); } }, "Remove");

  const same = original && slot.idx != null && original.slots.some((o) => o.idx === slot.idx && slotSummary(o) === slotSummary(slot));
  let preview;
  if (coveredBy(state.rhythm, slot)) preview = "The repeating times already send at this time, so this one is left out when you save.";
  else if (!slot.enabled) preview = "Paused.";
  else if (slot.mode === "once") preview = slot.date ? `Once, on ${fmtDay(slot.date)} at ${slot.time}.` : "Pick a date.";
  else if (slot.mode === "weekly") preview = `${daysLabel(slot.days)[0].toUpperCase()}${daysLabel(slot.days).slice(1)} at ${slot.time}.`;
  else if (!same) preview = "Save to see when this fires next.";
  else if (slot.preview && slot.preview.length) preview = "Next: " + slot.preview.join(", ");
  else preview = "Never fires.";

  return h("div", { class: "slot" + (slot.enabled ? "" : " off") },
    h("div", { class: "slot-time" }, time),
    when,
    h("div", { class: "slot-tools" }, onSwitch(slot, label), remove),
    whoRow(slot, label.toLowerCase(), slot.idx),
    h("p", { class: "slot-preview" }, preview));
}

async function editTargets(slot, label) {
  const t = slot.targets || { tags: [], ids: [] };
  const tagBoxes = allTags().map((tag) => h("label", { class: "check" },
    h("input", { type: "checkbox", value: tag, checked: (t.tags || []).includes(tag) }), tag));
  const search = h("input", { type: "search", placeholder: "Search", "aria-label": "Search recipients" });
  const picked = new Set((t.ids || []).map(String));
  const list = h("div", { class: "pick-list" });
  const draw = () => {
    const term = search.value.toLowerCase();
    list.replaceChildren(...state.recipients
      .filter((r) => !term || String(r.name).toLowerCase().includes(term) || String(r.id).includes(term))
      .map((r) => h("label", { class: "check" },
        h("input", { type: "checkbox", checked: picked.has(String(r.id)),
          onchange: (e) => { if (e.target.checked) picked.add(String(r.id)); else picked.delete(String(r.id)); } }),
        h("span", { class: r.enabled ? "" : "hint" }, r.name || String(r.id)))));
  };
  search.oninput = draw;
  draw();
  const body = [
    h("p", { class: "hint" }, "Leave everything unticked to send to everyone who is on. Only recipients who are on get it."),
    h("span", { class: "field-label" }, "Tags"),
    tagBoxes.length ? h("div", { class: "chips" }, ...tagBoxes) : h("p", { class: "hint" }, "No tags yet. Add them on the Recipients tab."),
    h("span", { class: "field-label" }, "Also these recipients"), search, list,
  ];
  if (!await dialog(`Who ${label} goes to`, body, "Done")) return;
  const tags = tagBoxes.map((l) => l.firstChild).filter((c) => c.checked).map((c) => c.value);
  const ids = state.recipients.filter((r) => picked.has(String(r.id))).map((r) => r.id);
  slot.targets = tags.length || ids.length ? { tags, ids } : null;
  changed(); renderSlots();
}

async function sendNow(item, at, label) {
  if (isDirty()) { banner("Save or discard your changes first. Send now uses the saved settings.", "err"); return; }
  const people = audience(item).filter((r) => !(r.paused_until && r.paused_until >= isoDay()));
  const running = state.service.running;
  const body = [h("p", {}, `Sends the ${item.variant ? `"${item.variant}" version` : "main message"} ` +
    `to the ${plural(people.length, noun())} that ${label} goes to, right now. ` +
    "Busy-groups-only and days off don't apply.")];
  if (!running) body.push(h("p", { class: "hint" }, "The service is stopped here, so it goes out when the service starts."));
  if (!await dialog("Send now?", body, `Send to ${people.length}`)) return;
  try {
    await post("/api/request", { platform, host, kind: "now", slot: at });
    banner(`Queued. The automation picks it up within 15 seconds; results show under Service, Recent sends.`, "ok");
  } catch (err) {
    banner(`Not sent: ${err.message}`, "err");
  }
}

function renderBlackouts() {
  $("#blackouts").replaceChildren(...[...state.blackout_dates].sort().map((d) => h("span", { class: "chip" },
    fmtDay(d), h("button", { type: "button", class: "x", "aria-label": `Remove ${d}`,
      onclick: () => { state.blackout_dates = state.blackout_dates.filter((x) => x !== d); changed(); renderBlackouts(); } }, "×"))));
}

$("#blackout-btn").onclick = () => {
  const d = $("#blackout-add").value;
  if (!d || state.blackout_dates.includes(d)) return;
  state.blackout_dates.push(d);
  $("#blackout-add").value = "";
  changed(); renderBlackouts();
};

for (const id of ["#pace-min", "#pace-max"]) {
  $(id).oninput = () => {
    const lo = Math.max(0, parseInt($("#pace-min").value, 10) || 0);
    const hi = Math.max(0, parseInt($("#pace-max").value, 10) || 0);
    state.pacing = lo || hi ? { min_seconds: lo, max_seconds: Math.max(lo, hi) } : null;
    changed();
  };
}

$("#add-slot").onclick = () => {
  state.slots.push(platform === "telegram" && !state.rhythm
    ? { time: "12:00", mode: "interval", days: null, interval_days: 1, enabled: true, preview: [] }
    : { time: "09:00", mode: "weekly", days: ["monday"], interval_days: null, enabled: true, preview: [] });
  changed(); renderSlots();
};

const setThreshold = (v) => { state.threshold = v; changed(); renderRecipients(); renderHero(); renderBusy(); };
$("#busy-on").onchange = (e) => setThreshold(e.target.checked ? lastThreshold : 0);
$("#threshold").oninput = (e) => { const v = parseInt(e.target.value, 10); if (v >= 1) setThreshold(v); };
$("#threshold").onchange = (e) => { e.target.value = lastThreshold; };
$("#th-down").onclick = () => setThreshold(Math.max(1, lastThreshold - 1));
$("#th-up").onclick = () => setThreshold(lastThreshold + 1);

$("#copy-schedule").onclick = async () => {
  const from = OTHER_PLATFORM[platform];
  let other;
  try {
    other = await api(`/api/state?platform=${from}&host=${host}`);
  } catch (err) {
    banner(`Can't read ${NAMES[from]} on ${THE[host]}: ${err.message}`, "err");
    return;
  }
  let slots = other.slots.map(({ preview, ...s }) => s);
  const dropped = platform === "signal" ? slots.filter((s) => s.mode === "interval").length : 0;
  if (dropped) slots = slots.filter((s) => s.mode !== "interval");
  const body = [h("p", {}, `Replace the ${plural(allSlots().length, "send time")} here with ` +
    `${NAMES[from]}'s ${plural(slots.length, "send time")}?`)];
  if (dropped) body.push(h("p", { class: "hint" }, `${plural(dropped, "time")} that repeat every few days can't be copied, because Signal only repeats on set days.`));
  if (!await dialog(`Copy send times from ${NAMES[from]}`, body, "Replace times")) return;
  const { rhythm, rest } = detectRhythm(slots);
  state.rhythm = rhythm && { ...rhythm, idx: null };
  state.slots = rest;
  changed(); renderSlots();
};

$("#pause-all").onclick = async () => {
  const key = `pause:${platform}:${host}`;
  const items = scheduleItems();
  if (items.every((s) => !s.enabled)) {
    const stash = (await api(`/api/store/${key}`).catch(() => ({}))).value;
    items.forEach((s, i) => { s.enabled = stash && i < stash.length ? stash[i] : true; });
    await post(`/api/store/${key}`, { value: null }, "PUT").catch(() => {});
    banner("Send times restored to how they were before the pause. Apply to make it live.");
  } else {
    await post(`/api/store/${key}`, { value: items.map((s) => s.enabled) }, "PUT").catch(() => {});
    items.forEach((s) => { s.enabled = false; });
    banner("All send times paused. Apply to make it live; Resume brings back the ones that were on.");
  }
  changed(); renderSlots(); renderHero();
};

// ── Recipients ────────────────────────────────────────────────────────────

let typeFilter = "all";

function allTags() {
  return [...new Set(state.recipients.flatMap((r) => r.tags || []))].sort((a, b) => a.localeCompare(b));
}

function visible() {
  const term = $("#search").value.trim().toLowerCase();
  const tag = $("#tag-filter").value;
  const show = $("#show-filter").value;
  let rows = state.recipients.map((r, i) => ({ r, i })).filter(({ r }) => {
    if (typeFilter !== "all" && r.type !== typeFilter) return false;
    if (tag === "__none" ? (r.tags || []).length : tag && !(r.tags || []).includes(tag)) return false;
    if (show === "on" && !r.enabled) return false;
    if (show === "off" && r.enabled) return false;
    if (show === "skip" && !willSkip(r)) return false;
    if (show === "cansend" && postStatus(r) !== "") return false;
    if (show === "cantsend" && !postStatus(r)) return false;
    if (!term) return true;
    return String(r.name).toLowerCase().includes(term) || String(r.id).toLowerCase().includes(term) ||
      (r.tags || []).some((t) => t.toLowerCase().includes(term));
  });
  const sort = $("#sort").value;
  const by = {
    name: (a, b) => String(a.r.name).localeCompare(String(b.r.name)),
    type: (a, b) => a.r.type.localeCompare(b.r.type) || String(a.r.name).localeCompare(String(b.r.name)),
    activity: (a, b) => actCount(a.r) - actCount(b.r),
  }[sort];
  if (by) rows = rows.slice().sort(by);
  return rows;
}

function actCount(r) {
  const a = activity[String(r.id)];
  return a ? (a.count === null ? 1e9 : a.count) : 2e9;
}

function renderTagFilter() {
  const sel = $("#tag-filter");
  const cur = sel.value;
  const tags = allTags();
  sel.replaceChildren(h("option", { value: "" }, "Any tag"),
    ...tags.map((t) => h("option", { value: t }, t)),
    h("option", { value: "__none" }, "No tags"));
  sel.value = tags.includes(cur) || cur === "__none" ? cur : "";
}

function renderCounts() {
  if (!state) return;
  const on = state.recipients.filter((r) => r.enabled).length;
  $("#tab-rcount").textContent = `${on}/${state.recipients.length}`;
}

function renderRecipients() {
  if (!state) return;
  renderTagFilter();
  const rows = visible();
  const box = $("#recipients");
  const on = state.recipients.filter((r) => r.enabled).length;
  const cant = state.recipients.filter((r) => postStatus(r)).length;
  // still on but can't be sent to: offer to turn them off (saved with the next save)
  const stuck = state.recipients.filter((r) => r.enabled && postStatus(r));
  const tidy = $("#tidy");
  tidy.hidden = !stuck.length;
  if (stuck.length) tidy.replaceChildren(
    h("span", {}, `${plural(stuck.length, "group")} on the list can't be sent to, so scheduled sends skip ${stuck.length === 1 ? "it" : "them"}.`),
    h("button", { type: "button", onclick: () => {
      for (const r of stuck) r.enabled = false;
      changed(); renderRecipients(); renderHero();
    } }, `Turn ${stuck.length === 1 ? "it" : "them"} off`));
  $("#rcount").textContent = `${plural(rows.length, "shown", "shown")}, ${on} of ${plural(state.recipients.length, noun())} on`
    + (cant ? `, ${cant} can't be sent to (skipped)` : "");
  if (!rows.length) {
    box.replaceChildren(h("p", { class: "empty", style: "padding: 1rem" },
      state.recipients.length ? "Nothing matches. Clear the search or filters." : `No ${noun()}s yet. Add one below.`));
  } else {
    box.replaceChildren(...rows.map(({ r, i }, pos) => recipientRow(r, i, rows, pos)));
  }
  const allSel = rows.length > 0 && rows.every(({ r }) => selected.has(r));
  $("#select-shown").checked = allSel;
  $("#select-shown").indeterminate = !allSel && rows.some(({ r }) => selected.has(r));
  renderSelbar();
  renderCounts();
  renderOtherGroups();
  if (!on && state.recipients.length) banner(`No ${noun()}s are on, so nothing will send.`);
}

// Groups you're in that aren't on the list, so the tab shows all of them.
function renderOtherGroups() {
  const box = $("#other-groups");
  const listed = new Set(state.recipients.map((r) => String(r.id)));
  const rest = groupList ? groupList.all.filter((g) => !listed.has(String(g.id))) : [];
  box.hidden = !rest.length;
  if (!rest.length) return box.replaceChildren();
  box.replaceChildren(h("h3", {}, `Other groups you're in (${rest.length})`),
    h("p", { class: "hint" }, "Not on the list, so scheduled sends don't reach them. Add one to send to it."),
    ...rest.sort((a, b) => a.name.localeCompare(b.name)).map((g) => h("div", { class: "rrow other" },
      h("span", { class: "rname" }, g.name || String(g.id)),
      h("span", { class: "tags" }, postChip(groupList.known ? g.post || "" : null)),
      h("span", { class: "act" }, g.members ? plural(g.members, "member") : ""),
      g.post ? h("span") : h("button", { type: "button", class: "quiet", onclick: () => {
        state.recipients.push({ type: "group", id: g.id, name: g.name, enabled: true, tags: [] });
        changed(); renderRecipients(); renderHero();
      } }, "Add"))));
}
const postChip = (why) => why === null ? null : why
  ? h("span", { class: "flag", title: `Can't send: ${POST_WHY[why] || why}. Scheduled sends skip it.` }, `can't send · ${POST_SHORT[why] || why}`)
  : h("span", { class: "ok-chip" }, "can send");

function recipientRow(r, i, rows, pos) {
  const a = activity[String(r.id)];
  const isGroup = platform === "signal" || r.type === "group";
  const sentAt = lastSent[String(r.id)];
  let act = "";
  if (isGroup && a) act = a.count === null ? (sentAt ? "" : "no sends yet") : `${a.count} since last send`;
  if (sentAt) act = act ? `${act}, sent ${ago(sentAt)}` : `sent ${ago(sentAt)}`;
  const rec = sendRecord[String(r.id)];
  const recText = rec && (rec.failed ? `${rec.sent} of ${rec.sent + rec.failed} sent in 24 h` : `${rec.sent} sent in 24 h`);
  const skip = willSkip(r);
  const today = isoDay();
  const isPaused = r.paused_until && r.paused_until >= today;

  const pick = h("input", { type: "checkbox", checked: selected.has(r), "aria-label": `Select ${r.name || r.id}`,
    onclick: (e) => {
      if (e.shiftKey && lastPicked !== null) {
        const from = Math.min(lastPicked, pos), to = Math.max(lastPicked, pos);
        for (let k = from; k <= to; k++) {
          if (e.target.checked) selected.add(rows[k].r); else selected.delete(rows[k].r);
        }
      } else if (e.target.checked) selected.add(r); else selected.delete(r);
      lastPicked = pos;
      renderRecipients();
    } });

  return h("div", { class: "rrow" + (r.enabled ? "" : " off") + (selected.has(r) ? " selected" : "") },
    pick,
    h("label", { class: "switch", title: r.enabled ? "On" : "Off" },
      h("input", { type: "checkbox", checked: r.enabled, "aria-label": `${r.name || r.id} on`,
        onchange: (e) => { r.enabled = e.target.checked; changed(); renderRecipients(); renderHero(); } }),
      h("span")),
    h("input", { class: "rname", value: r.name, placeholder: "No name", "aria-label": "Name",
      oninput: (e) => { r.name = e.target.value; changed(); } }),
    platform === "telegram" ? h("span", { class: "pill" }, r.type === "dm" ? "DM" : r.type) : h("span"),
    h("span", { class: "tags" },
      postChip(postStatus(r)),
      isPaused ? h("span", { class: "flag" }, `paused until ${fmtDay(r.paused_until)}`) : null,
      r.bypass_threshold ? h("span", { class: "flag" }, "always sends") : null,
      ...(r.tags || []).map((t) => h("span", { class: "tag" }, t))),
    h("span", { class: "act" + (skip ? " skip" : ""), title: skip ? `Below the threshold of ${state.threshold}` : "" },
      skip ? `${a.count} msgs, skips next send` : act,
      recText ? h("span", { class: "rec" + (rec.failed ? " bad" : "") }, recText) : null),
    h("span", { class: "rid-wrap" },
      h("span", { class: "rid", title: String(r.id) }, String(r.id)),
      h("button", { type: "button", class: "x", "aria-label": `Details for ${r.name || r.id}`,
        title: "Details", onclick: () => editRecipient(r) }, "⋯")));
}

async function editRecipient(r) {
  const field = (label, el, hint) => h("label", { class: "field" },
    h("span", { class: "field-label" }, label), hint ? h("span", { class: "hint" }, hint) : null, el);
  const tags = h("input", { value: (r.tags || []).join(", "), "aria-label": "Tags", placeholder: "family, work" });
  const body = [field("Tags", tags, "Separate with commas.")];
  const pause = h("input", { type: "date", value: r.paused_until || "", "aria-label": "Paused until" });
  const always = h("input", { type: "checkbox", checked: !!r.bypass_threshold });
  if (can("paused_until") || r.paused_until) {
    body.push(field("Paused until", pause, "Skipped by scheduled sends through this date. Clear it to resume."));
  }
  if (can("bypass_threshold") || r.bypass_threshold) {
    body.push(h("label", { class: "check" }, always, "Always send, even when the group is quiet"));
  }
  const mine = sendLog.filter((x) => String(x.id) === String(r.id)).slice(-5).reverse();
  if (mine.length) {
    body.push(h("span", { class: "field-label" }, "Recent sends"),
      h("ul", {}, ...mine.map((x) => h("li", {}, `${new Date(x.at).toLocaleString()}: ${outcomeText(x.outcome)}`))));
  }
  // Remove lives here, not on the row, so one stray tap can't drop someone.
  let remove = false;
  body.push(h("div", { class: "inline" }, h("p", { class: "hint grow" }, `Id ${r.id}`),
    h("button", { type: "button", class: "quiet danger",
      onclick: () => { remove = true; $("#dlg").close("ok"); } }, "Remove from the list")));
  if (!await dialog(r.name || String(r.id), body, "Done")) return;
  if (remove) {
    state.recipients.splice(state.recipients.indexOf(r), 1);
    selected.delete(r);
    changed(); renderRecipients(); renderHero();
    return;
  }
  r.tags = [...new Set(tags.value.split(",").map((t) => t.trim()).filter(Boolean))];
  r.paused_until = pause.value || null;
  r.bypass_threshold = always.checked;
  changed(); renderRecipients(); renderHero();
}

function renderSelbar() {
  $("#selbar").hidden = selected.size === 0;
  $("#selcount").textContent = `${selected.size} selected`;
}

["#search", "#tag-filter", "#show-filter", "#sort"].forEach((s) => {
  $(s).addEventListener(s === "#search" ? "input" : "change", () => { lastPicked = null; renderRecipients(); });
});
// Folded away, a filter that hides people would be easy to forget: say it.
["#tag-filter", "#show-filter"].forEach((s) => $(s).addEventListener("change", () => {
  const n = ["#tag-filter", "#show-filter"].filter((x) => !["", "all"].includes($(x).value)).length;
  $("#filters-on").textContent = n ? ` (${n} on)` : "";
}));

$("#type-seg").onclick = (e) => {
  if (e.target.tagName !== "BUTTON") return;
  [...e.currentTarget.children].forEach((b) => b.classList.toggle("on", b === e.target));
  typeFilter = e.target.dataset.v;
  lastPicked = null;
  renderRecipients();
};

$("#select-shown").onchange = (e) => {
  for (const { r } of visible()) { if (e.target.checked) selected.add(r); else selected.delete(r); }
  renderRecipients();
};

function tagInput() {
  const list = h("datalist", { id: "tag-options" }, ...allTags().map((t) => h("option", { value: t })));
  const input = h("input", { list: "tag-options", placeholder: "e.g. family", "aria-label": "Tag" });
  return { input, nodes: [h("label", { class: "field" }, h("span", { class: "field-label" }, "Tag"), input), list] };
}

$("#selbar").onclick = async (e) => {
  const act = e.target.dataset && e.target.dataset.bulk;
  if (!act) return;
  const picked = [...selected];
  if (act === "on" || act === "off") picked.forEach((r) => { r.enabled = act === "on"; });
  if (act === "clear") selected.clear();
  if (act === "invert") {
    for (const { r } of visible()) { if (selected.has(r)) selected.delete(r); else selected.add(r); }
  }
  if (act === "tag") {
    const { input, nodes } = tagInput();
    if (!await dialog(`Tag ${plural(picked.length, noun())}`, nodes, "Add tag")) return;
    const t = input.value.trim();
    if (t) picked.forEach((r) => { if (!r.tags.includes(t)) r.tags = [...r.tags, t]; });
  }
  if (act === "untag") {
    const present = [...new Set(picked.flatMap((r) => r.tags))].sort();
    if (!present.length) { banner("None of the selected have tags."); return; }
    const sel = h("select", { "aria-label": "Tag" }, ...present.map((t) => h("option", { value: t }, t)));
    if (!await dialog("Remove a tag", [sel], "Remove tag")) return;
    picked.forEach((r) => { r.tags = r.tags.filter((t) => t !== sel.value); });
  }
  if (act === "pause") {
    const until = h("input", { type: "date", "aria-label": "Paused until",
      min: isoDay() });
    if (!await dialog(`Pause ${plural(picked.length, noun())}`, [
      h("p", { class: "hint" }, "Scheduled sends skip them through this date. Leave it empty to unpause."), until],
    "Set pause")) return;
    picked.forEach((r) => { r.paused_until = until.value || null; });
  }
  if (act === "test") {
    if (!await dialog(`Send a test to ${plural(picked.length, noun())}?`, [h("p", {},
      `${names(picked)} get a short test message from the automation on ${THE[host]}, not your real message.`)],
    "Send test")) return;
    try {
      await post("/api/request", { platform, host, kind: "test", ids: picked.map((r) => r.id) });
      banner("Test queued. The automation sends it within 15 seconds.", "ok");
    } catch (err) {
      banner(`Test not sent: ${err.message}`, "err");
    }
    return;
  }
  if (act === "remove") {
    if (!await dialog(`Remove ${plural(picked.length, noun())}?`,
      [h("p", {}, `${names(picked)} will stop getting messages and leave this list. You can undo with Discard until you save.`)],
      "Remove", { danger: true })) return;
    state.recipients = state.recipients.filter((r) => !selected.has(r));
    selected.clear();
  }
  changed(); renderRecipients(); renderHero();
};

function parseId(raw) {
  const id = String(raw).trim();
  // Telegram ids are numbers; keep them numeric so the config matches what the
  // automation writes itself.
  return platform === "telegram" && /^-?\d+$/.test(id) ? Number(id) : id;
}

$("#add-recipient").onclick = async () => {
  const id = h("input", { "aria-label": "Id", placeholder: platform === "signal" ? "group.…" : "e.g. -1001234567890" });
  const name = h("input", { "aria-label": "Name" });
  const type = h("select", { "aria-label": "Type" },
    h("option", { value: "dm" }, "DM"), h("option", { value: "group" }, "Group"), h("option", { value: "secret" }, "Secret chat"));
  const { input: tag, nodes } = tagInput();
  const field = (label, el) => h("label", { class: "field" }, h("span", { class: "field-label" }, label), el);
  const body = [field("Id", id), field("Name", name)];
  if (platform === "telegram") body.push(field("Type", type));
  body.push(...nodes);
  if (!await dialog(`Add a ${noun()}`, body, "Add")) return;
  if (!id.value.trim()) { banner("Nothing added: the id was empty."); return; }
  state.recipients.push({
    type: platform === "signal" ? "group" : type.value, id: parseId(id.value),
    name: name.value.trim(), enabled: true, tags: tag.value.trim() ? [tag.value.trim()] : [],
  });
  changed(); renderRecipients(); renderHero();
};

$("#import-recipients").onclick = async () => {
  const area = h("textarea", { rows: "8", "aria-label": "List",
    placeholder: platform === "signal" ? "group.abc…, Book club" : "-1001234567890, Book club, group\n5550123, Ada, dm" });
  const { input: tag, nodes } = tagInput();
  const help = h("p", { class: "hint" }, platform === "signal"
    ? "One per line: id, then name."
    : "One per line: id, name, then type (dm, group or secret; dm if left out).");
  if (!await dialog(`Paste a list of ${noun()}s`, [help, area, ...nodes], "Add them")) return;
  const have = new Set(state.recipients.map((r) => String(r.id)));
  let added = 0, skipped = 0;
  for (const line of area.value.split("\n")) {
    if (!line.trim()) continue;
    const [rawId, rawName = "", rawType = "dm"] = line.split(",").map((s) => s.trim());
    const t = platform === "signal" ? "group" : rawType.toLowerCase();
    if (!rawId || have.has(String(parseId(rawId))) || !["dm", "group", "secret"].includes(t)) { skipped++; continue; }
    have.add(String(parseId(rawId)));
    state.recipients.push({ type: t, id: parseId(rawId), name: rawName, enabled: true,
      tags: tag.value.trim() ? [tag.value.trim()] : [] });
    added++;
  }
  banner(`Added ${plural(added, noun())}` + (skipped ? `, skipped ${skipped} (duplicate or unreadable).` : "."));
  changed(); renderRecipients(); renderHero();
};

$("#pick-chats").onclick = async () => {
  let data;
  try {
    data = await api(`/api/chats?${q()}`);
  } catch (err) {
    banner(`Couldn't read the chat list: ${err.message}`, "err");
    return;
  }
  const have = new Set(state.recipients.map((r) => String(r.id)));
  const fresh = data.chats.filter((c) => !have.has(String(c.id)));
  if (!fresh.length) {
    await dialog("Pick from your chats", [h("p", {}, data.chats.length
      ? "Every chat the automation knows about is already in your list."
      : "The automation hasn't listed your chats yet. It does this each time it starts.")], "Close", { cancel: false });
    return;
  }
  const search = h("input", { type: "search", placeholder: "Search", "aria-label": "Search chats" });
  const picked = new Set();
  const list = h("div", { class: "pick-list" });
  const draw = () => {
    const term = search.value.toLowerCase();
    list.replaceChildren(...fresh.filter((c) => !term || c.name.toLowerCase().includes(term))
      .map((c) => h("label", { class: "check" },
        h("input", { type: "checkbox", checked: picked.has(c),
          onchange: (e) => { if (e.target.checked) picked.add(c); else picked.delete(c); } }),
        c.name || String(c.id), platform === "telegram" ? h("span", { class: "pill" }, c.type === "dm" ? "DM" : c.type) : null)));
  };
  search.oninput = draw;
  draw();
  const when = data.updated_at ? `Listed ${ago(new Date(data.updated_at))}.` : "";
  if (!await dialog("Pick from your chats", [h("p", { class: "hint" },
    `${plural(fresh.length, "chat")} not in your list yet. ${when} New ones start turned off.`), search, list], "Add picked")) return;
  for (const c of picked) {
    state.recipients.push({ type: platform === "signal" ? "group" : c.type, id: c.id, name: c.name,
      enabled: false, tags: [], paused_until: null, bypass_threshold: false });
  }
  if (picked.size) banner(`Added ${plural(picked.size, noun())}, turned off. Turn them on when ready.`);
  changed(); renderRecipients();
};

// Saved sets: named lists of who is on, kept by the console, not the config.

async function loadSets() {
  sets = (await api(`/api/store/sets:${platform}`).catch(() => ({}))).value || {};
  renderSets();
}

function renderSets() {
  const names_ = Object.keys(sets).sort();
  const sel = $("#set-pick");
  sel.replaceChildren(...(names_.length
    ? names_.map((n) => h("option", { value: n }, `${n} (${sets[n].length})`))
    : [h("option", { value: "" }, "No saved sets yet")]));
  $("#set-use").disabled = $("#set-delete").disabled = !names_.length;
}

$("#set-save").onclick = async () => {
  const name = h("input", { "aria-label": "Set name", placeholder: "e.g. Weekend list" });
  const on = state.recipients.filter((r) => r.enabled);
  if (!await dialog("Save who's on as a set",
    [h("p", {}, `Saves the ${plural(on.length, noun())} that are on right now.`), name], "Save set")) return;
  const n = name.value.trim();
  if (!n) return;
  sets[n] = on.map((r) => String(r.id));
  await post(`/api/store/sets:${platform}`, { value: sets }, "PUT");
  renderSets();
  $("#set-pick").value = n;
};

$("#set-use").onclick = async () => {
  const n = $("#set-pick").value;
  const ids = new Set(sets[n] || []);
  const on = state.recipients.filter((r) => ids.has(String(r.id))).length;
  if (!await dialog(`Use "${n}"`, [h("p", {},
    `Turns on the ${plural(on, noun())} in this set and turns everyone else off. Nothing is sent until you apply.`)],
    "Use set")) return;
  state.recipients.forEach((r) => { r.enabled = ids.has(String(r.id)); });
  changed(); renderRecipients(); renderHero();
};

$("#set-delete").onclick = async () => {
  const n = $("#set-pick").value;
  if (!await dialog(`Delete "${n}"?`, [h("p", {}, "Only the saved set is deleted. Recipients stay as they are.")],
    "Delete set", { danger: true })) return;
  delete sets[n];
  await post(`/api/store/sets:${platform}`, { value: sets }, "PUT");
  renderSets();
};

// ── Chats (both apps, this machine, as long as each keeps them) ────────────────────────────
// Independent of the Signal/Telegram switch: one list for both. Sends are
// queued as control requests; the automation sends within ~15 s and the
// message shows up here on the next refresh.

let chats = new Map();        // "platform:chat" -> {platform, chat, type, name, msgs}
let chatAvail = {};           // platform -> automation supports chats
let chatActs = {};            // platform -> it takes react / edit / delete / quote
let chatJoin = {};            // platform -> it can join a group from an invite link
let chatGroups = {};          // platform -> it keeps group messages (read-only here)
let chatAlbums = {};          // platform -> several photos and videos in one reply
let chatReceipts = {};        // platform -> it records when your messages were delivered and read
let chatKeep = {};            // platform -> hours its automation keeps messages
let chatUnreadKeep = {};      // platform -> it keeps a direct message you haven't opened past that
let chatCaptcha = {};         // platform -> Signal wants a captcha before messaging someone new
let chatUnreadCheck = {};     // platform -> it can ask the app what's still unread there (Telegram)
const windowLabel = (p) => `last ${keepLabel(chatKeep[p] || 24)}`;
let chatView = "direct";      // the list shows "direct" chats, "unread" ones, or "groups"
try { if (["groups", "unread"].includes(localStorage.getItem("chat-view"))) chatView = localStorage.getItem("chat-view"); } catch { /* private mode */ }
let chatApp = "all";          // the Groups list shows "all", "signal" or "telegram"
try { if (["signal", "telegram"].includes(localStorage.getItem("chat-app"))) chatApp = localStorage.getItem("chat-app"); } catch { /* private mode */ }
const isGroup = (c) => c.type === "group";
let openChat = null;          // key of the thread on screen
// key -> ts of the newest message you've looked at. Kept in the console's
// store on the server, not the phone, since the keys are numbers and user ids.
let seen = null;
try { localStorage.removeItem("chat-seen"); } catch { /* older pages kept it here */ }

const chatKey = (p, chat) => `${p}:${chat}`;
// "Ola N." -> "ON", "@dev" -> "D", "+3584…" -> "#"
const initials = (name) => (String(name).match(/\p{L}+/gu) || ["#"]).slice(0, 2).map((w) => w[0]).join("").toUpperCase();
// Each person gets a colour from their name, the way both apps do it.
const hue = (s) => [...String(s)].reduce((a, ch) => (a * 31 + ch.codePointAt(0)) % 360, 7);
const avatar = (p, name) => h("span", { class: `avatar ${p}`, style: `--hue: ${hue(name)}`, "aria-hidden": "true" }, initials(name));
const chatName = (c) => c.name || c.chat;
const memberCount = (c) => (c.members ? plural(c.members, "member") : "");
const lastIn = (c) => Math.max(0, ...c.msgs.filter((m) => m.dir === "in").map((m) => m.ts));
const unreadN = (c) => c.msgs.filter((m) => m.dir === "in" && m.ts > ((seen || {})[chatKey(c.platform, c.chat)] || 0)).length;
const unread = (c) => unreadN(c) > 0;
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
// "Today", "Yesterday", else the date: an unopened message can be weeks old.
function dayLabel(ts) {
  const d = new Date(ts * 1000), today = new Date();
  if (d.toDateString() === today.toDateString()) return "Today";
  if (d.toDateString() === new Date(today - 86400000).toDateString()) return "Yesterday";
  return d.toLocaleDateString([], { weekday: "short", day: "numeric", month: "short" });
}

function fmtTs(ts) {
  const d = new Date(ts * 1000);
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const day = dayLabel(ts);
  return day === "Today" ? t : `${day === "Yesterday" ? "yesterday" : day} ${t}`;
}

// The hourly group list barely changes, so it's asked for every 5 minutes,
// not on every 10-second poll.
const knownCache = new Map();   // "platform:host" -> { at, data }
async function knownGroups(p) {
  const k = `${p}:${host}`, hit = knownCache.get(k);
  if (hit && Date.now() - hit.at < 300000) return hit.data;
  const data = await api(`/api/chats?platform=${p}&host=${host}`).catch(() => ({ chats: [] }));
  knownCache.set(k, { at: Date.now(), data });
  return data;
}

// Busy groups make a day of messages a megabyte or more, so each poll sends
// back the last answer's tag and the server only re-sends it when it changed.
const convCache = new Map();   // "platform:host:chat" -> the last full answer
// The list's answer carries group messages without their text (all but each
// group's newest); an open group asks for its own thread in full (chat=).
// limit: an open group's newest messages only (0 = all of them, for Links).
async function conversations(p, chat = "", limit = 0) {
  const k = `${p}:${host}:${chat}${chat ? `:${limit}` : ""}`, hit = convCache.get(k);
  const res = await api(`/api/conversations?platform=${p}&host=${host}${chat ? `&chat=${encodeURIComponent(chat)}&limit=${limit}` : ""}${hit?.tag ? `&tag=${encodeURIComponent(hit.tag)}` : ""}`);
  if (res.same && hit) return hit;
  // only the open group's thread is kept: a busy one is megabytes
  if (chat) for (const key of convCache.keys()) if (key !== k && !key.endsWith(":")) convCache.delete(key);
  convCache.set(k, res);
  return res;
}
// The open thread's platform and chat id, when it's a group.
const openGroup = () => {
  const c = openChat && chats.get(openChat);
  return c && isGroup(c) ? c : null;
};

let chatSig = "";   // what the last render drew; a poll that brings nothing new draws nothing
// On a slow phone connection a poll can outlast the 10 s timer: a second one
// for the same machine waits for it instead of stacking up behind it.
let chatsBusy = null;   // { host, done }
let chatsFrom = [];     // the answers the chat list was last built from
function loadChats() {
  if (chatsBusy?.host !== host) {
    const mine = { host, done: loadChatsNow().finally(() => { if (chatsBusy === mine) chatsBusy = null; }) };
    chatsBusy = mine;
  }
  return chatsBusy.done;
}
async function loadChatsNow() {
  const hst = host;
  if (!seen) seen = (await api("/api/store/chat-seen").catch(() => ({}))).value || {};
  const next = new Map();
  const og = openGroup();
  const [answers, thread] = await Promise.all([
    Promise.all(["signal", "telegram"].map((p) => Promise.all([
      // offline: keep the last answer, not "needs the updated automation"
      conversations(p).catch(() => convCache.get(`${p}:${host}:`) || { available: false, messages: [] }),
      knownGroups(p),
    ]))),
    // one more than shown: if it comes back, there are earlier messages
    og ? conversations(og.platform, og.chat, showLast + 1).catch(() => null) : null,
  ]);
  if (hst !== host) return;   // switched machines meanwhile; that machine's poll draws
  const from = [...answers.flat(), thread];
  if (!pending.size && from.every((a, i) => a === chatsFrom[i])) return;   // the same answers as last time
  chatsFrom = from;
  ["signal", "telegram"].forEach((p, i) => {
    const [res, known] = answers[i];
    chatAvail[p] = res.available;
    chatActs[p] = !!res.actions;
    chatJoin[p] = !!res.join;
    chatGroups[p] = !!res.groups;
    chatReceipts[p] = !!res.receipts;
    chatAlbums[p] = !!res.albums;
    chatKeep[p] = res.keep_hours || 24;
    chatUnreadKeep[p] = !!res.unread_keep;
    chatUnreadCheck[p] = !!res.unread_check;
    chatCaptcha[p] = !!res.captcha;
    for (const m of res.messages) {
      const k = chatKey(p, m.chat);
      const c = next.get(k) || { platform: p, chat: m.chat, type: m.type, name: "", msgs: [] };
      if (m.name) c.name = m.name;
      c.msgs.push(m);
      next.set(k, c);
    }
    // Every group you're in, quiet ones too (the hourly list, without channels).
    for (const g of res.groups ? known.chats : []) {
      if (g.type !== "group" || g.broadcast) continue;
      const c = next.get(chatKey(p, String(g.id)));
      if (c) { c.name ||= g.name; c.members = g.members; }
      else next.set(chatKey(p, String(g.id)), { platform: p, chat: String(g.id), type: "group", name: g.name, members: g.members, msgs: [] });
    }
  });
  // the open group, in full
  if (og && thread?.messages && next.has(chatKey(og.platform, og.chat))) {
    const c = next.get(chatKey(og.platform, og.chat));
    c.msgs = thread.messages; c.full = true;
  }
  // keep an opened-but-still-empty new chat on screen
  if (openChat && !next.has(openChat) && chats.has(openChat)) next.set(openChat, { ...chats.get(openChat), msgs: [] });
  syncSeen();
  const sig = JSON.stringify([host, [...next.values()], chatAvail, chatJoin, chatGroups, chatReceipts, chatKeep, chatUnreadCheck]);
  chats = next;
  const before = pending.size;
  for (const [k, v] of pending) if (v.until < Date.now()) pending.delete(k);
  if (sig === chatSig && !pending.size && pending.size === before && !outbox.size) return;
  chatSig = sig;
  renderChats();
}

// The automation keeps a direct message you haven't opened past its window,
// so it has to hear which ones you have: on each open, and once per page load
// for every chat marked here (the marks live in the console's store).
const seenSynced = new Set();   // "platform:host" told this page load
function sendSeen(p, marks) {
  if (!chatUnreadKeep[p] || !Object.keys(marks).length) return Promise.resolve();
  return post("/api/request", { platform: p, host, kind: "seen", marks });
}
function syncSeen() {
  for (const p of ["signal", "telegram"]) {
    const k = `${p}:${host}`;
    if (!chatUnreadKeep[p] || seenSynced.has(k)) continue;
    seenSynced.add(k);
    const marks = Object.fromEntries(Object.entries(seen || {}).filter(([key]) => key.startsWith(`${p}:`))
      .sort((a, b) => b[1] - a[1]).slice(0, 1000).map(([key, ts]) => [key.slice(p.length + 1), ts]));
    sendSeen(p, marks).catch(() => seenSynced.delete(k));   // offline: next load tries again
  }
}

// "Check Telegram": the automation fetches every direct message Telegram
// still has unread into Chats. Signal keeps no copy to ask for: signal-cli
// holds messages until the listener connects, so "Check Signal" says whether
// it is connected and when it last heard from Signal (logs/health.json).
let unreadAskedHealth = false;
let signalChecking = false;
function signalListenerText() {
  if (signalChecking) return "Checking…";
  const ear = health?.signal?.listener;
  if (!ear) return health ? "The listener hasn't reported yet. It does once the updated automation restarts." : "";
  const heard = ear.heard ? ` Last heard from Signal ${fmtTs(ear.heard)}.` : "";
  return ear.up ? `Listening since ${fmtTs(ear.since)}.${heard}`
    : `Not listening since ${fmtTs(ear.since)}: new messages won't show or alert. If it stays that way, restart Signal in Service.`;
}
function renderUnreadTools() {
  const box = $("#unread-tools");
  box.hidden = chatView !== "unread";
  if (box.hidden) return;
  $("#unread-signal").hidden = !chatAvail.signal || (chatApp === "telegram");
  $("#unread-telegram").hidden = !chatUnreadCheck.telegram || (chatApp === "signal");
  if (!health && !unreadAskedHealth) { unreadAskedHealth = true; loadHealth(); }   // the Service tab may not have asked yet
  $("#unread-signal-status").textContent = signalListenerText();
  const last = health?.telegram?.unread_check;
  $("#unread-status").textContent = !chatUnreadCheck.telegram ? ""
    : !last?.at ? "Not checked yet."
    : last.failed ? `The check at ${fmtTs(last.at)} didn't finish. Try again.`
    : `Checked ${fmtTs(last.at)}: ${last.found ? `${plural(last.found, "message")} added.` : "nothing it didn't already have."}`;
}
$("#unread-check-signal").onclick = async () => {
  const b = $("#unread-check-signal");
  b.disabled = signalChecking = true;
  renderUnreadTools();
  try {
    await Promise.all([loadHealth(), loadChats()]);
  } finally {
    b.disabled = signalChecking = false;
    renderUnreadTools();
  }
};
$("#unread-check").onclick = async () => {
  const b = $("#unread-check");
  b.disabled = true;
  try {
    await post("/api/request", { platform: "telegram", host, kind: "unread" });
    $("#unread-status").textContent = "Checking Telegram…";
    // picked up within ~15 s; a long unread list takes a little longer
    for (const s of [15, 30, 60]) setTimeout(() => { loadHealth(); loadChats(); }, s * 1000);
  } catch (e) {
    banner(`Couldn't ask Telegram: ${e.message}`, "error");
  } finally {
    setTimeout(() => { b.disabled = false; }, 15000);
  }
};

function renderChats() {
  $("#chat-window").textContent = chatKeep.signal === chatKeep.telegram ? windowLabel("signal")
    : `Signal ${windowLabel("signal")}, Telegram ${windowLabel("telegram")}`;
  const groupsOn = chatGroups.signal || chatGroups.telegram;
  if (!groupsOn && chatView === "groups") chatView = "direct";
  const groups = chatView === "groups", unreadOnly = chatView === "unread";
  $("#chat-views").querySelector('[data-view="groups"]').hidden = !groupsOn;
  for (const b of $("#chat-views").children) b.setAttribute("aria-pressed", String(b.dataset.view === chatView));
  for (const b of $("#chat-apps").children) b.setAttribute("aria-pressed", String(b.dataset.app === chatApp));
  $("#chat-apps").hidden = false;
  const apps = chatApp !== "all" ? [chatApp] : ["signal", "telegram"];
  // newest first; in Groups, the quiet ones after, A–Z
  const term = $("#chat-search").value.trim().toLowerCase();
  const list = [...chats.values()].filter((c) => apps.includes(c.platform) && (groups ? isGroup(c)
    : !isGroup(c) && c.msgs.length && (!unreadOnly || unread(c))))
    .filter((c) => !term || chatName(c).toLowerCase().includes(term))
    .sort((a, b) => (b.msgs.at(-1)?.ts || 0) - (a.msgs.at(-1)?.ts || 0) || chatName(a).localeCompare(chatName(b)));
  $("#chat-list").replaceChildren(...list.map((c) => {
    const last = c.msgs.at(-1);
    const who = !last ? "" : last.dir === "out" ? "You: " : isGroup(c) && last.sender ? `${last.sender}: ` : "";
    return h("li", {},
      h("button", { class: "chat-row" + (unread(c) ? " unread" : ""), onclick: () => showThread(chatKey(c.platform, c.chat)) },
        avatar(c.platform, chatName(c)),
        h("span", { class: "chat-main" },
          h("span", { class: "chat-name sensitive" }, chatName(c), c.type === "secret" ? h("span", { class: "pill" }, "secret") : null),
          h("span", { class: "chat-last sensitive" }, last ? who + last.text : `No messages in the ${windowLabel(c.platform)}`),
          memberCount(c) ? h("span", { class: "chat-members" }, memberCount(c)) : null),
        h("span", { class: "chat-when" }, last ? h("time", {}, fmtTs(last.ts)) : null,
          unread(c) ? h("span", { class: `badge ${c.platform}`, "aria-label": `${unreadN(c)} unread` }, String(unreadN(c))) : null,
          h("span", { class: `chat-appname ${c.platform}` }, NAMES[c.platform]))));
  }));
  const missing = apps.filter((p) => !(groups ? chatGroups : chatAvail)[p]).map((p) => NAMES[p]);
  const off = $("#chat-off");
  off.hidden = !(missing.length || !list.length);
  off.textContent = term && !missing.length ? `No ${groups ? "groups" : "chats"} named “${$("#chat-search").value.trim()}”.` : missing.length
    ? `${missing.join(" and ")} ${groups ? "groups" : "chats"} need the updated automation on ${THE[host]}.`
    : groups ? `No ${apps.length === 1 ? `${NAMES[chatApp]} ` : ""}groups listed yet. The list refreshes within the hour.`
    : unreadOnly ? `Nothing unread${apps.length === 1 ? ` on ${NAMES[chatApp]}` : ""}. A direct message you haven't opened stays here until you open it, for up to 30 days.`
    : `No ${apps.length === 1 ? `${NAMES[chatApp]} ` : ""}direct messages in the ${apps.length === 1 ? windowLabel(chatApp)
      : chatKeep.signal === chatKeep.telegram ? windowLabel("signal") : "time each app keeps them"}.`;
  // Busy groups would drown the tab's count, so it counts direct chats only.
  const n = [...chats.values()].filter((c) => !isGroup(c) && unread(c)).length;
  $("#tab-unread").textContent = n ? String(n) : "";
  $("#chat-views").querySelector('[data-view="unread"]').textContent = n ? `Unread · ${n}` : "Unread";
  renderUnreadTools();
  $("#chat-search").placeholder = groups ? "Search groups and messages" : "Search chats";
  if (groups && term.length >= 2) {
    if (hitsFor !== `${host}|${chatApp}|${term}`) findInGroups(term);
  } else { hitsFor = ""; hits = null; }
  renderHits();
  if (openChat) renderThread();
}

// Groups search: messages kept on this machine with every word you typed, both
// apps, newest first (POST /api/search). Asked 300 ms after you stop typing.
let hits = null, hitsFor = "", hitsTimer = 0;
function findInGroups(term) {
  const key = `${host}|${chatApp}|${term}`, hst = host;
  hitsFor = key;
  clearTimeout(hitsTimer);
  hitsTimer = setTimeout(async () => {
    const apps = (chatApp !== "all" ? [chatApp] : ["signal", "telegram"]).filter((p) => chatGroups[p]);
    const res = await Promise.all(apps.map((p) => post("/api/search", { platform: p, host: hst, q: term })
      .then((r) => r.hits.map((m) => ({ ...m, platform: p }))).catch(() => null)));
    if (hitsFor !== key) return;   // typed on meanwhile
    hits = { failed: res.includes(null), list: res.flatMap((r) => r || []).sort((a, b) => b.ts - a.ts) };
    renderHits();
  }, 300);
}
// text with each word marked, built from text nodes (never HTML)
function marked(text, words) {
  const re = new RegExp(words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|"), "giu");
  const out = [];
  let at = 0;
  for (const m of String(text).matchAll(re)) {
    if (m.index > at) out.push(text.slice(at, m.index));
    out.push(h("mark", {}, m[0]));
    at = m.index + m[0].length;
  }
  out.push(text.slice(at));
  return out;
}
function renderHits() {
  const head = $("#chat-hits-head");
  const term = $("#chat-search").value.trim();
  const on = chatView === "groups" && term.length >= 2;
  head.hidden = !on;
  if (!on) { $("#chat-hits").replaceChildren(); return; }
  const list = hits && hitsFor === `${host}|${chatApp}|${term.toLowerCase()}` ? hits : null;
  head.textContent = !list ? "Searching messages…"
    : list.list.length ? `${list.list.length >= 50 ? "Newest 50" : plural(list.list.length, "message")} with “${term}”`
      : list.failed ? "Couldn't search messages. Try again." : `No messages with “${term}” in the ${windowLabel(chatApp === "all" ? "signal" : chatApp)}.`;
  // "No groups named …" says nothing useful when messages matched
  if (list?.list.length && $("#chat-off").textContent.startsWith("No groups named")) $("#chat-off").hidden = true;
  const words = term.split(/\s+/).filter(Boolean);
  $("#chat-hits").replaceChildren(...(list?.list || []).map((m) => {
    const key = chatKey(m.platform, m.chat), c = chats.get(key);
    const who = m.dir === "out" ? "You" : m.sender || "";
    return h("li", {},
      h("button", { class: "chat-row", onclick: () => openAt(key, m.mid, m.back) },
        avatar(m.platform, c ? chatName(c) : m.name || ""),
        h("span", { class: "chat-main" },
          h("span", { class: "chat-name sensitive" }, c ? chatName(c) : m.name || "Group"),
          h("span", { class: "chat-last sensitive" }, who ? `${who}: ` : "", ...marked(m.text || "", words))),
        h("span", { class: "chat-when" }, h("time", {}, fmtTs(m.ts)),
          h("span", { class: `chat-appname ${m.platform}` }, NAMES[m.platform]))));
  }));
}
// Open a group at one message: load its thread back that far, then scroll there.
async function openAt(key, mid, back) {
  showThread(key, (back || 0) + 20);
  await loadChats();
  if (openChat === key && mid != null) jumpTo(mid);
}

$("#chat-search").oninput = () => renderChats();

for (const b of $("#chat-views").children) {
  b.onclick = () => {
    chatView = b.dataset.view;
    try { localStorage.setItem("chat-view", chatView); } catch { /* private mode */ }
    renderChats();
  };
}

for (const b of $("#chat-apps").children) {
  b.onclick = () => {
    chatApp = b.dataset.app;
    try { localStorage.setItem("chat-app", chatApp); } catch { /* private mode */ }
    renderChats();
  };
}

function showThread(key, last = 0) {
  if (key !== openChat) { setChatFiles([]); setCtx(null); showLast = SHOW_LAST; }  // a picked file or reply never follows you to another chat
  showLast = Math.max(showLast, last);   // a search hit further back than the newest 150
  openChat = key;
  // a group's thread comes in full on its own; ask now, not at the next poll
  if (openGroup() && !chats.get(key).full) loadChats().then(() => { if (openChat === key && !chats.get(key)?.full) loadChats(); });
  $("#chat-list-view").hidden = true;
  $("#chat-thread-view").hidden = false;
  $("#chat-status").textContent = "";
  renderThread();
  $("#chat-msgs").lastElementChild?.scrollIntoView({ block: "end" });
}

// A reply shows at once as "Sending…", until a refresh carries it (or the
// note saying it didn't go through), at most 2 minutes.
const outbox = new Map();   // chatKey -> [{ text, label, at }]
// The automations' notes for a refused reply (main.py in both repos).
const REFUSED = /^(Your reply didn't go through|Signal held this reply back)/;
function sendingIn(c) {
  const key = chatKey(c.platform, c.chat);
  const left = [];
  for (const o of outbox.get(key) || []) {
    const after = (m) => m.ts * 1000 >= o.at - 5000;
    if (c.msgs.some((m) => after(m) && m.dir === "out" && String(m.text).endsWith(o.text))) continue;   // sent
    if (c.msgs.some((m) => after(m) && m.dir === "note" && REFUSED.test(m.text))) { giveBack(key, o); continue; }
    if (o.at > Date.now() - 120000) left.push(o);
  }
  if (left.length) outbox.set(key, left); else outbox.delete(key);
  return left;
}
// A refused reply's text goes back in the box, so sending it again is one tap.
// Not over something you've started typing since; a file has to be picked again.
function giveBack(key, o) {
  if (openChat !== key || !o.text) return;
  if (!chatText.value.trim()) { chatText.value = o.text; fitComposer(); }
  $("#chat-status").textContent = chatText.value === o.text
    ? "Not sent. Your text is back: tap Send to retry." : "Not sent. See the note above.";
}

// What you just asked for (a reaction, an edit, a delete), shown until the
// automation has done it and a refresh carries it: "chatKey|mid" -> fields.
const pending = new Map();
const PENDING_MS = 45000;
function shown(m) {
  const p = pending.get(`${openChat}|${m.mid}`);
  if (!p || p.until < Date.now()) return m;
  const { until, ...fields } = p;
  return { ...m, ...fields };
}

let drawn = new Map(), drawnFor = null;   // the open thread's bubbles, by what they show
// A busy group opens on its newest messages; "Show earlier messages" adds more.
const SHOW_LAST = 150;
let showLast = SHOW_LAST;
function renderThread() {
  const c = chats.get(openChat);
  if (!c) return;
  $("#chat-thread-view").dataset.app = c.platform;
  $("#chat-avatar").replaceChildren(avatar(c.platform, chatName(c)));
  $("#chat-title").textContent = chatName(c);
  const group = isGroup(c);
  $("#chat-badge").textContent = c.type === "secret" ? `${NAMES[c.platform]}, secret chat` : group ? [`${NAMES[c.platform]} group`, memberCount(c)].filter(Boolean).join(" · ") : NAMES[c.platform];
  $("#chat-badge").className = `thread-app ${c.platform}`;
  $("#chat-expire").hidden = c.platform !== "signal" || group;
  $("#chat-compose").hidden = group;
  $("#chat-readonly").hidden = !group;
  $("#chat-captcha").hidden = group || c.type !== "dm" || !chatCaptcha[c.platform];
  $("#chat-links").hidden = !group;
  const box = $("#chat-msgs");
  box.dataset.app = c.platform;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  if (group && !c.full) {   // the list has only the newest message's text; the rest is on its way
    drawn = new Map(); drawnFor = null;
    box.replaceChildren(h("li", { class: "msg note" }, h("span", {}, "Loading messages…")));
    return;
  }
  const msgs = c.msgs.map(shown).filter((m) => !m.gone);
  // only the loaded messages are counted: "+" when earlier ones aren't loaded
  if (group) { const n = groupLinks(msgs).length; $("#chat-links-n").textContent = n ? `${n}${msgs.length > showLast ? "+" : ""}` : ""; }
  const byMid = new Map(msgs.filter((m) => m.mid != null).map((m) => [String(m.mid), m]));
  const lastRead = msgs.findLast((m) => m.dir === "out" && m.read_at);
  // A busy group has hundreds of messages and photos and videos: a refresh
  // keeps every bubble that hasn't changed, so only new or changed ones are
  // built and nothing already loaded is fetched again.
  if (drawnFor !== openChat) { drawn = new Map(); drawnFor = openChat; }
  const next = new Map(), items = [];
  const keep = (key, make) => {
    while (next.has(key)) key += "+";   // two identical rows still get a bubble each
    const el = drawn.get(key) || make();
    next.set(key, el); items.push(el);
  };
  const from = Math.max(0, msgs.length - showLast);
  if (from) keep("earlier", () => h("li", { class: "msg note" }, h("button", { type: "button", class: "quiet earlier", onclick: () => {
    const below = box.scrollHeight - box.scrollTop;   // keep what you were looking at in place
    showLast += SHOW_LAST * 2;
    loadChats().then(() => { box.scrollTop = box.scrollHeight - below; });
  } }, "Show earlier messages")));
  let day = "", prev = null;
  for (const m of msgs.slice(from)) {
    if (dayLabel(m.ts) !== day) {
      day = dayLabel(m.ts);
      keep(`day|${day}`, () => h("li", { class: "msg note day" }, h("span", {}, day)));
      prev = null;
    }
    // in a group, the sender's name heads each run of their messages
    const named = group && m.dir === "in" && m.sender && !(prev?.dir === "in" && prev.sender === m.sender);
    const q = m.quote != null ? byMid.get(String(m.quote)) : null;
    keep(JSON.stringify([m, named, m === lastRead, q && [q.dir, q.sender, q.text], chatName(c), chatReceipts[c.platform]]),
      () => bubble(c, m, byMid, named, m === lastRead));
    prev = m;
  }
  // replies you just sent, until the automation has sent them (or said it couldn't)
  for (const o of sendingIn(c)) keep(`sending|${o.at}`, () => h("li", { class: "msg out sending" },
    h("div", { class: "bubble" }, h("span", { class: "body" }, o.label), h("span", { class: "meta" }, "Sending…"))));
  if (!items.length) keep("empty", () => h("li", { class: "msg note" },
    h("span", {}, group ? `No messages in the ${windowLabel(c.platform)}.` : "No messages yet. Say hello.")));
  drawn = next;
  const want = new Set(items);
  for (const el of [...box.children]) if (!want.has(el)) el.remove();
  items.forEach((el, i) => { if (box.children[i] !== el) box.insertBefore(el, box.children[i] || null); });
  if (atBottom) box.scrollTop = box.scrollHeight;
  const newest = lastIn(c);
  if (newest > (seen[openChat] || 0)) {
    seen[openChat] = newest;
    // an unopened message is gone after at most 30 days, so its read mark can go too
    const cutoff = Date.now() / 1000 - 31 * 86400;
    for (const k of Object.keys(seen)) if (seen[k] < cutoff) delete seen[k];
    post("/api/store/chat-seen", { value: seen }, "PUT").catch(() => {});
    if (!isGroup(c)) sendSeen(c.platform, { [c.chat]: newest }).catch(() => {});
  }
}

// The Links sheet: what's been posted in the open group. A link to join a
// group shows that group's name and size first (console/linkinfo.py: Telegram
// looks any link up; Signal knows only groups you're in). rel keeps this
// page's address and window away from wherever a link goes.
// Telegram answers are kept for the session (the automation keeps them a day);
// Signal's are asked each time, since joining a group changes them.
const linkInfo = new Map();   // "host|url" -> answer
let linksGen = 0;             // a newer render of the sheet stops an older one's polling
async function lookUpLinks(urls, fill) {
  const gen = ++linksGen, key = (u) => `${host}|${u}`, until = Date.now() + 40000;
  let want = urls.filter((u) => !linkInfo.has(key(u)));
  for (const u of urls) if (linkInfo.has(key(u))) fill(u, linkInfo.get(key(u)));
  while (want.length && gen === linksGen && $("#links").open) {
    const res = await post("/api/link-info", { host, urls: want }).catch(() => ({}));
    if (gen !== linksGen) return;
    for (const u of want) {
      const i = res[u];
      if (!i || i.pending) continue;
      if (i.app === "telegram") linkInfo.set(key(u), i);
      fill(u, i);
    }
    want = want.filter((u) => !res[u] || res[u].pending);
    if (want.length && Date.now() > until) { for (const u of want) fill(u, { found: false, reason: "timeout" }); return; }
    if (want.length) await new Promise((r) => setTimeout(r, 2000));
  }
}
const num = (n) => Number(n).toLocaleString();
function sizeLine(i) {
  if (i.kind === "person") return "A person or bot, not a group";
  const n = i.members == null ? "" : i.kind === "channel" ? `${num(i.members)} subscribers` : `${num(i.members)} ${i.members === 1 ? "member" : "members"}`;
  return [i.kind === "channel" ? "Channel" : "", n, i.online ? `${num(i.online)} online` : ""].filter(Boolean).join(" · ");
}
const NOT_FOUND = {
  signal: "Not one of your groups. Signal shows its name and size only in its app, before you join.",
  update: "The Telegram automation needs updating to look this up.",
  timeout: "Couldn't look it up. Is the Telegram automation running?",
};

// The open group shows its newest messages; Links reads the whole thread.
let linksFrom = null;   // { key, msgs }
async function openLinks() {
  const c = chats.get(openChat), key = openChat;
  linksFrom = null;
  $("#links").showModal();
  renderLinks("all");
  const res = await conversations(c.platform, c.chat, 0).catch(() => null);
  if (res?.messages && openChat === key && $("#links").open) { linksFrom = { key, msgs: res.messages }; renderLinks("all"); }
}
function renderLinks(show) {
  const c = chats.get(openChat);
  if (!c) return;
  const msgs = linksFrom?.key === openChat ? linksFrom.msgs : c.msgs;
  const all = groupLinks(msgs.map(shown).filter((m) => !m.gone));
  const rows = show === "join" ? all.filter((r) => r.join) : all;
  for (const b of $("#links-filter").children) b.setAttribute("aria-pressed", String(b.dataset.links === show));
  const fills = new Map();   // url -> fill(answer) for its card
  $("#links-list").replaceChildren(...rows.map((r) => {
    const from = h("span", { class: "link-from" },
      h("span", {}, `${r.sender === null ? "You" : r.sender || "Someone"}, ${fmtTs(r.ts)}`),
      r.count > 1 ? h("span", {}, `posted ${r.count} times`) : null);
    if (!r.join) return h("li", { class: "link-row" }, h("a", { class: "link-url", href: r.url, target: "_blank", rel: "noopener noreferrer" }, r.url), from);
    // A group to join: a card that fills in once the automation says what it is
    const name = h("strong", { class: "link-name" }, `${NAMES[r.app]} group`);
    const size = h("span", { class: "link-size" }, "Looking it up…");
    const pic = h("span", { class: `avatar ${r.app} link-pic`, style: "--hue: 210", "aria-hidden": "true" }, "#");
    const actions = h("span", { class: "link-actions" },
      h("a", { class: "button quiet", href: r.url, target: "_blank", rel: "noopener noreferrer" }, "Open"));
    // Join only from a group of the same app: that app's automation does it and notes how it went there
    const canJoin = r.app === c.platform && chatJoin[c.platform] && (r.app === "telegram" || r.invite);
    const card = h("li", { class: "link-card", "aria-busy": "true" },
      pic, h("span", { class: "link-main" }, name, size, h("span", { class: "link-url" }, r.url), from), actions);
    fills.set(r.url, (i) => {
      card.removeAttribute("aria-busy");
      if (!i.found) {
        size.textContent = NOT_FOUND[i.reason] || "Expired, reset, or not a group.";
        if (canJoin && i.reason === "signal") actions.append(h("button", { type: "button", class: "primary", onclick: () => joinFromLink(c, r.url, {}) }, "Join"));
        return;
      }
      name.textContent = i.name || name.textContent;
      size.textContent = [sizeLine(i), i.member ? "You're in it" : i.approval ? "An admin approves new members" : ""].filter(Boolean).join(" · ");
      if (i.name) { pic.textContent = initials(i.name); pic.style.setProperty("--hue", hue(i.name)); }
      const yours = i.chat && chats.get(chatKey(r.app, i.chat));
      if (yours) actions.append(h("button", { type: "button", onclick: () => { $("#links").close(); showThread(chatKey(r.app, i.chat)); } }, "Go to it"));
      else if (canJoin && !i.member && i.kind !== "person") actions.append(h("button", { type: "button", class: "primary", onclick: () => joinFromLink(c, r.url, i) }, "Join"));
    });
    return card;
  }));
  $("#links-none").hidden = rows.length > 0;
  $("#links-none").textContent = show === "join" ? `No links to join a group in the ${windowLabel(c.platform)}.` : `No links in the ${windowLabel(c.platform)}.`;
  lookUpLinks([...fills.keys()], (u, i) => fills.get(u)?.(i));
}
async function joinFromLink(c, url, info) {
  const app = NAMES[c.platform];
  const what = info.name ? [h("p", { class: "join-what" }, h("strong", {}, info.name), info.members != null ? ` · ${sizeLine(info)}` : "")] : [];
  const ok = await dialog(info.name ? `Join ${info.name}?` : "Join this group?", [...what,
    h("p", {}, `You'll join as the ${app} account linked to this console, not the one on this phone. The group's members will see that account. Some groups need an admin to approve you first.`)], "Join");
  if (!ok) return;
  $("#links").close();  // the outcome shows in the thread behind it
  chatRequest(c, { kind: "join", url }, "Joining within 15 seconds. The result will show in this thread.");
}
$("#chat-links").onclick = openLinks;   // open first: lookups poll only while it's open
for (const b of $("#links-filter").children) b.onclick = () => renderLinks(b.dataset.links);

// Your direct message's state: one tick sent, two delivered, two in full colour
// read. Telegram never says "delivered", so there it goes straight to read.
function tick(c, m) {
  if (m.dir !== "out" || isGroup(c) || !chatReceipts[c.platform]) return null;
  const state = m.read_at ? "read" : m.delivered_at ? "delivered" : "sent";
  return h("span", { class: `tick ${state}`, role: "img", "aria-label": state[0].toUpperCase() + state.slice(1) }, state === "sent" ? "✓" : "✓✓");
}
const receiptLine = (m) => (m.read_at ? `Read ${fmtTs(m.read_at)}` : m.delivered_at ? `Delivered ${fmtTs(m.delivered_at)}` : "No read receipt yet");

// One message: the quoted message it answers, its text, time, "edited", ticks,
// reactions underneath, and when it was read if it's the newest one that was.
// Tap, Enter or right-click opens its menu.
function bubble(c, m, byMid, named, newestRead) {
  if (m.dir === "note") return h("li", { class: "msg note" }, h("span", {}, m.text));
  const q = m.quote != null && byMid.get(String(m.quote));
  const reacts = [m.react_them, m.react_me].filter(Boolean);
  const open = (e) => { e.preventDefault(); openMenu(c, m, e.currentTarget); };
  const media = m.file ? mediaEl(c, m.file) : null;
  const text = media ? m.text.replace(/^📎 .*\n?/, "") : m.text;   // the file itself replaces its 📎 label
  const ticked = tick(c, m);
  return h("li", {
    class: `msg ${m.dir}${m.edited ? " edited" : ""}${ticked ? " ticked" : ""}${media && !text ? " media-only" : ""}`,
    "data-mid": m.mid, tabindex: 0, "aria-haspopup": "menu",
    onclick: (e) => { if (!e.target.closest(".quote, .media, .file-link")) open(e); },
    oncontextmenu: open,
    onkeydown: (e) => { if (e.target === e.currentTarget && (e.key === "Enter" || e.key === " ")) open(e); },
  },
  h("div", { class: "bubble" },
    named ? h("strong", { class: "sender", style: `--hue: ${hue(m.sender)}` }, m.sender) : null,
    m.quote != null ? h("button", { type: "button", class: "quote", onclick: () => jumpTo(m.quote) },
      h("strong", {}, q ? (q.dir === "out" ? "You" : q.sender || chatName(c)) : "Reply"),
      h("span", {}, q ? q.text : "That message is gone")) : null,
    media,
    text ? h("span", { class: "body" }, text) : null,
    h("span", { class: "meta" }, m.edited ? "edited " : "", h("time", {}, clock(m.ts)), ticked)),
  reacts.length ? h("span", { class: "reacts", "aria-label": `Reactions ${reacts.join(" ")}` },
    reacts[0] === reacts[1] ? `${reacts[0]} 2` : reacts.join(" ")) : null,
  newestRead && ticked ? h("span", { class: "read-when" }, `Read ${fmtTs(m.read_at)}`) : null);
}

// A kept photo or video shows in the bubble (tap a photo for full screen);
// any other file is a download link. The server only serves photos and
// videos inline, so nothing a contact sends can run in this page.
const PHOTO = /\.(jpe?g|png|gif|webp|heic)$/i, VIDEO = /\.(mp4|mov|m4v|webm)$/i, AUDIO = /\.(ogg|oga|opus|m4a|aac|mp3|wav)$/i;
function mediaEl(c, file) {
  const name = file.slice(file.indexOf("/") + 1);
  const src = `/api/media?${new URLSearchParams({ platform: c.platform, host, file })}`;
  // A busy group holds dozens of photos and videos. Full-size photos and a
  // player per video used up a phone's memory, and iOS reloads a page that
  // does (back to the group list): the thread shows small previews, the
  // viewer the original, and a video becomes a player only when tapped.
  if (PHOTO.test(name)) return h("img", { class: "media", src: `${src}&thumb=1`, alt: name, loading: "lazy", decoding: "async",
    onclick: () => { $("#viewer-img").src = src; $("#viewer-img").alt = name; $("#viewer").showModal(); } });
  if (VIDEO.test(name)) {
    const tile = h("button", { type: "button", class: "media video-tile", "aria-label": `Play ${name}`, onclick: () => {
      tile.replaceWith(h("video", { class: "media", src, controls: true, autoplay: true, playsInline: true }));
    } }, h("span", { class: "play", "aria-hidden": "true" }, "▶"), h("span", { class: "video-name" }, "Video"));
    return tile;
  }
  // preload="none": nothing downloads until play is tapped, same reason as videos
  if (AUDIO.test(name)) return h("audio", { class: "media voice", src, controls: true, preload: "none", "aria-label": `Voice message ${name}` });
  return h("a", { class: "file-link", href: src, download: name },
    h("span", { class: "file-ico", "aria-hidden": "true" }, "📄"), h("span", {}, name));
}
$("#viewer").onclick = () => $("#viewer").close();
$("#viewer").onclose = () => { $("#viewer-img").removeAttribute("src"); };   // let go of the full-size photo

function jumpTo(mid) {
  const find = () => $("#chat-msgs").querySelector(`[data-mid="${CSS.escape(String(mid))}"]`);
  if (!find() && showLast < Infinity) { showLast = Infinity; renderThread(); }   // it's further back than drawn
  const el = find();
  if (!el) return;
  el.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
  el.classList.add("flash");
  setTimeout(() => el.classList.remove("flash"), 1200);
}

// The message menu: each app's quick reactions, then Reply, Copy, Edit and
// Delete for everyone where that app allows it. Secret chats and automations
// without chat_actions get Copy only.
const REACTIONS = { signal: ["❤️", "👍", "👎", "😂", "😮", "😢"], telegram: ["👍", "❤️", "🔥", "😁", "😮", "😢", "🙏"] };
const menu = $("#msg-menu");
function openMenu(c, m, el) {
  const can = chatActs[c.platform] && c.type === "dm" && m.mid != null;
  const mine = m.dir === "out";
  const item = (label, fn, cls) => h("button", { type: "button", role: "menuitem", class: cls,
    onclick: () => { menu.hidePopover(); fn(); } }, label);
  const react = (e) => {
    const emoji = e === m.react_me ? "" : e;   // your current one again takes it back
    act(c, m, { kind: "react", emoji }, { react_me: emoji },
      emoji ? `Reacting ${emoji} within 15 seconds.` : "Removing your reaction within 15 seconds.");
  };
  menu.dataset.app = c.platform;
  menu.replaceChildren(...[
    tick(c, m) ? h("p", { class: "menu-receipt", role: "none" }, receiptLine(m)) : null,
    can ? h("div", { class: "react-row", role: "group", "aria-label": "React" }, ...REACTIONS[c.platform].map((e) =>
      h("button", { type: "button", "aria-pressed": String(e === m.react_me), "aria-label": `React ${e}`,
        onclick: () => { menu.hidePopover(); react(e); } }, e))) : null,
    can ? item("Reply", () => setCtx("reply", c, m)) : null,
    // someone in a group: a direct chat with them
    c.type === "group" && m.dir === "in" && m.sender ? item(`Message ${m.sender}`, () => messagePerson(c, m)) : null,
    item("Copy", () => navigator.clipboard.writeText(m.text.replace(/^📎 .*\n?/, ""))
      .then(() => { $("#chat-status").textContent = "Copied."; }, () => { $("#chat-status").textContent = "Couldn't copy."; })),
    can && mine && !m.text.startsWith("📎") ? item("Edit", () => setCtx("edit", c, m)) : null,
    // Signal deletes only your own messages for everyone; Telegram, either side's.
    can && (mine || c.platform === "telegram") ? item("Delete for everyone", () => del(c, m), "danger") : null,
  ].filter(Boolean));
  menu.showPopover();
  // under the message (and its reactions), or above it when there's no room
  const r = el.querySelector(".bubble").getBoundingClientRect(), whole = el.getBoundingClientRect();
  const w = menu.offsetWidth, ht = menu.offsetHeight;
  menu.style.top = `${whole.bottom + 6 + ht > innerHeight ? Math.max(8, r.top - ht - 6) : whole.bottom + 6}px`;
  menu.style.left = `${Math.min(Math.max(8, mine ? r.right - w : r.left), innerWidth - w - 8)}px`;
  menu.querySelector("button").focus();
}

async function act(c, m, body, overlay, queued) {
  if (await chatRequest(c, { ...body, mid: String(m.mid) }, queued)) {
    const k = `${chatKey(c.platform, c.chat)}|${m.mid}`;
    pending.set(k, { ...(pending.get(k) || {}), ...overlay, until: Date.now() + PENDING_MS });
    renderThread();
  }
}

async function del(c, m) {
  const ok = await dialog("Delete for everyone?",
    [h("p", {}, `It disappears from ${NAMES[c.platform]} for both of you. This can't be undone.`)], "Delete", { danger: true });
  if (ok) act(c, m, { kind: "delete" }, { gone: true }, "Deleting within 15 seconds.");
}

// Replying to or editing a message: a bar above the composer, as in the apps.
let ctx = null;   // { mode: "reply" | "edit", mid }
function setCtx(mode, c, m) {
  if (ctx?.mode === "edit" && !mode) { chatText.value = ""; fitComposer(); }
  ctx = mode ? { mode, mid: String(m.mid) } : null;
  $("#chat-ctx").hidden = !ctx;
  $("#chat-attach").disabled = $("#chat-mic").disabled = mode === "edit";
  if (!ctx) return syncMic();
  $("#chat-ctx").dataset.mode = mode;
  $("#chat-ctx-label").textContent = mode === "edit" ? "Edit message" : `Reply to ${m.dir === "out" ? "yourself" : chatName(c)}`;
  $("#chat-ctx-snippet").textContent = m.text;
  if (mode === "edit") { setChatFiles([]); chatText.value = m.text; }
  fitComposer();
  chatText.focus();
}
$("#chat-ctx-clear").onclick = () => setCtx(null);

$("#chat-back").onclick = () => {
  openChat = null;
  setChatFiles([]);
  setCtx(null);
  $("#chat-thread-view").hidden = true;
  $("#chat-list-view").hidden = false;
  renderChats();
};

async function chatRequest(c, body, queued) {
  const status = $("#chat-status");
  try {
    await post("/api/request", { platform: c.platform, host, to: String(c.chat), ...body });
    status.textContent = queued;
    return true;
  } catch (err) {
    status.textContent = `Not sent: ${err.message}`;
    return false;
  }
}

// The captcha link goes to the automation, which hands it to Signal and says
// in this chat whether Signal took it.
$("#chat-captcha").onsubmit = async (e) => {
  e.preventDefault();
  const c = chats.get(openChat);
  const input = $("#chat-captcha-input");
  if (!c || !input.value.trim()) return;
  if (await chatRequest(c, { kind: "captcha", captcha: input.value.trim() },
    "Sent to Signal. Whether it took it shows here within seconds; then send your message again.")) input.value = "";
};

const chatText = $("#chat-text");
const fitComposer = () => { chatText.style.height = "auto"; chatText.style.height = `${Math.min(chatText.scrollHeight, 160)}px`; syncMic(); };
chatText.oninput = fitComposer;

// Keeps the composer above the phone's keyboard (body.typing in style.css).
// ponytail: visualViewport only; a browser without it keeps the old layout.
const vv = window.visualViewport;
function fitKeyboard() {
  const typing = !!vv && document.activeElement === chatText && matchMedia("(max-width: 860px)").matches;
  const list = $("#chat-msgs"), atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
  document.body.classList.toggle("typing", typing);
  if (typing) {
    document.documentElement.style.setProperty("--vv-top", `${vv.offsetTop}px`);
    document.documentElement.style.setProperty("--vv-h", `${vv.height}px`);
  }
  if (atEnd) list.scrollTop = list.scrollHeight;   // the newest message stays in view as the list shrinks
}
chatText.addEventListener("focus", fitKeyboard);
chatText.addEventListener("blur", fitKeyboard);
vv?.addEventListener("resize", fitKeyboard);
vv?.addEventListener("scroll", fitKeyboard);
// Tapping send/attach/saved replies would blur the textarea first, the layout
// would jump back and the tap would land on something else: keep the focus
// (and the keyboard) instead, as the apps do.
$("#chat-compose").addEventListener("pointerdown", (e) => { if (e.target.closest("button")) e.preventDefault(); });
chatText.onkeydown = (e) => {
  if (e.key === "Escape" && ctx) { e.preventDefault(); setCtx(null); return; }
  if (e.key === "Enter" && !e.shiftKey && matchMedia("(pointer: fine)").matches) {
    e.preventDefault();
    $("#chat-send").click();
  }
};

// Photos, videos or a file, shown above the composer until sent: up to 10
// photos and videos go together (one Signal message, one Telegram album,
// "chat_albums"), any other file goes alone. Each goes to the server first
// (runner.chat_file), and the automation deletes it once it is sent.
const FILE_MAX = 50 * 1024 * 1024;
const FILES_MAX = 10;
const isMedia = (f) => /^(image|video)\//.test(f.type) || /\.(heic|jpe?g|png|gif|webp|mp4|mov|m4v|webm)$/i.test(f.name);
let chatFiles = [];
let fileUrls = [];
function setChatFiles(files) {
  fileUrls.forEach((u) => URL.revokeObjectURL(u));
  fileUrls = [];
  chatFiles = files;
  const url = (f) => { const u = URL.createObjectURL(f); fileUrls.push(u); return u; };
  const voice = files[0]?.voice;
  const preview = $("#chat-voice-preview");
  preview.hidden = !voice;
  if (voice) preview.src = url(files[0]); else preview.removeAttribute("src");
  $("#chat-files").replaceChildren(...files.map((f, i) => h("li", { class: "file-tile" + (voice ? " voice" : "") },
    voice ? h("span", {}, `🎤 ${f.voice}`)
      : f.type.startsWith("image/") ? h("img", { src: url(f), alt: f.name })
      // the first frame; iOS shows nothing for a video until it has a time to seek to
      : f.type.startsWith("video/") ? h("video", { src: `${url(f)}#t=0.1`, muted: true, playsinline: true, preload: "metadata", "aria-label": f.name })
      : h("span", { class: "file-name" }, `📎 ${f.name}`),
    files.length > 1 ? h("button", { type: "button", class: "x", "aria-label": `Remove ${f.name}`,
      onclick: () => setChatFiles(chatFiles.filter((_, k) => k !== i)) }, "✕") : null)));
  $("#chat-file-clear").setAttribute("aria-label", files.length > 1 ? "Remove all" : "Remove");
  syncMic();
  $("#chat-file-chip").hidden = !files.length;
  $("#chat-file").value = "";
}
$("#chat-attach").onclick = () => $("#chat-file").click();
$("#chat-file").onchange = (e) => {
  const c = chats.get(openChat);
  const notes = [];
  let picked = [...e.target.files];
  if (picked.some((f) => f.size > FILE_MAX)) {
    notes.push("Files over 50 MB were left out.");
    picked = picked.filter((f) => f.size <= FILE_MAX);
  }
  if (c?.type === "secret" && picked.some((f) => !f.type.startsWith("image/"))) {
    notes.push("A secret chat takes photos only.");
    picked = picked.filter((f) => f.type.startsWith("image/"));
  }
  // what's already picked stays (a recording doesn't: it goes on its own)
  let next = [...chatFiles.filter((f) => !f.voice), ...picked];
  if (next.length > 1 && !chatAlbums[c?.platform]) {
    next = picked.slice(-1);
    notes.push(`The ${NAMES[c?.platform] || ""} automation on ${THE[host]} sends one file at a time until it's updated.`);
  } else if (next.length > 1 && !next.every(isMedia)) {
    next = next.filter(isMedia).length ? next.filter(isMedia) : picked.slice(-1);
    notes.push("Only photos and videos go together. Send other files one at a time.");
  }
  if (next.length > FILES_MAX) {
    next = next.slice(0, FILES_MAX);
    notes.push(`Up to ${FILES_MAX} at a time.`);
  }
  if (!next.length && !notes.length) return;
  setChatFiles(next);
  $("#chat-status").textContent = notes.join(" ");
  chatText.focus();
};
$("#chat-file-clear").onclick = () => setChatFiles([]);

// Voice messages: tap the mic to record, tap again to stop. The recording
// shows above the composer to play back, then Send (or ✕) like any file.
// The server converts it to what each app plays as a voice note.
const VOICE_MAX_S = 300;   // ponytail: 5 min cap keeps uploads small; raise if you need longer
let recorder = null;
const mic = $("#chat-mic"), canRecord = !!(window.MediaRecorder && navigator.mediaDevices?.getUserMedia);
// As in the apps: the mic while the box is empty, Send once there's something to send
function syncMic() {
  mic.hidden = !canRecord || (!recorder && (!!chatText.value.trim() || !!chatFiles.length || ctx?.mode === "edit"));
  $("#chat-send").hidden = !mic.hidden;
}
const mmss = (s) => `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
mic.onclick = async () => {
  if (recorder) { recorder.stop(); return; }
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch {
    $("#chat-status").textContent = "The microphone is off for this site. Allow it in the browser's settings to record.";
    return;
  }
  // Safari records AAC in MP4, Chrome and Firefox Opus in WebM or Ogg
  const type = ["audio/mp4", "audio/webm;codecs=opus", "audio/ogg;codecs=opus"].find((t) => MediaRecorder.isTypeSupported(t)) || "";
  const rec = new MediaRecorder(stream, type ? { mimeType: type } : {});
  const parts = [], start = Date.now();
  const status = $("#chat-status");
  const tick = setInterval(() => {
    const s = Math.round((Date.now() - start) / 1000);
    status.textContent = `Recording ${mmss(s)}. Tap the mic again to stop.`;
    if (s >= VOICE_MAX_S) rec.stop();
  }, 250);
  rec.ondataavailable = (e) => { if (e.data.size) parts.push(e.data); };
  rec.onstop = () => {
    clearInterval(tick);
    stream.getTracks().forEach((t) => t.stop());
    recorder = null;
    mic.classList.remove("recording"); mic.setAttribute("aria-label", "Record a voice message");
    syncMic();
    const secs = Math.round((Date.now() - start) / 1000);
    status.textContent = "";
    if (!parts.length || secs < 1) return;
    const mime = (rec.mimeType || type || "audio/webm").split(";")[0];
    const ext = { "audio/mp4": ".m4a", "audio/ogg": ".ogg" }[mime] || ".webm";
    const file = new File(parts, `voice-${Date.now()}${ext}`, { type: mime });
    if (file.size > FILE_MAX) { status.textContent = "That recording is too long to send."; return; }
    file.voice = mmss(secs);
    setChatFiles([file]);
  };
  recorder = rec;
  rec.start(1000);
  mic.classList.add("recording"); mic.setAttribute("aria-label", "Stop recording");
  status.textContent = "Recording 0:00. Tap the mic again to stop.";
};

// Saved replies: tap one to put it in the box (edit it, then Send). Kept on
// the server (data/store.json, "quick-replies"), so every device has them.
const QUICK_MAX = 30;
async function quickReplies() {
  let list = (await api("/api/store/quick-replies").catch(() => ({}))).value;
  list = Array.isArray(list) ? list.filter((t) => typeof t === "string") : [];
  const save = (next) => post("/api/store/quick-replies", { value: next }, "PUT")
    .then(() => { list = next; draw(); })
    .catch((err) => { $("#chat-status").textContent = `Couldn't save: ${err.message}`; });
  const box = h("ul", { class: "quick-list" });
  const typed = chatText.value.trim();
  const add = h("button", { type: "button", disabled: !typed || list.length >= QUICK_MAX,
    onclick: () => save([...list.filter((t) => t !== typed), typed]) }, "Save the text in the box");
  function draw() {
    box.replaceChildren(...(list.length ? list.map((t, i) => h("li", {},
      h("button", { type: "button", class: "quick-pick sensitive", onclick: () => {
        chatText.value = t; fitComposer(); $("#dlg").close(); chatText.focus();
      } }, t),
      h("button", { type: "button", class: "x", "aria-label": "Delete this saved reply",
        onclick: () => save(list.filter((_, k) => k !== i)) }, "✕")))
      : [h("li", { class: "hint" }, "None yet. Type a reply, then save it here.")]));
    add.disabled = !typed || list.length >= QUICK_MAX || list.includes(typed);
  }
  draw();
  await dialog("Saved replies", [box, add], null);
}
$("#chat-quick").onclick = quickReplies;

$("#chat-send").onclick = async () => {
  const c = chats.get(openChat);
  const text = $("#chat-text").value;
  if (!c || (!text.trim() && !chatFiles.length)) return;
  const send = $("#chat-send");
  send.disabled = true;
  if (ctx?.mode === "edit") {
    const mid = ctx.mid;
    if (text.trim() && await chatRequest(c, { kind: "edit", mid, text }, "Saving your edit within 15 seconds.")) {
      pending.set(`${openChat}|${mid}`, { ...(pending.get(`${openChat}|${mid}`) || {}), text, edited: 1, until: Date.now() + PENDING_MS });
      setCtx(null);
      renderThread();
    }
    send.disabled = false;
    return;
  }
  const body = { kind: "reply", text, type: c.type === "secret" ? "secret" : "dm", ...(ctx ? { quote: ctx.mid } : {}) };
  try {
    // one at a time: a phone on mobile data copes better than with ten at once
    const files = chatFiles, refs = [];
    for (const [i, f] of files.entries()) {
      $("#chat-status").textContent = files.length > 1 ? `Uploading ${i + 1} of ${files.length}…` : "Uploading…";
      const form = new FormData();
      form.append("platform", c.platform); form.append("host", host); form.append("file", f);
      if (f.voice) { form.append("voice", "1"); body.voice = true; }
      refs.push((await api("/api/chat-file", { method: "POST", body: form })).file);
    }
    if (refs.length > 1) body.files = refs; else if (refs.length) body.file = refs[0];
    if (await chatRequest(c, body, "")) {
      const key = chatKey(c.platform, c.chat);
      const label = files[0]?.voice ? "🎤 Voice message" : files.length > 1 ? `📎 ${files.length} photos and videos`
        : files.length ? `📎 ${files[0].name}` : "";
      outbox.set(key, [...(outbox.get(key) || []), { text, label: text || label, at: Date.now() }]);
      chatText.value = ""; fitComposer(); setChatFiles([]); setCtx(null);
      renderThread();
      $("#chat-msgs").scrollTop = $("#chat-msgs").scrollHeight;
      // the automation sends within ~15 s; look sooner than the 10 s poll would
      for (const ms of [4000, 9000, 16000]) setTimeout(() => { if (openChat === key) loadChats(); }, ms);
    }
  } catch (err) {
    $("#chat-status").textContent = `Not sent: ${err.message}`;
  }
  send.disabled = false;
};

// Signal only. The app doesn't say what the timer is now, so the menu reads
// "Timer" and applies the moment you pick one.
$("#chat-expire-sel").onchange = async (e) => {
  const c = chats.get(openChat);
  const seconds = Number(e.target.value);
  const label = e.target.selectedOptions[0].textContent;
  e.target.value = "";
  if (c) await chatRequest(c, { kind: "expire", seconds },
    seconds ? `Disappearing messages: ${label}. Changes within 15 seconds.` : "Turning disappearing messages off within 15 seconds.");
};

// New chat: pick a person from the account's contacts (and anyone who has
// messaged it); typing a number/id that isn't listed offers it as its own row.
let pickApp = null;
$("#chat-new").onclick = async () => {
  const ready = ["signal", "telegram"].filter((p) => chatAvail[p]);
  if (!ready.length) { banner(`Chats need the updated automations on ${THE[host]}.`, "err"); return; }
  if (!ready.includes(pickApp)) pickApp = ready[0];
  let people = [];
  let picked = null;
  const search = h("input", { type: "search", class: "sensitive", placeholder: "Search", "aria-label": "Search contacts", autocomplete: "off" });
  const list = h("ul", { class: "pick-people", "aria-label": "Contacts" });
  const secret = h("input", { type: "checkbox" });
  const secretRow = h("label", { class: "check secret-row" }, secret,
    h("span", {}, "Secret chat (end-to-end encrypted; they accept it in Telegram first)"));
  const seg = h("div", { class: "seg", role: "group", "aria-label": "App" }, ...ready.map((p) =>
    h("button", { type: "button", "data-app": p, onclick: () => { pickApp = p; load(); } }, NAMES[p])));

  const choose = (person) => { picked = person; $("#dlg").close("ok"); };
  function render() {
    const q = search.value.trim().toLowerCase();
    const digits = search.value.replace(/[\s()-]/g, "");
    const hits = people.filter((x) => !q || x.name.toLowerCase().includes(q) || x.sub.toLowerCase().includes(q) || x.id.includes(digits));
    const typed = pickApp === "signal" ? /^\+\d{7,15}$/.test(digits) : /^\d{5,}$/.test(digits);
    const rows = hits.map((x) => h("li", {}, h("button", { type: "button", class: "person", onclick: () => choose(x) },
      avatar(pickApp, x.name || x.sub || x.id),
      h("span", { class: "person-text" }, h("span", { class: "sensitive" }, x.name || x.sub || x.id),
        x.sub && x.name ? h("span", { class: "person-sub sensitive" }, x.sub) : null))));
    if (typed && !people.some((x) => x.id === digits)) {
      rows.unshift(h("li", {}, h("button", { type: "button", class: "person", onclick: () => choose({ id: digits, name: "", sub: "" }) },
        avatar(pickApp, "#"), h("span", { class: "person-text" }, `Message ${digits}`))));
    }
    // Not in the list: the automation looks them up by username (or, on
    // Telegram, phone number) as the account, then the chat opens on their id.
    const fq = findQuery(pickApp, search.value);
    if (fq) {
      const shown = fq.startsWith("+") || pickApp === "signal" ? fq : `@${fq}`;
      const text = h("span", { class: "person-text" }, `Find ${shown} on ${NAMES[pickApp]}`);
      const row = h("li", {}, h("button", { type: "button", class: "person", onclick: () => lookUp(fq, shown, text) },
        avatar(pickApp, "@"), text));
      // a typed @ or + means a lookup; a bare word is more likely a contact's name
      if (/^[@+]/.test(search.value.trim()) || pickApp === "signal") rows.unshift(row); else rows.push(row);
    }
    list.replaceChildren(...(rows.length ? rows : [h("li", { class: "empty" },
      people.length ? (pickApp === "signal" ? "Nobody matches. Type a full number with the country code, like +358…, or a username like name.01"
        : "Nobody matches. Type a @username, or a number with the country code, like +358…") : "Loading contacts…")]));
  }
  async function lookUp(q, shown, text) {
    const p = pickApp;
    text.textContent = `Looking up ${shown}…`;
    for (let i = 0; i < 20; i++) {
      let r;
      try { r = await post("/api/find", { platform: p, host, query: q }); } catch (err) { text.textContent = err.message; return; }
      if (pickApp !== p || !$("#dlg").open) return;
      if (r.found) { choose({ id: String(r.id), name: r.name || shown, sub: "" }); return; }
      if (!r.pending) { text.textContent = FIND_MISS[r.reason] || `Nobody on ${NAMES[p]} has ${shown}`
        + (q.startsWith("+") ? ", or they don't let others find them by number." : "."); return; }
      await new Promise((ok) => setTimeout(ok, 1500));
    }
    text.textContent = `${NAMES[p]} didn't answer. Is the automation running? Try again in a minute.`;
  }
  async function load() {
    const p = pickApp;
    [...seg.children].forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.app === p)));
    secretRow.hidden = p !== "telegram";
    search.placeholder = p === "signal" ? "Search name or number" : "Search name or @username";
    people = [];
    render();
    const [senders, known] = await Promise.all([
      api(`/api/replies/senders?platform=${p}&host=${host}`).catch(() => []),
      api(`/api/chats?platform=${p}&host=${host}`).catch(() => ({ chats: [] })),
    ]);
    if (pickApp !== p) return;  // switched apps while this was loading
    const byId = new Map();
    for (const c of known.chats) if (c.type === "dm") byId.set(String(c.id), { id: String(c.id), name: c.name || "", sub: c.sub || "" });
    for (const s of senders) if (!byId.has(String(s.number))) byId.set(String(s.number), { id: String(s.number), name: s.name || "", sub: "" });
    // people you're already talking to first, then A–Z
    const active = new Set([...chats.values()].filter((c) => c.platform === p).map((c) => String(c.chat)));
    people = [...byId.values()].sort((a, b) => (active.has(b.id) - active.has(a.id))
      || (a.name || a.sub || a.id).localeCompare(b.name || b.sub || b.id));
    render();
  }
  search.oninput = render;
  load();
  const ok = await dialog("New chat", [h("div", { class: "pick-head" }, seg, search, secretRow), list], null);
  if (!ok || !picked) return;
  const p = pickApp;
  if (p === "telegram" && secret.checked) {
    try {
      await post("/api/request", { platform: "telegram", host, kind: "secret", to: picked.id });
      banner(`Secret chat requested${picked.name ? ` (${picked.name})` : ""}. It shows in Chats within 15 seconds and works once they accept.`, "ok");
    } catch (err) { banner(`Couldn't request a secret chat: ${err.message}`, "err"); }
    return;
  }
  openDm(p, picked.id, picked.name);
};

// What the New chat search box holds, as /api/find takes it (linkinfo.FIND), or null.
function findQuery(p, typed) {
  const v = typed.trim().replace(/^@/, "").toLowerCase();
  const phone = typed.replace(/[\s()-]/g, "");
  if (p === "telegram") return /^\+\d{7,15}$/.test(phone) ? phone : /^[a-z]\w{3,31}$/.test(v) ? v : null;
  return /^[a-z_][a-z0-9_]{2,31}\.\d{2,9}$/.test(v) ? v : null;
}
const FIND_MISS = { "not-person": "That's a group or channel, not a person." };

function openDm(p, id, name) {
  const key = chatKey(p, id);
  if (!chats.has(key)) chats.set(key, { platform: p, chat: id, type: "dm", name, msgs: [] });
  showThread(key);
  chatText.focus();
}

// Their id comes with each group message since the automations started keeping
// it; an older message borrows it from a newer one of theirs in the same group.
// ponytail: matched by display name within one group; two members with the same name would mix.
function messagePerson(c, m) {
  if (!chatAvail[c.platform]) { banner(`Chats need the updated automations on ${THE[host]}.`, "err"); return; }
  const id = m.sender_id || c.msgs.findLast((x) => x.dir === "in" && x.sender === m.sender && x.sender_id)?.sender_id;
  if (!id) {
    $("#chat-status").textContent = `Can't tell which member ${m.sender} is: two in this group have that name, `
      + "or they have no profile name. Once they post here again, you can message them.";
    return;
  }
  openDm(c.platform, String(id), m.sender);
}

// Live updates: the server says the moment an app's messages change
// (/api/events), so Chats refreshes at once. Open only while the page is
// visible; with it up, the poll below is just a 30 s safety net. Without it
// (another machine, an old server) the poll is every 10 s as before.
// Live means events actually arrive: a hello at once and a ping every 25 s.
// Behind a proxy that buffers, they don't, and the 10 s poll stays on.
let live = null, liveAt = 0, chatsAgain = false;
const liveOk = () => Date.now() - liveAt < 60000;
function goLive() {
  if (live) { live.close(); live = null; liveAt = 0; }
  if (!unlocked || document.hidden || typeof EventSource === "undefined") return;
  const es = new EventSource(`/api/events?host=${host}`);
  live = es;
  const heard = () => { if (live === es) liveAt = Date.now(); };
  es.addEventListener("hello", heard);
  es.addEventListener("ping", heard);
  es.onerror = () => { if (live === es && es.readyState !== EventSource.OPEN) liveAt = 0; };
  es.addEventListener("chats", () => {
    heard();
    if (chatsBusy) { chatsAgain = true; return; }   // one more refresh once the running one ends
    loadChats().finally(() => { if (chatsAgain) { chatsAgain = false; loadChats(); } });
  });
}
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { live?.close(); live = null; liveAt = 0; }
  else { goLive(); if (unlocked) loadChats(); }   // catch up on anything missed while hidden
});

// Refresh while the page is visible: every 10 s with Chats open (30 s with live
// updates), else every minute (enough for the unread count).
let chatTick = 0;
setInterval(() => {
  if (document.hidden || !unlocked) return;
  chatTick += 1;
  const open = !$('[data-panel="chats"]').hidden;
  if (open ? !liveOk() || chatTick % 3 === 0 : chatTick % 6 === 0) loadChats();
}, 10000);

// ── Service ───────────────────────────────────────────────────────────────

function renderService() {
  const running = state && state.service.running;
  $("#svc").replaceChildren(h("span", { class: `dot ${running ? "live" : "stopped"}`, "aria-hidden": "true" }),
    `${NAMES[platform]} is ${running ? "running" : "stopped"} on ${THE[host]}`);
  const keep = state ? state.keep_hours || 24 : 24;
  $("#keep-hours").value = String(keep);
  $("#keep-hint").textContent = `${NAMES[platform]} messages in Chats, with their photos, videos and files, are deleted ` +
    `${keepLabel(keep)} after they arrive. Saving restarts the automation, and anything older than the new time goes at once.` +
    (keep > 24 ? " Busy groups can fill hundreds of megabytes of disk a day." : "");
}
$("#keep-hours").onchange = (e) => { state.keep_hours = Number(e.target.value); changed(); renderService(); };

$$("[data-act]").forEach((btn) => {
  btn.onclick = async () => {
    const verb = { up: "Start", restart: "Restart", down: "Stop" }[btn.dataset.act];
    if (btn.dataset.act === "down" && !await dialog(`Stop ${NAMES[platform]} on ${THE[host]}?`,
      [h("p", {}, "Scheduled sends from this machine stop until you start it again.")], "Stop", { danger: true })) return;
    btn.disabled = true;
    try {
      // a command that fails still answers 200, with ok false
      const r = await post(`/api/service/${btn.dataset.act}`, { platform, host });
      if (r.ok) banner(`${verb} done.`, "ok");
      else banner(`${verb} failed: ${NAMES[platform]} ${r.running ? "is" : "isn't"} running on ${THE[host]}. The log below says why.`, "err");
    } catch (err) {
      banner(`${verb} refused: ${err.message}`, "err");
    }
    btn.disabled = false;
    const keep = $("#banner").textContent, kind = $("#banner").className.replace("banner", "").trim();
    await load();
    banner(keep, kind);
    loadOverview();
  };
});

function outcomeText(o) {
  if (o === "sent") return "sent";
  if (o === "dry-run") return "sent (dry run)";
  const [kind, why = ""] = String(o).split(":");
  const reasons = {
    threshold: "too quiet since the last send", paused: "paused", blackout: "day off",
    "admins-only": "only admins can post", "not-member": "not in the group",
    "rate-limited": "Signal is limiting this account", restricted: "you're restricted from posting",
    api: "no confirmation (it may still have arrived)", image: "image missing",
    "deleted-account": "account deleted", "secret-not-ready": "secret chat not set up", send: "send error",
  };
  return `${kind === "skipped" ? "skipped" : "failed"}: ${reasons[why] || why}`;
}

async function loadHistory() {
  // a day of half-hourly runs to ~30 groups: enough for each group's day and the health panel
  sendLog = can("history") ? await api(`/api/history?${q("&lines=2000")}`).catch(() => []) : [];
  lastSent = {};
  sendRecord = {};
  for (const x of sendLog) {
    const id = String(x.id), o = String(x.outcome);
    if (x.outcome === "sent") lastSent[id] = new Date(x.at);
    if (typeof x.slot !== "number" || o.startsWith("skipped")) continue;   // scheduled sends that were tried
    const r = (sendRecord[id] ||= { sent: 0, failed: 0 });
    if (o === "sent") r.sent++; else if (o.startsWith("failed")) r.failed++;
  }
  renderHistory();
  renderRecipients();
  renderHealth();
}

// ── Health (Service tab) ──────────────────────────────────────────────────
// Scheduled runs from the send history: one run is a send time's rows, close
// together. Alerts and secret chats come from each automation's health.json.
let health = null;
// ── Alerts on this device (Web Push from the console, console/push.py) ──────
// On an iPhone this works in the Home Screen app only (iOS 16.4+). The alert
// goes from the console through Apple's push service, encrypted to the phone,
// so it doesn't depend on ntfy.sh; both run side by side.
const pushable = () => "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const b64u = (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)), (c) => c.charCodeAt(0));
async function pushSub() {
  const reg = await navigator.serviceWorker.getRegistration("/");
  return reg ? reg.pushManager.getSubscription() : null;
}
let pushSynced = false;
async function renderPush() {
  const btn = $("#push-on"), test = $("#push-test"), note = $("#push-note");
  if (!pushable()) {
    btn.hidden = test.hidden = true;
    note.textContent = /iPhone|iPad/.test(navigator.userAgent)
      ? "On an iPhone, alerts work in the Home Screen app: Share → Add to Home Screen, then open the console from there."
      : "This browser can't take alerts.";
    return;
  }
  const sub = await pushSub().catch(() => null);
  const on = !!sub && Notification.permission === "granted";
  // the server forgets a device whose subscription failed; tell it again once per load
  if (on && !pushSynced) { pushSynced = true; post("/api/push/subscribe", { subscription: sub.toJSON() }).catch(() => {}); }
  btn.hidden = false;
  btn.textContent = on ? "Turn off on this device" : "Turn on for this device";
  test.hidden = !on;
  note.textContent = Notification.permission === "denied"
    ? "Alerts are blocked for the console. Allow them in Settings → Notifications, then come back."
    : on ? "On. A new direct message on either app alerts this device straight from the console."
      : "Alerts for new direct messages, sent straight from the console to this device, alongside ntfy.";
}
$("#push-on").onclick = async () => {
  const btn = $("#push-on");
  btn.disabled = true;
  try {
    const sub = await pushSub();
    if (sub && Notification.permission === "granted") {
      await post("/api/push/unsubscribe", { endpoint: sub.endpoint });
      await sub.unsubscribe();
      banner("Alerts are off for this device.");
    } else {
      // first, while the tap still counts: iOS asks only from a tap
      if (await Notification.requestPermission() !== "granted") throw new Error("notifications weren't allowed");
      const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
      await navigator.serviceWorker.ready;
      const { key } = await api("/api/push");
      const s = sub || await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64u(key) });
      await post("/api/push/subscribe", { subscription: s.toJSON() });
      pushSynced = true;
      banner("Alerts are on for this device. Send yourself a test.");
    }
  } catch (e) {
    banner(`Couldn't change alerts: ${e.message}`, "error");
  } finally {
    btn.disabled = false;
    renderPush();
  }
};
$("#push-test").onclick = async () => {
  try {
    const r = await post("/api/push/test", {});
    banner(r.delivered ? `Test sent to ${plural(r.delivered, "device")}. It should show in a few seconds.` : "No device took it. Turn alerts off and on again here.", r.delivered ? "" : "error");
  } catch (e) {
    banner(`Couldn't send a test: ${e.message}`, "error");
  }
};

async function loadHealth() {
  const hst = host;
  const res = await api(`/api/health?host=${host}`).catch(() => null);
  if (hst === host) { health = res; renderHealth(); renderUnreadTools(); }
}
function scheduledRuns(log) {
  const runs = [];
  for (const x of log) {
    if (typeof x.slot !== "number") continue;   // replies, tests and send-nows aren't runs
    const at = new Date(x.at), last = runs.at(-1);
    if (!last || last.slot !== x.slot || at - last.end > 20 * 60000) runs.push({ slot: x.slot, start: at, end: at, rows: [] });
    const run = runs.at(-1);
    run.end = at; run.rows.push(x.outcome);
  }
  return runs.map((r) => ({ ...r,
    sent: r.rows.filter((o) => o === "sent").length,
    failed: r.rows.filter((o) => String(o).startsWith("failed")).length,
    skipped: r.rows.filter((o) => String(o).startsWith("skipped")).length }));
}
const ALERT_LIMIT = 250;   // ntfy.sh's daily limit per IP, shared by both automations on the server
function renderHealth() {
  const box = $("#health");
  if (!box) return;
  const runs = scheduledRuns(sendLog);
  const last = runs.at(-1), good = runs.findLast((r) => r.sent);
  let streak = 0;
  for (let i = runs.length - 1; i >= 0 && runs[i].failed; i--) streak++;
  const when = (d) => d.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
  const rows = [];
  const add = (label, text, warn) => rows.push(h("dt", {}, label), h("dd", { class: warn ? "warn" : "" }, text));
  if (!can("history")) add("Runs", "Needs the updated automation for send history.");
  else if (!last) add("Last run", "None in the history yet.");
  else {
    add("Last run", `${when(last.end)}: sent ${last.sent}, skipped ${last.skipped}${last.failed ? `, ${last.failed} failed` : ""}`, last.failed > 0);
    add("Last run that sent", good ? when(good.end) : "None in the history", !good);
    add("Runs with failures", streak ? `${streak} in a row` : "None lately", streak >= 2);
  }
  const used = health ? Object.values(health).reduce((n, x) => n + (x?.alerts_today || 0), 0) : null;
  if (used !== null) add("Phone alerts today", `${used} of about ${ALERT_LIMIT} (both apps)`, used > ALERT_LIMIT * 0.8);
  const secret = health?.telegram?.secret_chats;
  if (platform === "telegram" && secret != null) add("Secret chats", `${secret} set up`);
  box.replaceChildren(...rows);
}

function renderHistory() {
  const box = $("#history");
  const problems = $("#history-problems").checked;
  const rows = sendLog.filter((x) => !problems || x.outcome !== "sent").slice(-120).reverse();
  const week = Date.now() - 7 * 864e5;
  const recent = sendLog.filter((x) => new Date(x.at) >= week);
  const count = (pre) => recent.filter((x) => String(x.outcome).startsWith(pre)).length;
  $("#history-sum").textContent = sendLog.length
    ? `Last 7 days: ${count("sent")} sent, ${count("skipped")} skipped, ${count("failed")} failed.`
    : "Nothing recorded yet. Sends show up here once the updated automation has sent something.";
  box.replaceChildren(...rows.map((x) => {
    const bad = String(x.outcome).startsWith("failed"), skip = String(x.outcome).startsWith("skipped");
    const label = x.slot === "test" ? "test" : x.slot === "reply" ? "reply"
      : typeof x.slot === "number" ? `time ${x.slot + 1}` : "";
    return h("li", { class: bad ? "bad" : skip ? "skip" : "" },
      h("time", {}, new Date(x.at).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })),
      h("span", { class: "h-slot" }, label),
      h("span", { class: "h-name sensitive-name" }, x.name || String(x.id)),
      h("span", { class: "h-out" }, outcomeText(x.outcome)));
  }));
}

$("#history-problems").onchange = renderHistory;
$("#history-refresh").onclick = loadHistory;

function renderLog() {
  const term = $("#log-filter").value.toLowerCase();
  const problems = $("#log-errors").checked;
  const lines = logText.split("\n").filter((l) => {
    if (term && !l.toLowerCase().includes(term)) return false;
    if (problems && !/ERROR|CRITICAL|Traceback|WARNING|failed/i.test(l)) return false;
    return true;
  });
  const pre = $("#log");
  pre.replaceChildren(...lines.map((l) => h("span", {
    class: /ERROR|CRITICAL|Traceback|failed/i.test(l) ? "l-err" : /WARNING/.test(l) ? "l-warn" : "",
  }, l + "\n")));
  pre.scrollTop = pre.scrollHeight;
}

async function fetchLog() {
  try {
    logText = (await api(`/api/logs?${q("&lines=200")}`)).log || "(log is empty)";
  } catch (err) {
    logText = `Couldn't read the log: ${err.message}`;
  }
  renderLog();
}

$("#show-log").onclick = fetchLog;
$("#log-filter").oninput = renderLog;
$("#log-errors").onchange = renderLog;
setInterval(() => {
  if ($("#log-auto").checked && !$('[data-panel="service"]').hidden) fetchLog();
}, 10000);

function backupDate(name) {
  const ns = name.match(/\.(\d+)\.bak$/);
  return ns ? new Date(Number(BigInt(ns[1]) / 1000000n)) : null;
}

function ago(d) {
  const mins = Math.round((Date.now() - d) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return plural(mins, "minute") + " ago";
  if (mins < 2880) return plural(Math.round(mins / 60), "hour") + " ago";
  return plural(Math.round(mins / 1440), "day") + " ago";
}

async function loadBackups() {
  const list = await api(`/api/backups?${q()}`).catch(() => []);
  const box = $("#backups");
  if (!list.length) { box.replaceChildren(h("li", { class: "hint" }, "No backups yet.")); return; }
  box.replaceChildren(...list.map((n) => {
    const d = backupDate(n);
    return h("li", {},
      h("time", { datetime: d ? d.toISOString() : "" }, d ? d.toLocaleString() : n),
      h("span", { class: "hint grow" }, d ? ago(d) : ""),
      h("button", { type: "button", class: "quiet", onclick: () => compareBackup(n, d) }, "Compare"),
      h("button", { type: "button", onclick: () => restoreBackup(n, d) }, "Restore"));
  }));
}

async function compareBackup(name, d) {
  try {
    const { backup, current } = await api(`/api/backups/diff?${q("&name=" + encodeURIComponent(name))}`);
    const lines = describeChanges(splitSchedule(backup), splitSchedule(current), { message: false });
    await dialog(`Changes since ${d ? d.toLocaleString() : name}`,
      lines.length ? [h("ul", {}, ...lines.map((l) => h("li", {}, l)))]
        : [h("p", {}, "The current send times and recipients match this backup. (The message isn't compared.)")],
      "Close", { cancel: false });
  } catch (err) {
    banner(`Couldn't compare: ${err.message}`, "err");
  }
}

async function restoreBackup(name, d) {
  if (!await dialog("Restore this backup?", [h("p", {},
    `config.json goes back to how it was on ${d ? d.toLocaleString() : name}. ` +
    "The service isn't restarted; apply or restart to make it live.")], "Restore", { danger: true })) return;
  try {
    await post("/api/restore", { platform, host, name });
    await load();
    banner("Backup restored. Restart the service to make it live.", "ok");
  } catch (err) {
    banner(`Not restored: ${err.message}`, "err");
  }
}

// ── Save bar ──────────────────────────────────────────────────────────────

async function save(restart) {
  if (blocked) return;
  if (state.rhythm && !rhythmTimes(state.rhythm).length) {
    banner("Not saved. The repeating schedule needs a start and an end time.", "err");
    return;
  }
  $("#apply").disabled = $("#save-only").disabled = true;
  banner(restart ? "Applying and restarting…" : "Saving…");
  try {
    const res = await post("/api/apply", { platform, host, model: toModel(state), restart });
    await load();
    if (!restart) banner("Saved. It goes live the next time the service restarts.", "ok");
    else if (res.running) banner("Applied. The service restarted with your changes.", "ok");
    else banner(`Saved, but the service isn't running. ${res.log_tail || ""}`, "err");
    loadOverview();
  } catch (err) {
    if (err.status === 400 && err.fields) banner(`Not saved. ${err.fields.map(friendly).join(" ")}`, "err");
    else if (err.status === 500) banner(`Writing failed partway: ${err.message}. Check config.json and MESSAGE.md before trying again.`, "err");
    else banner(`Not saved: ${err.message}`, "err");
    changed();
  }
}

async function review() {
  const lines = describeChanges(original, state);
  if (!lines.length) return;
  const ok = await dialog(`Review ${plural(lines.length, "change")}`,
    [h("ul", {}, ...lines.map((l) => h("li", {}, l)))], "Apply and restart");
  if (ok) save(true);
}

$("#apply").onclick = () => save(true);
$("#save-only").onclick = () => save(false);
$("#review").onclick = review;
$("#discard").onclick = () => {
  state = clone(original);
  selected.clear();
  banner("");
  renderAll(); changed(); loadImages();
};

addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "s") { e.preventDefault(); review(); }
});
addEventListener("beforeunload", (e) => { if (isDirty()) e.preventDefault(); });

// ── Privacy ───────────────────────────────────────────────────────────────

$("#privacy").checked = ls.get("privacy") === "1";
document.body.classList.toggle("privacy", $("#privacy").checked);
$("#privacy").onchange = (e) => {
  document.body.classList.toggle("privacy", e.target.checked);
  ls.set("privacy", e.target.checked ? "1" : "0");
};

// ── Start ─────────────────────────────────────────────────────────────────

// On a phone the week list starts folded so the page opens on the next send.
if (matchMedia("(max-width: 860px)").matches) $("#week").open = false;

async function start() {
  unlocked = true;
  document.body.classList.remove("locked");
  if (location.hash === "#unread") {   // a tapped alert: straight to what's unread
    chatView = "unread";
    ls.set("tab", "chats");
    history.replaceState(null, "", location.pathname);
  }
  showTab($(`.tabs [data-tab="${ls.get("tab")}"]`) ? ls.get("tab") : "compose");
  renderPush();
  await loadOverview();
  load();
  goLive();
  setInterval(loadOverview, 60000);
  setInterval(renderHero, 30000);
}

// ── Lock ──────────────────────────────────────────────────────────────────
// Passkeys (Face ID). The server checks every signature (console/auth.py);
// this only moves bytes between the browser's WebAuthn API and JSON.

const b64 = {
  dec: (s) => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/")), (c) => c.charCodeAt(0)),
  enc: (b) => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, ""),
};
const withIds = (list) => (list || []).map((c) => ({ ...c, id: b64.dec(c.id) }));
const credJSON = (c) => ({
  id: c.id, rawId: b64.enc(c.rawId), type: c.type,
  response: Object.fromEntries(["clientDataJSON", "attestationObject", "authenticatorData", "signature", "userHandle"]
    .filter((k) => c.response[k]).map((k) => [k, b64.enc(c.response[k])])),
  clientExtensionResults: c.getClientExtensionResults(),
});

async function unlockWith(steps) {
  $("#lock-msg").textContent = "";
  try {
    await steps();
    start();
  } catch (err) {
    $("#lock-msg").textContent = err.name === "NotAllowedError" ? "Cancelled. Try again." : err.message;
  }
}

// iOS only shows Face ID when credentials.get() runs straight from the tap, not
// after awaiting a request, so the options (a 2-minute challenge) are fetched
// ahead of time and kept fresh while the lock screen is up.
let loginOpts = null, loginOptsAt = 0;
async function fetchLoginOpts() {
  const o = await api("/api/auth/login/options", {
    method: "POST", headers: { "content-type": "application/json" }, body: "{}",
    signal: AbortSignal.timeout(15000),
  });
  o.challenge = b64.dec(o.challenge);
  o.allowCredentials = withIds(o.allowCredentials);
  loginOpts = o;
  loginOptsAt = Date.now();
  return o;
}
const refreshLoginOpts = () => { if (!unlocked && !document.hidden) fetchLoginOpts().catch(() => {}); };
setInterval(refreshLoginOpts, 90000);
document.addEventListener("visibilitychange", refreshLoginOpts);

$("#lock-unlock").onclick = () => unlockWith(async () => {
  $("#lock-msg").textContent = "Waiting for Face ID…";
  const o = loginOpts && Date.now() - loginOptsAt < 90000 ? loginOpts : await fetchLoginOpts();
  loginOpts = null;   // each challenge works once
  const c = await navigator.credentials.get({ publicKey: o });
  await post("/api/auth/login", { credential: credJSON(c) });
}).then(refreshLoginOpts);

$("#lock-enroll").onsubmit = (e) => {
  e.preventDefault();
  const code = $("#lock-code").value.trim();
  unlockWith(async () => {
    const o = await post("/api/auth/register/options", { code });
    o.challenge = b64.dec(o.challenge);
    o.user.id = b64.dec(o.user.id);
    o.excludeCredentials = withIds(o.excludeCredentials);
    const c = await navigator.credentials.create({ publicKey: o });
    await post("/api/auth/register", { code, credential: credJSON(c) });
  });
};

$("#lock-add").onclick = () => {
  $("#lock-enroll").hidden = false;
  $("#lock-add").hidden = true;
  $("#lock-code").focus();
};

async function lockNow() {
  await post("/api/auth/logout", {}).catch(() => {});
  location.reload();
}
$("#lock-now").onclick = lockNow;

// Locks after ten minutes in the background (desktop timers keep polling while
// hidden, which would otherwise hold the session open), matching the server's
// ten idle minutes.
let hiddenAt = 0;
document.addEventListener("visibilitychange", () => {
  if (document.hidden) hiddenAt = Date.now();
  else if (unlocked && Date.now() - hiddenAt > 600000) lockNow();
});

(async () => {
  let s;
  try { s = await api("/api/auth/status"); } catch { s = { ready: true, enrolled: true }; }
  if (s.unlocked) return start();
  const say = (t) => { $("#lock-msg").textContent = t; };
  if (!s.ready) return say("The passkey lock isn't set up on the server yet.");
  if (!window.PublicKeyCredential) return say("Face ID needs the https:// address of this page.");
  if (s.enrolled) refreshLoginOpts();
  $("#lock-unlock").hidden = !s.enrolled;
  $("#lock-add").hidden = !s.enrolled;
  $("#lock-enroll").hidden = s.enrolled;
  say(s.enrolled ? "" : "No passkey yet. Make a setup code on the server and enter it here.");
})();

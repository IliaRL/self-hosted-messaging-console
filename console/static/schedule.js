// The repeating part of a schedule: "every 2 hours, 08:00 to 22:00, every day".
// every is in hours: 0.25 is every 15 minutes, 0.5 every half hour.
// The automations only know single send times, so a rhythm is saved as the
// send times it makes and found again in them on load: nothing new on disk, and
// a schedule built by hand shows as a rhythm too. Kept apart from app.js so a
// test can run it without a page.

const toMin = (t) => { const [h, m] = String(t).split(":").map(Number); return h * 60 + m; };
const EVERY = [0.25, 0.5, ...Array.from({ length: 12 }, (_, i) => i + 1)];   // the hours a rhythm can repeat at
const toTime = (n) => `${String(Math.floor(n / 60)).padStart(2, "0")}:${String(n % 60).padStart(2, "0")}`;

const DAY = 24 * 60;
const WEEK = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
// Each day moved by n (1: the next day, -1: the one before), for times past midnight.
const shiftDays = (days, n) => (days || []).map((d) => WEEK.includes(d) ? WEEK[(WEEK.indexOf(d) + n + 7) % 7] : d);

// Minutes from the start of the first day: "08:00".."22:00" every r.every hours,
// both ends included when they land on a step. An end before the start is the
// next morning (08:00 to 03:00), so those run past 24 * 60.
function rhythmMins(r) {
  const a = toMin(r.from), step = r.every * 60;
  let b = toMin(r.to);
  const out = [];
  if (!(step > 0) || Number.isNaN(a) || Number.isNaN(b)) return out;
  if (b < a) b += DAY;
  for (let t = a; t <= b; t += step) out.push(t);
  return out;
}
const rhythmTimes = (r) => rhythmMins(r).map((t) => toTime(t % DAY));
const pastMidnight = (r) => rhythmMins(r).some((t) => t >= DAY);

// A time after midnight goes on the day after each of the rhythm's days, so
// "Monday 08:00 to 03:00" sends its 01:00 on Tuesday morning.
function expandRhythm(r) {
  if (!r) return [];
  return rhythmMins(r).map((t) => ({
    time: toTime(t % DAY), mode: "weekly", days: t >= DAY ? shiftDays(r.days, 1) : [...r.days],
    interval_days: null, date: null, enabled: r.enabled, targets: r.targets || null, variant: r.variant || null,
  }));
}

// A separate time that the rhythm already sends (same time, days, on/off,
// audience and version). Saving both would send twice, so it's left out.
function coveredBy(r, s) {
  if (!r || s.mode !== "weekly") return false;
  const days = (x) => [...(x || [])].sort().join();
  return !!s.enabled === !!r.enabled && (s.variant || null) === (r.variant || null) &&
    JSON.stringify(s.targets || null) === JSON.stringify(r.targets || null) &&
    expandRhythm(r).some((x) => x.time === s.time && days(x.days) === days(s.days));
}

// slots -> { rhythm, rest }. The rhythm is the longest run of 3 or more weekly
// times 15 or 30 minutes or a whole number of hours apart (1 to 12) that share days, on/off,
// audience and version; rhythm.idx lists the slot indexes it was made from.
// Everything else stays a separate time, the same objects in the same order.
// ponytail: one rhythm per schedule; a second one shows as separate times.
function detectRhythm(slots) {
  const groups = new Map();
  // Each time is also seen as the day before's time past midnight (01:00 on
  // Tuesday = 25:00 on Monday), so a run can carry on into the next morning.
  const put = (days, t, s, i) => {
    const key = JSON.stringify([[...days].sort(), !!s.enabled, s.targets || null, s.variant || null]);
    if (!groups.has(key)) groups.set(key, new Map());
    const byMin = groups.get(key);
    if (!byMin.has(t)) byMin.set(t, i);   // a repeated time stays separate
  };
  slots.forEach((s, i) => {
    if (s.mode !== "weekly" || !/^\d\d:\d\d$/.test(s.time || "")) return;
    put(s.days || [], toMin(s.time), s, i);
    put(shiftDays(s.days, -1), toMin(s.time) + DAY, s, i);
  });
  let best = null;
  for (const byMin of groups.values()) {
    for (const start of byMin.keys()) {
      if (start >= DAY) continue;   // a run starts on its own day
      for (const every of EVERY) {
        const run = [];
        // under a day long, so no time is counted twice
        for (let t = start; byMin.has(t) && t - start < DAY; t += every * 60) run.push(t);
        if (run.length >= 3 && (!best || run.length > best.run.length ||
            (run.length === best.run.length && run[0] < best.run[0]))) best = { run, every, byMin };
      }
    }
  }
  if (!best) return { rhythm: null, rest: slots };
  const idx = best.run.map((t) => best.byMin.get(t));
  const first = slots[idx[0]];
  const taken = new Set(idx);
  return {
    rhythm: {
      every: best.every, from: toTime(best.run[0]), to: toTime(best.run[best.run.length - 1] % DAY),
      days: [...(first.days || [])], enabled: first.enabled, targets: first.targets || null,
      variant: first.variant || null, idx,
    },
    rest: slots.filter((_, i) => !taken.has(i)),
  };
}

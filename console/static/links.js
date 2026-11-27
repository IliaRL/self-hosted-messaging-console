// The links posted in a group's messages. Kept apart from app.js so a test can
// run it without a page. A link is judged by its real host, never by how it
// reads, so https://t.me@evil.example/+x is not a Telegram invite.
const LINK_RE = /(?<![\w.\-/@])(?:https?:\/\/|tg:\/\/|sgnl:\/\/|www\.|(?:t\.me|telegram\.me|signal\.group)\/)[^\s<>"'\p{Extended_Pictographic}]+/giu;
const LINK_SCHEMES = new Set(["http:", "https:", "tg:", "sgnl:"]);
const TELEGRAM_HOSTS = new Set(["t.me", "www.t.me", "telegram.me", "www.telegram.me"]);
// Telegram's own paths that aren't a group's name.
const TELEGRAM_PAGES = new Set(["share", "proxy", "socks", "iv", "s", "c", "setlanguage", "addstickers", "addemoji", "addtheme"]);

// A Signal invite the console's own account can join; the server checks the same shape.
const SIGNAL_INVITE = /^(?:https|sgnl):\/\/signal\.group\/#[\w-]+$/;

function isJoinLink(u) {
  if (u.hostname === "signal.group") return true;
  if (u.protocol === "tg:") return u.hostname === "join" || u.hostname === "resolve";
  if (!/^https?:$/.test(u.protocol) || !TELEGRAM_HOSTS.has(u.hostname)) return false;
  const [first, second, more] = u.pathname.split("/").slice(1);
  if (first?.startsWith("+")) return !!first.slice(1);
  if (first === "joinchat" || first === "addlist") return !!second;
  // ponytail: t.me/name may also be a channel or a person; only Telegram knows, and it shows which on opening
  return !!first && !second && !more && !TELEGRAM_PAGES.has(first.toLowerCase()) && !/bot$/i.test(first);
}

// msgs oldest first -> one row per link, newest first:
// { url, join, app, invite, sender, ts, count }, where app is the app a join link
// opens ("signal" | "telegram") and sender is null for your own message.
function groupLinks(msgs) {
  const found = new Map();
  for (const m of [...msgs].reverse()) {
    const text = (m.text || "").replace(/^📎 .*$/gm, "");   // a file's name is not a link
    for (let raw of text.match(LINK_RE) || []) {
      raw = raw.replace(/[.,;:!?*_~`]+$/, "");
      while (raw.endsWith(")") && !raw.includes("(")) raw = raw.slice(0, -1).replace(/[.,;:!?*_~`]+$/, "");
      let u;
      try { u = new URL(/^[a-z]+:\/\//i.test(raw) ? raw : `https://${raw}`); } catch { continue; }
      if (!LINK_SCHEMES.has(u.protocol)) continue;
      const row = found.get(u.href);
      if (row) row.count++;
      else {
        const join = isJoinLink(u);
        found.set(u.href, { url: u.href, join, app: join ? (u.hostname === "signal.group" ? "signal" : "telegram") : null,
          invite: SIGNAL_INVITE.test(u.href), sender: m.dir === "out" ? null : m.sender || "", ts: m.ts, count: 1 });
      }
    }
  }
  return [...found.values()];
}

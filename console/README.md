# messaging console

One page for the Signal and Telegram automations in this repo (`../signal`,
`../telegram`): message, schedule, recipients, chats and service control.

    ./run.sh          # http://127.0.0.1:8765, no access log

It listens on `127.0.0.1` only. Reach it through Tailscale Serve (HTTPS, your
tailnet only) and never expose the port to the internet. `CONSOLE_ROOT` is the
folder holding `signal/` and `telegram/` (default: this repo's root).

## Passkey lock

The page is public, the API isn't: every `/api/` route except `/api/auth/*`
needs a session from a passkey enrolled on the server, with Face ID (or the
device's own unlock). Sessions are in memory only and end after 10
idle minutes (in the background or not), on Lock, or
when the console restarts. `CONSOLE_RP_ID` (in `.env`) is the
https host name; without it everything stays locked. `CONSOLE_AUTH=off` is for
tests and demo mode only.

On the server, from this folder:

    uv run python -m console.auth enroll   # one-time setup code, 10 min, 5 tries
    uv run python -m console.auth list     # enrolled passkeys
    uv run python -m console.auth reset    # remove them all (lost phone)

Enter the code on the lock screen ("Add a passkey" once one exists). Lost the
phone: `reset`, then restart the console to end its session, and remove the
phone from the tailnet in the Tailscale admin.

## What it writes

Per repo, per host:

- `config.json` — read-modify-write; untouched keys and `${ENV_VAR}` tokens survive
  (the Signal automation also adds newly joined groups here itself)
- `MESSAGE.md` — source of truth for the main message + its photos and videos
  (`## Image`, one path per line, up to 10) and any named versions
  (`## Message: <name>`), stamped into each slot. A slot gets `image_path` (the
  first file, which an older automation still sends) and, for more than one,
  `image_paths`; sending several needs the `multi_media` feature. Telegram
  sends them as one album; secret chats get the photos only, one by one.
- `IMG's/*` — uploads only
- `control/<kind>-<ns>.json` — send-now / test / reply / secret-chat /
  disappearing-timer / react / edit / delete requests, picked up and deleted by
  the running automation (needs runner v2; secret-chat and timer need the
  `conversations` feature; react, edit, delete and quoted replies need
  `chat_actions`)

It reads, never writes: the activity databases (counts and DM-sender metadata
only, read-only), `logs/messages.db`, `logs/runner.json`, `logs/sends.jsonl`,
`logs/chats.json`. It never opens `.env`, `logs/telegram.session` or
`logs/secret_chats.db`.

## Chats

The Chats tab lists direct messages from both apps on the selected machine:
incoming, sent from the console, and sent from your phone. Each automation
keeps them in its own `logs/messages.db` (`message_store.py`) and deletes
anything older than 24 hours, or however long "Keep chat messages for" in the
Service tab says (1 hour to 7 days, per app; see below).

**Unread.** A direct message you haven't opened in the console is kept past
that window until you open it, for at most 30 days, so nothing is wiped
unread. Opening a chat sends a `seen` request (and every page load sends the
marks it has once), after which those messages go on the normal clock. The
**Unread** view lists those chats. On Telegram, **Check Telegram** asks the
automation to fetch every direct message Telegram still has unread into Chats
(`unread` request, up to 50 per chat, no alert), with the result shown under
the button. Opening a chat in the console doesn't mark it read on Telegram, so
the automation remembers the newest message id you opened per chat
(`seen_marks`, ids only) and the check skips those. Signal keeps no server
copy to ask for, but signal-cli holds messages until the receiver is back, so
they still arrive after a restart. **Check Signal** shows whether the Signal
listener (`receive_monitor.py`) is connected, since when, and when it last heard
from Signal (`listener` in its `logs/health.json`, at most one write a minute).
All / Signal / Telegram narrows Direct and Unread to one app, as it does Groups.

**Alerts.** The phone alert goes out before the message is saved, in the
background, and retries twice when ntfy.sh is unreachable or busy
(`policy.ntfy`). Telegram can drop a direct message's push, for example while
the automation restarts, so it checks every 5 minutes (and right after a
start) for direct messages Telegram has unread from inside the window that
Chats doesn't have, saves them, and sends one alert. A direct message the
other person deletes for everyone stays in the thread as "🚫 This message was
deleted" (its text and file gone), so an alert never points at nothing; one
you delete from the console goes entirely.
Replies, starting a Telegram secret chat, and a Signal disappearing-message
timer are all queued as control requests and sent by the automation within
~15 s. A secret chat works once the other person accepts it in Telegram.
One someone else starts is accepted automatically and shows up in Chats right
away, with the usual new-message alert, before they've sent anything.
A reply shows at once as "Sending…" until the automation has sent it; if
Signal or Telegram refuses it, a note in the thread says so (with Signal's
reason, never the text), so send it again. The chat list's poll carries group
messages without their text (only each group's newest), and an open group
loads its own thread in full: busy groups made every poll several MB.
New chat lists each account's contacts (in `logs/chats.json`). Someone who
isn't there: type their number (Signal opens a chat on it directly) or their
username, @name on Telegram or name.01 on Signal, and tap "Find". Telegram also
finds a +number, if they let people find them by it. The automation looks them
up as its account without messaging them (`find` request, `find_people`
feature): Telegram `contacts.resolveUsername` / `resolvePhone`, Signal
`getUserStatus` on the signal-cli daemon (0.13.4 or later, through `docker
exec` as for joining). The answer (their id and name, never the query in a log)
goes to `logs/lookups.json`, kept a day, and the chat opens on their id.

Signal can refuse a first message to someone new (429) until the account
solves a captcha, its spam check. The automation keeps the challenge
(`logs/signal_challenge.json`) and a bar above the message box says what to
do: open signalcaptchas.org/challenge/generate.html, solve it, copy the "Open
Signal" link and paste it. That goes as a `captcha` request (`captcha`
feature) to the REST API's `rate-limit-challenge`, and a note in the chat says
whether Signal took it. Then send again. Signal refreshes
that list every 5 minutes; Telegram hourly and the moment you're added to or
removed from a group, so a group someone adds you to shows up within minutes.

A thread is drawn the way its app draws it (Telegram: green sent bubbles on a
patterned wall; Signal: solid blue sent bubbles). Tap, Enter or right-click a
message for its menu: each app's quick reactions, Reply (quotes it), Copy,
Edit (your own text messages), and Delete for everyone (Signal: your own
messages; Telegram: either side's). The request names the message by its
platform id only; the automation looks up who wrote it and what it said in
`messages.db`. Reactions, edits and deletes from the other person or your
phone update the thread too. Secret chats get Copy only.

The paperclip takes up to 10 photos and videos at once (each with its own ✕
before you send, the text as their caption), or one other file. They go as one
Signal message or one Telegram album (`files` in the reply, `chat_albums`
feature) and show in the thread one per bubble. Without that feature the
picker keeps one file. A secret chat takes photos only, sent one by one.

Voice messages play in the thread. The mic (shown while the box is empty)
records one, up to 5 minutes, to play back before Send. The server converts
it with `ffmpeg` (`apt install ffmpeg` on the server): Ogg Opus for Telegram,
sent as a real voice note, and AAC for Signal, sent as an audio attachment
(signal-cli-rest-api has no voice-note flag). Without ffmpeg it goes as the
browser recorded it, as a plain file.

Your direct messages show one tick when sent and two when delivered (Signal
only; Telegram doesn't report delivery). Two in full colour means read: the
newest read message says when, and any message's menu shows its own time. It
needs the `read_receipts` feature. Signal shows read only for people with read
receipts on, and Telegram's time is when the automation heard about it (it gives
no read time). Scheduled sends to groups have no ticks.

### Groups

Direct / Groups at the top of Chats switches to every group you're in on both
apps (from `logs/chats.json`; Telegram channels are left out), busiest first,
quiet ones after. Group messages are kept in the same `messages.db` with the
same 24 h wipe, each with who wrote it (`sender`), and never send an alert.
Your own sends show too; a scheduled send to many groups keeps only its 📎
label, not a copy of the image per group. Groups are read-only here (Copy
only), and the server refuses a group reply. To write to someone from a group,
tap their message and choose "Message <name>": it opens a direct chat with
them, by the number (Signal) or user id (Telegram) the automation keeps with
each group message (`sender_id`). Messages kept before that column existed
don't offer it. Needs the `group_chats` feature.
All / Signal / Telegram narrows the list to one app. Each group shows its member
count, refreshed with that list (see below).

The search box in Groups finds group names and, from 2 letters on, messages
with every word you typed (any case, any order), in both apps, newest 50
first. Tapping one opens the group at that message. It searches what the
automation keeps (`/api/search`, the same window as Chats); the words go to the
read-only query on stdin, never in a URL or on a command line.

A Signal group you join, here or on your phone, goes on the Recipients list
turned on, within the hour (at once with Join), with a note in its thread. The
automation compares against `logs/known_groups.json`, not the Recipients list,
so groups you were already in and ones you took off stay off. The first run only
fills that file. A send time that targets tags or ids reaches a new group only
if you add it there. A page opened before a group was added keeps that group
when you save (`seen_ids`).

Links in a group's header lists every link posted there, once each, newest
first, with who posted it; "Join a group" narrows it to Signal group links and
Telegram invites and group names (`static/links.js`). It reads the kept
messages, so it only reaches back 24 hours. Telegram links hidden behind text or
on a button are stored in the message as a `🔗` line, so they're listed too.

A link to join a group shows what it leads to before you join
(`console/linkinfo.py`):

- Telegram: the automation looks the link up as its account, without joining
  (`messages.checkChatInvite`, `contacts.resolveUsername`): name, group or
  channel, member count, whether you're in it, whether an admin approves new
  members. A new link is a `preview` control request, picked up within ~2 s;
  answers go to `logs/link_previews.json` and are kept a day (`link_preview`
  feature). Telegram's public t.me pages say the same but stop answering a
  server after a few lookups, so the console doesn't use them.
- Signal: a group can't be looked up without joining it. An invite to a group
  you're already in shows that group, its member count and "Go to it": the
  automation writes a sha256 fingerprint of each group's invite link (never
  the link) to `logs/chats.json`. Any other Signal invite shows no details;
  Open shows them in the Signal app first.

Opening a link uses whichever account the phone's app is signed in to. Join, on
a Signal invite posted in a Signal group or a Telegram group or channel link
posted in a Telegram group, joins as the account linked to the console instead
(Telegram: `ImportChatInvite` / `JoinChannel` through the userbot). It's a control request (`group_join` feature), and the outcome
shows as a note in that thread: joined, waiting on an admin, or refused. The
REST API can't join from a link, so the automation calls `joinGroup` on the
signal-cli daemon inside the `signal-api` container with `docker exec`, which
means the user running it needs docker access.

### What is kept, and for how long

- Chat messages: 24 h unless "Keep chat messages for" (Service tab) says
  otherwise. It's `keep_hours` in that app's `config.json`, written only when
  it isn't 24, read by the automation at startup (`keep_hours` feature), so a
  save restarts it. The console shows only what is inside that window, plus
  direct messages you haven't opened yet (up to 30 days, see Unread above).
- Send history (`sends.jsonl`), DM-sender and group-activity rows: 24 h,
  whatever the chat setting. All purged by the runners every tick; SQLite runs
  with `secure_delete`.
- Automation logs rotate every 12 h with one old file kept. Logs and phone
  alerts (ntfy) never carry message text or names, nor which app: a new message
  reads "You got a message on PlayStation" (Signal) or "You got a message on
  Xbox" (Telegram), on an unguessable `NTFY_TOPIC` in each automation's `.env`
  (empty = no alerts).
- The signal-api container logs nothing (`logging: none`).
- Photos, videos and files in direct and group chats are kept with their message in each
  repo's `logs/media/` (shown in Chats via `/api/media`) and deleted with it,
  on the same clock. Busy Signal groups fill several hundred MB a day, so a
  week's window needs the disk for it. Only photos and videos display inline; anything else downloads.
- `retention.sh`, from cron on the server (`7 * * * * <repo>/console/retention.sh`),
  deletes signal-cli attachments older than 24 h every hour and flushes pm2's
  logs daily.
- The page is served only on the tailnet, behind the passkey lock; API
  responses are `no-store`, and uvicorn keeps no access log. Unread marks
  live in `data/store.json` on the server (pruned after 31 days), not on the phone.

The console's own saved recipient sets and pause stash live in `data/store.json`
(gitignored), not in either repo.

## Schedule

The Schedule tab leads with a repeating rhythm ("every 2 hours, from 08:00
until 22:00, every day"; every 15 minutes or half hour up to every 12 hours), then "Only send to busy groups" (the activity
threshold, with how many groups the next send would reach right now), then any
extra send times, such as 09:00 on Mondays. The automations still only know
single send times: the rhythm is saved as the times it makes, and on load the
longest run of 3 or more times an equal step apart (15 or 30 minutes, or 1 to 12 hours), with the same
days, audience and version, shows as the rhythm again (`static/schedule.js`).
Nothing new goes in `config.json`, and a schedule built by hand shows as a
rhythm too. One rhythm per platform; a second one shows as separate times.

Telegram's "Every few days" follows the calendar from its first day ("every 2
days from 21 Nov"): `start` in the slot, `interval_start` feature. It used to
count from the automation's last restart, and every save restarts it, so a
2-day slot saved daily never sent. Without `start` it's every Nth calendar day.

Times are the automations' clock: set `TZ` (in `.env`) to your timezone for
both the automations and the console, so "next send" matches.

## Live updates, health and saved replies

- Chats updates the moment a message arrives: `/api/events` is a server-sent
  event stream that says when an app's `logs/messages.db` changes (local host
  only; it checks the session each second without extending it). The page
  counts it live only while its hello and 25 s pings arrive, and otherwise
  polls every 10 s; with it live, the poll is a 30 s safety net.
- An open group asks for its newest messages only (`limit`), "Show earlier
  messages" asks for more, and Links reads the whole thread.
- Reads give up after 20 s and an "Offline, reconnecting…" pill shows until a
  request gets through; Chats keeps its last answer meanwhile.
- A refused reply's text goes back in the box ("tap Send to retry").
- A thread shows photos as small previews (`/api/media?thumb=1`, at most
  640 px, made with Pillow; the full photo opens when tapped) and videos as a
  tile that becomes a player when tapped. Busy groups with dozens of
  full-size photos and players ran iPhones out of memory, and iOS reloads a
  page that does.
- Saved replies (the bookmark button in a chat) live in `data/store.json`
  under `quick-replies`, so every device has them.
- Service → Health: the last scheduled run, the last one that sent, runs with
  failures in a row (from the send history), phone alerts today out of
  ntfy's ~250 (both apps share one IP), and Telegram's secret chats. The
  automations keep the counts in `logs/health.json`.
- Recipients shows each group's sends over the last 24 h and offers to turn
  off groups that can't be sent to.
- Signal: after one refused group in a run, the wait between the remaining
  groups doubles (up to 8x); two in a row still stop the run.
- Installs to a phone's Home Screen (`static/manifest.json`).

## Alerts on this phone (Web Push)

Besides ntfy, the console can alert the phone itself: Service tab, **Alerts on
this phone** → Turn on for this device. On an iPhone this works only in the
Home Screen app (iOS 16.4 or later): Share → Add to Home Screen, then open the
console from there. Each device that turns it on is kept in `data/push.json`
(0600, with this server's VAPID key; up to 10 devices).

`console/push.py` runs for the console's lifetime. Every 2 s it reads the
newest row id in each automation's `messages.db` on this machine (ids, types
and directions only, never text) and, when new incoming direct or secret
messages appear, sends one push per app: "You got a message on Xbox" or
"…PlayStation", the same wording as ntfy. The push goes from the console
through the phone's push service (Apple's, on an iPhone), encrypted end to end
to the device, with a 6 h TTL and high urgency, so a phone that's offline gets
it when it's back. Tapping it opens Chats on the Unread view. A device whose
subscription has ended (404/410) is forgotten; reopening the console sends it
again. `static/sw.js` is the service worker: it shows the alert and opens the
console, and caches nothing.

Because it watches `messages.db`, this alert also covers messages the Telegram
check picks up after a missed push. ntfy keeps running alongside it.

## Groups that can't be sent to

Each automation's group list (`logs/chats.json`) marks groups the
account can't post in with `post`: `admins-only` (only admins can send),
`not-member` (left or removed) or `restricted` (Telegram). Scheduled sends
skip them (`skipped:<reason>`, Signal re-checks at each run) and the run's
alert leaves them out of its count. The Recipients tab shows "can send" or
"can't send · reason" on every group, filters on it, and lists groups you're
in that aren't on the list, with Add.

## Per-contact controls and runner v2

Targets per send time, message versions, one-off dates, per-recipient pauses
and "always send", pacing, days off, Send now / Send test, Telegram replies and
send history need the automation's `policy.py` (runner v2). Each automation
writes `logs/runner.json` on startup listing what it supports; the UI hides
anything that host's automation doesn't list, and `apply` refuses it
server-side (an older automation would ignore a targeted slot and send it to
everyone).

## Backups

Every save copies `config.json` to `config.json.<ts>.bak` first, newest five
kept, comparable and restorable from the Service tab.

## Demo mode

Drive the UI against synthetic repos without touching real ones:

    uv run python dev/seed.py /tmp/console-demo
    CONSOLE_FAKE_ROOT=/tmp/console-demo ./run.sh --port 8766

The server becomes a local folder, every service command is a stub, and the
demo automations report runner v2, so every feature shows.

## Tests

    uv run pytest

All fixtures are synthetic — no real recipients, IDs, or message content.

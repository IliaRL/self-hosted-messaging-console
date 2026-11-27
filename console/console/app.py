"""FastAPI routes. Binds 127.0.0.1 only; Tailscale Serve is the one way in,
and every /api/ route but /api/auth/* needs a passkey session (auth.py).

Message content passes through /api/state and /api/apply. Uvicorn's access log
records method + path + status only; never add body logging.
"""

from __future__ import annotations

import asyncio
import io
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from urllib.parse import quote

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from . import (activity, adapters, apply as apply_mod, auth, hosts, linkinfo, paths, push, runner,
               schedule_preview, services, store)

# Everything the console writes (store, passkeys, push devices, uploads) is owner-only.
os.umask(0o077)

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")

@asynccontextmanager
async def _lifespan(_app):
    """For the console's lifetime: push alerts for new incoming direct messages (push.py)."""
    task = asyncio.create_task(push.watch())
    yield
    task.cancel()


app = FastAPI(title="messaging console", lifespan=_lifespan)
# app.js, the stylesheet and the chat lists shrink ~5x on the way to a phone
app.add_middleware(GZipMiddleware, minimum_size=1024)


PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "media-src 'self' blob:; connect-src 'self'; font-src 'self'; manifest-src 'self'; worker-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",            # a link opened from a chat never learns this address
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(self), geolocation=(), payment=(), usb=()",
    "Strict-Transport-Security": "max-age=31536000",
}


@app.middleware("http")
async def _security_headers(request, call_next):
    """On every response. Only the console's own scripts run (no inline code, no
    other origins); a file from a chat keeps its stricter sandbox policy."""
    resp = await call_next(request)
    for k, v in SECURITY_HEADERS.items():
        resp.headers.setdefault(k, v)
    resp.headers.setdefault("Content-Security-Policy", PAGE_CSP)
    return resp


@app.middleware("http")
async def _no_stale_pages(request, call_next):
    """Browsers must revalidate (ETag → 304 when unchanged), so a phone never
    runs yesterday's app.js against today's API; API responses, which carry
    message text, are never stored at all."""
    resp = await call_next(request)
    api = request.url.path.startswith("/api/")
    resp.headers["Cache-Control"] = "no-store" if api else "no-cache"
    return resp


@app.middleware("http")
async def _locked(request, call_next):
    """The page and its scripts are public (they hold no data); the API isn't."""
    path = request.url.path
    if path.startswith("/api/") and not path.startswith("/api/auth/") \
            and not auth.valid(request.cookies.get(auth.COOKIE)):
        return JSONResponse({"detail": "locked"}, status_code=401, headers={"Cache-Control": "no-store"})
    return await call_next(request)


def _session(token: str) -> Response:
    resp = JSONResponse({"ok": True})
    # Outlives closing the app (iOS drops session cookies when it closes a home-screen
    # app); the server still ends the session after IDLE, so the token is dead by then.
    resp.set_cookie(auth.COOKIE, token, max_age=12 * 3600, httponly=True, secure=True,
                    samesite="strict", path="/")
    return resp


@app.get("/api/auth/status")
def auth_status(request: Request):
    return auth.status(request.cookies.get(auth.COOKIE))


@app.post("/api/auth/register/options")
def auth_register_options(payload: dict = Body(...)):
    try:
        return Response(auth.register_options(payload.get("code", "")), media_type="application/json")
    except auth.Denied as exc:
        raise HTTPException(403, str(exc))


@app.post("/api/auth/register")
def auth_register(payload: dict = Body(...)):
    try:
        return _session(auth.register(payload.get("code", ""), payload.get("credential") or {}))
    except auth.Denied as exc:
        raise HTTPException(403, str(exc))


@app.post("/api/auth/login/options")
def auth_login_options():
    try:
        return Response(auth.login_options(), media_type="application/json")
    except auth.Denied as exc:
        raise HTTPException(403, str(exc))


@app.post("/api/auth/login")
def auth_login(payload: dict = Body(...)):
    try:
        return _session(auth.login(payload.get("credential") or {}))
    except auth.Denied as exc:
        raise HTTPException(403, str(exc))


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    auth.logout(request.cookies.get(auth.COOKIE))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


def _host(name: str):
    return hosts.get_host(name)


def _check(platform: str, host: str) -> None:
    if platform not in paths.PLATFORMS or host not in paths.HOSTS:
        raise HTTPException(400, "unknown platform or host")


@app.get("/api/state")
def get_state(platform: str, host: str):
    _check(platform, host)
    state = apply_mod.read_state(_host(host), platform)
    now = datetime.now()
    for slot in state["slots"]:
        slot["preview"] = schedule_preview.next_fires(slot, now)
    return state


@app.post("/api/apply")
def post_apply(payload: dict = Body(...)):
    platform, host = payload.get("platform"), payload.get("host")
    _check(platform, host)
    try:
        result = apply_mod.apply(
            _host(host), platform, payload["model"],
            restart=payload.get("restart", True) is not False,
        )
    except IOError:
        raise HTTPException(500, "write failed")
    if not result["ok"] and result["errors"]:
        raise HTTPException(400, {"errors": result["errors"]})
    return result


def _summary(platform: str, host_name: str) -> dict:
    """One switchboard row: status, counts, and the week's fires. Reads
    config.json only — never MESSAGE.md, so the overview carries no message."""
    base = {"platform": platform, "host": host_name}
    host = _host(host_name)
    try:
        model = apply_mod.current_model(host, platform)
    except (OSError, ValueError):
        return {**base, "reachable": True, "error": "config.json unreadable"}
    recipients = model["recipients"]
    return {
        **base,
        "reachable": True,
        "running": services.status(host, platform),
        "enabled": sum(1 for r in recipients if r["enabled"]),
        "total": len(recipients),
        "slots": sum(1 for s in model["slots"] if s["enabled"]),
        "upcoming": schedule_preview.upcoming(model["slots"], datetime.now()),
    }


@app.get("/api/overview")
def get_overview():
    targets = [(p, h) for p in paths.PLATFORMS for h in paths.HOSTS]
    with ThreadPoolExecutor(len(targets)) as pool:
        return list(pool.map(lambda t: _summary(*t), targets))


@app.get("/api/activity")
def get_activity(platform: str, host: str):
    _check(platform, host)
    return activity.counts(_host(host), platform)


@app.get("/api/backups/diff")
def get_backup_diff(platform: str, host: str, name: str):
    _check(platform, host)
    h = _host(host)
    try:
        return {"backup": apply_mod.backup_model(h, platform, name),
                "current": apply_mod.current_model(h, platform)}
    except ValueError:
        raise HTTPException(400, "not a backup name")
    except OSError:
        raise HTTPException(404, "backup not found")


@app.get("/api/store/{key}")
def get_store(key: str):
    try:
        return {"value": store.get(key)}
    except KeyError:
        raise HTTPException(400, "bad key")


@app.put("/api/store/{key}")
def put_store(key: str, payload: dict = Body(...)):
    try:
        store.put(key, payload.get("value"))
    except KeyError:
        raise HTTPException(400, "bad key")
    return {"ok": True}


@app.post("/api/service/{action}")
def post_service(action: str, payload: dict = Body(...)):
    platform, host = payload.get("platform"), payload.get("host")
    _check(platform, host)
    try:
        return services.act(_host(host), platform, action)
    except KeyError:
        raise HTTPException(400, "unknown action")


@app.get("/api/logs")
def get_logs(platform: str, host: str, lines: int = 50):
    _check(platform, host)
    return {"log": services.logs(_host(host), platform, lines=max(1, min(lines, 2000)))}


@app.get("/api/images")
def get_images(platform: str, host: str):
    _check(platform, host)
    return _host(host).listdir(paths.img_dir(platform, host))


IMAGE_MAX = 100 * 2**20


@app.post("/api/images")
async def post_image(
    platform: str = Form(...), host: str = Form(...), file: UploadFile = File(...)
):
    _check(platform, host)
    name = os.path.basename(file.filename or "")
    if name in ("", ".", ".."):
        raise HTTPException(400, "invalid filename")
    data = await file.read(IMAGE_MAX + 1)
    if len(data) > IMAGE_MAX:   # Signal's own limit; Telegram's is higher, but a phone upload this big fails anyway
        raise HTTPException(413, f"photos and videos up to {IMAGE_MAX // 2**20} MB")
    try:
        _host(host).write(f"{paths.img_dir(platform, host)}/{name}", data)
    except OSError:
        raise HTTPException(500, "upload failed")
    return {"image_path": f"{paths.IMG_SUBDIR}/{name}"}


@app.get("/api/backups")
def get_backups(platform: str, host: str):
    _check(platform, host)
    return apply_mod.backups(_host(host), platform)


@app.post("/api/restore")
def post_restore(payload: dict = Body(...)):
    platform, host = payload.get("platform"), payload.get("host")
    _check(platform, host)
    try:
        apply_mod.restore(_host(host), platform, payload.get("name", ""))
    except ValueError:
        raise HTTPException(400, "not a backup name")
    return {"ok": True}


@app.post("/api/request")
def post_request(payload: dict = Body(...)):
    """Send now / test send / Telegram reply, picked up by the running
    automation within ~15 s."""
    platform, host = payload.get("platform"), payload.get("host")
    _check(platform, host)
    h = _host(host)
    try:
        name = runner.request(h, platform, payload, apply_mod.runner_info(h, platform)["features"])
    except runner.NotSupported as exc:
        raise HTTPException(409, str(exc))
    except ValueError as exc:
        # field name only — a reply body must not come back in an error
        raise HTTPException(400, f"missing or invalid: {exc}")
    except OSError:
        raise HTTPException(500, "could not write the request")
    return {"ok": True, "queued": name}


@app.post("/api/chat-file")
async def post_chat_file(platform: str = Form(...), host: str = Form(...), file: UploadFile = File(...),
                         voice: int = Form(0)):
    """Stage a photo or file for the next chat reply (see runner.chat_file).
    voice=1: a recording from the composer, converted for the app first."""
    _check(platform, host)
    h = _host(host)
    data = await file.read(runner.FILE_MAX + 1)
    if len(data) > runner.FILE_MAX:
        raise HTTPException(413, f"files up to {runner.FILE_MAX // 2**20} MB")
    name = file.filename or ""
    if voice:
        name, data = await asyncio.to_thread(runner.voice_note, platform, name, data)
    try:
        ref = runner.chat_file(h, platform, name, data, apply_mod.runner_info(h, platform)["features"])
    except runner.NotSupported as exc:
        raise HTTPException(409, str(exc))
    except ValueError:
        raise HTTPException(400, "that file can't be sent")
    except OSError:
        raise HTTPException(500, "upload failed")
    return {"file": ref}


THUMB_PX = 640   # a thread shows photos at most ~18rem wide; 640 px covers a 2x screen


def _thumb(path: str) -> bytes | None:
    """A JPEG at most THUMB_PX on its long side, or None if Pillow can't read
    it (HEIC, a broken file): the caller sends the original then. A phone that
    decodes dozens of full-size photos in a busy group runs out of memory and
    reloads the page; previews keep each one well under a megabyte decoded."""
    from PIL import Image, ImageOps   # local: only thumbnails need it

    try:
        with Image.open(path) as im:
            im.draft("RGB", (THUMB_PX, THUMB_PX))   # JPEG: decode at reduced size, much faster
            im = ImageOps.exif_transpose(im)
            im.thumbnail((THUMB_PX, THUMB_PX))
            out = io.BytesIO()
            im.convert("RGB").save(out, "JPEG", quality=80, optimize=True)
            return out.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


@app.get("/api/media")
def get_media(platform: str, host: str, file: str, thumb: int = 0):
    """A photo, video or file from a chat (kept 24 h by the automation).
    thumb=1: a small JPEG preview of a photo, for the thread."""
    _check(platform, host)
    h = _host(host)
    try:
        path = runner.media_path(h, platform, file)
    except ValueError:
        raise HTTPException(400, "not a file reference")
    name = file.split("/", 1)[1]
    ext = os.path.splitext(name)[1].lower()
    if thumb and ext != ".gif" and runner.INLINE.get(ext, "").startswith("image/") \
            and isinstance(h, hosts.LocalHost) and os.path.isfile(path):
        data = _thumb(path)
        if data is not None:
            return Response(data, media_type="image/jpeg", headers={
                "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'", "Content-Encoding": "identity"})
    return _serve(h, path, name, "gone (files are kept 24 h)")


@app.get("/api/image")
def get_image(platform: str, host: str, name: str):
    """A photo or video from the IMG's library, for the Message and Schedule
    previews. Only photos and videos: anything else in there isn't shown."""
    _check(platform, host)
    if os.path.basename(name) != name or name in ("", ".", "..") \
            or os.path.splitext(name)[1].lower() not in runner.INLINE:
        raise HTTPException(400, "not a photo or video")
    return _serve(_host(host), f"{paths.img_dir(platform, host)}/{name}", name, "not in the library")


def _serve(h, path: str, name: str, missing: str):
    kind = runner.INLINE.get(os.path.splitext(name)[1].lower())
    headers = {"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
               "Content-Security-Policy": "sandbox; default-src 'none'",
               # keeps GZipMiddleware off it: a gzipped video breaks Range, and photos don't shrink
               "Content-Encoding": "identity"}
    if isinstance(h, hosts.LocalHost):
        if not os.path.isfile(path):
            raise HTTPException(404, missing)
        # FileResponse answers Range requests, which Safari needs to play video.
        return FileResponse(path, media_type=kind or "application/octet-stream", filename=name,
                            content_disposition_type="inline" if kind else "attachment", headers=headers)
    # ponytail: over ssh the whole file comes back in one go (no Range), so
    # iOS may not play a video from the other machine; images are fine.
    try:
        data = h.read(path)
    except OSError:
        raise HTTPException(404, missing)
    headers["Content-Disposition"] = f"{'inline' if kind else 'attachment'}; filename*=UTF-8''{quote(name)}"
    return Response(data, media_type=kind or "application/octet-stream", headers=headers)


@app.get("/api/history")
def get_history(platform: str, host: str, lines: int = 400):
    _check(platform, host)
    return runner.history(_host(host), platform, lines=max(1, min(lines, 5000)))


@app.get("/api/health")
def get_health(host: str):
    """Both apps' counts for the Service tab (ntfy's daily limit is shared)."""
    if host not in paths.HOSTS:
        raise HTTPException(400, "unknown host")
    h = _host(host)
    return {p: runner.health(h, p) for p in paths.PLATFORMS}


@app.get("/api/chats")
def get_chats(platform: str, host: str):
    _check(platform, host)
    return runner.chats(_host(host), platform)


@app.get("/api/replies/senders")
def get_reply_senders(platform: str, host: str):
    _check(platform, host)
    return runner.senders(_host(host), platform)


@app.get("/api/conversations")
def get_conversations(platform: str, host: str, tag: str = "", chat: str = "", limit: int = 0):
    """The last 24 h of direct and group messages. Replies, secret chats and
    timers go through /api/request (kinds reply / secret / expire / react /
    edit / delete / join); "keep_hours" is how long the automation keeps them; "actions" says whether the automation takes react,
    edit and delete, "groups" whether it keeps group messages (read-only here),
    "join" whether it can join a group from an invite link, "receipts" whether
    it records when your direct messages were delivered and read. Pass back
    the last answer's "tag" and an unchanged one comes back as {"same": true}.
    Without "chat", group messages other than each group's newest come without
    their text (the list doesn't show it); "chat" returns that one chat in full,
    or its newest "limit" messages."""
    _check(platform, host)
    if len(chat) > 200:
        raise HTTPException(400, "chat id too long")
    h = _host(host)
    features = apply_mod.runner_info(h, platform)["features"]
    if "conversations" not in features:
        return {"available": False, "actions": False, "groups": False, "receipts": False, "messages": []}
    try:
        keep = adapters.keep_hours(apply_mod._load_raw(h, platform)) if "keep_hours" in features \
            else adapters.DEFAULT_KEEP_HOURS
    except (OSError, ValueError):
        keep = adapters.DEFAULT_KEEP_HOURS
    now = runner.messages_tag(h, platform, features, keep)
    if now and tag == now:
        return {"same": True}
    return {"available": True, "actions": "chat_actions" in features, "groups": "group_chats" in features,
            "join": "group_join" in features, "receipts": "read_receipts" in features, "keep_hours": keep,
            "albums": "chat_albums" in features,
            # Signal wants a captcha before this account can message someone new
            "captcha": "captcha" in features
                       and h.exists(f"{paths.repo_path(platform, h.name)}/logs/signal_challenge.json"),
            # unopened direct messages outlive keep_hours; Telegram can be asked for what it has unread
            "unread_keep": "unread_keep" in features, "unread_check": "unread_check" in features,
            "messages": runner.conversations(h, platform, keep * 3600, chat, limit), "tag": now}


@app.post("/api/search")
def post_search(payload: dict = Body(...)):
    """Group messages kept on that machine that contain every word of "q"
    (any case), newest first, at most 50. POST so the words stay out of URLs."""
    platform, host, q = payload.get("platform"), payload.get("host"), payload.get("q")
    _check(platform, host)
    if not isinstance(q, str) or len(q) > 200:
        raise HTTPException(400, "up to 200 characters")
    h = _host(host)
    features = apply_mod.runner_info(h, platform)["features"]
    if "group_chats" not in features:
        return {"available": False, "hits": []}
    try:
        keep = adapters.keep_hours(apply_mod._load_raw(h, platform)) if "keep_hours" in features \
            else adapters.DEFAULT_KEEP_HOURS
    except (OSError, ValueError):
        keep = adapters.DEFAULT_KEEP_HOURS
    return {"available": True, "hits": runner.search(h, platform, q, keep * 3600)}


EVENTS_TICK = 1.0          # seconds between looks at messages.db
EVENTS_HEARTBEAT = 25      # a ping keeps proxies from closing a quiet stream, and tells the page it's live


def _stamp(platform: str, host_name: str) -> tuple:
    """What changes when messages.db does (and its WAL, if one appears)."""
    base = f"{paths.repo_path(platform, host_name)}/{runner.MESSAGES_DB}"
    out = []
    for path in (base, base + "-wal"):
        try:
            st = os.stat(path)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


@app.get("/api/events")
async def get_events(request: Request, host: str):
    """Server-sent events: "chats" with the platform whenever that app's
    messages.db changes, so Chats refreshes at once instead of on its 10 s
    poll. Local host only (the console runs beside its automations); the page
    falls back to polling without it. Ends when the session does."""
    if host not in paths.HOSTS:
        raise HTTPException(400, "unknown host")
    if not isinstance(_host(host), hosts.LocalHost):
        raise HTTPException(404, "events need the console on that machine")
    token = request.cookies.get(auth.COOKIE)

    async def stream():
        last = {p: _stamp(p, host) for p in paths.PLATFORMS}
        quiet = 0.0
        # hello and ping are events, not comments: the page counts itself live only
        # while they arrive, so a proxy that buffers the stream falls back to polling
        yield "retry: 5000\nevent: hello\ndata: 1\n\n"
        while auth.alive(token) and not await request.is_disconnected():
            await asyncio.sleep(EVENTS_TICK)
            quiet += EVENTS_TICK
            for p in paths.PLATFORMS:
                now = _stamp(p, host)
                if now != last[p]:
                    last[p], quiet = now, 0.0
                    yield f"event: chats\ndata: {p}\n\n"
            if quiet >= EVENTS_HEARTBEAT:
                quiet = 0.0
                yield "event: ping\ndata: 1\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no"})


@app.post("/api/link-info")
def post_link_info(payload: dict = Body(...)):
    """What group links lead to before joining: name, member count, whether
    you're in it (linkinfo.py). Ask again while an answer says pending."""
    host = payload.get("host")
    urls = payload.get("urls")
    if host not in paths.HOSTS or not isinstance(urls, list) or len(urls) > 50 \
            or not all(isinstance(u, str) and len(u) <= 2048 for u in urls):
        raise HTTPException(400, "host and up to 50 links")
    h = _host(host)
    features = {p: apply_mod.runner_info(h, p)["features"] for p in paths.PLATFORMS}
    try:
        return linkinfo.preview(h, urls, features)
    except OSError:
        raise HTTPException(500, "could not ask the automation")


@app.post("/api/find")
def post_find(payload: dict = Body(...)):
    """Someone to start a chat with, by username or number, looked up by that
    app's automation as its account. Ask again while the answer says pending."""
    platform, host = payload.get("platform"), payload.get("host")
    _check(platform, host)
    h = _host(host)
    try:
        return linkinfo.find(h, platform, str(payload.get("query") or ""), apply_mod.runner_info(h, platform)["features"])
    except runner.NotSupported as exc:
        raise HTTPException(409, str(exc))
    except ValueError:
        raise HTTPException(400, "not a username or number")
    except OSError:
        raise HTTPException(500, "could not ask the automation")


@app.get("/api/push")
def get_push():
    """This server's push key, and how many devices have alerts on."""
    return {"key": push.public_key(), "devices": len(push.devices())}


@app.post("/api/push/subscribe")
def post_push_subscribe(payload: dict = Body(...)):
    try:
        return {"devices": push.add(payload.get("subscription"))}
    except ValueError:
        raise HTTPException(400, "not a push subscription")


@app.post("/api/push/unsubscribe")
def post_push_unsubscribe(payload: dict = Body(...)):
    push.remove(str(payload.get("endpoint") or ""))
    return {"devices": len(push.devices())}


@app.post("/api/push/test")
def post_push_test():
    return {"delivered": push.send("Messaging console", "Test alert: alerts on this phone work.", "/")}


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/sw.js")
def service_worker():
    """At the root, so its scope is the whole console (alerts only; it caches nothing)."""
    return FileResponse(os.path.join(STATIC_DIR, "sw.js"), media_type="text/javascript")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

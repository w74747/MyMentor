"""The phone app (installable PWA) and its JSON API, served by the same Railway service."""
import asyncio
import logging
import secrets
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from . import brain, config, db, pdf, tts

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
KINDS = ("item", "digest", "edition")
RUN_HOOK = None            # set by main.py: starts an extra run (same as /run in Telegram)
_audio_jobs: dict = {}     # (kind, id) -> asyncio.Task
_audio_errors: dict = {}


def app_token():
    tok = db.get_setting("app_token")
    if not tok:
        tok = secrets.token_urlsafe(24)
        db.set_setting("app_token", tok)
    return tok


def app_link():
    return f"{config.APP_URL}/?t={app_token()}" if config.APP_URL else None


@web.middleware
async def auth(request, handler):
    if request.path.startswith("/api/"):
        tok = request.headers.get("X-Token") or request.query.get("t")
        if not tok or not secrets.compare_digest(tok, await asyncio.to_thread(app_token)):
            return web.json_response({"error": "unauthorized"}, status=401)
    return await handler(request)


def _iso(d):
    return d.isoformat() if d else None


def _progress(r):
    return {"position": r.get("position") or 0, "duration": r.get("duration") or 0,
            "done": bool(r.get("done")), "opened": bool(r.get("opened"))}


def _kind_id(request):
    kind, ref_id = request.match_info["kind"], int(request.match_info["id"])
    if kind not in KINDS:
        raise web.HTTPNotFound()
    return kind, ref_id


# ---------- inbox ----------
async def feed(request):
    qy = request.query
    tab = qy.get("tab", "editions")
    page = max(1, int(qy.get("page", "1") or 1))
    size = min(50, max(5, int(qy.get("size", "10") or 10)))
    f = {"topic": qy.get("topic") or None, "list_id": int(qy["list"]) if qy.get("list", "").isdigit() else None,
         "date_from": qy.get("from") or None, "date_to": qy.get("to") or None}
    if tab == "items":
        rows, total = await asyncio.to_thread(db.feed_items, page, size, **f)
        data = [{"id": r["id"], "title": r["title"], "source": r["author"], "url": r["url"], "image": r["image_url"],
                 "line": r["one_line"], "kind": r["kind"], "topic": r["topic"], "created_at": _iso(r["created_at"]),
                 "lists": r["lists"], "has_audio": r["has_audio"], **_progress(r)} for r in rows]
    else:
        rows, total = await asyncio.to_thread(db.feed_editions, page, size, **f)
        data = [{"id": r["id"], "edition_kind": r["kind"], "created_at": _iso(r["created_at"]),
                 "brief": r["brief"] or r["first_text"] or "", "topics": r["topics"], "count": r["count"],
                 "image": r["image"] or "", "lists": r["lists"], "has_audio": r["has_audio"], **_progress(r)} for r in rows]
    topics = await asyncio.to_thread(db.topics)
    lists = await asyncio.to_thread(db.lists_all)
    return web.json_response({"items": data, "total": total, "page": page, "pages": max(1, -(-total // size)),
                              "topics": topics, "lists": lists})


async def _reader_extras(kind, ref_id):
    audio = await asyncio.to_thread(db.get_audio_meta, kind, ref_id)
    prog = await asyncio.to_thread(db.get_progress, kind, ref_id) or {}
    return {"audio": {"duration": audio["duration"], "peaks": audio["peaks"]} if audio else None,
            "progress": {k: prog.get(k, 0) for k in ("position", "duration", "scroll", "done")},
            "in_lists": await asyncio.to_thread(db.lists_of, kind, ref_id)}


def _item_card(i):
    return {"id": i["id"], "title": i["title"], "image": i["image_url"], "kind": i["kind"], "source": i["author"]}


async def item(request):
    iid = int(request.match_info["id"])
    r = await asyncio.to_thread(db.get_item, iid)
    if not r or r["status"] != "done":
        raise web.HTTPNotFound()
    return web.json_response({
        "id": iid, "type": "item", "title": r["title"], "source": r["author"], "url": r["url"],
        "image": r["image_url"], "line": r["one_line"], "text": r["summary"], "kind": r["kind"],
        "topic": r["topic"], "created_at": _iso(r["created_at"]), "feedback": r["feedback"],
        "threads": [{"id": t["id"], "title": t["title"]} for t in await asyncio.to_thread(
            db.q, "SELECT t.id, t.title FROM thread_links l JOIN threads t ON t.id=l.thread_id WHERE l.item_id=%s", (iid,))],
        **(await _reader_extras("item", iid))})


# ---------- العقل ----------
def _plain(row):
    return {k: (_iso(v) if hasattr(v, "isoformat") else v) for k, v in row.items() if k != "embedding"}


async def brain_list(request):
    q = request.query
    d = await asyncio.to_thread(brain.threads, q.get("topic") or None, (q.get("q") or "").strip() or None,
                                max(1, int(q.get("page", 1) or 1)), 15)
    return web.json_response({**d, "threads": [_plain(t) for t in d["threads"]],
                              "topics": await asyncio.to_thread(db.topics)})


async def brain_thread(request):
    d = await asyncio.to_thread(brain.thread, int(request.match_info["id"]))
    if not d:
        raise web.HTTPNotFound()
    return web.json_response({"thread": _plain(d["thread"]), "facts": [_plain(f) for f in d["facts"]],
                              "links": [_plain(l) for l in d["links"]]})


async def brain_export(request):
    data = await asyncio.to_thread(brain.export_zip)
    return web.Response(body=data, content_type="application/zip", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote('مدار-العقل.zip')}"})


async def digest(request):
    did = int(request.match_info["id"])
    d = await asyncio.to_thread(db.get_digest, did)
    if not d:
        raise web.HTTPNotFound()
    items = [i for i in [await asyncio.to_thread(db.get_item, x) for x in d["item_ids"]] if i]
    return web.json_response({
        "id": did, "type": "digest", "title": f"ملخص {d['topic']}", "topic": d["topic"], "text": d["text"],
        "image": next((i["image_url"] for i in items if i["image_url"]), ""), "created_at": _iso(d["created_at"]),
        "edition_id": d.get("edition_id"), "items": [_item_card(i) for i in items],
        **(await _reader_extras("digest", did))})


async def edition(request):
    eid = int(request.match_info["id"])
    e = await asyncio.to_thread(db.get_edition, eid)
    if not e:
        raise web.HTTPNotFound()
    ids = [i for d in e["digests"] for i in d["item_ids"]]
    items = [i for i in [await asyncio.to_thread(db.get_item, x) for x in ids] if i]
    return web.json_response({
        "id": eid, "type": "edition", "edition_kind": e["kind"],
        "title": "ملخص اليوم" if e["kind"] == "daily" else "ملخص إضافي",
        "text": e["brief"], "created_at": _iso(e["created_at"]),
        "image": next((i["image_url"] for i in items if i["image_url"]), ""),
        "topics": [{"id": d["id"], "topic": d["topic"], "preview": d["text"][:220], "count": len(d["item_ids"])}
                   for d in e["digests"]],
        "items": [_item_card(i) for i in items], **(await _reader_extras("edition", eid))})


# ---------- audio ----------
def _speech_text(kind, ref_id):
    if kind == "item":
        r = db.get_item(ref_id)
        return f"{r['title']}.\n\n{r['summary']}" if r else None
    if kind == "digest":
        d = db.get_digest(ref_id)
        return f"ملخص {d['topic']}.\n\n{d['text']}" if d else None
    e = db.get_edition(ref_id)
    if not e:
        return None
    return (e["brief"] or "") + "\n\n" + "\n\n".join(f"موضوع {d['topic']}:\n{d['text']}" for d in e["digests"])


async def _make_audio(kind, ref_id):
    text = await asyncio.to_thread(_speech_text, kind, ref_id)
    if not text:
        raise RuntimeError("not found")
    mp3, duration, peaks = await asyncio.to_thread(tts.synthesize, text, kind)
    await asyncio.to_thread(db.save_audio, kind, ref_id, mp3, duration, peaks)


def _friendly(e):
    msg = str(e)
    if "401" in msg or "UNAUTHENTICATED" in msg or "API key" in msg:
        return "مفتاح Gemini غير صالح. أنشئ مفتاحاً جديداً من aistudio.google.com وضعه في Railway."
    return msg[:300]


async def audio_status(request, start=False):
    kind, ref_id = _kind_id(request)
    meta = await asyncio.to_thread(db.get_audio_meta, kind, ref_id)
    if meta:
        return web.json_response({"status": "ready", "duration": meta["duration"], "peaks": meta["peaks"]})
    key = (kind, ref_id)
    job = _audio_jobs.get(key)
    if job and job.done():
        _audio_jobs.pop(key, None)
        if job.exception():
            log.error("tts failed for %s: %s", key, job.exception())
            _audio_errors[key] = _friendly(job.exception())
        job = None
    if job is None and start:
        _audio_errors.pop(key, None)
        _audio_jobs[key] = asyncio.create_task(_make_audio(kind, ref_id))
        return web.json_response({"status": "pending"})
    if key in _audio_errors:
        return web.json_response({"status": "error", "error": _audio_errors[key]})
    return web.json_response({"status": "pending" if job else "none"})


async def audio_start(request):
    return await audio_status(request, start=True)


def _ranged(request, data, ctype, filename=None):
    size = len(data)
    headers = {"Accept-Ranges": "bytes", "Content-Type": ctype, "Cache-Control": "private, max-age=31536000"}
    if filename:
        headers["Content-Disposition"] = f"inline; filename*=UTF-8''{quote(filename)}"
    rng = request.headers.get("Range")
    if rng and rng.startswith("bytes="):
        a, _, b = rng[6:].partition("-")
        start = int(a) if a else 0
        end = min(int(b) if b else size - 1, size - 1)
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return web.Response(status=206, body=data[start:end + 1], headers=headers)
    return web.Response(body=data, headers=headers)


async def audio_mp3(request):
    kind, ref_id = _kind_id(request)
    data = await asyncio.to_thread(db.get_audio_bytes, kind, ref_id)
    if data is None:
        raise web.HTTPNotFound()
    return _ranged(request, data, "audio/mpeg", f"مدار-{kind}-{ref_id}.mp3")


async def audio_voice(request):
    kind, ref_id = _kind_id(request)
    data = await asyncio.to_thread(db.get_audio_bytes, kind, ref_id)
    if data is None:
        raise web.HTTPNotFound()
    ogg = await asyncio.to_thread(tts.mp3_to_voice, data)
    return _ranged(request, ogg, "audio/ogg", f"مدار-{kind}-{ref_id}.ogg")


# ---------- PDF ----------
async def pdf_file(request):
    kind, ref_id = _kind_id(request)
    try:
        res = await asyncio.to_thread(pdf.build, kind, ref_id)
    except Exception as e:
        log.exception("pdf failed")
        return web.json_response({"error": str(e)[:300]}, status=500)
    if not res:
        raise web.HTTPNotFound()
    data, name = res
    return _ranged(request, data, "application/pdf", name)


# ---------- lists (favourites) ----------
async def lists_get(request):
    return web.json_response(await asyncio.to_thread(db.lists_all))


async def lists_create(request):
    b = await request.json()
    name = (b.get("name") or "").strip()
    if not name:
        return web.json_response({"error": "اكتب اسماً للقائمة"}, status=400)
    return web.json_response(await asyncio.to_thread(db.list_create, name, b.get("color") or "#f5b301"))


async def lists_update(request):
    b = await request.json()
    await asyncio.to_thread(db.list_update, int(request.match_info["id"]), b.get("name"), b.get("color"))
    return web.json_response({"ok": True})


async def lists_delete(request):
    await asyncio.to_thread(db.list_delete, int(request.match_info["id"]))
    return web.json_response({"ok": True})


async def lists_toggle(request):
    b = await request.json()
    if b.get("kind") not in KINDS:
        raise web.HTTPBadRequest()
    await asyncio.to_thread(db.list_toggle, int(request.match_info["id"]), b["kind"], int(b["id"]), bool(b.get("on")))
    return web.json_response({"ok": True})


# ---------- misc ----------
async def progress(request):
    b = await request.json()
    if b.get("kind") not in KINDS:
        raise web.HTTPBadRequest()
    await asyncio.to_thread(db.save_progress, b["kind"], int(b["id"]), float(b.get("position", 0)),
                            float(b.get("duration", 0)), float(b.get("scroll", 0)), bool(b.get("done")))
    return web.json_response({"ok": True})


async def feedback(request):
    b = await request.json()
    v = int(b.get("value", 0))
    await asyncio.to_thread(db.set_feedback, int(b["id"]), v if v in (1, -1) else None)
    return web.json_response({"ok": True})


async def run_extra(request):
    if RUN_HOOK is None:
        return web.json_response({"error": "غير متاح"}, status=503)
    return web.json_response({"status": await RUN_HOOK()})


async def index(request):
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


async def sw(request):
    return web.FileResponse(STATIC / "sw.js", headers={"Cache-Control": "no-cache",
                                                       "Content-Type": "application/javascript"})


def build_web():
    app = web.Application(middlewares=[auth])
    for path in ("/", "/item/{id}", "/digest/{id}", "/edition/{id}", "/brain", "/brain/{id}"):
        app.router.add_get(path, index)
    app.router.add_get("/sw.js", sw)
    app.router.add_get("/api/feed", feed)
    app.router.add_get("/api/item/{id:\\d+}", item)
    app.router.add_get("/api/digest/{id:\\d+}", digest)
    app.router.add_get("/api/edition/{id:\\d+}", edition)
    app.router.add_post("/api/audio/{kind}/{id:\\d+}", audio_start)
    app.router.add_get("/api/audio/{kind}/{id:\\d+}/status", audio_status)
    app.router.add_get("/api/audio/{kind}/{id:\\d+}.mp3", audio_mp3)
    app.router.add_get("/api/audio/{kind}/{id:\\d+}.ogg", audio_voice)
    app.router.add_get("/api/pdf/{kind}/{id:\\d+}.pdf", pdf_file)
    app.router.add_get("/api/lists", lists_get)
    app.router.add_post("/api/lists", lists_create)
    app.router.add_post("/api/lists/{id:\\d+}", lists_update)
    app.router.add_delete("/api/lists/{id:\\d+}", lists_delete)
    app.router.add_post("/api/lists/{id:\\d+}/toggle", lists_toggle)
    app.router.add_post("/api/progress", progress)
    app.router.add_post("/api/feedback", feedback)
    app.router.add_post("/api/run", run_extra)
    app.router.add_get("/api/brain", brain_list)
    app.router.add_get("/api/brain/export.zip", brain_export)
    app.router.add_get("/api/brain/{id:\\d+}", brain_thread)
    app.router.add_get("/health", lambda r: web.Response(text="ok"))
    app.router.add_static("/static", STATIC)
    return app

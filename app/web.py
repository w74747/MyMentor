"""The phone app (installable PWA) and its small JSON API, served by the same Railway service."""
import asyncio
import logging
import secrets
from pathlib import Path

from aiohttp import web

from . import config, db, tts

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
_audio_locks: dict = {}


def app_token():
    tok = db.get_setting("app_token")
    if not tok:
        tok = secrets.token_urlsafe(24)
        db.set_setting("app_token", tok)
    return tok


def app_link():
    if not config.APP_URL:
        return None
    return f"{config.APP_URL}/?t={app_token()}"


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


async def feed(request):
    kind = request.query.get("kind", "items")
    before = int(request.query["before"]) if request.query.get("before", "").isdigit() else None
    topic = request.query.get("topic") or None
    if kind == "digests":
        rows = await asyncio.to_thread(db.feed_digests, before, topic)
        data = [{"id": r["id"], "topic": r["topic"], "created_at": _iso(r["created_at"]),
                 "preview": r["preview"], "count": len(r["item_ids"]), **_progress(r)} for r in rows]
    else:
        rows = await asyncio.to_thread(db.feed_items, before, topic)
        data = [{"id": r["id"], "title": r["title"], "source": r["author"], "url": r["url"],
                 "image": r["image_url"], "line": r["one_line"], "kind": r["kind"], "topic": r["topic"],
                 "created_at": _iso(r["created_at"]), "score": r["score"], "feedback": r["feedback"],
                 "has_audio": r["has_audio"], **_progress(r)} for r in rows]
    topics = await asyncio.to_thread(db.topics)
    return web.json_response({"items": data, "topics": topics})


async def item(request):
    iid = int(request.match_info["id"])
    r = await asyncio.to_thread(db.get_item, iid)
    if not r or r["status"] != "done":
        raise web.HTTPNotFound()
    audio = await asyncio.to_thread(db.get_audio_meta, "item", iid)
    prog = await asyncio.to_thread(db.get_progress, "item", iid) or {}
    return web.json_response({
        "id": iid, "type": "item", "title": r["title"], "source": r["author"], "url": r["url"],
        "image": r["image_url"], "line": r["one_line"], "text": r["summary"], "kind": r["kind"],
        "topic": r["topic"], "created_at": _iso(r["created_at"]), "feedback": r["feedback"],
        "audio": {"duration": audio["duration"], "peaks": audio["peaks"]} if audio else None,
        "progress": {k: prog.get(k, 0) for k in ("position", "duration", "scroll", "done")}})


async def digest(request):
    did = int(request.match_info["id"])
    d = await asyncio.to_thread(db.get_digest, did)
    if not d:
        raise web.HTTPNotFound()
    items = [await asyncio.to_thread(db.get_item, i) for i in d["item_ids"]]
    audio = await asyncio.to_thread(db.get_audio_meta, "digest", did)
    prog = await asyncio.to_thread(db.get_progress, "digest", did) or {}
    first_img = next((i["image_url"] for i in items if i and i["image_url"]), "")
    return web.json_response({
        "id": did, "type": "digest", "title": f"ملخص {d['topic']}", "topic": d["topic"], "text": d["text"],
        "image": first_img, "created_at": _iso(d["created_at"]),
        "items": [{"id": i["id"], "title": i["title"], "image": i["image_url"], "kind": i["kind"]} for i in items if i],
        "audio": {"duration": audio["duration"], "peaks": audio["peaks"]} if audio else None,
        "progress": {k: prog.get(k, 0) for k in ("position", "duration", "scroll", "done")}})


def _speech_text(kind, ref_id):
    if kind == "item":
        r = db.get_item(ref_id)
        return f"{r['title']}.\n\n{r['summary']}" if r else None
    d = db.get_digest(ref_id)
    return f"ملخص اليوم في {d['topic']}.\n\n{d['text']}" if d else None


async def make_audio(request):
    kind, ref_id = request.match_info["kind"], int(request.match_info["id"])
    if kind not in ("item", "digest"):
        raise web.HTTPNotFound()
    lock = _audio_locks.setdefault((kind, ref_id), asyncio.Lock())
    async with lock:
        meta = await asyncio.to_thread(db.get_audio_meta, kind, ref_id)
        if not meta:
            text = await asyncio.to_thread(_speech_text, kind, ref_id)
            if not text:
                raise web.HTTPNotFound()
            try:
                mp3, duration, peaks = await asyncio.to_thread(tts.synthesize, text)
            except Exception as e:
                log.exception("tts failed")
                msg = str(e)
                if "401" in msg or "UNAUTHENTICATED" in msg or "API key" in msg:
                    msg = "مفتاح Gemini غير صالح. أنشئ مفتاحاً جديداً من aistudio.google.com وضعه في Railway."
                return web.json_response({"error": msg[:300]}, status=502)
            await asyncio.to_thread(db.save_audio, kind, ref_id, mp3, duration, peaks)
            meta = {"duration": duration, "peaks": peaks}
    return web.json_response({"duration": meta["duration"], "peaks": meta["peaks"]})


async def audio_file(request):
    kind, ref_id = request.match_info["kind"], int(request.match_info["id"])
    data = await asyncio.to_thread(db.get_audio_bytes, kind, ref_id)
    if data is None:
        raise web.HTTPNotFound()
    size = len(data)
    headers = {"Accept-Ranges": "bytes", "Content-Type": "audio/mpeg", "Cache-Control": "private, max-age=31536000"}
    rng = request.headers.get("Range")
    if rng and rng.startswith("bytes="):
        start_s, _, end_s = rng[6:].partition("-")
        start = int(start_s) if start_s else 0
        end = min(int(end_s) if end_s else size - 1, size - 1)
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return web.Response(status=206, body=data[start:end + 1], headers=headers)
    return web.Response(body=data, headers=headers)


async def progress(request):
    b = await request.json()
    await asyncio.to_thread(db.save_progress, b["kind"], int(b["id"]), float(b.get("position", 0)),
                            float(b.get("duration", 0)), float(b.get("scroll", 0)), bool(b.get("done")))
    return web.json_response({"ok": True})


async def feedback(request):
    b = await request.json()
    v = int(b.get("value", 0))
    await asyncio.to_thread(db.set_feedback, int(b["id"]), v if v in (1, -1) else None)
    return web.json_response({"ok": True})


async def index(request):
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


async def sw(request):
    return web.FileResponse(STATIC / "sw.js", headers={"Cache-Control": "no-cache",
                                                       "Content-Type": "application/javascript"})


def build_web():
    app = web.Application(middlewares=[auth])
    app.router.add_get("/", index)
    app.router.add_get("/item/{id}", index)
    app.router.add_get("/digest/{id}", index)
    app.router.add_get("/sw.js", sw)
    app.router.add_get("/api/feed", feed)
    app.router.add_get("/api/item/{id:\\d+}", item)
    app.router.add_get("/api/digest/{id:\\d+}", digest)
    app.router.add_post("/api/audio/{kind}/{id:\\d+}", make_audio)
    app.router.add_get("/api/audio/{kind}/{id:\\d+}.mp3", audio_file)
    app.router.add_post("/api/progress", progress)
    app.router.add_post("/api/feedback", feedback)
    app.router.add_get("/health", lambda r: web.Response(text="ok"))
    app.router.add_static("/static", STATIC)
    return app

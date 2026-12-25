"""YouTube discovery (followed channels via free RSS + Data API search) and audio-only content
extraction (transcript → Gemini listening fallback)."""
import logging
import re
from datetime import datetime, timedelta, timezone

import feedparser
import httpx

from . import config, costs

log = logging.getLogger(__name__)
API = "https://www.googleapis.com/youtube/v3"


def _iso_duration_minutes(d):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return days * 1440 + h * 60 + mi + s / 60


def thumbnail(video_id):
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def _video(vid, title, channel, channel_id, published, description="", trusted=False):
    return {"id": vid, "title": title, "channel": channel, "channel_id": channel_id,
            "published_at": published, "description": description or "", "trusted": trusted,
            "url": f"https://www.youtube.com/watch?v={vid}", "image": thumbnail(vid)}


# ---------- channels ----------
def resolve_channel(text):
    """Accepts a channel URL, @handle or UC… id. Returns {id, title} or raises."""
    text = text.strip()
    m = re.search(r"(UC[\w-]{22})", text)
    params = {"key": config.YOUTUBE_API_KEY, "part": "snippet"}
    if m:
        params["id"] = m.group(1)
    else:
        h = re.search(r"@([\w.\-]+)", text)
        if not h:
            raise ValueError("أرسل رابط القناة أو اسمها بصيغة ‎@handle")
        params["forHandle"] = "@" + h.group(1)
    r = httpx.get(f"{API}/channels", params=params, timeout=30)
    r.raise_for_status()
    items = r.json().get("items", [])
    if not items:
        raise ValueError("لم أجد هذه القناة")
    return {"id": items[0]["id"], "title": items[0]["snippet"]["title"]}


def channel_title(channel_id):
    try:
        return resolve_channel(channel_id)["title"]
    except Exception:
        return channel_id


def from_channels(channels, lookback_days):
    """Latest uploads of followed channels through YouTube's public RSS feeds (free, no quota)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    found = {}
    for ch in channels:
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={ch['id']}"
        try:
            feed = feedparser.parse(httpx.get(url, timeout=30).content)
        except Exception as e:
            log.warning("channel feed %s failed: %s", ch, e)
            continue
        for e in feed.entries[:15]:
            vid = e.get("yt_videoid")
            t = e.get("published_parsed")
            pub = datetime(*t[:6], tzinfo=timezone.utc) if t else None
            if not vid or (pub and pub < cutoff):
                continue
            found[vid] = _video(vid, e.get("title", ""), ch.get("title", ""), ch["id"],
                                pub.isoformat() if pub else None, e.get("summary", "")[:400], trusted=True)
    return found


def search(queries, languages, lookback_days):
    """Search recent videos for every query in its own language. Returns {video_id: info}."""
    if not config.YOUTUBE_API_KEY:
        return {}
    after = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = {}
    with httpx.Client(timeout=30) as http:
        for q in queries:
            lang = "ar" if re.search(r"[؀-ۿ]", q) else "en"
            if lang not in languages:
                continue
            r = http.get(f"{API}/search", params={
                "key": config.YOUTUBE_API_KEY, "part": "snippet", "type": "video", "q": q,
                "maxResults": 15, "order": "relevance", "publishedAfter": after,
                "relevanceLanguage": lang, "safeSearch": "moderate"})
            if r.status_code != 200:
                log.warning("youtube search %s failed: %s %s", q, r.status_code, r.text[:200])
                continue
            for it in r.json().get("items", []):
                vid = it["id"].get("videoId")
                if vid and vid not in found:
                    sn = it["snippet"]
                    found[vid] = _video(vid, sn.get("title", ""), sn.get("channelTitle", ""),
                                        sn.get("channelId", ""), sn.get("publishedAt"), sn.get("description", ""))
    return found


def add_details(found):
    """Duration + views for every candidate (1 quota unit per 50 videos); drop shorts / overlong."""
    ids = list(found)
    if config.YOUTUBE_API_KEY:
        with httpx.Client(timeout=30) as http:
            for i in range(0, len(ids), 50):
                r = http.get(f"{API}/videos", params={
                    "key": config.YOUTUBE_API_KEY, "part": "contentDetails,statistics",
                    "id": ",".join(ids[i:i + 50])})
                if r.status_code != 200:
                    continue
                for it in r.json().get("items", []):
                    v = found.get(it["id"])
                    if v:
                        v["minutes"] = round(_iso_duration_minutes(it["contentDetails"].get("duration")), 1)
                        v["views"] = int(it.get("statistics", {}).get("viewCount", 0) or 0)
    return {k: v for k, v in found.items()
            if "minutes" not in v or config.MIN_VIDEO_MINUTES <= v["minutes"] <= config.MAX_VIDEO_MINUTES}


# ---------- full content (audio only) ----------
def _transcript_api(video_id):
    r = httpx.get("https://transcriptapi.com/api/v2/youtube/transcript",
                  params={"video_url": video_id, "language": "ar,en,asr"},
                  headers={"Authorization": f"Bearer {config.TRANSCRIPT_API_KEY}"}, timeout=90)
    if r.status_code == 402:
        costs.mark_out("transcriptapi")
    r.raise_for_status()
    costs.clear_out("transcriptapi")
    costs.record_units("transcriptapi", 1, costs.TRANSCRIPT_CREDIT_USD, "transcript")
    return " ".join(s.get("text", "") for s in r.json().get("transcript", [])).strip()


def _transcript_direct(video_id):
    from youtube_transcript_api import YouTubeTranscriptApi
    data = YouTubeTranscriptApi().fetch(video_id, languages=["ar", "en"])
    return " ".join(s.text for s in data).strip()


def _gemini_listen(url):
    from google import genai
    from google.genai import types
    g = genai.Client(api_key=config.GEMINI_API_KEY, http_options=types.HttpOptions(timeout=600000))
    prompt = (
        "Listen to the audio of this entire video from start to finish; ignore the visuals. "
        "Write exhaustive, faithful notes of everything that is said, in the original spoken language "
        "and in order: every idea, argument, framework, story, example, number, name, book and "
        "recommendation, and who said it if there are several speakers. Cover the whole video evenly, "
        "including the end. This is not a summary: keep all substance, drop only filler and ads.")
    resp = g.models.generate_content(
        model=config.GEMINI_MODEL,
        contents=types.Content(parts=[
            types.Part(file_data=types.FileData(file_uri=url),
                       video_metadata=types.VideoMetadata(fps=config.GEMINI_FPS)),
            types.Part(text=prompt)]),
        config=types.GenerateContentConfig(
            media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW, max_output_tokens=24000))
    costs.record_gemini(config.GEMINI_MODEL, resp.usage_metadata, note="listen video")
    return (resp.text or "").strip()


def get_content(video):
    """Return (text, method): hosted transcript → direct transcript → Gemini listening."""
    from . import db
    vid, errors = video["id"], []
    if config.TRANSCRIPT_API_KEY and not costs.is_out("transcriptapi"):
        try:
            t = _transcript_api(vid)
            if len(t) > 500:
                return t, "transcriptapi"
        except Exception as e:
            errors.append(f"transcriptapi: {e}")
    try:
        t = _transcript_direct(vid)
        if len(t) > 500:
            return t, "youtube-transcript"
    except Exception as e:
        errors.append(f"direct: {type(e).__name__}")
    if not config.GEMINI_API_KEY:
        pass
    elif video.get("minutes", 0) > config.GEMINI_MAX_MINUTES:
        errors.append(f"gemini skipped: longer than {config.GEMINI_MAX_MINUTES} min")
    elif db.gemini_uses_today() >= config.GEMINI_DAILY_LIMIT:
        errors.append("gemini skipped: daily limit reached")
    else:
        try:
            t = _gemini_listen(video["url"])
            if len(t) > 500:
                return t, "gemini"
        except Exception as e:
            errors.append(f"gemini: {e}")
    raise RuntimeError("; ".join(errors) or "no content")

"""YouTube discovery (Data API v3) and full-content extraction (transcript → Gemini fallback)."""
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx

from . import config

log = logging.getLogger(__name__)
API = "https://www.googleapis.com/youtube/v3"


def _iso_duration_minutes(d):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return days * 1440 + h * 60 + mi + s / 60


def search(queries, languages, lookback_days):
    """Search recent videos for every query/language. Returns {video_id: info}."""
    if not config.YOUTUBE_API_KEY:
        raise RuntimeError("YOUTUBE_API_KEY غير مضبوط")
    after = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    found = {}
    with httpx.Client(timeout=30) as http:
        for q in queries:
            # search each query only in its own language (saves API quota)
            lang = "ar" if re.search(r"[؀-ۿ]", q) else "en"
            if lang not in languages:
                continue
            for lang in [lang]:
                params = {
                    "key": config.YOUTUBE_API_KEY, "part": "snippet", "type": "video",
                    "q": q, "maxResults": 15, "order": "relevance",
                    "publishedAfter": after, "relevanceLanguage": lang,
                    "videoDuration": "any", "safeSearch": "moderate",
                }
                r = http.get(f"{API}/search", params=params)
                if r.status_code != 200:
                    log.warning("youtube search %s failed: %s %s", q, r.status_code, r.text[:200])
                    continue
                for it in r.json().get("items", []):
                    vid = it["id"].get("videoId")
                    if vid and vid not in found:
                        sn = it["snippet"]
                        found[vid] = {
                            "id": vid, "title": sn.get("title", ""), "channel": sn.get("channelTitle", ""),
                            "published_at": sn.get("publishedAt"), "description": sn.get("description", ""),
                            "url": f"https://www.youtube.com/watch?v={vid}",
                        }
        # details: duration + views, filter out shorts / overly long
        ids = list(found)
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
            if config.MIN_VIDEO_MINUTES <= v.get("minutes", 0) <= config.MAX_VIDEO_MINUTES}


# ---------- full content ----------
def _transcript_api(video_id):
    r = httpx.get(
        "https://transcriptapi.com/api/v2/youtube/transcript",
        params={"video_url": video_id, "language": "ar,en,asr"},
        headers={"Authorization": f"Bearer {config.TRANSCRIPT_API_KEY}"},
        timeout=60,
    )
    r.raise_for_status()
    segs = r.json().get("transcript", [])
    return " ".join(s.get("text", "") for s in segs).strip()


def _transcript_direct(video_id):
    from youtube_transcript_api import YouTubeTranscriptApi
    data = YouTubeTranscriptApi().fetch(video_id, languages=["ar", "en"])
    return " ".join(s.text for s in data).strip()


def _gemini_watch(url):
    from google import genai
    from google.genai import types
    g = genai.Client(api_key=config.GEMINI_API_KEY)
    prompt = (
        "Listen to the audio of this entire video from start to finish; ignore the visuals. "
        "Write exhaustive, faithful notes of everything that is said, in the original spoken language "
        "and in order: every idea, argument, framework, story, example, number, name, book and "
        "recommendation, and who said it if there are several speakers. Cover the whole video evenly, "
        "including the end. This is not a summary: keep all substance, drop only filler and ads."
    )
    resp = g.models.generate_content(
        model=config.GEMINI_MODEL,
        contents=types.Content(parts=[
            types.Part(file_data=types.FileData(file_uri=url),
                       video_metadata=types.VideoMetadata(fps=config.GEMINI_FPS)),
            types.Part(text=prompt),
        ]),
        config=types.GenerateContentConfig(
            media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
            max_output_tokens=24000,
        ),
    )
    return (resp.text or "").strip()


def get_content(video):
    """Return (text, method). Tries hosted transcript, direct transcript, then Gemini watching."""
    vid, errors = video["id"], []
    if config.TRANSCRIPT_API_KEY:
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
    from . import db
    if not config.GEMINI_API_KEY:
        pass
    elif video.get("minutes", 0) > config.GEMINI_MAX_MINUTES:
        errors.append(f"gemini skipped: longer than {config.GEMINI_MAX_MINUTES} min")
    elif db.gemini_uses_today() >= config.GEMINI_DAILY_LIMIT:
        errors.append("gemini skipped: daily limit reached")
    else:
        try:
            t = _gemini_watch(video["url"])
            if len(t) > 500:
                return t, "gemini"
        except Exception as e:
            errors.append(f"gemini: {e}")
    raise RuntimeError("; ".join(errors) or "no content")

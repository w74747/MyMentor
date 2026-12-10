"""Article discovery (RSS feeds + Claude web search) and full-text extraction."""
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse, urlunparse

import feedparser
import httpx
import trafilatura

from . import config, llm

log = logging.getLogger(__name__)
UA = "Mozilla/5.0 (compatible; MyMentorBot/1.0; +https://t.me)"

# Domains that are not articles (video, social, shopping...)
BLOCKED = ["youtube.com", "facebook.com", "instagram.com", "tiktok.com", "x.com",
           "twitter.com", "amazon.com", "pinterest.com"]


def normalize_url(url):
    p = urlparse(url)
    return urlunparse((p.scheme, p.netloc.lower().removeprefix("www."), p.path.rstrip("/"), "", "", ""))


def source_id(url):
    return hashlib.sha1(normalize_url(url).encode()).hexdigest()


def from_feeds(feeds, lookback_days):
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    out = []
    for f in feeds:
        try:
            r = httpx.get(f, headers={"User-Agent": UA}, timeout=30, follow_redirects=True)
            parsed = feedparser.parse(r.content)
        except Exception as e:
            log.warning("feed %s failed: %s", f, e)
            continue
        for e in parsed.entries[:30]:
            t = e.get("published_parsed") or e.get("updated_parsed")
            pub = datetime(*t[:6], tzinfo=timezone.utc) if t else None
            if pub and pub < cutoff:
                continue
            if e.get("link"):
                out.append({"url": e.link, "title": e.get("title", ""),
                            "published_at": pub.isoformat() if pub else None,
                            "source": urlparse(e.link).netloc,
                            "snippet": re.sub(r"<[^>]+>", " ", e.get("summary", ""))[:300]})
    return out


def from_web_search(agent):
    queries = agent["queries"][:4]
    langs = "العربية والإنجليزية" if "ar" in agent["languages"] and "en" in agent["languages"] else agent["languages"]
    prompt = (
        f"Find recently published, substantive articles (analysis, research, long-form insights — "
        f"not news briefs, not ads, not listicles) about: {agent['name']} — {agent['description']}.\n"
        f"Use these search angles: {', '.join(queries)}.\n"
        f"Search in these languages: {langs}. Prefer articles from the last {config.LOOKBACK_DAYS} days "
        f"from reputable sources (business schools, research firms, respected publications)."
    )
    results = llm.web_search_urls(prompt, max_uses=config.WEB_SEARCHES_PER_RUN, blocked_domains=BLOCKED)
    return [{"url": r["url"], "title": r["title"], "published_at": r["page_age"],
             "source": urlparse(r["url"]).netloc, "snippet": ""} for r in results]


def fetch_text(url):
    r = httpx.get(url, headers={"User-Agent": UA}, timeout=40, follow_redirects=True)
    r.raise_for_status()
    text = trafilatura.extract(r.text, include_comments=False, include_tables=True, favor_recall=True)
    meta = trafilatura.extract_metadata(r.text)
    return (text or "").strip(), (meta.author if meta and meta.author else ""), \
        (meta.title if meta and meta.title else "")

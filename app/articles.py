"""Article discovery (RSS feeds + Exa or Claude web search) and full-text extraction
(trafilatura, with Jina Reader as fallback for pages that resist extraction)."""
import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse, urlunparse

import feedparser
import httpx
import trafilatura

from . import config, costs, llm

log = logging.getLogger(__name__)
UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Mobile Safari/537.36"

BLOCKED = ["youtube.com", "facebook.com", "instagram.com", "tiktok.com", "x.com",
           "twitter.com", "amazon.com", "pinterest.com", "linkedin.com"]


# Hard paywalls: their pages can't be read in full, so they are never candidates
PAYWALLED = ["hbrarabic.com", "economist.com", "ft.com", "wsj.com", "bloomberg.com", "nytimes.com", "barrons.com",
             "theinformation.com", "washingtonpost.com", "businessinsider.com", "foreignaffairs.com"]


def paywalled(url):
    host = urlparse(url).netloc.lower().removeprefix("www.")
    return any(host == d or host.endswith("." + d) for d in PAYWALLED)


def normalize_url(url):
    p = urlparse(url)
    return urlunparse((p.scheme, p.netloc.lower().removeprefix("www."), p.path.rstrip("/"), "", "", ""))


def source_id(url):
    return hashlib.sha1(normalize_url(url).encode()).hexdigest()


def _cand(url, title="", published=None, snippet="", text="", image="", author=""):
    return {"url": url, "title": title or "", "published_at": published, "source": urlparse(url).netloc.removeprefix("www."),
            "snippet": snippet or "", "text": text or "", "image": image or "", "author": author or ""}


def from_feeds(feeds, lookback_days):
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    out = []
    for f in feeds:
        try:
            parsed = feedparser.parse(httpx.get(f, headers={"User-Agent": UA}, timeout=30,
                                                follow_redirects=True).content)
        except Exception as e:
            log.warning("feed %s failed: %s", f, e)
            continue
        base = parsed.feed.get("link") or f   # some feeds (e.g. HBR) give relative links
        for e in parsed.entries[:30]:
            t = e.get("published_parsed") or e.get("updated_parsed")
            pub = datetime(*t[:6], tzinfo=timezone.utc) if t else None
            if (pub and pub < cutoff) or not e.get("link"):
                continue
            e["link"] = urljoin(base, e["link"])
            if not e["link"].startswith("http"):
                continue
            img = ""
            for m in e.get("media_content", []) + e.get("media_thumbnail", []):
                img = m.get("url", "") or img
            out.append(_cand(e["link"], e.get("title", ""), pub.isoformat() if pub else None,
                             re.sub(r"<[^>]+>", " ", e.get("summary", ""))[:300], image=img))
    return out


def _rotating(queries, n):
    """Pick n queries, rotating daily so every angle gets searched over the week."""
    if not queries:
        return []
    start = datetime.now().timetuple().tm_yday % len(queries)
    return [queries[(start + i) % len(queries)] for i in range(min(n, len(queries)))]


def from_exa(agent):
    news = agent.get("mode") == "news"
    days = agent.get("lookback") or config.LOOKBACK_DAYS
    after = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    out = []
    n = config.WEB_SEARCHES_PER_RUN + (2 if news else 0)   # news: cover economy, development and politics daily
    for q in _rotating(agent["queries"], n):
        body = {"query": q if news else f"{q} — in-depth analysis", "type": "auto", "numResults": 10,
                "startPublishedDate": after, "excludeDomains": BLOCKED + PAYWALLED,
                "contents": {"text": {"maxCharacters": 60000}}}
        if news:
            body["category"] = "news"
        try:
            r = httpx.post("https://api.exa.ai/search", timeout=60,
                           headers={"x-api-key": config.EXA_API_KEY, "Content-Type": "application/json"}, json=body)
            if r.status_code == 402:
                costs.mark_out("exa")
            r.raise_for_status()
            costs.clear_out("exa")
            costs.record_units("exa", 1, costs.EXA_SEARCH_USD, "search")
        except Exception as e:
            log.warning("exa search failed: %s", e)
            continue
        for it in r.json().get("results", []):
            out.append(_cand(it["url"], it.get("title"), it.get("publishedDate"),
                             (it.get("text") or "")[:300], it.get("text") or "", it.get("image") or "",
                             it.get("author") or ""))
    return out


def from_web_search(agent):
    langs = "العربية والإنجليزية" if "ar" in agent["languages"] and "en" in agent["languages"] else agent["languages"]
    what = ("the latest reliable news reports (economy, development projects, politics)" if agent.get("mode") == "news"
            else "recently published, substantive articles (analysis, research, long-form insights — "
                 "not news briefs, not ads, not listicles)")
    prompt = (
        f"Find {what} about: {agent['topic']} — {agent['description']}.\n"
        f"Use these search angles: {', '.join(_rotating(agent['queries'], 3))}.\n"
        f"Search in these languages: {langs}. Prefer articles from the last {config.LOOKBACK_DAYS} days "
        f"from reputable sources (business schools, research firms, respected publications).")
    results = llm.web_search_urls(prompt, max_uses=config.WEB_SEARCHES_PER_RUN, blocked_domains=BLOCKED + PAYWALLED)
    return [_cand(r["url"], r["title"]) for r in results]


def discover(agent):
    found = from_feeds(agent["feeds"], agent.get("lookback") or config.LOOKBACK_DAYS)
    found += from_exa(agent) if config.EXA_API_KEY else from_web_search(agent)
    return found


def _jina(url):
    headers = {"Accept": "text/plain"}
    if config.JINA_API_KEY:
        headers["Authorization"] = f"Bearer {config.JINA_API_KEY}"
    r = httpx.get(f"https://r.jina.ai/{url}", headers=headers, timeout=60)
    r.raise_for_status()
    text = r.text
    if "Markdown Content:" in text:
        text = text.split("Markdown Content:", 1)[1]
    if config.JINA_API_KEY:
        tokens = len(text) // 3
        costs._safe_add("jina", "reader", 0, tokens, 1, tokens * costs.JINA_USD_PER_M / 1e6, False, "reader")
    # drop markdown images/links noise
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return text.strip()


def fetch(cand):
    """Return (text, author, title, image, method)."""
    if len(cand.get("text", "")) >= config.MIN_ARTICLE_CHARS:   # Exa already gave us the full text
        return cand["text"], cand.get("author", ""), cand["title"], cand.get("image", ""), "exa"
    text, author, title, image = "", "", "", ""
    try:
        r = httpx.get(cand["url"], headers={"User-Agent": UA}, timeout=40, follow_redirects=True)
        r.raise_for_status()
        text = (trafilatura.extract(r.text, include_comments=False, include_tables=True, favor_recall=True) or "").strip()
        meta = trafilatura.extract_metadata(r.text)
        if meta:
            author, title, image = meta.author or "", meta.title or "", meta.image or ""
    except Exception as e:
        log.info("direct fetch failed %s: %s", cand["url"], e)
    if len(text) >= config.MIN_ARTICLE_CHARS:
        return text, author, title, image, "article"
    try:
        text = _jina(cand["url"])
        return text, author, title, image, "jina"
    except Exception as e:
        raise RuntimeError(f"extraction failed ({len(text)} chars; jina: {e})")

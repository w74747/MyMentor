"""Claude helpers: plain completions, JSON completions and web search."""
import json
import logging
import re
import time

import anthropic

from . import config

log = logging.getLogger(__name__)
_client = None


def client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY, max_retries=4)
    return _client


def _text(resp):
    return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()


def ask(prompt, system="", model=None, max_tokens=4000):
    model = model or config.CLAUDE_MAIN_MODEL
    for attempt in range(3):
        try:
            resp = client().messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system or anthropic.NOT_GIVEN,
                messages=[{"role": "user", "content": prompt}],
            )
            return _text(resp)
        except anthropic.APIStatusError as e:
            if e.status_code in (429, 500, 502, 503, 529) and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            raise


def parse_json(text):
    """Pull the first JSON object/array out of a model reply."""
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    start = min([i for i in (text.find("{"), text.find("[")) if i != -1], default=-1)
    if start == -1:
        raise ValueError("no JSON found")
    end = max(text.rfind("}"), text.rfind("]"))
    return json.loads(text[start:end + 1])


def ask_json(prompt, system="", model=None, max_tokens=4000):
    out = ask(prompt + "\n\nأجب بـ JSON صالح فقط، دون أي نص آخر.", system, model, max_tokens)
    try:
        return parse_json(out)
    except Exception:
        out = ask(prompt + "\n\nIMPORTANT: reply with valid JSON only.", system, model, max_tokens)
        return parse_json(out)


def web_search_urls(prompt, max_uses=3, blocked_domains=None):
    """Let Claude search the web and return the result URLs it found: [{url, title, page_age}]."""
    tool = {"type": "web_search_20250305", "name": "web_search", "max_uses": max_uses}
    if blocked_domains:
        tool["blocked_domains"] = blocked_domains
    try:
        resp = client().messages.create(
            model=config.CLAUDE_FAST_MODEL,
            max_tokens=2000,
            tools=[tool],
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as e:  # web search is a bonus source; never fail the run on it
        log.warning("web search failed: %s", e)
        return []
    found, seen = [], set()
    for block in resp.content:
        if getattr(block, "type", "") != "web_search_tool_result":
            continue
        content = block.content
        if not isinstance(content, list):
            continue
        for r in content:
            url = getattr(r, "url", None)
            if url and url not in seen:
                seen.add(url)
                found.append({"url": url, "title": getattr(r, "title", "") or "",
                              "page_age": getattr(r, "page_age", "") or ""})
    return found

"""Claude helpers: completions (with cost tracking), JSON parsing, web search and Batch API runs."""
import json
import logging
import re
import time

import anthropic

from . import config, costs

log = logging.getLogger(__name__)
_client = None


def client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY, max_retries=3, timeout=240)
    return _client


def _text(msg):
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()


def _params(prompt, system="", model=None, max_tokens=4000):
    p = {"model": model or config.CLAUDE_MAIN_MODEL, "max_tokens": max_tokens,
         "messages": [{"role": "user", "content": prompt}]}
    if system:
        p["system"] = system
    return p


def ask(prompt, system="", model=None, max_tokens=4000, note=""):
    params = _params(prompt, system, model, max_tokens)
    for attempt in range(3):
        try:
            resp = client().messages.create(**params)
            costs.record_claude(params["model"], resp.usage, note=note)
            return _text(resp)
        except anthropic.APIStatusError as e:
            if e.status_code in (429, 500, 502, 503, 529) and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            raise


def parse_json(text):
    """Pull the first JSON object/array out of a model reply."""
    m = re.search(r"```(?:json)?\s*(.*?)(?:```|$)", text, re.S)
    if m and ("{" in m.group(1) or "[" in m.group(1)):
        text = m.group(1)
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if not starts:
        raise ValueError("no JSON found")
    end = max(text.rfind("}"), text.rfind("]"))
    try:
        return json.loads(text[min(starts):end + 1])
    except ValueError:
        # Long Arabic replies sometimes carry an unescaped quote or get cut off at the end: repair what is there.
        from json_repair import repair_json
        out = repair_json(text[min(starts):], return_objects=True)
        if not out:
            raise ValueError("no JSON found")
        return out


JSON_SUFFIX = "\n\nأجب بـ JSON صالح فقط، دون أي نص آخر."


def ask_json(prompt, system="", model=None, max_tokens=4000, note=""):
    out = ask(prompt + JSON_SUFFIX, system, model, max_tokens, note)
    try:
        return parse_json(out)
    except Exception:
        log.warning("no JSON in reply (%s): %r", note, (out or "")[:300])
        out = ask(prompt + "\n\nIMPORTANT: reply with ONE valid JSON object only, starting with {.",
                  system, model, max(max_tokens, 2000), note)
        return parse_json(out)


def run_many(requests, use_batch=False, note=""):
    """Run many independent prompts. requests: [{id, prompt, model, max_tokens, system?, json?}].
    With use_batch, they go through the Message Batches API (50% cheaper, results within minutes
    to hours); anything the batch doesn't return is retried in real time. Returns {id: text}."""
    out = {}
    if not requests:
        return out
    if use_batch:
        try:
            out = _run_batch(requests, note)
        except Exception as e:
            log.warning("batch failed, falling back to realtime: %s", e)
    for r in requests:
        if r["id"] not in out:
            try:
                prompt = r["prompt"] + (JSON_SUFFIX if r.get("json") else "")
                out[r["id"]] = ask(prompt, r.get("system", ""), r.get("model"), r.get("max_tokens", 3000), note)
            except Exception as e:
                log.warning("request %s failed: %s", r["id"], e)
    return out


def _run_batch(requests, note):
    reqs = []
    for r in requests:
        prompt = r["prompt"] + (JSON_SUFFIX if r.get("json") else "")
        reqs.append({"custom_id": r["id"],
                     "params": _params(prompt, r.get("system", ""), r.get("model"), r.get("max_tokens", 3000))})
    models = {r["id"]: (r.get("model") or config.CLAUDE_MAIN_MODEL) for r in requests}
    batch = client().messages.batches.create(requests=reqs)
    log.info("batch %s submitted with %d requests", batch.id, len(reqs))
    deadline = time.time() + config.BATCH_TIMEOUT_MIN * 60
    while batch.processing_status != "ended":
        if time.time() > deadline:
            log.warning("batch %s timed out; cancelling", batch.id)
            try:
                client().messages.batches.cancel(batch.id)
            except Exception:
                pass
            break
        time.sleep(30)
        batch = client().messages.batches.retrieve(batch.id)
    out = {}
    if batch.processing_status != "ended":
        return out
    for res in client().messages.batches.results(batch.id):
        if res.result.type == "succeeded":
            msg = res.result.message
            out[res.custom_id] = _text(msg)
            costs.record_claude(models.get(res.custom_id, msg.model), msg.usage, batch=True, note=note)
    log.info("batch %s done: %d/%d succeeded", batch.id, len(out), len(reqs))
    return out


def web_search_urls(prompt, max_uses=2, blocked_domains=None):
    """Let Claude search the web and return the result URLs it found: [{url, title, page_age}]."""
    tool = {"type": "web_search_20250305", "name": "web_search", "max_uses": max_uses}
    if blocked_domains:
        tool["blocked_domains"] = blocked_domains
    try:
        resp = client().messages.create(
            model=config.CLAUDE_FAST_MODEL, max_tokens=2000, tools=[tool],
            messages=[{"role": "user", "content": prompt}])
        costs.record_claude(config.CLAUDE_FAST_MODEL, resp.usage, note="web search")
    except Exception as e:  # web search is a bonus source; never fail the run on it
        log.warning("web search failed: %s", e)
        return []
    found, seen = [], set()
    for block in resp.content:
        if getattr(block, "type", "") != "web_search_tool_result" or not isinstance(block.content, list):
            continue
        for r in block.content:
            url = getattr(r, "url", None)
            if url and url not in seen:
                seen.add(url)
                found.append({"url": url, "title": getattr(r, "title", "") or "",
                              "page_age": getattr(r, "page_age", "") or ""})
    return found


def ask_with_search(prompt, max_uses=3, model=None, max_tokens=3000, note=""):
    """One answer written after Claude searched the web itself (used to check claims against official sources)."""
    model = model or config.CLAUDE_FAST_MODEL
    tool = {"type": "web_search_20250305", "name": "web_search", "max_uses": max_uses}
    resp = client().messages.create(model=model, max_tokens=max_tokens, tools=[tool],
                                    messages=[{"role": "user", "content": prompt}])
    costs.record_claude(model, resp.usage, note=note)
    return _text(resp)

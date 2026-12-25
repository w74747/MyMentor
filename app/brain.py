"""العقل: a lasting memory of what Madar has covered.

Every source that is learned is filed under a story thread (a topic that keeps developing: a policy, a project,
a company, an idea). Each thread keeps dated key points with their sources, checks of the most important claims
against official or trusted sources, and the analysis of what changed each time new information arrived.
When news on a thread arrives later, the digest and the audio discussion get its history and link the two."""
import io
import json
import logging
import re
import zipfile
from datetime import datetime, timezone

import numpy as np

from . import config, costs, db, knowledge, llm

log = logging.getLogger(__name__)

VERDICTS = {"confirmed": "✅ مؤكَّد", "differs": "⚠️ يختلف", "unverified": "❔ لم يُتحقق منه"}


# ---------- storage helpers ----------
def _threads_for(topic, limit=25):
    return db.q("SELECT id, topic, title, summary, updated_at FROM threads WHERE topic=%s "
                "ORDER BY updated_at DESC LIMIT %s", (topic, limit))


def _similar_threads(text, k=8):
    rows = db.q("SELECT id, topic, title, summary, updated_at, embedding FROM threads WHERE embedding IS NOT NULL")
    if not rows:
        return []
    try:
        v = knowledge.embed([text[:2500]], task="RETRIEVAL_QUERY")[0]
    except Exception as e:
        log.info("thread search without embeddings: %s", e)
        return []
    if v is None:
        return []
    mat = np.array([r["embedding"] for r in rows], dtype=np.float32)
    q = np.array(v, dtype=np.float32)
    sims = mat @ q / (np.linalg.norm(mat, axis=1) * np.linalg.norm(q) + 1e-9)
    return [rows[i] for i in np.argsort(-sims)[:k] if sims[i] >= 0.55]


def history(thread_id, before=None, limit=8):
    sql = ("SELECT f.*, i.title AS item_title, i.url AS item_url FROM facts f LEFT JOIN items i ON i.id=f.item_id "
           "WHERE f.thread_id=%s")
    args = [thread_id]
    if before:
        sql += " AND f.created_at < %s"
        args.append(before)
    sql += " ORDER BY f.created_at DESC, f.id DESC LIMIT %s"
    args.append(limit)
    return list(reversed(db.q(sql, args)))


def _fact_line(f):
    src = f.get("item_title") or ""
    v = VERDICTS.get(f.get("verdict") or "", "")
    ref = f" — {f['ref_title']}" if f.get("ref_title") else ""
    when = f.get("happened") or (f["created_at"].strftime("%Y-%m-%d") if f.get("created_at") else "")
    return f"• {when}: {f['fact']}" + (f" (المصدر: {src})" if src else "") + (f" [{v}{ref}]" if v else "")


def _save_thread_embedding(tid, title, summary):
    try:
        v = knowledge.embed([f"{title}\n{summary}"])[0]
        if v is not None:
            db.q("UPDATE threads SET embedding=%s WHERE id=%s", (v, tid))
    except Exception as e:
        log.info("thread embedding skipped: %s", e)


# ---------- filing new sources ----------
def _file_prompt(topic, entries, candidates):
    from .agent import goal
    goal = (f"هدف المتابعة: {goal()} فاحفظ في النقاط ما يهم هذا الهدف: الموارد والكميات، المشاريع والتمويل، "
            "القوانين والحوافز والضرائب، البنية التحتية والطاقة والنقل، التجارة والأسواق المجاورة، والمخاطر.")
    items = "\n\n".join(f"[{n}] {p['cand']['title']} — {p['cand']['source']}\n{notes[:3500]}"
                        for n, (p, notes, *_ ) in enumerate(entries, 1))
    cands = "\n".join(
        f"#{c['id']} «{c['title']}» ({c['topic']}، آخر تحديث {c['updated_at']:%Y-%m-%d}): {c['summary'][:300]}"
        for c in candidates) or "(لا توجد قصص سابقة بعد)"
    return (
        f"أنت أمين «العقل»: ذاكرة دائمة لمشروع يتابع موضوع «{topic}». نحفظ فيها القصص والملفات التي نتابعها "
        "(سياسة، مشروع، شركة، اتجاه اقتصادي، فكرة إدارية...) مع النقاط المهمة مؤرخة.\n\n"
        f"{goal}\nالقصص الموجودة في العقل:\n{cands}\n\nالمواد الجديدة اليوم:\n{items}\n\n"
        "لكل مادة جديدة أعد عنصراً في JSON بهذا الشكل:\n"
        '{"items": [{"n": 1, "thread": رقم القصة الموجودة إن كانت المادة تتناول القصة نفسها أو تطوراً لها، وإلا null، '
        '"new_title": "عنوان قصير ومحدد لقصة جديدة إن كانت thread = null (مثل: موازنة تشاد 2027، أو: القيادة بالتمكين)", '
        '"entities": ["أهم الجهات والأشخاص والأماكن"], '
        '"points": [{"fact": "نقطة جوهرية واحدة بصياغة دقيقة، مع الرقم أو التاريخ إن وُجد", "date": "تاريخ وقوعها YYYY-MM-DD إن عُرف وإلا \\"\\"", '
        '"check": true إن كانت ادعاءً واقعياً مهماً (رقم، قرار رسمي، إحصاء) يحسن التحقق منه من مصدر رسمي}], '
        '"change": "إن كانت القصة موجودة: ما الجديد أو المختلف مقارنة بما سبق في جملة أو جملتين، وإلا \\"\\"", '
        '"summary": "الحالة الحالية للقصة بعد هذه المادة في جملتين"}]}\n'
        "قواعد: لا تستخدم علامة التنصيص \" داخل النصوص (استعمل « » بدلاً منها)، وخمس جهات على الأكثر في entities. "
        "من 2 إلى 4 نقاط لكل مادة، حقائق وأرقام وقرارات وأفكار محورية فقط، دون نصائح أو دروس. "
        "اربط بقصة موجودة فقط إن كانت فعلاً القصة نفسها، لا لمجرد تشابه الموضوع العام. "
        "مادتان جديدتان عن القصة نفسها تأخذان new_title نفسه. "
        f"اكتب النصوص بـ{config.SUMMARY_LANGUAGE}.")


def file_entries(topic, entries, run_started):
    """File today's learned entries for one topic. Returns {item_id: context} for the digest."""
    probe = "\n".join(p["cand"]["title"] for p, *_ in entries)
    cands = {c["id"]: c for c in _threads_for(topic)}
    for c in _similar_threads(probe):
        cands.setdefault(c["id"], c)
    try:
        out = llm.ask_json(_file_prompt(topic, entries, list(cands.values())), model=config.CLAUDE_LEARN_MODEL,
                           max_tokens=9000, note="brain filing")
    except Exception as e:
        log.warning("brain filing failed for %s: %s", topic, e)
        return {}
    rows = out.get("items", []) if isinstance(out, dict) else []
    new_threads, ctx = {}, {}
    for r in rows:
        try:
            p = entries[int(r.get("n", 0)) - 1][0]
        except (ValueError, IndexError, TypeError):
            continue
        item_id = p.get("item_id")
        tid = r.get("thread")
        existed = isinstance(tid, int) and tid in cands
        if not existed:
            title = (r.get("new_title") or p["cand"]["title"]).strip()[:150]
            if title in new_threads:
                tid = new_threads[title]
            else:
                tid = db.q("INSERT INTO threads (topic, title, summary, entities) VALUES (%s,%s,%s,%s) RETURNING id",
                           (topic, title, r.get("summary", ""), json.dumps(r.get("entities") or [], ensure_ascii=False)),
                           one=True)["id"]
                new_threads[title] = tid
        prior = history(tid, before=run_started) if existed else []
        summary = (r.get("summary") or "").strip()
        db.q("UPDATE threads SET summary=COALESCE(NULLIF(%s,''), summary), updated_at=now(), "
             "entities=(SELECT to_jsonb(array(SELECT DISTINCT jsonb_array_elements_text(entities || %s::jsonb)))) "
             "WHERE id=%s", (summary, json.dumps(r.get("entities") or [], ensure_ascii=False), tid))
        db.q("INSERT INTO thread_links (thread_id, item_id, analysis) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
             (tid, item_id, (r.get("change") or "").strip()))
        fact_ids = []
        for pt in (r.get("points") or [])[:5]:
            if not (pt.get("fact") or "").strip():
                continue
            fid = db.q("INSERT INTO facts (thread_id, item_id, fact, happened, needs_check) VALUES (%s,%s,%s,%s,%s) "
                       "RETURNING id", (tid, item_id, pt["fact"].strip(), (pt.get("date") or "").strip()[:20],
                                        bool(pt.get("check"))), one=True)["id"]
            fact_ids.append(fid)
        t = db.q("SELECT title, summary, created_at FROM threads WHERE id=%s", (tid,), one=True)
        _save_thread_embedding(tid, t["title"], t["summary"])
        ctx[item_id] = {"thread_id": tid, "thread": t["title"], "since": t["created_at"], "existed": existed,
                        "history": prior, "change": (r.get("change") or "").strip(), "fact_ids": fact_ids}
    return ctx


# ---------- checking against official / trusted sources ----------
def _verify_prompt(topic, claims):
    lines = "\n".join(f"{i}. {c['fact']}" for i, c in enumerate(claims, 1))
    return (
        f"تحقق من الادعاءات التالية (ضمن متابعة: {topic}) بالبحث في المصادر الرسمية أو الموثوقة: الجهات الحكومية "
        "والبنوك المركزية والوزارات، المنظمات الدولية (صندوق النقد، البنك الدولي، الأمم المتحدة، منظمة التجارة)، "
        "الإفصاحات الرسمية للشركات، الدراسات المحكّمة، ووكالات الأنباء الكبرى (رويترز، أسوشيتد برس، فرانس برس). "
        "تجنب المدونات والمنتديات ومواقع الرأي.\n\n"
        f"{lines}\n\n"
        'بعد انتهاء البحث، اختم ردك بـ JSON فقط (لا تستخدم علامة التنصيص " داخل النصوص):  {"checks": [{"n": 1, "verdict": "confirmed" إن أكده مصدر رسمي أو موثوق، أو "differs" إن ذكر '
        'المصدر الرسمي رقماً أو معلومة مختلفة، أو "unverified" إن لم تجد مصدراً موثوقاً, "source": "اسم الجهة وعنوان الصفحة", '
        f'"url": "رابط الصفحة", "note": "جملة بـ{config.SUMMARY_LANGUAGE}: ما الذي يقوله المصدر الرسمي، خاصة عند الاختلاف"}}]}}')


def verify(topic, ctx):
    """Check the most important claims filed today for one topic. Uses at most VERIFY_CLAIMS_PER_TOPIC claims."""
    ids = [fid for c in ctx.values() for fid in c["fact_ids"]]
    if not ids or config.VERIFY_CLAIMS_PER_TOPIC <= 0 or costs.over_budget():
        return
    claims = db.q("SELECT id, fact FROM facts WHERE id = ANY(%s) AND needs_check ORDER BY id LIMIT %s",
                  (ids, config.VERIFY_CLAIMS_PER_TOPIC))
    if not claims:
        return
    try:
        text = llm.ask_with_search(_verify_prompt(topic, claims), max_uses=config.VERIFY_SEARCHES_PER_TOPIC,
                                   max_tokens=4000, note="brain verify")
        i = text.rfind('{"checks"')
        out = llm.parse_json(text[i:] if i >= 0 else text)
    except Exception as e:
        log.warning("verification failed for %s: %s", topic, e)
        return
    for c in out.get("checks", []) if isinstance(out, dict) else []:
        try:
            f = claims[int(c.get("n", 0)) - 1]
        except (ValueError, IndexError, TypeError):
            continue
        verdict = c.get("verdict") if c.get("verdict") in VERDICTS else "unverified"
        url = (c.get("url") or "").strip()
        if not url.startswith("http"):
            url, verdict = "", ("unverified" if verdict == "confirmed" else verdict)
        db.q("UPDATE facts SET verdict=%s, ref_title=%s, ref_url=%s, ref_note=%s WHERE id=%s",
             (verdict, (c.get("source") or "")[:300], url[:1000], (c.get("note") or "")[:600], f["id"]))


def update(topic, entries, run_started):
    """File, check and return the context block for the digest of one topic ('' when there is nothing)."""
    ctx = file_entries(topic, entries, run_started)
    if not ctx:
        return ""
    verify(topic, ctx)
    return context_block(entries, ctx)


def context_block(entries, ctx):
    """Text for the digest prompt: per source, its story, what was covered before and the official checks."""
    blocks, refs = [], []
    for n, (p, *_) in enumerate(entries, 1):
        c = ctx.get(p.get("item_id"))
        if not c:
            continue
        lines = [f"[{n}] القصة في العقل: «{c['thread']}»" +
                 (f" (نتابعها منذ {c['since']:%Y-%m-%d})" if c["existed"] else " (قصة جديدة)")]
        if c["history"]:
            lines.append("ما سبق تناوله:")
            lines += [_fact_line(f) for f in c["history"]]
        if c["change"]:
            lines.append(f"الجديد مقارنة بما سبق: {c['change']}")
        for f in db.q("SELECT * FROM facts WHERE id = ANY(%s) AND verdict <> ''", (c["fact_ids"],)):
            refs.append(f)
            lines.append(f"تحقق: «{f['fact']}» → {VERDICTS[f['verdict']]}"
                         + (f" — {f['ref_title']} ({f['ref_url']})" if f["ref_url"] else "")
                         + (f". {f['ref_note']}" if f["ref_note"] else ""))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


# ---------- reading the brain ----------
def threads(topic=None, q=None, page=1, size=20):
    where, args = ["TRUE"], []
    if topic:
        where.append("t.topic=%s")
        args.append(topic)
    if q:
        where.append("(t.title ILIKE %s OR t.summary ILIKE %s OR t.entities::text ILIKE %s)")
        args += [f"%{q}%"] * 3
    w = " AND ".join(where)
    total = db.q(f"SELECT count(*) AS n FROM threads t WHERE {w}", args, one=True)["n"]
    rows = db.q(f"""SELECT t.id, t.topic, t.title, t.summary, t.created_at, t.updated_at,
                    (SELECT count(*) FROM thread_links l WHERE l.thread_id=t.id) AS sources,
                    (SELECT count(*) FROM facts f WHERE f.thread_id=t.id) AS points,
                    (SELECT count(*) FROM facts f WHERE f.thread_id=t.id AND f.verdict='confirmed') AS confirmed
                    FROM threads t WHERE {w} ORDER BY t.updated_at DESC LIMIT %s OFFSET %s""",
                args + [size, (max(1, page) - 1) * size])
    return {"total": total, "page": page, "pages": max(1, -(-total // size)), "threads": rows}


def thread(tid):
    t = db.q("SELECT * FROM threads WHERE id=%s", (tid,), one=True)
    if not t:
        return None
    links = db.q("""SELECT l.analysis, l.created_at, i.id, i.title, i.url, i.one_line, a.kind
                    FROM thread_links l JOIN items i ON i.id=l.item_id JOIN agents a ON a.id=i.agent_id
                    WHERE l.thread_id=%s ORDER BY l.created_at""", (tid,))
    facts = db.q("SELECT * FROM facts WHERE thread_id=%s ORDER BY created_at, id", (tid,))
    t.pop("embedding", None)
    return {"thread": t, "links": links, "facts": facts}


def for_question(question, k=4):
    """Brain context for Q&A: the closest threads with their dated, checked points."""
    found = _similar_threads(question, k)
    if not found:
        words = [w for w in re.findall(r"\w{4,}", question)][:4]
        for w in words:
            found += [r for r in threads(q=w, size=2)["threads"] if r["id"] not in {f["id"] for f in found}]
        found = found[:k]
    out = []
    for t in found:
        out.append(f"### {t['title']} ({t['topic']})\n{t['summary']}\n" + "\n".join(_fact_line(f) for f in history(t["id"], limit=10)))
    return "\n\n".join(out)


# ---------- Obsidian export ----------
_BAD = re.compile(r'[\\/:*?"<>|#^\[\]\n\r\t]+')


def _fname(s):
    return _BAD.sub(" ", s).strip()[:90] or "بدون عنوان"


def export_zip():
    """A zip of Markdown notes for Obsidian: مدار/العقل.md (index), one folder per topic, one note per story."""
    buf = io.BytesIO()
    rows = db.q("SELECT id, topic, title FROM threads ORDER BY topic, updated_at DESC")
    names, by_topic = {}, {}
    for r in rows:
        base, n = _fname(r["title"]), 2
        name = base
        while name in names.values():
            name, n = f"{base} {n}", n + 1
        names[r["id"]] = name
        by_topic.setdefault(r["topic"] or "عام", []).append(r)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        index = ["---", "type: index", f"updated: {today}", "tags: [madar]", "---", "", "# العقل — مدار", "",
                 "القصص والملفات التي تابعها مدار، مع النقاط المهمة مؤرخة ومصادرها والتحقق منها.", ""]
        for topic, ts in by_topic.items():
            index.append(f"## {topic}")
            index += [f"- [[{names[t['id']]}]]" for t in ts]
            index.append("")
        z.writestr("مدار/العقل.md", "\n".join(index))
        for r in rows:
            d = thread(r["id"])
            t = d["thread"]
            md = ["---", "type: thread", f"topic: \"{t['topic']}\"", f"started: {t['created_at']:%Y-%m-%d}",
                  f"updated: {t['updated_at']:%Y-%m-%d}", "tags: [madar]", "---", "",
                  f"# {t['title']}", "", f"الموضوع: [[العقل]] · {t['topic']}", "", "## الحالة الآن", t["summary"] or "—", ""]
            ents = t.get("entities") or []
            if ents:
                md += ["## الأطراف", "، ".join(ents), ""]
            md.append("## الخط الزمني")
            src = {l["id"]: l for l in d["links"]}
            for f in d["facts"]:
                when = f["happened"] or f"{f['created_at']:%Y-%m-%d}"
                s = src.get(f["item_id"])
                line = f"- **{when}:** {f['fact']}"
                if s:
                    line += f" ([{s['title']}]({s['url']}))"
                if f["verdict"]:
                    line += f" — {VERDICTS[f['verdict']]}"
                    if f["ref_url"]:
                        line += f": [{f['ref_title'] or 'المصدر الرسمي'}]({f['ref_url']})"
                    if f["ref_note"]:
                        line += f" — {f['ref_note']}"
                md.append(line)
            analyses = [l for l in d["links"] if l["analysis"]]
            if analyses:
                md += ["", "## ما الذي تغيّر"]
                md += [f"- **{l['created_at']:%Y-%m-%d}:** {l['analysis']}" for l in analyses]
            md += ["", "## المصادر"] + [f"- [{l['title']}]({l['url']})" for l in d["links"]]
            z.writestr(f"مدار/{_fname(t['topic'] or 'عام')}/{names[r['id']]}.md", "\n".join(md) + "\n")
    return buf.getvalue()


def backfill_thread_embeddings():
    """Give story threads saved while embeddings were unavailable their vectors (runs at startup)."""
    rows = db.q("SELECT id, title, summary FROM threads WHERE embedding IS NULL ORDER BY id LIMIT 500")
    for r in rows:
        _save_thread_embedding(r["id"], r["title"], r["summary"])
    if rows:
        log.info("thread embeddings backfilled for %d threads", len(rows))

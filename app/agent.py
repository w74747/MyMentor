"""One learning agent run: discover new content → pick the best → read/watch fully → learn → digest."""
import logging
from datetime import datetime, timezone

from . import articles, config, db, knowledge, llm, youtube

log = logging.getLogger(__name__)


def _langs(agent):
    return [l.strip() for l in agent["languages"].split(",") if l.strip()]


# ---------- discovery ----------
def discover(agent):
    if agent["kind"] == "youtube":
        found = youtube.search(agent["queries"], _langs(agent), config.LOOKBACK_DAYS)
        cands = [{"source_id": v["id"], "url": v["url"], "title": v["title"],
                  "source": v["channel"], "published_at": v["published_at"],
                  "extra": f"{v.get('minutes')} دقيقة، {v.get('views', 0):,} مشاهدة",
                  "snippet": v["description"][:250], "raw": v} for v in found.values()]
    else:
        raw = articles.from_feeds(agent["feeds"], config.LOOKBACK_DAYS) + articles.from_web_search(agent)
        cands, seen = [], set()
        for a in raw:
            sid = articles.source_id(a["url"])
            if sid in seen:
                continue
            seen.add(sid)
            cands.append({"source_id": sid, "url": a["url"], "title": a["title"], "source": a["source"],
                          "published_at": a["published_at"], "extra": "", "snippet": a["snippet"], "raw": a})
    already = db.seen_source_ids(agent["id"], [c["source_id"] for c in cands], config.MAX_ATTEMPTS)
    return [c for c in cands if c["source_id"] not in already]


def select(agent, cands):
    """Ask Claude to rank candidates by depth/quality and reject clickbait or off-topic ones."""
    if not cands:
        return [], []
    listing = "\n".join(
        f"{i}. {c['title']} | {c['source']} | {c['published_at'] or ''} | {c['extra']} | {c['snippet']}"
        for i, c in enumerate(cands[:80]))
    kind = "فيديوهات يوتيوب" if agent["kind"] == "youtube" else "مقالات"
    prompt = (
        f"أنت محرر محتوى صارم لوكيل تعلّم يتابع موضوع: {agent['name']} — {agent['description']}.\n"
        f"هذه {kind} جديدة مرشحة:\n{listing}\n\n"
        f"اختر حتى {config.ITEMS_PER_RUN * 2} عناصر الأعلى قيمة معرفية، مرتبة من الأفضل: محتوى عميق، "
        "من مصادر موثوقة أو خبراء حقيقيين، يقدم أفكاراً أو أطراً أو بيانات قابلة للتطبيق. "
        "وارفض بوضوح ما هو: عناوين مبالغ فيها (clickbait)، تسويق أو بيع دورات، محتوى سطحي أو مكرر، "
        "أخبار عابرة بلا تحليل، أو خارج الموضوع. لا تضع في أي من القائمتين ما هو مقبول لكنه أقل أولوية.\n"
        'الصيغة: {"selected": [أرقام], "rejected": [أرقام]}'
    )
    try:
        res = llm.ask_json(prompt, model=config.CLAUDE_FAST_MODEL, max_tokens=800)
        sel = [cands[i] for i in res.get("selected", []) if isinstance(i, int) and 0 <= i < len(cands)]
        rej = [cands[i] for i in res.get("rejected", []) if isinstance(i, int) and 0 <= i < len(cands)]
        return sel, rej
    except Exception as e:
        log.warning("selection failed, using order: %s", e)
        return cands[: config.ITEMS_PER_RUN * 2], []


# ---------- learning ----------
def get_content(agent, cand):
    if agent["kind"] == "youtube":
        return youtube.get_content(cand["raw"])
    text, author, title = articles.fetch_text(cand["url"])
    if len(text) < config.MIN_ARTICLE_CHARS:
        raise RuntimeError(f"article text too short ({len(text)} chars)")
    if title and not cand["title"]:
        cand["title"] = title
    if author:
        cand["source"] = f"{cand['source']} — {author}"
    return text, "article"


def _split_parts(text, size):
    if len(text) <= size:
        return [text]
    parts, i = [], 0
    while i < len(text):
        end = min(len(text), i + size)
        cut = text.rfind(" ", i + size // 2, end) if end < len(text) else end
        end = cut if cut > i else end
        parts.append(text[i:end])
        i = end
    return parts


def learn(agent, cand, content):
    """Read the full content. Long content (e.g. a 2–3 hour podcast) is read in parts
    so nothing is cut and each call stays in Haiku's cheaper price band."""
    kind = "فيديو" if agent["kind"] == "youtube" else "مقال"
    content = content[:config.MAX_CONTENT_CHARS]
    parts = _split_parts(content, config.PART_CHARS)
    if len(parts) > 1:
        part_notes = []
        for n, part in enumerate(parts, 1):
            p = (
                f"هذا الجزء {n} من {len(parts)} من {kind} بعنوان «{cand['title']}» من {cand['source']}، "
                f"ضمن متابعة موضوع: {agent['name']}.\n<content>\n{part}\n</content>\n\n"
                f"اكتب بـ{config.SUMMARY_LANGUAGE} ملاحظات تفصيلية بكل الأفكار والأطر والأمثلة والأرقام "
                "والدروس العملية الواردة في هذا الجزء. ملاحظات فقط، دون مقدمة."
            )
            part_notes.append(f"— الجزء {n} —\n" + llm.ask(p, model=config.CLAUDE_LEARN_MODEL, max_tokens=3000))
        content = "\n\n".join(part_notes)
        kind = f"{kind} (ملاحظات تفصيلية مأخوذة من كامل محتواه على أجزاء)"
    prompt = (
        f"أنت وكيل تعلّم متخصص في: {agent['name']} — {agent['description']}.\n"
        f"هذا المحتوى الكامل لـ{kind} بعنوان «{cand['title']}» من {cand['source']}:\n\n"
        f"<content>\n{content}\n</content>\n\n"
        f"اكتب بـ{config.SUMMARY_LANGUAGE} ملاحظات تعلّم دقيقة (لا ملخصاً عاماً):\n"
        "- الفكرة المحورية في جملتين.\n"
        "- أهم الأفكار والأطر والنماذج، مع الأرقام والأمثلة المحددة إن وجدت.\n"
        "- الدروس العملية القابلة للتطبيق.\n"
        "- أي رأي مخالف للشائع أو تحفظ يستحق الانتباه.\n"
        "ثم قيّم القيمة المعرفية الفعلية من 1 إلى 10 (10 = عميق ومفيد جداً، 1 = سطحي أو تسويقي).\n"
        'الصيغة: {"notes": "نص الملاحظات", "score": رقم, "one_line": "سطر واحد يلخص أهم درس"}'
    )
    res = llm.ask_json(prompt, model=config.CLAUDE_LEARN_MODEL, max_tokens=3000)
    return res.get("notes", ""), int(res.get("score", 5) or 5), res.get("one_line", "")


def compose_digest(agent, learned):
    blocks = "\n\n".join(
        f"[{i+1}] {c['title']} — {c['source']}\nالرابط: {c['url']}\nالتقييم: {score}/10\n{notes}"
        for i, (c, notes, score) in enumerate(learned))
    prompt = (
        f"أنت وكيل تعلّم يتابع: {agent['name']}. هذه معرفتك المتراكمة حتى الآن:\n"
        f"<knowledge>\n{agent['knowledge'] or '(لا شيء بعد — هذا أول يوم)'}\n</knowledge>\n\n"
        f"وهذا ما تعلمته اليوم من مصادر جديدة:\n{blocks}\n\n"
        f"اكتب بـ{config.SUMMARY_LANGUAGE} الملخص اليومي الذي سيصل للمستخدم على تلجرام:\n"
        "- ابدأ بأهم 3 إلى 5 دروس جديدة اليوم، مرتبة حسب الأهمية، كل درس في فقرة قصيرة مع رقم المصدر [n].\n"
        "- ركّز على الجديد: إن كانت فكرة موجودة في معرفتك السابقة فلا تكررها إلا إذا أضاف اليوم جديداً أو ناقضها، وعندها قل ذلك صراحة.\n"
        "- أضف قسماً قصيراً «للتطبيق» بخطوة عملية واحدة أو اثنتين.\n"
        "- اختم بقائمة المصادر: [n] العنوان — الرابط.\n"
        "نص عادي مناسب لتلجرام، يمكن استخدام الرموز التعبيرية باعتدال، دون Markdown أو جداول. لا تتجاوز 3000 حرف."
    )
    return llm.ask(prompt, max_tokens=3000)


def update_knowledge(agent, learned):
    today = "\n\n".join(f"- {c['title']}: {notes}" for c, notes, _ in learned)
    prompt = (
        f"هذه مذكرة المعرفة المتراكمة لوكيل يتعلم عن: {agent['name']}:\n"
        f"<knowledge>\n{agent['knowledge'] or '(فارغة)'}\n</knowledge>\n\n"
        f"وهذه ملاحظات اليوم:\n{today}\n\n"
        "أعد كتابة المذكرة كاملة بعد دمج الجديد: نظّمها حسب المحاور، احفظ الأفكار الجوهرية والأطر والأرقام المهمة، "
        "سجّل الآراء المتعارضة إن وجدت، واحذف التكرار. اجعلها مكثفة ولا تتجاوز 1500 كلمة. "
        f"اكتبها بـ{config.SUMMARY_LANGUAGE}. أعد المذكرة فقط."
    )
    return llm.ask(prompt, max_tokens=4000)


def run(agent):
    """Run one agent end to end. Returns the digest text, or None if nothing new was learned."""
    log.info("agent %s (%s) starting", agent["id"], agent["name"])
    cands = discover(agent)
    selected, rejected = select(agent, cands)
    for c in rejected:  # remember rejects so they are never reconsidered
        db.save_item(agent["id"], c["source_id"], c["url"], c["title"], c["source"],
                     c["published_at"] if agent["kind"] == "youtube" else None, status="rejected")

    learned = []
    for c in selected:
        if len(learned) >= config.ITEMS_PER_RUN:
            break
        pub = c["published_at"] if agent["kind"] == "youtube" else None
        try:
            content, method = get_content(agent, c)
        except Exception as e:
            log.info("skip %s: %s", c["url"], e)
            db.save_item(agent["id"], c["source_id"], c["url"], c["title"], c["source"], pub,
                         status="failed", error=str(e))
            continue
        try:
            dup = knowledge.is_duplicate(content)
        except Exception as e:
            log.warning("duplicate check failed: %s", e)
            dup = False
        if dup:
            log.info("duplicate content, skipped: %s", c["url"])
            db.save_item(agent["id"], c["source_id"], c["url"], c["title"], c["source"], pub,
                         content_method=method, status="duplicate")
            continue
        try:
            notes, score, _ = learn(agent, c, content)
        except Exception as e:
            log.warning("learn failed %s: %s", c["url"], e)
            continue  # not saved → may be retried next run
        status = "done" if score >= 5 else "low_value"
        item_id = db.save_item(agent["id"], c["source_id"], c["url"], c["title"], c["source"], pub,
                               content=content, content_method=method, summary=notes, score=score, status=status)
        if status == "done":
            try:
                knowledge.index_item(item_id, agent["id"], c["title"], notes, content)
            except Exception as e:
                log.warning("indexing failed: %s", e)
            learned.append((c, notes, score))

    db.update_agent(agent["id"], last_run=datetime.now(timezone.utc))
    if not learned:
        log.info("agent %s: nothing new (%d candidates)", agent["id"], len(cands))
        return None
    digest = compose_digest(agent, learned)
    try:
        db.update_agent(agent["id"], knowledge=update_knowledge(agent, learned))
    except Exception as e:
        log.warning("knowledge update failed: %s", e)
    db.save_digest(agent["id"], digest)
    return digest

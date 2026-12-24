"""The learning pipeline.

For every active agent: discover new content → screen it (Haiku) → get the full text (audio-only for
videos) → drop duplicates. Then, for all agents together: read & take notes (Haiku), write one digest
per topic and update each agent's knowledge notes (Sonnet). The nightly run sends the Claude work
through the Batch API (50% cheaper)."""
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import urlparse

from . import articles, brain, config, costs, db, knowledge, llm, youtube

log = logging.getLogger(__name__)


DEFAULT_GOAL = (
    "المستخدم مستثمر مهتم بالاستثمار في تشاد: الاستفادة من ثرواتها ومواردها الخام وإقامة صناعات تحويلية منها "
    "لتلبية احتياجات السوق المحلي والتصدير إلى أسواق الدول المجاورة ضمن المجموعة الاقتصادية والنقدية لوسط أفريقيا (CEMAC).")


def goal():
    return db.get_setting("focus_goal") or DEFAULT_GOAL


def goal_line():
    return (f"هدف المستخدم من المتابعة: {goal()}\nقدّم ما يخدم هذا الهدف وحلّل في ضوئه "
            "(الموارد، الفرص، المخاطر، التشريعات والحوافز، البنية التحتية والتجارة الإقليمية)، دون نصائح عامة.\n")


def _langs(agent):
    return [l.strip() for l in agent["languages"].split(",") if l.strip()]


# ---------- discovery ----------
def discover(agent):
    if agent.get("mode") == "news":
        agent = dict(agent, lookback=config.NEWS_LOOKBACK_DAYS)
    if agent["kind"] == "youtube":
        found = youtube.from_channels(agent["channels"], config.LOOKBACK_DAYS)
        queries = agent["queries"] if len(agent["channels"]) < 5 else agent["queries"][:2]
        for vid, v in youtube.search(queries, _langs(agent), config.LOOKBACK_DAYS).items():
            found.setdefault(vid, v)
        found = youtube.add_details(found)
        cands = [{"source_id": v["id"], "url": v["url"], "title": v["title"], "source": v["channel"],
                  "channel_id": v["channel_id"], "published_at": v["published_at"], "image": v["image"],
                  "trusted": v["trusted"],
                  "extra": f"{v.get('minutes', '?')} دقيقة، {v.get('views', 0):,} مشاهدة",
                  "snippet": v["description"][:250], "raw": v} for v in found.values()]
    else:
        cands, seen = [], set()
        followed = {urlparse(f).netloc.removeprefix("www.").removeprefix("feeds.") for f in agent["feeds"]}
        for a in articles.discover(agent):
            if articles.paywalled(a["url"]):
                continue
            sid = articles.source_id(a["url"])
            if sid in seen:
                continue
            seen.add(sid)
            cands.append({"source_id": sid, "url": a["url"], "title": a["title"], "source": a["source"],
                          "channel_id": "", "published_at": a["published_at"], "image": a["image"],
                          "trusted": any(a["source"].endswith(d) for d in followed),
                          "extra": "", "snippet": a["snippet"], "raw": a})
    already = db.seen_source_ids(agent["id"], [c["source_id"] for c in cands], config.MAX_ATTEMPTS)
    return [c for c in cands if c["source_id"] not in already]


def select(agent, cands):
    """Haiku ranks candidates by depth/quality, using the owner's 👍/👎 history as taste guide."""
    if not cands:
        return [], []
    cands = cands[:80]
    listing = "\n".join(
        f"{i}. {'⭐ ' if c['trusted'] else ''}{c['title']} | {c['source']} | {c['published_at'] or ''} | "
        f"{c['extra']} | {c['snippet']}" for i, c in enumerate(cands))
    liked, disliked = db.feedback_examples(agent["topic"])
    taste = ""
    if liked:
        taste += "\nأمثلة لمصادر أعجبت المستخدم:\n- " + "\n- ".join(liked)
    if disliked:
        taste += "\nأمثلة لمصادر لم تعجبه (تجنّب ما يشبهها):\n- " + "\n- ".join(disliked)
    kind = "فيديوهات يوتيوب" if agent["kind"] == "youtube" else "مقالات"
    if agent.get("mode") == "news":
        prompt = (
            f"أنت محرر أخبار صارم يتابع: {agent['topic']} — {agent['description']}.\n" + goal_line() +
            f"هذه أخبار ومقالات جديدة مرشحة:\n{listing}\n{taste}\n\n"
            f"اختر حتى {config.ITEMS_PER_RUN * 2} عناصر الأهم، مرتبة من الأهم: تطورات حقيقية وجديدة في الاقتصاد والمشاريع "
            "التنموية والسياسة والاستثمار والتجارة، من مصادر موثوقة، مع تنويع المواضيع. وارفض: المكرر (نفس الخبر من مصدر آخر)، الإشاعات، "
            "الإعلانات، الأخبار القديمة، أو ما لا يخص الموضوع مباشرة.\n"
            'أجب بكائن JSON واحد فقط: {"selected": [3, 0, 7], "rejected": [1, 5]}')
        try:
            res = llm.ask_json(prompt, model=config.CLAUDE_FAST_MODEL, max_tokens=2000, note="select news")
            pick = lambda key: [cands[i] for i in res.get(key, []) if isinstance(i, int) and 0 <= i < len(cands)]
            return pick("selected"), pick("rejected")
        except Exception as e:
            log.warning("news selection failed, using order: %s", e)
            return cands[: config.ITEMS_PER_RUN * 2], []
    prompt = (
        f"أنت محرر محتوى صارم لوكيل تعلّم يتابع موضوع: {agent['topic']} — {agent['description']}.\n" + goal_line() +
        f"هذه {kind} جديدة مرشحة (⭐ = من مصدر يتابعه المستخدم ويثق به):\n{listing}\n{taste}\n\n"
        f"اختر حتى {config.ITEMS_PER_RUN * 2} عناصر الأعلى قيمة معرفية، مرتبة من الأفضل: محتوى عميق، "
        "من مصادر موثوقة أو خبراء حقيقيين، يقدم بيانات أو تحليلاً أو دراسات تخدم هدف المستخدم. "
        "وارفض بوضوح ما هو: عناوين مبالغ فيها، تسويق أو بيع دورات، محتوى سطحي أو مكرر، "
        "أخبار عابرة بلا تحليل، أو خارج الموضوع. لا تضع في أي من القائمتين ما هو مقبول لكنه أقل أولوية.\n"
        'أجب بكائن JSON واحد فقط بهذه الصيغة، والأرقام هي أرقام العناصر في القائمة: '
        '{"selected": [3, 0, 7], "rejected": [1, 5]}')
    try:
        res = llm.ask_json(prompt, model=config.CLAUDE_FAST_MODEL, max_tokens=2000, note="select")
        pick = lambda key: [cands[i] for i in res.get(key, []) if isinstance(i, int) and 0 <= i < len(cands)]
        return pick("selected"), pick("rejected")
    except Exception as e:
        log.warning("selection failed, using order: %s", e)
        return cands[: config.ITEMS_PER_RUN * 2], []


def _pub(agent, c):
    p = c.get("published_at")
    if not p:
        return None
    try:
        return datetime.fromisoformat(str(p).replace("Z", "+00:00"))
    except ValueError:
        return None


def _save(agent, c, **kw):
    return db.save_item(agent["id"], c["source_id"], c["url"], c["title"], c["source"], _pub(agent, c),
                        image_url=c.get("image", ""), channel_id=c.get("channel_id", ""), **kw)


def prepare(agent):
    """Find, screen and fetch up to ITEMS_PER_RUN new sources for one agent."""
    cands = discover(agent)
    selected, rejected = select(agent, cands)
    for c in rejected:
        _save(agent, c, status="rejected")
    ready = []
    for c in selected:
        if len(ready) >= (config.ITEMS_PER_RUN + 2 if agent.get("mode") == "news" else config.ITEMS_PER_RUN):
            break
        try:
            if agent["kind"] == "youtube":
                content, method = youtube.get_content(c["raw"])
            else:
                content, author, title, image, method = articles.fetch(c["raw"])
                if len(content) < config.MIN_ARTICLE_CHARS:
                    raise RuntimeError(f"article text too short ({len(content)} chars)")
                c["title"] = c["title"] or title
                c["image"] = c["image"] or image
                if author:
                    c["source"] = f"{c['source']} — {author}"
        except Exception as e:
            log.info("skip %s: %s", c["url"], e)
            _save(agent, c, status="failed", error=str(e))
            continue
        try:
            dup = knowledge.is_duplicate(content)
        except Exception as e:
            log.warning("duplicate check failed: %s", e)
            dup = False
        if dup:
            log.info("duplicate content, skipped: %s", c["url"])
            _save(agent, c, content_method=method, status="duplicate")
            continue
        ready.append({"agent": agent, "cand": c, "content": content[:config.MAX_CONTENT_CHARS], "method": method})
    log.info("agent %s: %d candidates, %d ready", agent["id"], len(cands), len(ready))
    return ready


# ---------- learning ----------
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


def _learn_prompt(p, content, from_parts=False):
    a, c = p["agent"], p["cand"]
    if a.get("mode") == "news":
        return (
            f"أنت محلل أخبار يتابع: {a['topic']} — {a['description']}.\n" + goal_line() +
            f"هذا النص الكامل لخبر أو مقال بعنوان «{c['title']}» من {c['source']}:\n\n<content>\n{content}\n</content>\n\n"
            "أجب بهذا الشكل بالضبط، بثلاثة أقسام:\n"
            "SCORE: رقم من 1 إلى 10 لأهمية الخبر وموثوقيته (10 = تطور مهم ومؤكد)\n"
            "LINE: سطر واحد أقل من 25 كلمة يلخص الخبر\n"
            "NOTES:\n"
            f"بـ{config.SUMMARY_LANGUAGE}، في حدود 150 إلى 350 كلمة، ونقاط تبدأ بـ «•»: ماذا حدث، ومتى، ومن الأطراف، "
            "والأرقام المهمة (مبالغ، نسب، مواعيد)، ولماذا يهم (أثره على الاقتصاد أو التنمية أو الوضع السياسي)، "
            "وما المتوقع بعده إن ذكره المصدر. افصل الحقائق عن الآراء، ولا تضف معلومات من خارج النص.")
    kind = "فيديو" if a["kind"] == "youtube" else "مقال"
    if from_parts:
        kind += " (ملاحظات تفصيلية مأخوذة من كامل محتواه على أجزاء)"
    return (
        f"أنت وكيل تعلّم متخصص في: {a['topic']} — {a['description']}.\n" + goal_line() +
        f"هذا المحتوى الكامل لـ{kind} بعنوان «{c['title']}» من {c['source']}:\n\n"
        f"<content>\n{content}\n</content>\n\n"
        "أجب بهذا الشكل بالضبط، بثلاثة أقسام:\n"
        "SCORE: رقم من 1 إلى 10 للقيمة المعرفية الفعلية (10 = عميق ومفيد جداً، 1 = سطحي أو تسويقي)\n"
        "LINE: سطر واحد أقل من 25 كلمة يلخص الفكرة أو المعلومة الأهم، ليظهر تحت العنوان\n"
        "NOTES:\n"
        f"ملاحظات تعلّم دقيقة بـ{config.SUMMARY_LANGUAGE} (لا ملخصاً عاماً)، بفقرات قصيرة ونقاط تبدأ بـ «•»، "
        "في حدود 350 إلى 600 كلمة:\n"
        "- الفكرة المحورية في جملتين.\n"
        "- أهم الأفكار والأطر والنماذج، مع الأرقام والأمثلة المحددة إن وجدت.\n"
        "- الحقائق والأرقام والتواريخ والجهات المذكورة بدقة، مع تمييز ما هو حقيقة موثقة عمّا هو رأي المتحدث.\n"
        "- أي رأي مخالف للشائع أو تحفظ يستحق الانتباه.\n"
        "لا تكتب نصائح أو دروساً مستفادة أو خطوات للتطبيق.")


def parse_learned(text):
    """Read SCORE / LINE / NOTES. Tolerates a cut-off reply: score and line come first."""
    if not text:
        return None
    m = re.search(r"SCORE\s*[:：]\s*(\d+)", text)
    line = re.search(r"LINE\s*[:：]\s*(.+)", text)
    notes = re.split(r"NOTES\s*[:：]\s*", text, maxsplit=1)
    if not m or len(notes) < 2 or len(notes[1].strip()) < 50:
        return None
    return {"score": max(1, min(10, int(m.group(1)))), "one_line": line.group(1).strip() if line else "",
            "notes": notes[1].strip()}


def learn_all(preps, use_batch=False):
    """Read every prepared source with Haiku (in parts when long). Returns [(prep, notes, score, line)]."""
    stage1, multipart = [], {}
    for i, p in enumerate(preps):
        parts = _split_parts(p["content"], config.PART_CHARS)
        if len(parts) == 1:
            stage1.append({"id": f"l{i}", "prompt": _learn_prompt(p, p["content"]), "model": config.CLAUDE_LEARN_MODEL, "max_tokens": 4000})
        else:
            multipart[i] = len(parts)
            c = p["cand"]
            for n, part in enumerate(parts, 1):
                stage1.append({"id": f"p{i}_{n}", "model": config.CLAUDE_LEARN_MODEL, "max_tokens": 3000, "prompt": (
                    f"هذا الجزء {n} من {len(parts)} من محتوى بعنوان «{c['title']}» من {c['source']}، "
                    f"ضمن متابعة موضوع: {p['agent']['topic']}.\n<content>\n{part}\n</content>\n\n"
                    f"اكتب بـ{config.SUMMARY_LANGUAGE} ملاحظات تفصيلية بكل الأفكار والأطر والأمثلة والأرقام "
                    "والحقائق الواردة في هذا الجزء. ملاحظات فقط، دون مقدمة ودون نصائح.")})
    log.info("learning: %d sources, %d requests (batch=%s)", len(preps), len(stage1), use_batch)
    res = llm.run_many(stage1, use_batch, note="learn")
    stage2 = []
    for i, n in multipart.items():
        notes = "\n\n".join(f"— الجزء {k} —\n{res.get(f'p{i}_{k}', '')}" for k in range(1, n + 1))
        stage2.append({"id": f"l{i}", "prompt": _learn_prompt(preps[i], notes, True), "model": config.CLAUDE_LEARN_MODEL, "max_tokens": 4000})
    res.update(llm.run_many(stage2, use_batch, note="learn merge"))
    out = []
    for i, p in enumerate(preps):
        j = parse_learned(res.get(f"l{i}"))
        if j is None:
            log.warning("unreadable notes for %s: %r", p["cand"]["url"], (res.get(f"l{i}") or "")[:200])
            try:
                j = parse_learned(llm.ask(_learn_prompt(p, p["content"][:config.PART_CHARS]),
                                          model=config.CLAUDE_LEARN_MODEL, max_tokens=4000, note="learn retry"))
            except Exception as e:
                log.warning("learn failed %s: %s", p["cand"]["url"], e)
        if j is None:
            continue
        out.append((p, j["notes"], j["score"], j["one_line"]))
    return out


def finalize(p, notes, score, one_line):
    a, c = p["agent"], p["cand"]
    status = "done" if score >= 5 else "low_value"
    item_id = _save(a, c, content=p["content"], content_method=p["method"], summary=notes,
                    score=score, status=status, one_line=one_line)
    if status == "done":
        try:
            knowledge.index_item(item_id, a["id"], c["title"], notes, p["content"])
        except Exception as e:
            log.warning("indexing failed: %s", e)
        return item_id
    return None


# ---------- digests & knowledge ----------
def _digest_prompt(topic, knowledge_text, learned, brain_text=""):
    brain_part = ""
    if brain_text:
        brain_part = (
            "\n\nومن «العقل» (ذاكرة المشروع): القصة التي ينتمي إليها كل مصدر، وما سبق أن تناولناه فيها بتواريخه، "
            "ونتائج التحقق من المصادر الرسمية والموثوقة:\n<brain>\n" + brain_text + "\n</brain>\n")
    link_rules = (
        "- حين يكون المصدر تطوراً لقصة سبق تناولها: قل ذلك صراحة مع تاريخ ما سبق، ثم حلّل الفرق: ما الذي تغيّر، "
        "ولماذا، وما دلالته. إن ناقض الجديد ما سبق فاذكر التناقض بوضوح.\n"
        "- ادعم المعلومات المهمة بنتائج التحقق: اذكر الجهة الرسمية التي أكدت الرقم أو المعلومة، ونبّه بوضوح "
        "إن ذكر المصدر الرسمي رقماً مختلفاً. لا تقدّم معلومة غير مؤكدة على أنها حقيقة.\n"
        "- لا نصائح ولا دروس مستفادة ولا خطوات عملية.\n"
        "- اختم بقسم «خلاصة تحليلية» في ثلاثة إلى أربعة أسطر: ما الذي تغيّر اليوم، ودلالته على فرص الاستثمار والتصنيع "
        "ومخاطره، وما الذي يستحق المتابعة.\n"
        "- ثم قائمة «المصادر»: [n] العنوان — الرابط، ثم «مصادر رسمية وموثوقة»: الجهة — الرابط، لكل تحقق ورد في العقل.\n")
    if learned and learned[0][0]["agent"].get("mode") == "news":
        blocks = "\n\n".join(f"[{i+1}] {p['cand']['title']} — {p['cand']['source']}\nالرابط: {p['cand']['url']}\n{notes}"
                               for i, (p, notes, score, _) in enumerate(learned))
        return (
            f"أنت محرر نشرة يومية عن: {topic}.\n" + goal_line() + "هذه خلفيتك عن المستجدات السابقة:\n"
            f"<knowledge>\n{knowledge_text or '(لا شيء بعد)'}\n</knowledge>{brain_part}\n\nوهذه أخبار اليوم:\n{blocks}\n\n"
            f"اكتب بـ{config.SUMMARY_LANGUAGE} «أهم المستجدات» بأسلوب تحليلي مهني، في ثلاثة أقسام قصيرة حسب المتوفر: "
            "«الاقتصاد»، «المشاريع التنموية»، «السياسة». كل خبر في فقرة قصيرة: ماذا حدث، ولماذا يهم، مع رقم المصدر [n].\n"
            + link_rules +
            "نص عادي دون Markdown، ولا تتجاوز 3200 حرف.")
    blocks = "\n\n".join(
        f"[{i+1}] {'🎥' if p['agent']['kind'] == 'youtube' else '📰'} {p['cand']['title']} — {p['cand']['source']}\n"
        f"الرابط: {p['cand']['url']}\nالتقييم: {score}/10\n{notes}"
        for i, (p, notes, score, _) in enumerate(learned))
    return (
        f"أنت محلل يتابع موضوع: {topic}.\n" + goal_line() + "هذه معرفتك المتراكمة حتى الآن:\n"
        f"<knowledge>\n{knowledge_text or '(لا شيء بعد — هذا أول يوم)'}\n</knowledge>{brain_part}\n\n"
        f"وهذا ما تعلمته اليوم من فيديوهات ومقالات جديدة:\n{blocks}\n\n"
        f"اكتب بـ{config.SUMMARY_LANGUAGE} الملخص اليومي لهذا الموضوع، ليُقرأ على تلجرام ويُستمع إليه صوتياً:\n"
        "- ابدأ بأهم 3 إلى 5 أفكار أو معلومات جديدة اليوم، مرتبة حسب الأهمية، كل منها في فقرة قصيرة مع رقم المصدر [n]، "
        "بأسلوب تحليلي مهني.\n"
        "- ركّز على الجديد: لا تكرر فكرة موجودة في معرفتك السابقة إلا إذا أضاف اليوم جديداً أو ناقضها، وعندها قل ذلك صراحة.\n"
        + link_rules +
        "نص عادي دون Markdown أو جداول، ودون رموز تعبيرية. لا تتجاوز 3500 حرف.")


def _knowledge_prompt(agent, learned):
    today = "\n\n".join(f"- {p['cand']['title']}: {notes}" for p, notes, _, _ in learned)
    return (
        f"هذه مذكرة المعرفة المتراكمة لوكيل يتعلم عن: {agent['topic']} ({agent['kind']}):\n"
        f"<knowledge>\n{agent['knowledge'] or '(فارغة)'}\n</knowledge>\n\nوهذه ملاحظات اليوم:\n{today}\n\n"
        "أعد كتابة المذكرة كاملة بعد دمج الجديد: نظّمها حسب المحاور، احفظ الأفكار الجوهرية والأطر والأرقام المهمة، "
        "سجّل الآراء المتعارضة إن وجدت، واحذف التكرار. مكثفة ولا تتجاوز 1500 كلمة. "
        f"اكتبها بـ{config.SUMMARY_LANGUAGE}. أعد المذكرة فقط.")


def channel_suggestions(agents):
    out = []
    for a in agents:
        if a["kind"] != "youtube":
            continue
        followed = {c["id"] for c in a["channels"]}
        for r in db.channel_candidates(a["id"]):
            key = f"chan_suggested:{a['id']}:{r['channel_id']}"
            if r["channel_id"] in followed or db.get_setting(key):
                continue
            db.set_setting(key, "1")
            out.append({"agent": a, "channel_id": r["channel_id"], "title": r["title"], "n": r["n"]})
    return out


def _brief_prompt(digests):
    body = "\n\n".join(f"### {d['topic']}\n{d['text']}" for d in digests)
    return (
        "هذه ملخصات اليوم في مواضيع يتابعها المستخدم:\n\n" + body + "\n\n"
        f"اكتب بـ{config.SUMMARY_LANGUAGE} «رسالة اليوم» الموحدة التي ستصله مرة واحدة، بأسلوب نشرة تحليلية مهنية: "
        f"{goal_line()}سطر افتتاحي قصير، ثم أهم 5 إلى 7 نقاط من كل المواضيع مرتبة حسب الأهمية، كل نقطة في سطرين على الأكثر وتبدأ بـ «•» "
        "وتُختم باسم موضوعها بين قوسين، وإن كانت تطوراً لقصة سابقة فاذكر ذلك. ثم سطر «ما يستحق المتابعة:» بجملة واحدة. "
        "لا نصائح ولا دروس ولا خطوات عملية. دون روابط، ودون Markdown، وفي حدود 1500 حرف.")


def run_all(agent_ids=None, use_batch=False, edition_kind="daily"):
    """Run agents end to end. Returns {"digests": [{topic, digest_id, text, items}], "notes": [...],
    "suggestions": [...], "quiet": [topics with nothing new]}."""
    agents = db.list_agents(active_only=not agent_ids)
    if agent_ids:
        agents = [a for a in agents if a["id"] in agent_ids]
    result = {"digests": [], "notes": [], "suggestions": [], "quiet": []}
    run_started = datetime.now(timezone.utc)
    preps = []
    for a in agents:
        if costs.over_budget():
            result["notes"].append(f"⛔ توقف الوكلاء: بلغ إنفاق اليوم السقف اليومي ({costs.daily_budget():.2f}$). "
                                   "يمكنك رفعه بالأمر /budget")
            break
        try:
            preps += prepare(a)
        except Exception as e:
            log.exception("agent %s failed", a["id"])
            result["notes"].append(f"⚠️ الوكيل «{a['name']}» واجه مشكلة: {str(e)[:250]}")
        db.update_agent(a["id"], last_run=datetime.now(timezone.utc))

    learned = []
    log.info("prepared %d sources from %d agents", len(preps), len(agents))
    for p, notes, score, line in learn_all(preps, use_batch):
        item_id = finalize(p, notes, score, line)
        if item_id:
            p["item_id"] = item_id
            learned.append((p, notes, score, line))

    by_topic, by_agent = defaultdict(list), defaultdict(list)
    for entry in learned:
        by_topic[entry[0]["agent"]["topic"]].append(entry)
        by_agent[entry[0]["agent"]["id"]].append(entry)
    topic_agents = defaultdict(list)
    for a in agents:
        topic_agents[a["topic"]].append(a)
    result["quiet"] = [t for t in topic_agents if t not in by_topic]

    brain_ctx = {}
    for t, entries in by_topic.items():     # العقل: file each source under its story, check key claims, link to the past
        try:
            brain_ctx[t] = brain.update(t, entries, run_started)
        except Exception as e:
            log.warning("brain update failed for %s: %s", t, e)
    reqs = []
    for t, entries in by_topic.items():
        know = "\n\n".join(a["knowledge"] for a in topic_agents[t] if a["knowledge"])
        reqs.append({"id": f"d{len(reqs)}", "topic": t, "prompt": _digest_prompt(t, know, entries, brain_ctx.get(t, "")),
                     "model": config.CLAUDE_MAIN_MODEL, "max_tokens": 4000})
    kreqs = [{"id": f"k{aid}", "prompt": _knowledge_prompt(entries[0][0]["agent"], entries),
              "model": config.CLAUDE_MAIN_MODEL, "max_tokens": 4000} for aid, entries in by_agent.items()]
    log.info("learned %d sources; writing %d digests", len(learned), len(reqs))
    res = llm.run_many(reqs + kreqs, use_batch, note="digest+knowledge")
    for aid in by_agent:
        if res.get(f"k{aid}"):
            db.update_agent(aid, knowledge=res[f"k{aid}"])
    for r in reqs:
        text = res.get(r["id"])
        if not text:
            continue
        entries = by_topic[r["topic"]]
        ids = [p["item_id"] for p, *_ in entries]
        did = db.save_digest(r["topic"], text, ids)
        result["digests"].append({"topic": r["topic"], "digest_id": did, "text": text,
                                  "items": [(p["item_id"], p["cand"]["title"]) for p, *_ in entries]})
    result["edition_id"] = None
    if result["digests"]:
        brief = llm.run_many([{"id": "brief", "prompt": _brief_prompt(result["digests"]),
                               "model": config.CLAUDE_MAIN_MODEL, "max_tokens": 1500}], use_batch, note="brief")
        result["brief"] = brief.get("brief", "")
        result["edition_id"] = db.create_edition(edition_kind, result["brief"],
                                                 [d["digest_id"] for d in result["digests"]])
    log.info("run finished: %d digests, edition %s", len(result["digests"]), result["edition_id"])
    try:
        result["suggestions"] = channel_suggestions(agents)
    except Exception as e:
        log.warning("channel suggestions failed: %s", e)
    return result

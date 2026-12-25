"""Knowledge base: chunk + embed everything the agents learn, then answer questions from it."""
import logging

import numpy as np

from . import config, costs, db, llm

log = logging.getLogger(__name__)


def chunk_text(text, size=2500, overlap=250):
    text = " ".join(text.split())
    if len(text) <= size:
        return [text] if text else []
    out, i = [], 0
    while i < len(text):
        end = min(len(text), i + size)
        cut = text.rfind(". ", i + size // 2, end)
        if end < len(text) and cut != -1:
            end = cut + 1
        out.append(text[i:end].strip())
        if end >= len(text):
            break
        i = max(end - overlap, i + 1)
    return out


def embed(texts, task="RETRIEVAL_DOCUMENT"):
    """Return a list of embeddings (or [None]*n when Gemini isn't configured)."""
    if not config.GEMINI_API_KEY or not texts:
        return [None] * len(texts)
    from google import genai
    from google.genai import types
    g = genai.Client(api_key=config.GEMINI_API_KEY, http_options=types.HttpOptions(timeout=180000))
    out = []
    for i in range(0, len(texts), 50):
        batch = texts[i:i + 50]
        try:
            res = g.models.embed_content(
                model=config.GEMINI_EMBED_MODEL, contents=batch,
                config=types.EmbedContentConfig(task_type=task, output_dimensionality=config.EMBED_DIM),
            )
            out.extend([list(e.values) for e in res.embeddings])
            costs.record_embeddings(sum(len(t) for t in batch))
        except Exception as e:
            log.warning("embedding failed: %s", e)
            out.extend([None] * len(batch))
    return out


def index_item(item_id, agent_id, title, summary, content):
    log.info("indexing item %s", item_id)
    chunks = [f"{title}\n{summary}"] + [f"{title}\n{c}" for c in chunk_text(content)]
    vectors = embed(chunks)
    db.save_chunks(item_id, agent_id, chunks, vectors)


def backfill_embeddings(batch=300, rounds=40):
    """Embed chunks saved while Gemini was unavailable (an invalid key, no credit). Works in batches and pauses a
    minute whenever Google's per-minute limit is reached, until nothing is left."""
    import time
    total, empty = 0, 0
    if not config.GEMINI_API_KEY:
        return 0
    for _ in range(rounds):
        rows = db.q("SELECT id, text FROM chunks WHERE embedding IS NULL ORDER BY id LIMIT %s", (batch,))
        if not rows:
            break
        vecs = embed([r["text"] for r in rows])
        done = 0
        for r, v in zip(rows, vecs):
            if v is not None:
                db.q("UPDATE chunks SET embedding=%s WHERE id=%s", (v, r["id"]))
                done += 1
        total += done
        log.info("backfilled %d/%d embeddings (total %d)", done, len(rows), total)
        empty = empty + 1 if done == 0 else 0
        if empty >= 2:          # Gemini keeps refusing (no credit or bad key): stop, the next start tries again
            break
        if done < len(rows):
            time.sleep(65)      # per-minute limit reached (or Gemini unavailable): wait and try again
    return total


def retrieve(question, agent_id=None, k=12):
    rows = db.all_chunks(agent_id)
    qv = embed([question], task="RETRIEVAL_QUERY")[0]
    if not rows or qv is None:
        return []
    mat = np.array([r["embedding"] for r in rows], dtype=np.float32)
    q = np.array(qv, dtype=np.float32)
    sims = mat @ q / (np.linalg.norm(mat, axis=1) * np.linalg.norm(q) + 1e-9)
    top = np.argsort(-sims)[:k]
    return [rows[i] | {"score": float(sims[i])} for i in top]


def is_duplicate(content):
    """True when this content is (almost) the same as something already learned,
    e.g. a clip cut from a lecture already watched, or an article republished elsewhere.
    Costs one cheap embedding call instead of a full read."""
    probe = " ".join(content.split())[:2500]
    rows = db.all_chunks()
    if not rows or not probe:
        return False
    v = embed([probe])[0]
    if v is None:
        return False
    mat = np.array([r["embedding"] for r in rows], dtype=np.float32)
    q = np.array(v, dtype=np.float32)
    sims = mat @ q / (np.linalg.norm(mat, axis=1) * np.linalg.norm(q) + 1e-9)
    return float(sims.max()) >= config.DUPLICATE_SIMILARITY


def answer(question, agent_id=None):
    agents = [db.get_agent(agent_id)] if agent_id else db.list_agents()
    notes = "\n\n".join(f"### {a['name']} ({a['kind']})\n{a['knowledge'] or '—'}" for a in agents if a)
    hits = retrieve(question, agent_id)
    if hits:
        ctx = "\n\n".join(f"[{i+1}] {h['title']} — {h['url']}\n{h['text']}" for i, h in enumerate(hits))
    else:  # no embeddings available: fall back to recent summaries
        items = db.recent_items(agent_id, limit=30)
        ctx = "\n\n".join(f"[{i+1}] {it['title']} — {it['url']}\n{it['summary']}" for i, it in enumerate(items))
    if not ctx.strip() and not notes.strip("—\n "):
        return "لم أتعلم شيئاً بعد في هذا المجال. انتظر أول ملخص يومي، أو شغّل الوكلاء الآن بالأمر /run"
    system = (
        "أنت «مدار»، مستشار ومحلل شخصي يجيب من قاعدة معرفة بناها وكلاء يشاهدون فيديوهات ويقرؤون مقالات يومياً "
        "في مواضيع يختارها المستخدم. أجب بالعربية، بوضوح ودقة وأسلوب تحليلي مهني. "
        "اعتمد على المقتطفات والمعرفة المتراكمة المرفقة، واذكر أرقام المصادر [n] بعد المعلومات المأخوذة منها. "
        "حين تتصل الإجابة بقصة نتابعها في العقل فاذكر تطورها بتواريخه، واستند إلى المصادر الرسمية حين تتوفر. "
        "إذا لم تكف المعرفة المتوفرة للإجابة فقل ذلك بصراحة، ويمكنك إضافة رأيك العام مع توضيح أنه خارج ما تعلمه الوكلاء. "
        "اكتب نصاً عادياً لتلجرام دون Markdown معقد (لا جداول ولا عناوين #)."
    )
    try:
        from . import brain
        mem = brain.for_question(question)
    except Exception as e:
        log.info("brain context skipped: %s", e)
        mem = ""
    if mem:
        ctx += ("\n\nمن «العقل» (القصص التي نتابعها، بنقاط مؤرخة ونتائج التحقق من المصادر الرسمية):\n" + mem)
    prompt = (f"المعرفة المتراكمة لدى الوكلاء:\n{notes}\n\nمقتطفات من المصادر:\n{ctx}\n\n"
              f"السؤال: {question}\n\nفي نهاية الإجابة أضف سطر 'المصادر:' بروابط المصادر التي استخدمتها فقط.")
    return llm.ask(prompt, system=system, max_tokens=3000, note="Q&A")

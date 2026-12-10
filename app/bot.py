"""Telegram bot: daily digests, agent management and Q&A over everything learned."""
import asyncio
import logging
import re
from datetime import time as dtime
from functools import wraps
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from . import agent as agent_mod
from . import config, db, knowledge, llm

log = logging.getLogger(__name__)
TZ = ZoneInfo(config.TIMEZONE)
RUN_LOCK = asyncio.Lock()
KIND_WORDS = {"يوتيوب": "youtube", "فيديو": "youtube", "youtube": "youtube",
              "مقالات": "articles", "مقال": "articles", "articles": "articles"}
KIND_LABEL = {"youtube": "🎥 فيديو", "articles": "📰 مقالات"}

HELP = """أنا مرشدك الذكي 🤖
لدي وكلاء يتابعون يوتيوب والمقالات يومياً في مواضيعك، ويرسلون لك ملخص ما تعلموه، ولا يكررون أي مصدر.

💬 للاستشارة: اكتب سؤالك مباشرة، وسأجيبك من كل ما تعلمه الوكلاء مع المصادر.
/ask رقم سؤال — اسأل وكيلاً محدداً

⚙️ إدارة الوكلاء:
/agents — قائمة الوكلاء
/add الموضوع — وكيلان جديدان (فيديو + مقالات)
/add يوتيوب الموضوع — وكيل فيديو فقط
/add مقالات الموضوع — وكيل مقالات فقط
/queries رقم بحث1 | بحث2 | ... — تعديل كلمات البحث
/feed رقم رابط — إضافة خلاصة RSS لوكيل مقالات
/pause رقم  ·  /resume رقم  ·  /remove رقم
/knowledge رقم — ما تعلمه الوكيل حتى الآن

⏰ التشغيل:
/time 07:00 — وقت الملخص اليومي
/run — تشغيل كل الوكلاء الآن
/run رقم — تشغيل وكيل واحد الآن
/status — الحالة"""


# ---------- helpers ----------
def split_message(text, limit=4000):
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts


async def send(bot, chat_id, text):
    for part in split_message(text):
        await bot.send_message(chat_id=chat_id, text=part, disable_web_page_preview=True)


def owner_id():
    return config.OWNER_CHAT_ID or db.get_setting("owner_chat_id")


def owner_only(fn):
    @wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        oid = await asyncio.to_thread(owner_id)
        if not oid or str(update.effective_chat.id) != str(oid):
            await update.message.reply_text("هذا البوت خاص. 🔒")
            return
        return await fn(update, ctx)
    return wrapper


def _agent_arg(ctx, n=0):
    try:
        return int(ctx.args[n])
    except (IndexError, ValueError):
        return None


# ---------- running agents ----------
async def run_agents(app: Application, agent_ids=None, announce=True):
    chat = await asyncio.to_thread(owner_id)
    if not chat:
        log.warning("no owner yet; send /start to the bot first")
        return
    if RUN_LOCK.locked():
        await send(app.bot, chat, "⏳ الوكلاء يعملون الآن بالفعل، سأرسل النتائج عند الانتهاء.")
        return
    async with RUN_LOCK:
        agents = await asyncio.to_thread(db.list_agents, True)
        if agent_ids:
            agents = [a for a in await asyncio.to_thread(db.list_agents) if a["id"] in agent_ids]
        nothing = []
        for a in agents:
            try:
                digest = await asyncio.to_thread(agent_mod.run, a)
            except Exception as e:
                log.exception("agent %s failed", a["id"])
                await send(app.bot, chat, f"⚠️ الوكيل «{a['name']}» واجه مشكلة: {str(e)[:300]}")
                continue
            if digest:
                await send(app.bot, chat, f"{KIND_LABEL[a['kind']]} | {a['name']}\n{'─' * 20}\n\n{digest}")
            else:
                nothing.append(a["name"])
        if nothing and announce:
            await send(app.bot, chat, "ℹ️ لم يجد هؤلاء الوكلاء محتوى جديداً ذا قيمة اليوم:\n• " + "\n• ".join(nothing))


async def daily_job(ctx: ContextTypes.DEFAULT_TYPE):
    await run_agents(ctx.application)


def schedule_daily(app: Application, hhmm: str):
    h, m = (int(x) for x in hhmm.split(":"))
    for job in app.job_queue.get_jobs_by_name("daily"):
        job.schedule_removal()
    app.job_queue.run_daily(daily_job, time=dtime(h, m, tzinfo=TZ), name="daily")


# ---------- commands ----------
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = str(update.effective_chat.id)
    oid = await asyncio.to_thread(owner_id)
    if not oid:
        await asyncio.to_thread(db.set_setting, "owner_chat_id", chat_id)
        await update.message.reply_text("✅ تم تسجيلك مالكاً لهذا البوت، ولن يستجيب لأي شخص آخر.\n\n" + HELP)
    elif oid == chat_id:
        await update.message.reply_text(HELP)
    else:
        await update.message.reply_text("هذا البوت خاص. 🔒")


@owner_only
async def cmd_help(update: Update, ctx):
    await update.message.reply_text(HELP)


@owner_only
async def cmd_agents(update: Update, ctx):
    agents = await asyncio.to_thread(db.list_agents)
    lines = []
    for a in agents:
        st = await asyncio.to_thread(db.agent_stats, a["id"])
        state = "✅" if a["active"] else "⏸"
        lines.append(f"{state} {a['id']}. {KIND_LABEL[a['kind']]} — {a['name']}\n"
                     f"    تعلّم من {st['done']} مصدراً · بحث: {', '.join(a['queries'][:3])}…")
    await send(ctx.bot, update.effective_chat.id, "\n\n".join(lines) or "لا يوجد وكلاء. أضف واحداً بـ /add")


@owner_only
async def cmd_add(update: Update, ctx):
    if not ctx.args:
        await update.message.reply_text("اكتب الموضوع، مثال:\n/add التسويق الرقمي\n/add يوتيوب الذكاء الاصطناعي في الأعمال")
        return
    kinds = ["youtube", "articles"]
    words = list(ctx.args)
    if words[0].lower() in KIND_WORDS:
        kinds = [KIND_WORDS[words.pop(0).lower()]]
    topic = " ".join(words).strip()
    if not topic:
        await update.message.reply_text("اكتب اسم الموضوع بعد نوع الوكيل.")
        return
    await update.message.reply_chat_action(ChatAction.TYPING)
    prompt = (
        f"سيتم إنشاء وكيل تعلّم يتابع يومياً المحتوى الجديد عن الموضوع: «{topic}».\n"
        "اكتب وصفاً دقيقاً لنطاق الموضوع في سطر، و3 عبارات بحث عربية و3 إنجليزية متنوعة الزوايا "
        "تجلب محتوى عميقاً (محاضرات، مقابلات خبراء، تحليلات) لا محتوى سطحياً.\n"
        '{"description": "...", "queries": ["...", "..."]}'
    )
    try:
        spec = await asyncio.to_thread(llm.ask_json, prompt, "", config.CLAUDE_FAST_MODEL, 800)
    except Exception:
        spec = {"description": topic, "queries": [topic]}
    created = []
    for k in kinds:
        suffix = "فيديو" if k == "youtube" else "مقالات"
        a = await asyncio.to_thread(db.create_agent, f"{topic} — {suffix}", k,
                                    spec.get("description", topic), spec.get("queries", [topic]), [])
        created.append(a)
    msg = "✅ تم إنشاء:\n" + "\n".join(f"{a['id']}. {KIND_LABEL[a['kind']]} — {a['name']}" for a in created)
    msg += f"\n\nالنطاق: {spec.get('description', topic)}\nعبارات البحث:\n• " + "\n• ".join(spec.get("queries", []))
    msg += f"\n\nلتعديل البحث: /queries {created[0]['id']} بحث1 | بحث2\nلتشغيله الآن: /run {created[0]['id']}"
    await send(ctx.bot, update.effective_chat.id, msg)


@owner_only
async def cmd_queries(update: Update, ctx):
    aid = _agent_arg(ctx)
    rest = " ".join(ctx.args[1:])
    queries = [q.strip() for q in rest.split("|") if q.strip()]
    if not aid or not queries:
        await update.message.reply_text("مثال: /queries 3 القيادة التحويلية | transformational leadership")
        return
    await asyncio.to_thread(db.update_agent, aid, queries=queries)
    await update.message.reply_text("✅ تم تحديث عبارات البحث:\n• " + "\n• ".join(queries))


@owner_only
async def cmd_feed(update: Update, ctx):
    aid = _agent_arg(ctx)
    url = ctx.args[1] if len(ctx.args) > 1 else ""
    a = await asyncio.to_thread(db.get_agent, aid) if aid else None
    if not a or not url.startswith("http"):
        await update.message.reply_text("مثال: /feed 2 https://example.com/feed")
        return
    await asyncio.to_thread(db.update_agent, aid, feeds=list(dict.fromkeys(a["feeds"] + [url])))
    await update.message.reply_text("✅ أضيفت الخلاصة.")


async def _set_active(update, ctx, active):
    aid = _agent_arg(ctx)
    if not aid or not await asyncio.to_thread(db.get_agent, aid):
        await update.message.reply_text("اكتب رقم الوكيل، راجع /agents")
        return
    await asyncio.to_thread(db.update_agent, aid, active=active)
    await update.message.reply_text("✅ تم الاستئناف." if active else "⏸ تم الإيقاف المؤقت.")


@owner_only
async def cmd_pause(update, ctx):
    await _set_active(update, ctx, False)


@owner_only
async def cmd_resume(update, ctx):
    await _set_active(update, ctx, True)


@owner_only
async def cmd_remove(update: Update, ctx):
    aid = _agent_arg(ctx)
    a = await asyncio.to_thread(db.get_agent, aid) if aid else None
    if not a:
        await update.message.reply_text("اكتب رقم الوكيل، راجع /agents")
        return
    if len(ctx.args) < 2 or ctx.args[1] != "تأكيد":
        await update.message.reply_text(
            f"سيُحذف «{a['name']}» مع كل ما تعلمه نهائياً. للتأكيد اكتب:\n/remove {aid} تأكيد\n"
            f"(أو أوقفه مؤقتاً بـ /pause {aid})")
        return
    await asyncio.to_thread(db.delete_agent, aid)
    await update.message.reply_text("🗑 تم الحذف.")


@owner_only
async def cmd_knowledge(update: Update, ctx):
    aid = _agent_arg(ctx)
    a = await asyncio.to_thread(db.get_agent, aid) if aid else None
    if not a:
        await update.message.reply_text("مثال: /knowledge 1")
        return
    await send(ctx.bot, update.effective_chat.id,
               f"🧠 معرفة «{a['name']}»:\n\n{a['knowledge'] or 'لم يتعلم شيئاً بعد.'}")


@owner_only
async def cmd_time(update: Update, ctx):
    t = ctx.args[0] if ctx.args else ""
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t):
        await update.message.reply_text("مثال: /time 07:30 (بتوقيت مسقط)")
        return
    await asyncio.to_thread(db.set_setting, "digest_time", t)
    schedule_daily(ctx.application, t)
    await update.message.reply_text(f"⏰ سيصلك الملخص يومياً الساعة {t} بتوقيت {config.TIMEZONE}.")


@owner_only
async def cmd_run(update: Update, ctx):
    ids = [int(x) for x in ctx.args if x.isdigit()] or None
    await update.message.reply_text("🚀 بدأ الوكلاء العمل، قد يستغرق ذلك عدة دقائق. سأرسل كل ملخص فور جاهزيته.")
    ctx.application.create_task(run_agents(ctx.application, ids))


@owner_only
async def cmd_status(update: Update, ctx):
    agents = await asyncio.to_thread(db.list_agents)
    t = await asyncio.to_thread(db.get_setting, "digest_time", config.DEFAULT_DIGEST_TIME)
    keys = {"Claude": bool(config.ANTHROPIC_API_KEY), "YouTube": bool(config.YOUTUBE_API_KEY),
            "Gemini": bool(config.GEMINI_API_KEY), "TranscriptAPI": bool(config.TRANSCRIPT_API_KEY)}
    lines = [f"⏰ الملخص اليومي: {t} ({config.TIMEZONE})",
             f"🤖 الوكلاء: {sum(a['active'] for a in agents)} نشط من {len(agents)}",
             "🔑 المفاتيح: " + " · ".join(f"{k} {'✅' if v else '❌'}" for k, v in keys.items()),
             f"🧠 القراءة: {config.CLAUDE_LEARN_MODEL} · الكتابة والاستشارة: {config.CLAUDE_MAIN_MODEL}",
             "🏃 يعمل الآن" if RUN_LOCK.locked() else "💤 في انتظار الموعد"]
    await update.message.reply_text("\n".join(lines))


async def _answer(update: Update, ctx, question, agent_id=None):
    await update.message.reply_chat_action(ChatAction.TYPING)
    try:
        reply = await asyncio.to_thread(knowledge.answer, question, agent_id)
    except Exception as e:
        log.exception("answer failed")
        reply = f"⚠️ تعذرت الإجابة: {str(e)[:300]}"
    await send(ctx.bot, update.effective_chat.id, reply)


@owner_only
async def cmd_ask(update: Update, ctx):
    aid = _agent_arg(ctx)
    question = " ".join(ctx.args[1:])
    if not aid or not question:
        await update.message.reply_text("مثال: /ask 5 ما أهم أخطاء القادة الجدد؟")
        return
    await _answer(update, ctx, question, aid)


@owner_only
async def on_text(update: Update, ctx):
    await _answer(update, ctx, update.message.text)


# ---------- app ----------
async def post_init(app: Application):
    t = await asyncio.to_thread(db.get_setting, "digest_time", config.DEFAULT_DIGEST_TIME)
    schedule_daily(app, t)
    log.info("daily digest scheduled at %s %s", t, config.TIMEZONE)


def build_app():
    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    for name, fn in [("help", cmd_help), ("agents", cmd_agents), ("add", cmd_add),
                     ("queries", cmd_queries), ("feed", cmd_feed), ("pause", cmd_pause),
                     ("resume", cmd_resume), ("remove", cmd_remove), ("knowledge", cmd_knowledge),
                     ("time", cmd_time), ("run", cmd_run), ("status", cmd_status), ("ask", cmd_ask)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app

"""Telegram bot: digests per topic, 👍/👎 feedback, channel suggestions, cost reports, agent management
and Q&A over everything learned."""
import asyncio
import logging
import re
from datetime import datetime, timedelta
from datetime import time as dtime
from functools import wraps
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from . import agent as agent_mod
from . import brain, config, costs, db, knowledge, llm, tts, web, youtube

log = logging.getLogger(__name__)
TZ = ZoneInfo(config.TIMEZONE)
RUN_LOCK = asyncio.Lock()
KIND_WORDS = {"يوتيوب": "youtube", "فيديو": "youtube", "youtube": "youtube",
              "مقالات": "articles", "مقال": "articles", "articles": "articles"}
KIND_LABEL = {"youtube": "🎥 فيديو", "articles": "📰 مقالات"}

HELP = """أنا «مدار» 🛰️
وكلائي يتابعون يوتيوب والمقالات في مواضيعك، ويرسلون لك رسالة تحليلية واحدة كل صباح، ولا يكررون أي مصدر. وإن أردت ملخصاً إضافياً اطلبه بـ /run

💬 الاستشارة: اكتب سؤالك مباشرة، وسأجيبك مما تعلمه الوكلاء مع المصادر.
/ask رقم سؤال — اسأل وكيلاً محدداً

📱 /app — رابط تطبيق القراءة والاستماع على جوالك

⚙️ الوكلاء:
/agents — القائمة
/add الموضوع — وكيلان جديدان (فيديو + مقالات)
/add يوتيوب الموضوع — وكيل فيديو فقط
/add مقالات الموضوع — وكيل مقالات فقط
/queries رقم بحث1 | بحث2 — تعديل عبارات البحث
/channel رقم رابط-القناة — متابعة قناة يوتيوب موثوقة
/channels رقم — قنوات الوكيل  ·  /unchannel رقم ترتيب-القناة
/feed رقم رابط — خلاصة RSS لوكيل مقالات
/pause رقم · /resume رقم · /remove رقم
/knowledge رقم — ما تعلمه الوكيل

🎯 /goal — هدف المتابعة (الاستثمار في تشاد وCEMAC)

🧠 العقل:
/brain — أحدث القصص التي يتابعها مدار
/brain كلمة — بحث في العقل (مثل: /brain تشاد)
/export — ملف Obsidian بكل القصص والنقاط ومصادرها

🔊 /voice — اختيار الصوت والأسلوب ونموذج ElevenLabs
🎙️ /say نص — يُقرأ نصك حرفياً بالصوت المعتمد

💰 التكلفة:
/cost — تقرير الإنفاق والرصيد المتبقي
/cost تفصيل — الإنفاق حسب كل مهمة (آخر 7 أيام)
/costreport 08:00 — وقت التقرير اليومي على تلجرام (أو off)
/balance anthropic 7.5 — تسجيل رصيدك بعد الشحن
/budget 0.6 — السقف اليومي بالدولار

⏰ التشغيل:
/time 07:00 — وقت وصول الملخص
/run — ملخص إضافي الآن (يصلك ملخص واحد تلقائياً كل صباح)
/run رقم — ملخص إضافي من وكيل واحد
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


async def send(bot, chat_id, text, markup=None):
    parts = split_message(text)
    for i, part in enumerate(parts):
        await bot.send_message(chat_id=chat_id, text=part, disable_web_page_preview=True,
                               reply_markup=markup if i == len(parts) - 1 else None)


def owner_id():
    return config.OWNER_CHAT_ID or db.get_setting("owner_chat_id")


def owner_only(fn):
    @wraps(fn)
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        oid = await asyncio.to_thread(owner_id)
        if not oid or str(update.effective_chat.id) != str(oid):
            if update.message:
                await update.message.reply_text("هذا البوت خاص. 🔒")
            elif update.callback_query:
                await update.callback_query.answer("هذا البوت خاص.")
            return
        return await fn(update, ctx)
    return wrapper


def _arg_int(ctx, n=0):
    try:
        return int(ctx.args[n])
    except (IndexError, ValueError):
        return None


def _feedback_markup(items):
    rows = []
    for n, (item_id, title) in enumerate(items, 1):
        short = title[:28] + ("…" if len(title) > 28 else "")
        rows.append([InlineKeyboardButton(f"[{n}] {short}", callback_data="noop"),
                     InlineKeyboardButton("👍", callback_data=f"fb:{item_id}:1"),
                     InlineKeyboardButton("👎", callback_data=f"fb:{item_id}:-1")])
    return InlineKeyboardMarkup(rows)


# ---------- running agents ----------
async def run_agents(app: Application, agent_ids=None, use_batch=False, send_at=None, edition_kind="extra"):
    chat = await asyncio.to_thread(owner_id)
    if not chat:
        log.warning("no owner yet; send /start to the bot first")
        return "no_owner"
    if RUN_LOCK.locked():
        await send(app.bot, chat, "⏳ الوكلاء يعملون الآن بالفعل، ستصلك النتيجة عند الانتهاء.")
        return "running"
    async with RUN_LOCK:
        try:
            result = await asyncio.to_thread(agent_mod.run_all, agent_ids, use_batch, edition_kind)
        except Exception as e:
            log.exception("run failed")
            await send(app.bot, chat, f"⚠️ تعذر تشغيل الوكلاء: {str(e)[:300]}")
            return "failed"
    if result.get("edition_id") and (config.ELEVENLABS_API_KEY or config.GEMINI_API_KEY):
        async def prebuild():   # make the episode audio now, so ▶ plays instantly
            try:
                await web._make_audio("edition", result["edition_id"])
            except Exception as e:
                log.warning("episode audio prebuild failed: %s", e)
        if send_at:
            await prebuild()          # nightly: ready before the morning message
        else:
            app.create_task(prebuild())
    if send_at:  # nightly run: hold the message until the chosen morning time
        wait = (send_at - datetime.now(TZ)).total_seconds()
        if wait > 0:
            await asyncio.sleep(wait)
    await send_edition(app, chat, result, edition_kind)
    for s in result["suggestions"]:
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("➕ تابِع القناة", callback_data=f"ch:add:{s['agent']['id']}:{s['channel_id']}"),
            InlineKeyboardButton("لا، شكراً", callback_data="ch:no")]])
        await app.bot.send_message(
            chat_id=chat, reply_markup=kb,
            text=f"💡 قناة «{s['title']}» قدمت {s['n']} فيديوهات عالية القيمة لوكيل «{s['agent']['name']}». "
                 "هل تريد متابعتها مباشرة؟")
    return "done"


async def send_edition(app, chat, result, kind):
    """One Telegram message per run: the day's brief, the topics covered, and a button to the app."""
    now = datetime.now(TZ)
    title = ("📬 ملخص اليوم" if kind == "daily" else "📬 ملخص إضافي") + f" — {now.day}/{now.month}"
    if not result["digests"]:
        body = "لم يجد الوكلاء محتوى جديداً ذا قيمة هذه المرة."
    else:
        body = result.get("brief") or "\n".join(f"• {d['topic']}" for d in result["digests"])
        n = sum(len(d["items"]) for d in result["digests"])
        body += f"\n\n📚 {len(result['digests'])} مواضيع · {n} مصدراً"
    if result["quiet"]:
        body += "\nℹ️ لا جديد في: " + "، ".join(result["quiet"])
    for note in result["notes"]:
        body += "\n" + note
    markup = None
    if config.APP_URL and result.get("edition_id"):
        markup = InlineKeyboardMarkup([[InlineKeyboardButton(
            "📖 اقرأ واستمع في التطبيق", url=f"{config.APP_URL}/edition/{result['edition_id']}")]])
    await send(app.bot, chat, f"{title}\n\n{body}", markup)


def _digest_time():
    t = db.get_setting("digest_time", config.DEFAULT_DIGEST_TIME)
    h, m = (int(x) for x in t.split(":"))
    return h, m


async def nightly_job(ctx: ContextTypes.DEFAULT_TYPE):
    h, m = await asyncio.to_thread(_digest_time)
    now = datetime.now(TZ)
    send_at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if send_at < now:
        send_at += timedelta(days=1)
    await run_agents(ctx.application, use_batch=config.USE_BATCH, send_at=send_at, edition_kind="daily")


def schedule_daily(app: Application, hhmm: str):
    h, m = (int(x) for x in hhmm.split(":"))
    lead = config.BATCH_LEAD_HOURS if config.USE_BATCH else 0
    start = (datetime(2000, 1, 1, h, m) - timedelta(hours=lead)).time()
    for job in app.job_queue.get_jobs_by_name("daily"):
        job.schedule_removal()
    app.job_queue.run_daily(nightly_job, time=dtime(start.hour, start.minute, tzinfo=TZ), name="daily")
    log.info("agents start at %s, digest delivered at %s (%s)", start.strftime("%H:%M"), hhmm, config.TIMEZONE)


DEFAULT_COST_REPORT_TIME = "08:00"


async def cost_report_job(ctx):
    oid = await asyncio.to_thread(owner_id)
    if not oid:
        return
    try:
        text = await asyncio.to_thread(costs.daily_report)
    except Exception as e:
        log.exception("cost report failed")
        text = f"⚠️ تعذر إعداد تقرير الاستهلاك اليومي: {str(e)[:200]}"
    await send(ctx.bot, int(oid), text)


def schedule_cost_report(app: Application, hhmm: str):
    for job in app.job_queue.get_jobs_by_name("cost_report"):
        job.schedule_removal()
    if hhmm == "off":
        return
    h, m = (int(x) for x in hhmm.split(":"))
    app.job_queue.run_daily(cost_report_job, time=dtime(h, m, tzinfo=TZ), name="cost_report")
    log.info("daily cost report at %s", hhmm)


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
async def cmd_app(update: Update, ctx):
    link = await asyncio.to_thread(web.app_link)
    if not link:
        await update.message.reply_text("التطبيق غير مفعّل بعد: يحتاج نطاقاً عاماً للخدمة في Railway.")
        return
    await update.message.reply_text(
        "📱 تطبيق مدار\n\n"
        f"افتح هذا الرابط في Chrome على جوالك:\n{link}\n\n"
        "ثم من قائمة Chrome (⋮) اختر «إضافة إلى الشاشة الرئيسية» أو «تثبيت التطبيق». "
        "سيظهر كأي تطبيق، ويحفظ مكانك في القراءة والاستماع.\n\n"
        "🔒 الرابط خاص بك، لا تشاركه.", disable_web_page_preview=True)


@owner_only
async def cmd_agents(update: Update, ctx):
    agents = await asyncio.to_thread(db.list_agents)
    lines = []
    for a in agents:
        st = await asyncio.to_thread(db.agent_stats, a["id"])
        state = "✅" if a["active"] else "⏸"
        ch = f" · {len(a['channels'])} قناة" if a["channels"] else ""
        lines.append(f"{state} {a['id']}. {KIND_LABEL[a['kind']]} — {a['name']}\n"
                     f"    تعلّم من {st['done']} مصدراً{ch} · بحث: {', '.join(a['queries'][:3])}…")
    await send(ctx.bot, update.effective_chat.id, "\n\n".join(lines) or "لا يوجد وكلاء. أضف واحداً بـ /add")


@owner_only
async def cmd_add(update: Update, ctx):
    if not ctx.args:
        await update.message.reply_text("اكتب الموضوع، مثال:\n/add التسويق الرقمي\n/add يوتيوب الذكاء الاصطناعي في الأعمال")
        return
    kinds, words = ["youtube", "articles"], list(ctx.args)
    if words[0].lower() in KIND_WORDS:
        kinds = [KIND_WORDS[words.pop(0).lower()]]
    topic = " ".join(words).strip()
    if not topic:
        await update.message.reply_text("اكتب اسم الموضوع بعد نوع الوكيل.")
        return
    await update.message.reply_chat_action(ChatAction.TYPING)
    prompt = (f"سيتم إنشاء وكيل تعلّم يتابع يومياً المحتوى الجديد عن الموضوع: «{topic}».\n"
              "اكتب وصفاً دقيقاً لنطاق الموضوع في سطر، و3 عبارات بحث عربية و3 إنجليزية متنوعة الزوايا "
              "تجلب محتوى عميقاً (محاضرات، مقابلات خبراء، تحليلات) لا محتوى سطحياً.\n"
              '{"description": "...", "queries": ["...", "..."]}')
    try:
        spec = await asyncio.to_thread(llm.ask_json, prompt, "", config.CLAUDE_FAST_MODEL, 800, "add agent")
    except Exception:
        spec = {"description": topic, "queries": [topic]}
    created = []
    for k in kinds:
        suffix = "فيديو" if k == "youtube" else "مقالات"
        created.append(await asyncio.to_thread(
            db.create_agent, f"{topic} — {suffix}", k, spec.get("description", topic),
            spec.get("queries", [topic]), [], "ar,en", topic))
    msg = "✅ تم إنشاء:\n" + "\n".join(f"{a['id']}. {KIND_LABEL[a['kind']]} — {a['name']}" for a in created)
    msg += f"\n\nالنطاق: {spec.get('description', topic)}\nعبارات البحث:\n• " + "\n• ".join(spec.get("queries", []))
    msg += f"\n\nلتعديل البحث: /queries {created[0]['id']} بحث1 | بحث2\nلتشغيله الآن: /run {created[0]['id']}"
    await send(ctx.bot, update.effective_chat.id, msg)


@owner_only
async def cmd_queries(update: Update, ctx):
    aid = _arg_int(ctx)
    queries = [q.strip() for q in " ".join(ctx.args[1:]).split("|") if q.strip()]
    if not aid or not queries:
        await update.message.reply_text("مثال: /queries 3 القيادة التحويلية | transformational leadership")
        return
    await asyncio.to_thread(db.update_agent, aid, queries=queries)
    await update.message.reply_text("✅ تم تحديث عبارات البحث:\n• " + "\n• ".join(queries))


@owner_only
async def cmd_feed(update: Update, ctx):
    aid = _arg_int(ctx)
    url = ctx.args[1] if len(ctx.args) > 1 else ""
    a = await asyncio.to_thread(db.get_agent, aid) if aid else None
    if not a or not url.startswith("http"):
        await update.message.reply_text("مثال: /feed 2 https://example.com/feed")
        return
    await asyncio.to_thread(db.update_agent, aid, feeds=list(dict.fromkeys(a["feeds"] + [url])))
    await update.message.reply_text("✅ أضيفت الخلاصة.")


async def _add_channel(aid, text):
    a = await asyncio.to_thread(db.get_agent, aid)
    if not a or a["kind"] != "youtube":
        raise ValueError("اختر رقم وكيل فيديو، راجع /agents")
    ch = await asyncio.to_thread(youtube.resolve_channel, text)
    chans = [c for c in a["channels"] if c["id"] != ch["id"]] + [ch]
    await asyncio.to_thread(db.update_agent, aid, channels=chans)
    return ch, a


@owner_only
async def cmd_channel(update: Update, ctx):
    aid = _arg_int(ctx)
    if not aid or len(ctx.args) < 2:
        await update.message.reply_text("مثال: /channel 1 https://www.youtube.com/@HarvardBusinessReview")
        return
    try:
        ch, a = await _add_channel(aid, " ".join(ctx.args[1:]))
    except Exception as e:
        await update.message.reply_text(f"⚠️ {e}")
        return
    await update.message.reply_text(f"✅ سيتابع «{a['name']}» كل جديد من قناة «{ch['title']}» مجاناً عبر RSS.")


@owner_only
async def cmd_channels(update: Update, ctx):
    aid = _arg_int(ctx)
    a = await asyncio.to_thread(db.get_agent, aid) if aid else None
    if not a:
        await update.message.reply_text("مثال: /channels 1")
        return
    if not a["channels"]:
        await update.message.reply_text("لا توجد قنوات متابعة لهذا الوكيل بعد. أضف بـ /channel")
        return
    lines = [f"{i}. {c['title']}" for i, c in enumerate(a["channels"], 1)]
    await update.message.reply_text(f"قنوات «{a['name']}»:\n" + "\n".join(lines) + f"\n\nللإزالة: /unchannel {aid} رقم")


@owner_only
async def cmd_unchannel(update: Update, ctx):
    aid, n = _arg_int(ctx), _arg_int(ctx, 1)
    a = await asyncio.to_thread(db.get_agent, aid) if aid else None
    if not a or not n or not (1 <= n <= len(a["channels"])):
        await update.message.reply_text("مثال: /unchannel 1 2")
        return
    removed = a["channels"].pop(n - 1)
    await asyncio.to_thread(db.update_agent, aid, channels=a["channels"])
    await update.message.reply_text(f"🗑 أزيلت قناة «{removed['title']}».")


async def _set_active(update, ctx, active):
    aid = _arg_int(ctx)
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
    aid = _arg_int(ctx)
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
    aid = _arg_int(ctx)
    a = await asyncio.to_thread(db.get_agent, aid) if aid else None
    if not a:
        await update.message.reply_text("مثال: /knowledge 1")
        return
    await send(ctx.bot, update.effective_chat.id, f"🧠 معرفة «{a['name']}»:\n\n{a['knowledge'] or 'لم يتعلم شيئاً بعد.'}")


@owner_only
async def cmd_goal(update: Update, ctx):
    text = " ".join(ctx.args).strip()
    if text:
        await asyncio.to_thread(db.set_setting, "focus_goal", text)
        await update.message.reply_text("🎯 تم تحديث هدف المتابعة. سيختار الوكلاء المصادر ويحللونها في ضوئه من التشغيل القادم.")
        return
    g = await asyncio.to_thread(agent_mod.goal)
    await update.message.reply_text(f"🎯 هدف المتابعة الحالي:\n{g}\n\nلتغييره: /goal ثم النص الجديد")


@owner_only
async def cmd_brain(update: Update, ctx):
    q = " ".join(ctx.args).strip() or None
    d = await asyncio.to_thread(brain.threads, None, q, 1, 12)
    if not d["threads"]:
        await update.message.reply_text("🧠 العقل فارغ حتى الآن." if not q else f"🧠 لا شيء في العقل عن «{q}».")
        return
    lines = [f"🧠 العقل — {d['total']} قصة" + (f" عن «{q}»" if q else "") + ":\n"]
    for t in d["threads"]:
        lines.append(f"• {t['title']} ({t['topic']})\n  {t['points']} نقطة · {t['sources']} مصدر · "
                     f"{t['confirmed']} مؤكدة رسمياً · آخر تحديث {t['updated_at']:%Y-%m-%d}")
    link = await asyncio.to_thread(web.app_link)
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("🧠 افتح العقل في التطبيق", url=link.replace("?", "brain?", 1) if "?" in link else link + "brain")]]) if link else None
    await send(ctx.bot, update.effective_chat.id, "\n".join(lines), markup)


@owner_only
async def cmd_export(update: Update, ctx):
    data = await asyncio.to_thread(brain.export_zip)
    await ctx.bot.send_document(update.effective_chat.id, document=data, filename="مدار-العقل.zip",
                                caption="🧠 العقل بصيغة Obsidian: فكّ الضغط وضع مجلد «مدار» داخل خزنتك.")


@owner_only
async def cmd_time(update: Update, ctx):
    t = ctx.args[0] if ctx.args else ""
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t):
        await update.message.reply_text("مثال: /time 07:30 (بتوقيت مسقط)")
        return
    t = f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}"
    await asyncio.to_thread(db.set_setting, "digest_time", t)
    schedule_daily(ctx.application, t)
    extra = f" (يبدأ الوكلاء العمل قبلها بـ{config.BATCH_LEAD_HOURS:g} ساعات لتوفير 50% من التكلفة)" if config.USE_BATCH else ""
    await update.message.reply_text(f"⏰ سيصلك الملخص يومياً الساعة {t} بتوقيت {config.TIMEZONE}{extra}.")


@owner_only
async def cmd_run(update: Update, ctx):
    ids = [int(x) for x in ctx.args if x.isdigit()] or None
    await update.message.reply_text("🚀 طلبت ملخصاً إضافياً. يعمل الوكلاء الآن، وتصلك رسالة واحدة عند الانتهاء خلال دقائق.")
    ctx.application.create_task(run_agents(ctx.application, ids, edition_kind="extra"))


@owner_only
async def cmd_status(update: Update, ctx):
    agents = await asyncio.to_thread(db.list_agents)
    h, m = await asyncio.to_thread(_digest_time)
    keys = {"Claude": config.ANTHROPIC_API_KEY, "YouTube": config.YOUTUBE_API_KEY, "Gemini": config.GEMINI_API_KEY,
            "TranscriptAPI": config.TRANSCRIPT_API_KEY, "Exa": config.EXA_API_KEY, "Jina": config.JINA_API_KEY,
            "ElevenLabs": config.ELEVENLABS_API_KEY}
    today = await asyncio.to_thread(costs.spent_today)
    lines = [f"⏰ الملخص اليومي: {h:02d}:{m:02d} ({config.TIMEZONE})" + (" · بخصم الدفعات 50%" if config.USE_BATCH else ""),
             f"🤖 الوكلاء: {sum(a['active'] for a in agents)} نشط من {len(agents)} · المواضيع: {len({a['topic'] for a in agents})}",
             "🔑 " + " · ".join(f"{k} {'✅' if v else '—'}" for k, v in keys.items()),
             f"🧠 القراءة: {config.CLAUDE_LEARN_MODEL} · الكتابة: {config.CLAUDE_MAIN_MODEL}",
             f"💰 إنفاق اليوم: {today:.3f}$ من {costs.daily_budget():.2f}$",
             f"📱 التطبيق: {'جاهز — /app' if config.APP_URL else 'غير مفعّل'}",
             "🏃 يعمل الآن" if RUN_LOCK.locked() else "💤 في انتظار الموعد"]
    await update.message.reply_text("\n".join(lines))


@owner_only
async def cmd_cost(update: Update, ctx):
    if ctx.args and ctx.args[0] in ("تفصيل", "details", "تفاصيل"):
        days = int(ctx.args[1]) if len(ctx.args) > 1 and ctx.args[1].isdigit() else 7
        await send(ctx.bot, update.effective_chat.id, await asyncio.to_thread(costs.breakdown, days))
        return
    await send(ctx.bot, update.effective_chat.id, await asyncio.to_thread(costs.report))


@owner_only
async def cmd_costreport(update: Update, ctx):
    t = (ctx.args[0] if ctx.args else "").lower()
    if t in ("off", "إيقاف", "ايقاف"):
        await asyncio.to_thread(db.set_setting, "cost_report_time", "off")
        schedule_cost_report(ctx.application, "off")
        await update.message.reply_text("🔕 أوقفت تقرير الاستهلاك اليومي. لإعادته: /costreport 08:00")
        return
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", t):
        cur = await asyncio.to_thread(db.get_setting, "cost_report_time", DEFAULT_COST_REPORT_TIME)
        state = "موقوف" if cur == "off" else f"يصلك يومياً الساعة {cur}"
        await update.message.reply_text(f"📊 تقرير الاستهلاك اليومي: {state}.\n"
                                        "لتغيير الوقت: /costreport 21:00 · للإيقاف: /costreport off")
        await send(ctx.bot, update.effective_chat.id, await asyncio.to_thread(costs.daily_report))
        return
    t = f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}"
    await asyncio.to_thread(db.set_setting, "cost_report_time", t)
    schedule_cost_report(ctx.application, t)
    await update.message.reply_text(f"📊 سيصلك تقرير الاستهلاك والأرصدة يومياً الساعة {t} بتوقيت {config.TIMEZONE}.")


@owner_only
async def cmd_balance(update: Update, ctx):
    prov = (ctx.args[0].lower() if ctx.args else "")
    try:
        amount = float(ctx.args[1])
    except (IndexError, ValueError):
        amount = None
    if prov not in costs.PROVIDERS or amount is None:
        await update.message.reply_text(
            "سجّل رصيدك الحالي بعد كل شحن، وسأطرح منه ما يُستهلك:\n"
            "/balance anthropic 7.5\n/balance transcriptapi 100   (بالأرصدة)\n/balance exa 10\n/balance gemini 5")
        return
    await asyncio.to_thread(costs.set_balance, prov, amount)
    await update.message.reply_text(f"✅ سُجّل رصيد {costs.PROVIDERS[prov]}: {amount:g}")


@owner_only
async def cmd_budget(update: Update, ctx):
    try:
        v = float(ctx.args[0])
    except (IndexError, ValueError):
        await update.message.reply_text(f"السقف الحالي: {costs.daily_budget():.2f}$ يومياً. للتغيير: /budget 0.6  (0 = بلا سقف)")
        return
    await asyncio.to_thread(db.set_setting, "daily_budget", v)
    await update.message.reply_text(f"✅ السقف اليومي الآن {v:.2f}$." if v > 0 else "✅ أُلغي السقف اليومي.")


_voice_names: dict = {}


def _voice_label(v):
    if v.startswith("eleven:"):
        return _voice_names.get(v, "ElevenLabs")
    return tts.GEMINI_VOICES.get(v, v)


def _voice_menu(cur_voice, voices):
    st = tts.style()
    rows = []
    if config.ELEVENLABS_API_KEY:
        rows.append([InlineKeyboardButton(("✅ " if st == k else "") + n, callback_data=f"vst:{k}")
                     for k, n in (("msa", "فصحى"), ("gulf", "لهجة خليجية"))])
        m = tts.eleven_model()
        rows.append([InlineKeyboardButton(("✅ " if m == k else "") + n, callback_data=f"vm:{k}")
                     for k, n in tts.ELEVEN_MODELS.items()])
    fmt = tts.audio_format()
    rows.append([InlineKeyboardButton(("✅ " if fmt == k else "") + n, callback_data=f"vf:{k}")
                 for k, n in (("dialogue", "🎙️ حوار بين شخصين"), ("solo", "👤 مذيع واحد"))])
    second = tts.second_voice() if tts.audio_format() == "dialogue" else None
    for v, name in voices:
        mark = "①" if v == cur_voice else ("②" if v == second else "🔊")
        rows.append([InlineKeyboardButton(f"{mark} {name}", callback_data=f"vs:{v}")])
    rows.append([InlineKeyboardButton("🔄 أعد توليد الأصوات السابقة بالإعداد الحالي", callback_data="vclear")])
    return InlineKeyboardMarkup(rows)


def _voice_choices():
    voices = []
    if config.ELEVENLABS_API_KEY:
        for v in tts.eleven_voices()[:12]:
            key = f"eleven:{v['id']}"
            sex = {"male": "♂ ", "female": "♀ "}.get(v.get("gender", ""), "")
            _voice_names[key] = sex + v["name"] + (f" — {v['accent']}" if v["accent"] else "")
            voices.append((key, _voice_names[key]))
    else:
        voices = list(tts.GEMINI_VOICES.items())
    return voices


@owner_only
async def cmd_voice(update: Update, ctx):
    try:
        voices = await asyncio.to_thread(_voice_choices)
    except Exception as e:
        await update.message.reply_text(f"⚠️ تعذر جلب الأصوات: {str(e)[:200]}")
        return
    cur = await asyncio.to_thread(tts.current_voice)
    intro = "🔊 صوت القراءة\n\n"
    if config.ELEVENLABS_API_KEY:
        intro += ("هذه الأصوات الموجودة في حسابك على ElevenLabs. لإضافة أصوات خليجية: من موقع ElevenLabs افتح "
                  "Voice Library، ابحث بـ Arabic واختر اللكنة (Gulf / Saudi / Emirati / Kuwaiti)، ثم اضغط Add to my voices.\n\n"
                  "الصفوف الأولى: الأسلوب، ونموذج ElevenLabs، وشكل الاستماع (حوار أو مذيع واحد). "
                  "ثم اضغط أي صوت لتصلك عينة، واعتمده صوتاً أول ① (المضيف) أو ثانياً ② (الخبير في الحوار).\n\n"
                  "للمقارنة العادلة مع المنصة: /say ثم نصك، فيُقرأ حرفياً بالصوت المعتمد دون أي تعديل.")
    else:
        intro += "اضغط أي صوت لتصلك عينة، ثم اعتمد ما يعجبك."
    if not voices:
        intro += "\n\n⚠️ لا توجد أصوات في حسابك بعد. أضف صوتاً من Voice Library ثم أرسل /voice مجدداً."
    await update.message.reply_text(intro, reply_markup=_voice_menu(cur, voices))


@owner_only
async def cmd_say(update: Update, ctx):
    text = update.message.text.partition(" ")[2].strip()
    if not text:
        await update.message.reply_text("اكتب النص بعد الأمر، مثال:\n/say صباح الخير، هذا اختبار للصوت.")
        return
    await update.message.reply_chat_action(ChatAction.RECORD_VOICE)
    try:
        ogg = await asyncio.to_thread(tts.say, text[:3000])
    except Exception as e:
        await update.message.reply_text(f"⚠️ {str(e)[:300]}")
        return
    voice = await asyncio.to_thread(tts.current_voice)
    await ctx.bot.send_voice(chat_id=update.effective_chat.id, voice=ogg,
                             caption=f"{_voice_label(voice)} · {tts.ELEVEN_MODELS.get(tts.eleven_model(), '')}")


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
    aid = _arg_int(ctx)
    question = " ".join(ctx.args[1:])
    if not aid or not question:
        await update.message.reply_text("مثال: /ask 5 ما أهم أخطاء القادة الجدد؟")
        return
    await _answer(update, ctx, question, aid)


@owner_only
async def on_text(update: Update, ctx):
    await _answer(update, ctx, update.message.text)


@owner_only
async def on_button(update: Update, ctx):
    qr = update.callback_query
    data = qr.data or ""
    if data.startswith("fb:"):
        _, item_id, v = data.split(":")
        await asyncio.to_thread(db.set_feedback, int(item_id), int(v))
        await qr.answer("شكراً، سيتعلم الوكيل من تقييمك 👍" if v == "1" else "فهمت، سيتجنب ما يشبهه 👎")
        rows = []
        for row in qr.message.reply_markup.inline_keyboard:
            if row[1].callback_data.split(":")[1] == item_id:
                row = [row[0], InlineKeyboardButton("✅👍" if v == "1" else "👍", callback_data=f"fb:{item_id}:1"),
                       InlineKeyboardButton("✅👎" if v == "-1" else "👎", callback_data=f"fb:{item_id}:-1")]
            rows.append(row)
        try:
            await qr.edit_message_reply_markup(InlineKeyboardMarkup(rows))
        except Exception:
            pass
    elif data.startswith("ch:add:"):
        _, _, aid, cid = data.split(":", 3)
        try:
            ch, a = await _add_channel(int(aid), cid)
            await qr.edit_message_text(f"✅ صار «{a['name']}» يتابع قناة «{ch['title']}».")
        except Exception as e:
            await qr.answer(f"تعذر: {e}"[:190], show_alert=True)
    elif data.startswith("vs:"):
        voice = data[3:]
        if voice not in tts.GEMINI_VOICES and not voice.startswith("eleven:"):
            await qr.answer()
            return
        await qr.answer("جاري تجهيز العينة… ثوانٍ")
        try:
            ogg = await asyncio.to_thread(tts.sample, voice)
        except Exception as e:
            await qr.message.reply_text(f"⚠️ تعذرت العينة: {str(e)[:200]}")
            return
        await ctx.bot.send_voice(chat_id=qr.message.chat_id, voice=ogg, caption=f"{_voice_label(voice)} · {'لهجة خليجية' if tts.style() == 'gulf' else 'فصحى'} · {tts.ELEVEN_MODELS.get(tts.eleven_model(), '')}",
                                 reply_markup=InlineKeyboardMarkup([[
                                     InlineKeyboardButton("① الصوت الأول (المضيف)", callback_data=f"vset:{voice}"),
                                     InlineKeyboardButton("② الصوت الثاني (الخبير)", callback_data=f"vb:{voice}")]]))
    elif data.startswith("vset:"):
        voice = data[5:]
        if voice in tts.GEMINI_VOICES or voice.startswith("eleven:"):
            await asyncio.to_thread(db.set_setting, "tts_voice", voice)
            await qr.answer("تم")
            await qr.message.reply_text(f"✅ الصوت الأول (المضيف، أو المذيع الوحيد): {_voice_label(voice)}.\nيُطبَّق على الملخصات التي لم يُولَّد صوتها بعد.")
    elif data.startswith("vst:"):
        st = data[4:]
        if st in ("msa", "gulf"):
            await asyncio.to_thread(db.set_setting, "tts_style", st)
            await qr.answer("الأسلوب: " + ("لهجة خليجية" if st == "gulf" else "فصحى"))
            try:
                voices = await asyncio.to_thread(_voice_choices)
                cur = await asyncio.to_thread(tts.current_voice)
                await qr.edit_message_reply_markup(_voice_menu(cur, voices))
            except Exception:
                pass
    elif data.startswith("vb:"):
        voice = data[3:]
        await asyncio.to_thread(db.set_setting, "tts_voice_b", voice)
        await qr.answer("تم")
        msg = f"✅ الصوت الثاني (الخبير) في الحوارات: {_voice_label(voice)}."
        first = await asyncio.to_thread(tts.current_voice)
        a, b = _voice_label(first)[:1], _voice_label(voice)[:1]
        if a in "♂♀" and a == b:
            msg += "\n⚠️ الصوتان من الجنس نفسه. للحوار الأوضح اختر صوت رجل وصوت امرأة."
        await qr.message.reply_text(msg)
    elif data.startswith("vf:"):
        f = data[3:]
        if f in ("dialogue", "solo"):
            await asyncio.to_thread(db.set_setting, "audio_format", f)
            await qr.answer("حوار بين شخصين" if f == "dialogue" else "مذيع واحد")
            try:
                voices = await asyncio.to_thread(_voice_choices)
                cur = await asyncio.to_thread(tts.current_voice)
                await qr.edit_message_reply_markup(_voice_menu(cur, voices))
            except Exception:
                pass
    elif data.startswith("vm:"):
        m = data[3:]
        if m in tts.ELEVEN_MODELS:
            await asyncio.to_thread(db.set_setting, "eleven_model", m)
            await qr.answer(f"النموذج: {tts.ELEVEN_MODELS[m]}")
            try:
                voices = await asyncio.to_thread(_voice_choices)
                cur = await asyncio.to_thread(tts.current_voice)
                await qr.edit_message_reply_markup(_voice_menu(cur, voices))
            except Exception:
                pass
    elif data == "vclear":
        await asyncio.to_thread(db.clear_audio)
        await qr.answer("تم")
        await qr.message.reply_text("🔄 حُذفت الأصوات السابقة. سيُولَّد صوت كل ملخص من جديد بالإعداد الحالي عند تشغيله.")
    elif data == "ch:no":
        await qr.edit_message_text("حسناً، لن أقترحها مجدداً.")
    else:
        await qr.answer()


# ---------- app ----------
def build_app():
    app = Application.builder().token(config.TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    for name, fn in [("help", cmd_help), ("app", cmd_app), ("agents", cmd_agents), ("add", cmd_add),
                     ("queries", cmd_queries), ("feed", cmd_feed), ("channel", cmd_channel),
                     ("channels", cmd_channels), ("unchannel", cmd_unchannel), ("pause", cmd_pause),
                     ("resume", cmd_resume), ("remove", cmd_remove), ("knowledge", cmd_knowledge),
                     ("time", cmd_time), ("run", cmd_run), ("status", cmd_status), ("ask", cmd_ask),
                     ("cost", cmd_cost), ("balance", cmd_balance), ("budget", cmd_budget), ("voice", cmd_voice), ("say", cmd_say),
                     ("brain", cmd_brain), ("export", cmd_export), ("goal", cmd_goal), ("costreport", cmd_costreport)]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


async def start_scheduler(app: Application):
    t = await asyncio.to_thread(db.get_setting, "digest_time", config.DEFAULT_DIGEST_TIME)
    schedule_daily(app, t)
    schedule_cost_report(app, await asyncio.to_thread(db.get_setting, "cost_report_time", DEFAULT_COST_REPORT_TIME))

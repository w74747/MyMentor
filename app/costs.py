"""Cost tracking: every paid call is recorded with its price, so the bot can report spend,
estimate the remaining balance and stop when the daily budget is reached."""
import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config, db

log = logging.getLogger(__name__)

# USD per 1M tokens (input, output). Batch API = 50% off for Claude.
CLAUDE = {
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-haiku-5-5": (0.10, 0.50),          # prompts ≤ 100k tokens
    "claude-haiku-5-5>100k": (0.50, 2.50),
}
WEB_SEARCH_USD = 0.01        # per search (Claude web search tool)
EXA_SEARCH_USD = 0.007       # per search with contents (≤10 results)
TRANSCRIPT_CREDIT_USD = 0.005  # $5 / 1,000 credits
EMBED_USD_PER_M = 0.15
JINA_USD_PER_M = 0.05        # only when a key is used; keyless is free


def _gemini_prices(kind):
    intro = date.today() < date(2027, 1, 1)
    if kind == "tts":           # (text in, audio out)
        return (0.5, 9.0) if intro else (1.0, 18.0)
    return (0.75, 3.75) if intro else (1.5, 7.5)


def claude_cost(model, inp, out, batch=False):
    key = model
    if model.startswith("claude-haiku") and inp > 100_000:
        key = model + ">100k"
    pin, pout = CLAUDE.get(key, CLAUDE.get(model, (2.0, 10.0)))
    c = (inp * pin + out * pout) / 1e6
    return c / 2 if batch else c


def record_claude(model, usage, batch=False, note=""):
    if usage is None:
        return
    inp = (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "cache_read_input_tokens", 0) or 0) \
        + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
    out = getattr(usage, "output_tokens", 0) or 0
    searches = 0
    stu = getattr(usage, "server_tool_use", None)
    if stu is not None:
        searches = getattr(stu, "web_search_requests", 0) or 0
    cost = claude_cost(model, inp, out, batch) + searches * WEB_SEARCH_USD
    _safe_add("anthropic", model, inp, out, searches, cost, batch, note)


def record_gemini(model, usage_metadata, kind="text", note=""):
    if usage_metadata is None or not config.GEMINI_PAID:
        inp = getattr(usage_metadata, "prompt_token_count", 0) or 0 if usage_metadata else 0
        out = getattr(usage_metadata, "candidates_token_count", 0) or 0 if usage_metadata else 0
        _safe_add("gemini", model, inp, out, 0, 0.0, False, note + " (free tier)")
        return
    inp = getattr(usage_metadata, "prompt_token_count", 0) or 0
    out = (getattr(usage_metadata, "candidates_token_count", 0) or 0) + \
        (getattr(usage_metadata, "thoughts_token_count", 0) or 0)
    pin, pout = _gemini_prices(kind)
    _safe_add("gemini", model, inp, out, 0, (inp * pin + out * pout) / 1e6, False, note)


def record_embeddings(chars):
    tokens = chars // 3
    cost = tokens * EMBED_USD_PER_M / 1e6 if config.GEMINI_PAID else 0.0
    _safe_add("gemini", config.GEMINI_EMBED_MODEL, tokens, 0, 0, cost, False, "embeddings")


def record_units(provider, units, unit_usd, note=""):
    _safe_add(provider, "", 0, 0, units, units * unit_usd, False, note)


def _safe_add(*args):
    try:
        db.add_usage(*args)
    except Exception as e:  # cost tracking must never break the pipeline
        log.warning("usage record failed: %s", e)


# ---------- budget ----------
def _local_midnight_utc():
    tz = ZoneInfo(config.TIMEZONE)
    now = datetime.now(tz)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def daily_budget():
    try:
        return float(db.get_setting("daily_budget", config.DAILY_BUDGET_USD))
    except (TypeError, ValueError):
        return config.DAILY_BUDGET_USD


def spent_today():
    return float(db.spend_since(_local_midnight_utc())["c"])


def over_budget():
    b = daily_budget()
    return b > 0 and spent_today() >= b


# ---------- balances ----------
PROVIDERS = {"anthropic": "Anthropic (Claude)", "transcriptapi": "TranscriptAPI",
             "exa": "Exa", "gemini": "Gemini", "elevenlabs": "ElevenLabs"}


def mark_out(provider):
    """A provider refused a request for lack of credit (HTTP 402): remembered for the daily report."""
    if not db.get_setting(f"out_of_credit:{provider}"):
        db.set_setting(f"out_of_credit:{provider}", datetime.now(timezone.utc).isoformat())


def clear_out(provider):
    if db.get_setting(f"out_of_credit:{provider}"):
        db.q("DELETE FROM settings WHERE key=%s", (f"out_of_credit:{provider}",))


def is_out(provider, hours=6):
    """True for a few hours after a 402, so the run skips a provider that has no credit left."""
    at = db.get_setting(f"out_of_credit:{provider}")
    return bool(at) and datetime.now(timezone.utc) - datetime.fromisoformat(at) < timedelta(hours=hours)


def set_balance(provider, amount):
    db.set_setting(f"balance:{provider}", amount)
    clear_out(provider)
    db.set_setting(f"balance_at:{provider}", datetime.now(timezone.utc).isoformat())


def remaining(provider):
    """Estimated remaining balance (USD, or credits for TranscriptAPI) since the owner last set it."""
    amount = db.get_setting(f"balance:{provider}")
    at = db.get_setting(f"balance_at:{provider}")
    if amount is None or at is None:
        return None
    s = db.spend_since(datetime.fromisoformat(at), provider)
    if provider == "transcriptapi":
        return float(amount) - float(s["u"])
    return float(amount) - float(s["c"])


def daily_average():
    week = float(db.spend_since(datetime.now(timezone.utc) - timedelta(days=7))["c"])
    first = db.q("SELECT min(ts) AS t FROM usage WHERE ts >= now() - interval '7 days'", one=True)["t"]
    days = max(1.0, (datetime.now(timezone.utc) - first).total_seconds() / 86400) if first else 7.0
    return week / min(days, 7.0)


def report():
    tz = ZoneInfo(config.TIMEZONE)
    today = db.spend_since(_local_midnight_utc())["c"]
    week = db.spend_since(datetime.now(timezone.utc) - timedelta(days=7))["c"]
    month_start = datetime.now(tz).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month = db.spend_since(month_start.astimezone(timezone.utc))["c"]
    avg = daily_average()
    lines = ["💰 تقرير التكلفة (تقديري، محسوب من استهلاك كل طلب)", "",
             f"اليوم: {today:.3f}$  (السقف اليومي: {daily_budget():.2f}$)",
             f"آخر 7 أيام: {week:.2f}$  · المتوسط اليومي: {avg:.3f}$",
             f"هذا الشهر: {month:.2f}$  · المتوقع للشهر كاملاً: {avg * 30:.2f}$", "",
             "حسب المزوّد (آخر 30 يوماً):"]
    rows = db.spend_by_provider("now() - interval '30 days'")
    for r in rows:
        lines.append(_fmt_line(r))
    if not rows:
        lines.append("• لا يوجد استهلاك بعد")
    if config.ELEVENLABS_API_KEY:
        from . import tts
        u = tts.eleven_usage()
        if u and u[1]:
            lines.append(f"🎙️ ElevenLabs: استُخدم {u[0]:,} من {u[1]:,} حرف هذا الشهر (المتبقي {u[1] - u[0]:,})")
    lines += ["", "الرصيد المتبقي التقديري:"]
    any_bal = False
    for p, label in PROVIDERS.items():
        rem = remaining(p)
        if rem is None:
            continue
        any_bal = True
        if p == "transcriptapi":
            lines.append(f"• {label}: {rem:.0f} رصيد")
        else:
            days = f" (يكفي نحو {rem / avg:.0f} يوماً)" if avg > 0 and p == "anthropic" else ""
            lines.append(f"• {label}: {rem:.2f}${days}")
    if not any_bal:
        lines.append("• لم تسجّل أرصدتك بعد. مثال: /balance anthropic 7.5")
    lines += ["", "لتحديث رصيد بعد الشحن: /balance anthropic 20 · /balance transcriptapi 1000",
              "لتغيير السقف اليومي: /budget 0.5"]
    return "\n".join(lines)


def _fmt_line(r):
    extra = ""
    if r["provider"] == "transcriptapi":
        extra = f" · {int(r['units'])} رصيد"
    elif r["provider"] == "elevenlabs":
        extra = f" · {int(r['units']):,} حرف"
    elif r["provider"] == "anthropic" and r["units"]:
        extra = f" · {int(r['units'])} بحث ويب"
    return f"• {PROVIDERS.get(r['provider'], r['provider'])}: {float(r['cost']):.3f}${extra}"


def alerts():
    """Warnings for balances or quotas that are running low."""
    out = []
    for p, label in PROVIDERS.items():
        at = db.get_setting(f"out_of_credit:{p}")
        if at:
            out.append(f"⛔ نفد رصيد {label}: يرفض الطلبات منذ {datetime.fromisoformat(at).astimezone(ZoneInfo(config.TIMEZONE)):%Y-%m-%d %H:%M}. "
                       f"اشحنه ثم سجّله: /balance {p} الرصيد")
    avg = daily_average()
    for p, label in PROVIDERS.items():
        rem = remaining(p)
        if rem is None:
            continue
        if p == "transcriptapi":
            if rem < 50:
                out.append(f"⚠️ رصيد {label} منخفض: {rem:.0f} رصيد متبقٍ")
            continue
        if rem <= 0:
            out.append(f"⛔ رصيد {label} نفد تقريباً ({rem:.2f}$). اشحنه ثم سجّله: /balance {p} المبلغ")
        elif p == "anthropic" and avg > 0 and rem / avg < 7:
            out.append(f"⚠️ رصيد {label} يكفي نحو {rem / avg:.0f} أيام فقط ({rem:.2f}$)")
        elif rem < 1:
            out.append(f"⚠️ رصيد {label} منخفض: {rem:.2f}$")
    if config.ELEVENLABS_API_KEY:
        try:
            from . import tts
            u = tts.eleven_usage()
            if u and u[1] and (u[1] - u[0]) / u[1] < 0.15:
                out.append(f"⚠️ ElevenLabs: بقي {u[1] - u[0]:,} حرف فقط هذا الشهر ({100 * (u[1] - u[0]) / u[1]:.0f}%)")
        except Exception:
            pass
    b = daily_budget()
    if b > 0 and spent_today() >= 0.8 * b:
        out.append(f"⚠️ إنفاق اليوم {spent_today():.2f}$ قارب السقف اليومي {b:.2f}$")
    return out


def daily_report():
    tz = ZoneInfo(config.TIMEZONE)
    now = datetime.now(tz)
    rows = db.spend_by_provider("now() - interval '24 hours'")
    total = sum(float(r["cost"]) for r in rows)
    lines = [f"📊 التقرير اليومي للاستهلاك — {now:%Y-%m-%d}", ""]
    warn = alerts()
    if warn:
        lines += warn + [""]
    lines.append(f"آخر 24 ساعة: {total:.3f}$")
    lines += [_fmt_line(r) for r in rows] or ["• لا يوجد استهلاك"]
    lines.append("")
    body = report().split("\n")
    return "\n".join(lines + body[2:])


TASKS = {
    "select": "اختيار المصادر", "select news": "اختيار الأخبار", "learn": "قراءة المصادر وتلخيصها",
    "learn retry": "قراءة المصادر (إعادة)", "learn merge": "دمج أجزاء المصادر الطويلة",
    "digest+knowledge": "ملخصات المواضيع والمعرفة", "brief": "رسالة اليوم", "brain filing": "العقل: حفظ القصص",
    "brain verify": "العقل: التحقق الرسمي", "dialogue script": "نص الحوار الصوتي", "episode script": "نص النشرة الصوتية",
    "speech script": "نص صوتي", "Q&A": "الإجابة عن أسئلتك", "web search": "بحث ويب عن مصادر",
    "listen video": "الاستماع لفيديو (Gemini)", "dialogue characters": "أحرف الحوار الصوتي", "search": "بحث Exa",
    "transcript": "نصوص الفيديو", "embedding": "الفهرسة والبحث الدلالي",
}


def breakdown(days=7):
    """Spend by task over the last days, most expensive first: shows where savings matter."""
    rows = db.q("""SELECT provider, CASE WHEN note LIKE 'learn%%' THEN split_part(note, ':', 1) ELSE note END AS task,
                   sum(cost_usd) AS cost, count(*) AS n FROM usage WHERE ts >= now() - (%s || ' days')::interval
                   GROUP BY 1, 2 ORDER BY 3 DESC""", (str(days),))
    total = sum(float(r["cost"]) for r in rows) or 0.0
    lines = [f"🔎 الإنفاق حسب المهمة — آخر {days} أيام: {total:.2f}$ (متوسط {total / days:.2f}$ يومياً)", ""]
    for r in rows:
        c = float(r["cost"])
        if c < 0.005:
            continue
        label = TASKS.get((r["task"] or "").strip(), r["task"] or "أخرى")
        lines.append(f"• {label} ({PROVIDERS.get(r['provider'], r['provider'])}): {c:.2f}$ — {100 * c / total:.0f}% · {r['n']} طلب")
    if config.ELEVENLABS_API_KEY:
        lines += ["", "ElevenLabs اشتراك شهري ثابت، وتكلفته لا تظهر هنا."]
    return "\n".join(lines)

"""Text-to-speech for the app: ElevenLabs (main) / Azure / Gemini → MP3 + waveform peaks. Generated only when you first
press play, then stored, so you never pay twice for the same summary."""
import base64
import logging
import re
import subprocess

import numpy as np

from . import config, costs

log = logging.getLogger(__name__)
RATE = 24000
STYLE = ("Read the following Arabic text aloud, fully and exactly as written, in a calm, warm and clear "
         "podcast-narrator voice in correct Modern Standard Arabic, following the diacritics exactly, at a natural pace. "
         "Do not read these instructions.\n\n")


def clean_for_speech(text):
    """Drop links, source lists and reference marks that sound bad when read aloud."""
    lines = []
    for line in text.splitlines():
        if re.match(r"\s*(المصادر|Sources)\s*[:：]?\s*$", line):
            break
        lines.append(line)
    t = "\n".join(lines)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"\[\d+(?:[،,]\s*\d+)*\]", "", t)
    t = re.sub(r"[•\-–—]{1,2}\s", "، ", t)
    t = re.sub(r"[ \t]+", " ", t)
    return t.strip()


def _chunks(text, size=1400):
    """Split for the speech service, keeping paragraph breaks (they become pauses)."""
    pieces = []
    for line in text.split("\n"):
        line = line.strip()
        while len(line) > size:                      # very long paragraph: cut at a sentence end
            cut = max(line.rfind(c, 0, size) for c in ".!؟?،")
            cut = cut + 1 if cut > size // 3 else size
            pieces.append(line[:cut])
            line = line[cut:].strip()
        if line:
            pieces.append(line)
    out, cur = [], ""
    for p in pieces:
        if cur and len(cur) + len(p) > size:
            out.append(cur)
            cur = ""
        cur += p + "\n"
    if cur.strip():
        out.append(cur)
    return out


def _pcm_from(data):
    if isinstance(data, str):
        data = base64.b64decode(data)
    if data[:4] == b"RIFF":  # WAV: skip to the data chunk
        i = data.find(b"data")
        return data[i + 8:] if i != -1 else data[44:]
    return data


AZURE_VOICES = {
    "ar-SA-HamedNeural": "حامد — فصحى (موصى به)",
    "ar-SA-ZariyahNeural": "زارية — فصحى",
    "ar-OM-AbdullahNeural": "عبدالله — فصحى",
    "ar-OM-AyshaNeural": "عائشة — فصحى",
    "ar-AE-HamdanNeural": "حمدان — فصحى",
    "ar-EG-ShakirNeural": "شاكر — فصحى",
    "gemini:Charon": "Gemini (رجالي) — فصحى",
    "gemini:Kore": "Gemini (نسائي) — فصحى",
}

TASHKEEL_RULES = (
    "أنت مُشكِّل ومدقق لغوي محترف تُعِدّ نصوصاً يقرؤها مذيع نشرة أو بودكاست بالفصحى. "
    "شكّل النص التالي تشكيلاً تاماً صحيحاً:\n"
    "- ضع الحركات على حروف كل كلمة بما يضبط بنيتها، مع الشدة والتنوين وهمزات القطع والوصل.\n"
    "- اضبط أواخر الكلمات وفق الإعراب الصحيح، وراجع كل حالة إعراب قبل كتابتها.\n"
    "- عند نهاية كل جملة أو عند الوقف قبل الفاصلة الطويلة، ضع السكون على آخر الكلمة كما يقف القارئ المحترف.\n"
    "- حوّل الأرقام إلى كلمات مشكّلة بصيغتها النحوية الصحيحة (العدد والمعدود)، والرموز مثل % و$ إلى كلمات.\n"
    "- اكتب الأسماء والمصطلحات الأجنبية بحروف عربية كما تُلفظ بالإنجليزية (مثل: أُو إِي سِي دِي).\n"
    "- لا تغيّر أي كلمة ولا ترتيبها، ولا تحذف ولا تضف أي معلومة.\n"
    "- إن طالت الجملة جداً فأضف فاصلة حيث يتنفس القارئ، دون تغيير الكلمات.\n"
    "أعد النص المشكّل فقط، دون أي مقدمة أو تعليق أو رموز تنسيق.")


LIGHT_RULES = (
    "جهّز النص التالي ليُقرأ بصوت مذيع بودكاست بالفصحى. لا تغيّر الكلمات ولا المعنى ولا الترتيب، ولا تضف التشكيل، "
    "إلا على كلمة قد يُخطأ في نطقها فعلاً. فقط: اكتب الأرقام والنسب والرموز كلمات كما تُنطق بصيغتها الصحيحة، "
    "واكتب الأسماء والمصطلحات الأجنبية بحروف عربية كما تُلفظ، واحذف الرموز والتنسيق. أعد النص الجاهز فقط.")
GULF_RULES = (
    "أعد كتابة النص التالي بلهجة خليجية محكية طبيعية كما يتكلمها مذيع بودكاست خليجي مثقف، بجمل قصيرة، "
    "دون مبالغة أو كلمات عامية غريبة. حافظ على كل المعلومات والأرقام والأسماء وترتيبها ولا تضف شيئاً. "
    "اكتب الأرقام كلمات كما تُنطق، والمصطلحات الأجنبية بحروف عربية كما تُلفظ. أعد النص الجاهز فقط.")


def style():
    from . import db
    return db.get_setting("tts_style") or "msa"


def make_script(text, voice=None):
    """Prepare text for the ear. ElevenLabs/Gemini read plain Arabic well from context, so they get light
    preparation (spoken numbers, foreign names) — or Gulf dialect if chosen; Azure gets full diacritics."""
    from concurrent.futures import ThreadPoolExecutor
    from . import llm
    voice = voice or current_voice()
    if voice.startswith("eleven:") or voice.startswith("gemini:"):
        rules, model = (GULF_RULES if style() == "gulf" else LIGHT_RULES), config.CLAUDE_FAST_MODEL
    else:
        rules, model = TASHKEEL_RULES, config.SPEECH_SCRIPT_MODEL
    parts, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) > 2000 and cur:
            parts.append(cur)
            cur = ""
        cur += para + "\n"
    if cur.strip():
        parts.append(cur)

    def one(part):
        try:
            return llm.ask(f"{rules}\n\n<text>\n{part}\n</text>", model=model, max_tokens=8000, note="speech script")
        except Exception as e:
            log.warning("speech script failed, reading original: %s", e)
            return part
    with ThreadPoolExecutor(max_workers=4) as pool:
        return "\n\n".join(pool.map(one, parts))


def provider():
    if config.ELEVENLABS_API_KEY:
        return "eleven"
    return "azure" if config.AZURE_SPEECH_KEY else "gemini"


def current_voice():
    from . import db
    v = db.get_setting("tts_voice")
    if v and (not v.startswith("eleven:") or config.ELEVENLABS_API_KEY):
        return v
    if provider() == "eleven":
        voices = eleven_voices()
        if voices:
            return f"eleven:{voices[0]['id']}"
    if provider() == "azure":
        return config.AZURE_VOICE
    return f"gemini:{config.TTS_VOICE}"


azure_voice = current_voice   # backwards compatible name


# ---------- ElevenLabs ----------
_EL = "https://api.elevenlabs.io"


def _el_headers():
    return {"xi-api-key": config.ELEVENLABS_API_KEY}


def eleven_voices():
    """Voices in the owner's ElevenLabs account ("My Voices"), Arabic first."""
    import httpx
    r = httpx.get(f"{_EL}/v2/voices", headers=_el_headers(), params={"page_size": 100}, timeout=30)
    r.raise_for_status()
    out = []
    for v in r.json().get("voices", []):
        langs = {(x.get("language") or "") for x in v.get("verified_languages") or []}
        labels = v.get("labels") or {}
        arabic = "ar" in langs or "arabic" in (labels.get("language", "") + labels.get("accent", "") + v.get("name", "")).lower()
        out.append({"id": v["voice_id"], "name": v.get("name", ""), "arabic": arabic,
                    "accent": labels.get("accent", "")})
    out.sort(key=lambda x: not x["arabic"])
    return out


def eleven_usage():
    """(used, limit, reset_unix) characters on the ElevenLabs plan, or None."""
    import httpx
    try:
        r = httpx.get(f"{_EL}/v1/user/subscription", headers=_el_headers(), timeout=20)
        r.raise_for_status()
        j = r.json()
        return j.get("character_count"), j.get("character_limit"), j.get("next_character_count_reset_unix")
    except Exception as e:
        log.info("eleven usage unavailable: %s", e)
        return None


def _mp3_to_pcm(mp3):
    p = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-ar", str(RATE), "-ac", "1",
                        "pipe:1"], input=mp3, capture_output=True, check=True)
    return p.stdout


def _speak_eleven(chunk, voice_id, prev="", nxt=""):
    import httpx
    body = {"text": chunk, "model_id": config.ELEVEN_MODEL,
            "voice_settings": {"stability": 0.55, "similarity_boost": 0.8, "style": 0.15, "use_speaker_boost": True}}
    if prev:
        body["previous_text"] = prev[-500:]
    if nxt:
        body["next_text"] = nxt[:500]
    r = httpx.post(f"{_EL}/v1/text-to-speech/{voice_id}", headers=_el_headers(), json=body, timeout=180)
    if r.status_code == 401:
        raise RuntimeError("مفتاح ElevenLabs غير صالح (401). تحقق من ELEVENLABS_API_KEY.")
    if r.status_code == 402 or "quota" in r.text.lower():
        raise RuntimeError("نفد رصيد الأحرف في ElevenLabs لهذا الشهر.")
    r.raise_for_status()
    costs.record_units("elevenlabs", len(chunk), 0.0, "tts characters")
    return _mp3_to_pcm(r.content)


def _speak_azure(chunk, voice=None):
    import html as _html
    import httpx
    voice = voice or azure_voice()
    lang = "-".join(voice.split("-")[:2])
    paras = [p.strip() for p in chunk.split("\n") if p.strip()]
    body = "<break time='550ms'/>".join(_html.escape(p) for p in paras)
    ssml = (f"<speak version='1.0' xml:lang='{lang}'><voice name='{voice}'>"
            f"<prosody rate='-6%'>{body}</prosody></voice></speak>")
    r = httpx.post(
        f"https://{config.AZURE_SPEECH_REGION}.tts.speech.microsoft.com/cognitiveservices/v1",
        content=ssml.encode("utf-8"), timeout=120,
        headers={"Ocp-Apim-Subscription-Key": config.AZURE_SPEECH_KEY,
                 "Content-Type": "application/ssml+xml; charset=utf-8",
                 "X-Microsoft-OutputFormat": "raw-24khz-16bit-mono-pcm", "User-Agent": "MyMentor"})
    if r.status_code == 401:
        raise RuntimeError("مفتاح Azure Speech غير صالح (401). تحقق من AZURE_SPEECH_KEY و AZURE_SPEECH_REGION.")
    r.raise_for_status()
    costs.record_units("azure-speech", len(chunk), 0.0, "tts characters")
    return r.content


def _speak(chunk, voice=None, prev="", nxt=""):
    voice = voice or current_voice()
    try:
        if voice.startswith("eleven:"):
            return _speak_eleven(chunk, voice.split(":", 1)[1], prev, nxt)
        if voice.startswith("gemini:"):
            return _speak_gemini(chunk, voice.split(":", 1)[1])
        return _speak_azure(chunk, voice)
    except Exception as e:
        log.warning("tts %s failed (%s); trying fallback", voice, e)
        if config.AZURE_SPEECH_KEY and not voice.startswith("ar-"):
            return _speak_azure(chunk, config.AZURE_VOICE)
        if config.GEMINI_API_KEY and not voice.startswith("gemini:"):
            return _speak_gemini(chunk)
        raise


SAMPLE = ("صباح الخير. أهم ما تعلمناه اليوم: الاقتصاد العالمي يتحسن، لكن هوامش الأمان ما زالت ضعيفة، "
          "والقائد الناجح يبني الثقة بالوضوح قبل الحماس. خطوة اليوم: حدد ثلاث أولويات فقط، والتزم بها.")


def sample(voice):
    """A short sample as a voice message (ogg/opus), used to pick a voice."""
    pcm = _speak(make_script(SAMPLE, voice), voice)
    p = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0",
                        "-c:a", "libopus", "-b:a", "32k", "-f", "ogg", "pipe:1"], input=pcm, capture_output=True, check=True)
    return p.stdout


def _speak_gemini(chunk, voice_name=None):
    from google import genai
    from google.genai import types
    g = genai.Client(api_key=config.GEMINI_API_KEY, http_options=types.HttpOptions(timeout=180000))
    try:
        resp = g.models.generate_content(
            model=config.TTS_MODEL, contents=STYLE + chunk,
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name or config.TTS_VOICE)))))
        costs.record_gemini(config.TTS_MODEL, resp.usage_metadata, kind="tts", note="tts")
        return _pcm_from(resp.candidates[0].content.parts[0].inline_data.data)
    except Exception as e:  # newer models may only be served through the Interactions API
        log.info("generate_content TTS failed (%s); trying interactions API", e)
        it = g.interactions.create(
            model=config.TTS_MODEL,
            input=[{"type": "user_input", "content": [{"type": "text", "text": STYLE + chunk}]}],
            response_format={"type": "audio"},
            generation_config={"speech_config": [{"voice": voice_name or config.TTS_VOICE}]})
        costs.record_gemini(config.TTS_MODEL, getattr(it, "usage", None), kind="tts", note="tts")
        return _pcm_from(it.output_audio.data)


def peaks_from(samples, bars=160):
    if len(samples) == 0:
        return [0] * bars
    a = np.abs(samples.astype(np.float32))
    edges = np.linspace(0, len(a), bars + 1).astype(int)
    vals = np.array([a[edges[i]:edges[i + 1]].max() if edges[i + 1] > edges[i] else 0 for i in range(bars)])
    top = np.percentile(vals, 98) or 1
    return [round(float(min(v / top, 1.0)), 3) for v in vals]


def to_mp3(pcm):
    p = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0",
         "-codec:a", "libmp3lame", "-b:a", "48k", "-f", "mp3", "pipe:1"],
        input=pcm, capture_output=True, check=True)
    return p.stdout


def synthesize(text):
    """Return (mp3_bytes, duration_seconds, peaks)."""
    from concurrent.futures import ThreadPoolExecutor
    if not (config.ELEVENLABS_API_KEY or config.AZURE_SPEECH_KEY or config.GEMINI_API_KEY):
        raise RuntimeError("لا يوجد مزوّد صوت: أضف ELEVENLABS_API_KEY")
    voice = current_voice()
    text = make_script(clean_for_speech(text), voice)
    if voice.startswith("eleven:"):
        # sequential, each chunk told what comes before/after → one continuous, consistent narration
        chunks = _chunks(text, size=2400)
        pcm = b"".join(_speak(c, voice, chunks[i - 1] if i else "", chunks[i + 1] if i + 1 < len(chunks) else "")
                       for i, c in enumerate(chunks))
    else:
        with ThreadPoolExecutor(max_workers=4) as pool:      # chunks in parallel, joined in order
            pcm = b"".join(pool.map(lambda c: _speak(c, voice), _chunks(text)))
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
    return to_mp3(pcm), len(samples) / RATE, peaks_from(samples)


def mp3_to_voice(mp3):
    """Opus/OGG: the format WhatsApp uses for voice messages (and ~3x smaller)."""
    p = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", "32k",
                        "-ac", "1", "-f", "ogg", "pipe:1"], input=mp3, capture_output=True, check=True)
    return p.stdout


def edition_script(e):
    """The day's audio: a ~4-minute podcast-style episode written from the brief and topic digests."""
    from . import llm
    body = (e["brief"] or "") + "\n\n" + "\n\n".join(f"### {d['topic']}\n{d['text']}" for d in e["digests"])
    try:
        return llm.ask(
            "اكتب نص حلقة صوتية قصيرة بأسلوب بودكاست يومي اسمه «مرشدي»، مدتها نحو 4 دقائق (450 إلى 550 كلمة)، "
            "يقرؤها مذيع واحد بالفصحى السلسة: تحية قصيرة، ثم أهم الدروس من كل موضوع بترتيب منطقي وانتقالات طبيعية بين "
            "المواضيع، ثم «خطوة اليوم» وختام قصير. لا روابط ولا أرقام مصادر ولا عناوين ولا رموز، فقط الكلام المنطوق.\n\n"
            f"<material>\n{body[:30000]}\n</material>", model=config.CLAUDE_MAIN_MODEL, max_tokens=2500, note="episode script")
    except Exception as ex:
        log.warning("episode script failed: %s", ex)
        return body

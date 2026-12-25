"""Text-to-speech for the app: ElevenLabs (main) / Gemini (fallback) → MP3 + waveform peaks. Generated only when you first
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
    lines, in_sources = [], False
    for line in text.splitlines():
        if re.match(r"\s*(المصادر|مصادر رسمية وموثوقة|المصادر الرسمية|Sources)\b.*[:：]?\s*$", line) and len(line) < 40:
            in_sources = True               # skip the source list, but keep reading: an edition has several digests
            continue
        if in_sources:
            if not line.strip() or re.match(r"\s*(\[|•|-|–|\d+[.)]|http)", line) or "http" in line:
                continue
            in_sources = False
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


GEMINI_VOICES = {
    "gemini:Charon": "Gemini (رجالي) — احتياطي",
    "gemini:Kore": "Gemini (نسائي) — احتياطي",
}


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
    preparation (spoken numbers, foreign names) — or Gulf dialect if chosen."""
    from concurrent.futures import ThreadPoolExecutor
    from . import llm
    if style() == "gulf":
        rules, model = GULF_RULES, config.CLAUDE_MAIN_MODEL
    else:
        rules, model = LIGHT_RULES, config.CLAUDE_FAST_MODEL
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
    return "eleven" if config.ELEVENLABS_API_KEY else "gemini"


def current_voice():
    from . import db
    v = db.get_setting("tts_voice")
    if v and (v.startswith("gemini:") or (v.startswith("eleven:") and config.ELEVENLABS_API_KEY)):
        return v
    if provider() == "eleven":
        voices = eleven_voices()
        if voices:
            return f"eleven:{voices[0]['id']}"
    return f"gemini:{config.TTS_VOICE}"


# ---------- ElevenLabs ----------
_EL = "https://api.elevenlabs.io"


def _el_headers():
    return {"xi-api-key": config.ELEVENLABS_API_KEY}


def _el_error(r):
    """Readable reason from an ElevenLabs error response (e.g. a key missing a permission)."""
    try:
        d = r.json().get("detail")
        msg = d.get("message") if isinstance(d, dict) else str(d)
    except Exception:
        msg = r.text[:200]
    return f"ElevenLabs {r.status_code}: {msg}"


def eleven_voices():
    """Voices in the owner's ElevenLabs account ("My Voices"), Arabic first."""
    import httpx
    r = httpx.get(f"{_EL}/v2/voices", headers=_el_headers(), params={"page_size": 100}, timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(_el_error(r))
    out = []
    for v in r.json().get("voices", []):
        langs = {(x.get("language") or "") for x in v.get("verified_languages") or []}
        labels = v.get("labels") or {}
        arabic = "ar" in langs or "arabic" in (labels.get("language", "") + labels.get("accent", "") + v.get("name", "")).lower()
        out.append({"id": v["voice_id"], "name": v.get("name", ""), "arabic": arabic,
                    "accent": labels.get("accent", ""), "gender": (labels.get("gender") or "").lower()})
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


SEED = 7  # same seed every time → steadier accent and delivery

ELEVEN_MODELS = {"eleven_v4": "Eleven v4 (الأحدث)", "eleven_v3": "Eleven v3", "eleven_multilingual_v2": "Multilingual v2"}


def eleven_model():
    from . import db
    return db.get_setting("eleven_model") or config.ELEVEN_MODEL


def _speak_eleven(chunk, voice_id, prev="", nxt=""):
    import httpx
    model = eleven_model()
    # no voice_settings: use the voice's own saved settings, exactly like the ElevenLabs app does
    body = {"text": chunk, "model_id": model, "seed": SEED}
    if model != "eleven_multilingual_v2":
        body["language_code"] = "ar"
    if model == "eleven_multilingual_v2":       # continuity hints (newer models read long text in one go)
        if prev:
            body["previous_text"] = prev[-500:]
        if nxt:
            body["next_text"] = nxt[:500]
    r = httpx.post(f"{_EL}/v1/text-to-speech/{voice_id}", headers=_el_headers(), json=body, timeout=180)
    if r.status_code >= 400:
        log.warning("elevenlabs tts error: %s", r.text[:500])
        raise RuntimeError(_el_error(r))
    costs.record_units("elevenlabs", len(chunk), 0.0, "tts characters")
    return _mp3_to_pcm(r.content)


def _speak(chunk, voice=None, prev="", nxt=""):
    voice = voice or current_voice()
    try:
        if voice.startswith("eleven:"):
            return _speak_eleven(chunk, voice.split(":", 1)[1], prev, nxt)
        return _speak_gemini(chunk, voice.split(":", 1)[1] if ":" in voice else None)
    except Exception as e:
        log.warning("tts %s failed (%s); trying fallback", voice, e)
        if config.GEMINI_API_KEY and not voice.startswith("gemini:"):
            try:
                return _speak_gemini(chunk)
            except Exception as e2:
                log.warning("gemini fallback failed too: %s", e2)
        raise


SAMPLE = ("صباح الخير، ومرحباً بكم في مدار. يتوقع صندوق النقد الدولي تحسناً في نمو الاقتصاد العالمي هذا العام، "
          "لكنه ينبّه إلى أن هوامش الأمان المالي ما زالت ضعيفة، وهذا ما يستحق المتابعة في الأشهر المقبلة.")


def to_voice_note(pcm):
    p = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0",
                        "-c:a", "libopus", "-b:a", "48k", "-f", "ogg", "pipe:1"], input=pcm, capture_output=True, check=True)
    return p.stdout


def say(text, voice=None):
    """Speak the owner's text exactly as written (no rewriting) — for a fair comparison with the ElevenLabs app."""
    return to_voice_note(_speak(text, voice or current_voice()))


def sample(voice):
    """A short sample as a voice message (ogg/opus), used to pick a voice."""
    pcm = _speak(make_script(SAMPLE, voice), voice)
    p = subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0",
                        "-c:a", "libopus", "-b:a", "32k", "-f", "ogg", "pipe:1"], input=pcm, capture_output=True, check=True)
    return p.stdout


def _speak_gemini(chunk, voice_name=None):
    from google import genai
    from google.genai import types
    g = genai.Client(api_key=config.GEMINI_API_KEY,
                     http_options=types.HttpOptions(timeout=180000, api_version="v1beta"))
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


def audio_format():
    from . import db
    return db.get_setting("audio_format") or "dialogue"


def second_voice():
    """The second speaker for dialogues: the chosen one, or another voice from the account."""
    from . import db
    v = db.get_setting("tts_voice_b")
    first = current_voice()
    if v and v != first and (v.startswith("gemini:") or config.ELEVENLABS_API_KEY):
        return v
    if config.ELEVENLABS_API_KEY:
        voices = eleven_voices()
        g1 = next((x["gender"] for x in voices if f"eleven:{x['id']}" == first), "")
        others = [x for x in voices if f"eleven:{x['id']}" != first]
        opposite = [x for x in others if x["gender"] and g1 and x["gender"] != g1]
        for x in opposite + others:            # a woman with a man (or the reverse) when genders are known
            return f"eleven:{x['id']}"
    return "gemini:Kore" if first != "gemini:Kore" else "gemini:Charon"


DIALOGUE_WORDS = {"edition": 700, "digest": 450, "item": 350}


def dialogue_script(material, kind):
    """A lively two-host conversation (A = host who asks and links ideas, B = expert who explains)."""
    from . import llm
    words = DIALOGUE_WORDS.get(kind, 400)
    tone = ("بلهجة خليجية مهذبة كما يتحدث بها المذيعون المحترفون في البرامج الحوارية الرصينة" if style() == "gulf"
            else "بالفصحى المعاصرة الرصينة كما في البرامج الحوارية الإخبارية المحترفة")
    prompt = (
        "حوّل المادة التالية إلى حلقة من برنامج «مدار» الصوتي: نقاش تحليلي احترافي بين اثنين:\n"
        "A: المحاور — يقدّم المحاور بإيجاز، ويطرح أسئلة دقيقة ومباشرة، ويطلب الأرقام والمصادر، ويربط بين المحاور.\n"
        "B: المحلل — يشرح بدقة ورصانة، ويستند إلى الأرقام والتواريخ، ويفرّق بوضوح بين الحقيقة المؤكدة والرأي والتقدير.\n\n"
        f"الطول نحو {words} كلمة. الأسلوب {tone}: هادئ وواثق ومنظم، بلا مبالغة ولا مجاملات ولا تعجب ولا مزاح، "
        "ولا عبارات حشو مثل «سؤال رائع» أو «هذا مدهش». ابدأ بتقديم قصير لمحاور الحلقة.\n"
        "حين تذكر المادة أن معلومة أكدها مصدر رسمي أو موثوق، اذكر الجهة شفهياً عند الاستشهاد (مثل: «بحسب بيانات البنك الدولي»)، "
        "وإن ذكر المصدر الرسمي رقماً مختلفاً فناقش الفرق. وحين تكون المعلومة تطوراً لقصة سبق تناولها، "
        "اذكر ذلك مع توقيته («تناولنا في حلقة سابقة...») وحلّل ما الذي تغيّر ودلالته.\n"
        "لا نصائح ولا دروس مستفادة ولا خطوات عملية ولا «خطوة اليوم». اختم بخلاصة تحليلية موجزة يقدّمها المحلل: "
        "ما الذي تغيّر، وما الذي يستحق المتابعة، ثم جملة ختام قصيرة من المحاور.\n"
        f"قواعد صارمة: كل السطور، لكلا المتحدثَين ومن أول الحلقة لآخرها، {tone} نفسه دون أي خلط بين اللهجات أو مع العامية. "
        "لا تضف أي معلومة غير موجودة في المادة. لا يذكر أحدهما اسم الآخر. لا روابط ولا أرقام مصادر. "
        "اكتب الأرقام كلمات كما تُنطق، والمصطلحات الأجنبية بحروف عربية كما تُلفظ. "
        "كل سطر يبدأ بـ «A:» أو «B:» ثم الكلام فقط، دون أي عناوين أو وصف أو مؤثرات.\n\n"
        f"<material>\n{material[:30000]}\n</material>")
    out = llm.ask(prompt, model=config.CLAUDE_MAIN_MODEL, max_tokens=6000, note="dialogue script")
    turns = []
    for line in out.splitlines():
        m = re.match(r"^\s*\**\s*([AB])\s*\**\s*[:：]\s*(.+)$", line.strip())
        if not m:
            continue
        who, text = m.group(1), re.sub(r"[*_#]+", "", m.group(2)).strip()
        if turns and turns[-1][0] == who:
            turns[-1] = (who, turns[-1][1] + " " + text)
        else:
            turns.append((who, text))
    return turns


# Arabic speech runs at roughly 12–15 characters a second. A dialogue request that comes back far shorter than its
# text was cut off by the model (it happens now and then with long multi-speaker requests), so it is redone.
CHARS_PER_SECOND = 14
MIN_AUDIO_RATIO = 0.55
GROUP_CHARS = 1200


def _pcm_seconds(pcm):
    return len(pcm) / 2 / RATE


def _dialogue_eleven(turns, voices):
    """Text-to-Dialogue in groups of ~1,200 characters of turns (the API takes up to 2,000), each request linked to
    the previous ones, Arabic fixed, same seed → one consistent conversation. Every group's audio is checked against
    the length of its text: a group that comes back cut short is redone once, then read turn by turn."""
    import httpx
    model = eleven_model() if eleven_model() != "eleven_multilingual_v2" else "eleven_v4"
    groups, cur, size = [], [], 0
    for who, line in turns:
        if cur and size + len(line) > GROUP_CHARS:
            groups.append(cur)
            cur, size = [], 0
        cur.append((who, line[:1900]))
        size += len(line)
    if cur:
        groups.append(cur)
    pcm, ids = [], []
    for n, g in enumerate(groups, 1):
        chars = sum(len(t) for _, t in g)
        expected = chars / CHARS_PER_SECOND
        got = b""
        for attempt in (1, 2):
            body = {"inputs": [{"text": t, "voice_id": voices[w].split(":", 1)[1]} for w, t in g],
                    "model_id": model, "language_code": "ar", "seed": SEED + attempt - 1}
            if ids:
                body["previous_request_ids"] = ids[-3:]
            r = httpx.post(f"{_EL}/v1/text-to-dialogue", headers=_el_headers(), json=body, timeout=300)
            if r.status_code >= 400:
                raise RuntimeError(_el_error(r))
            costs.record_units("elevenlabs", chars, 0.0, "dialogue characters")
            got = _mp3_to_pcm(r.content)
            secs = _pcm_seconds(got)
            log.info("dialogue group %d/%d: %d chars → %.0fs of audio (expected ~%.0fs, attempt %d)",
                     n, len(groups), chars, secs, expected, attempt)
            if secs >= MIN_AUDIO_RATIO * expected:
                if r.headers.get("request-id"):
                    ids.append(r.headers["request-id"])
                break
            log.warning("dialogue group %d came back cut short (%.0fs for ~%.0fs)", n, secs, expected)
            got = b""
        if not got:                     # still short: read this group's turns one by one, each in its own voice
            parts = []
            for who, line in g:
                parts.append(_speak(line, voices[who]))
                parts.append(_silence(280))
            got = b"".join(parts)
            log.info("dialogue group %d read turn by turn: %.0fs", n, _pcm_seconds(got))
        pcm.append(got)
        pcm.append(_silence(250))
    return b"".join(pcm)


def _silence(ms):
    return b"\x00\x00" * int(RATE * ms / 1000)


def synthesize(text, kind="item"):
    """Return (mp3_bytes, duration_seconds, peaks). Two-host dialogue by default; single narrator otherwise."""
    from concurrent.futures import ThreadPoolExecutor
    if not (config.ELEVENLABS_API_KEY or config.GEMINI_API_KEY):
        raise RuntimeError("لا يوجد مزوّد صوت: أضف ELEVENLABS_API_KEY")
    voice = current_voice()
    material = clean_for_speech(text)
    pcm = b""
    if audio_format() == "dialogue":
        try:
            turns = dialogue_script(material, kind)
        except Exception as e:
            log.warning("dialogue script failed: %s", e)
            turns = []
        log.info("dialogue script (%s): %d turns, %d characters", kind, len(turns), sum(len(t) for _, t in turns))
        if len(turns) >= 4:
            voices = {"A": voice, "B": second_voice()}
            if voices["A"].startswith("eleven:") and voices["B"].startswith("eleven:"):
                try:
                    pcm = _dialogue_eleven(turns, voices)
                except Exception as e:
                    log.warning("text-to-dialogue failed, reading turn by turn: %s", e)
            if not pcm:
                parts = []
                for who, line in turns:            # fallback: in order, each speaker with their own voice
                    parts.append(_speak(line, voices[who]))
                    parts.append(_silence(280))
                pcm = b"".join(parts)
    if not pcm:                                 # single narrator
        if kind == "edition":
            material = edition_script({"brief": material, "digests": []})
        script = make_script(material, voice)
        if voice.startswith("eleven:"):
            chunks = _chunks(script, size=4500 if eleven_model() != "eleven_multilingual_v2" else 2400)
            pcm = b"".join(_speak(c, voice, chunks[i - 1] if i else "", chunks[i + 1] if i + 1 < len(chunks) else "")
                           for i, c in enumerate(chunks))
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                pcm = b"".join(pool.map(lambda c: _speak(c, voice), _chunks(script)))
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
    log.info("audio ready (%s): %.0fs", kind, len(samples) / RATE)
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
            "اكتب نص نشرة صوتية تحليلية من برنامج «مدار»، مدتها نحو 4 دقائق (450 إلى 550 كلمة)، "
            + ("يقرؤها مذيع محترف بلهجة خليجية مهذبة رصينة: " if style() == "gulf" else "يقرؤها مذيع محترف بالفصحى المعاصرة الرصينة: ")
            + "تحية قصيرة، ثم أهم المستجدات والأفكار من كل موضوع بترتيب منطقي وانتقالات سلسة، مع ذكر الجهات الرسمية "
            "التي أكدت المعلومات وربط ما هو تطور لقصة سابقة بما سبق، ثم خلاصة تحليلية موجزة: ما الذي تغيّر وما الذي يستحق المتابعة. "
            "لا نصائح ولا دروس ولا خطوات عملية. لا روابط ولا أرقام مصادر ولا عناوين ولا رموز، فقط الكلام المنطوق.\n\n"
            f"<material>\n{body[:30000]}\n</material>", model=config.CLAUDE_MAIN_MODEL, max_tokens=2500, note="episode script")
    except Exception as ex:
        log.warning("episode script failed: %s", ex)
        return body

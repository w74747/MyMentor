"""Text-to-speech for the app: Gemini TTS → MP3 + waveform peaks. Generated only when you first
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
         "podcast-narrator voice, at a natural pace. Do not read these instructions.\n\n")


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
    out, cur = [], ""
    for para in re.split(r"(?<=[.!؟?\n])\s+", text):
        if len(cur) + len(para) > size and cur:
            out.append(cur)
            cur = ""
        cur += para + " "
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


def _speak(chunk):
    from google import genai
    from google.genai import types
    g = genai.Client(api_key=config.GEMINI_API_KEY, http_options=types.HttpOptions(timeout=180000))
    try:
        resp = g.models.generate_content(
            model=config.TTS_MODEL, contents=STYLE + chunk,
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=config.TTS_VOICE)))))
        costs.record_gemini(config.TTS_MODEL, resp.usage_metadata, kind="tts", note="tts")
        return _pcm_from(resp.candidates[0].content.parts[0].inline_data.data)
    except Exception as e:  # newer models may only be served through the Interactions API
        log.info("generate_content TTS failed (%s); trying interactions API", e)
        it = g.interactions.create(
            model=config.TTS_MODEL,
            input=[{"type": "user_input", "content": [{"type": "text", "text": STYLE + chunk}]}],
            response_format={"type": "audio"},
            generation_config={"speech_config": [{"voice": config.TTS_VOICE}]})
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
    if not config.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY غير مضبوط، والصوت يحتاجه")
    from concurrent.futures import ThreadPoolExecutor
    text = clean_for_speech(text)
    with ThreadPoolExecutor(max_workers=4) as pool:      # chunks in parallel, joined in order
        pcm = b"".join(pool.map(_speak, _chunks(text)))
    samples = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
    return to_mp3(pcm), len(samples) / RATE, peaks_from(samples)


def mp3_to_voice(mp3):
    """Opus/OGG: the format WhatsApp uses for voice messages (and ~3x smaller)."""
    p = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", "32k",
                        "-ac", "1", "-f", "ogg", "pipe:1"], input=mp3, capture_output=True, check=True)
    return p.stdout

"""Settings read from environment variables (set them in Railway → Variables)."""
import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


# --- Required secrets (set by you in Railway, never in code) ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")

# --- Strongly recommended ---
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")   # YouTube Data API v3 (search)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")     # video fallback + embeddings for Q&A

# --- Optional ---
TRANSCRIPT_API_KEY = os.environ.get("TRANSCRIPT_API_KEY", "")  # transcriptapi.com (avoids YouTube cloud-IP blocks)
OWNER_CHAT_ID = os.environ.get("OWNER_CHAT_ID", "")            # lock the bot to one Telegram chat

# --- Models ---
# Sonnet writes what you read (digest, knowledge notes, answers): short inputs, quality matters.
CLAUDE_MAIN_MODEL = os.environ.get("CLAUDE_MAIN_MODEL", "claude-sonnet-5-5")
# Haiku does the heavy reading (full transcripts/articles) and screening: ~20x cheaper.
CLAUDE_LEARN_MODEL = os.environ.get("CLAUDE_LEARN_MODEL", "claude-haiku-5-5")
CLAUDE_FAST_MODEL = os.environ.get("CLAUDE_FAST_MODEL", "claude-haiku-5-5")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")
GEMINI_EMBED_MODEL = os.environ.get("GEMINI_EMBED_MODEL", "gemini-embedding-001")
EMBED_DIM = _int("EMBED_DIM", 768)

# --- Behaviour ---
TIMEZONE = os.environ.get("TZ_NAME", "Asia/Muscat")
DEFAULT_DIGEST_TIME = os.environ.get("DIGEST_TIME", "07:00")   # HH:MM local time
ITEMS_PER_RUN = _int("ITEMS_PER_RUN", 4)                       # new videos/articles per agent per day
LOOKBACK_DAYS = _int("LOOKBACK_DAYS", 14)                      # how far back to search for "new" content
MIN_VIDEO_MINUTES = _int("MIN_VIDEO_MINUTES", 8)
MAX_VIDEO_MINUTES = _int("MAX_VIDEO_MINUTES", 240)
MIN_ARTICLE_CHARS = _int("MIN_ARTICLE_CHARS", 1500)
WEB_SEARCHES_PER_RUN = _int("WEB_SEARCHES_PER_RUN", 2)
# Haiku is priced higher above 100k prompt tokens: keep the full text under that
# (long transcripts are read in parts of this size, then the notes are merged)
PART_CHARS = _int("PART_CHARS", 120_000)
MAX_CONTENT_CHARS = _int("MAX_CONTENT_CHARS", 600_000)
# Gemini is the fallback when no transcript exists. It LISTENS to the audio:
# frames are sampled almost never (1 per GEMINI_FPS⁻¹ s), which makes it ~3x cheaper.
GEMINI_FPS = float(os.environ.get("GEMINI_FPS", "0.05"))
GEMINI_MAX_MINUTES = _int("GEMINI_MAX_MINUTES", 180)
GEMINI_DAILY_LIMIT = _int("GEMINI_DAILY_LIMIT", 4)
MAX_ATTEMPTS = _int("MAX_ATTEMPTS", 3)          # retries for sources that failed to load
DUPLICATE_SIMILARITY = float(os.environ.get("DUPLICATE_SIMILARITY", "0.93"))
SUMMARY_LANGUAGE = os.environ.get("SUMMARY_LANGUAGE", "العربية")

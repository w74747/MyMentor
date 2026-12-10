import logging
import sys

from app import config, db, seeds
from app.bot import build_app

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)


def main():
    missing = [n for n in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "DATABASE_URL") if not getattr(config, n)]
    if missing:
        logging.error("Missing required variables: %s — set them in Railway → Variables.", ", ".join(missing))
        sys.exit(1)
    db.init()
    seeds.seed(db)
    build_app().run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()

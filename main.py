import asyncio
import logging
import sys

from aiohttp import web as aioweb

from app import brain, config, db, seeds
from app.bot import build_app, start_scheduler
from app.web import build_web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for noisy in ("httpx", "aiohttp.access", "apscheduler.executors.default"):
    logging.getLogger(noisy).setLevel(logging.WARNING)


async def main():
    missing = [n for n in ("TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY", "DATABASE_URL") if not getattr(config, n)]
    if missing:
        logging.error("Missing required variables: %s — set them in Railway → Variables.", ", ".join(missing))
        sys.exit(1)
    db.init()
    seeds.seed(db)

    # phone app (PWA) + API
    runner = aioweb.AppRunner(build_web())
    await runner.setup()
    await aioweb.TCPSite(runner, "0.0.0.0", config.PORT).start()
    logging.info("web app listening on :%s (%s)", config.PORT, config.APP_URL or "no public domain yet")

    # embed anything saved while Gemini was unavailable
    from app import knowledge
    asyncio.get_running_loop().run_in_executor(None, knowledge.backfill_embeddings)
    asyncio.get_running_loop().run_in_executor(None, brain.backfill_thread_embeddings)

    # telegram bot + daily schedule
    bot = build_app()
    await bot.initialize()
    await start_scheduler(bot)
    await bot.start()
    await bot.updater.start_polling(drop_pending_updates=True)

    # "extra summary" button in the app = /run in Telegram
    from app import bot as bot_mod, web as web_mod

    async def run_hook():
        if bot_mod.RUN_LOCK.locked():
            return "running"
        bot.create_task(bot_mod.run_agents(bot, edition_kind="extra"))
        return "started"
    web_mod.RUN_HOOK = run_hook
    try:
        await asyncio.Event().wait()
    finally:
        await bot.updater.stop()
        await bot.stop()
        await bot.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())

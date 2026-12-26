"""Standalone lightweight entrypoint to run ONLY the DSoundPro Discord Music Bot.

Does not launch FastAPI, Uvicorn, or the desktop window.
Suitable for running in the background on Windows, Termux (Android), or a Linux VPS (Oracle Cloud, etc.).

Token resolution order:
  1. Environment variable `DISCORD_BOT_TOKEN`
  2. Local private config `data/discord_bot.json` (configured in DSoundPro Settings)

Optional YouTube cookies for datacenter/VPS IPs:
  - Set `YTDLP_COOKIES_FILE=/path/to/cookies.txt` or place `data/cookies.txt`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from dsoundpro.config import DATA_DIR, ensure_directories
from dsoundpro.database import Database
from dsoundpro.discord_bot import DISCORD_AVAILABLE, DISCORD_IMPORT_ERROR, DiscordBotManager
from dsoundpro.music_engine import MusicEngine
from dsoundpro.radio_engine import RadioEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("dsoundpro.discord_standalone")


async def _run_standalone() -> int:
    if not DISCORD_AVAILABLE:
        logger.error(
            "discord.py[voice] no está instalado (%s). "
            "Instala las dependencias con: pip install -r requirements-discord.txt",
            DISCORD_IMPORT_ERROR,
        )
        return 1

    ensure_directories()
    db = Database()
    engine = MusicEngine(db)
    radio = RadioEngine(engine, db)
    bot = DiscordBotManager(engine, radio, db)

    env_token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not env_token and not bot.get_status().get("has_token"):
        logger.error(
            "No se encontró Bot Token. Configúralo en DSoundPro (data/discord_bot.json) "
            "o define la variable de entorno DISCORD_BOT_TOKEN."
        )
        await engine.close()
        db.close()
        return 1

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass

    try:
        status = await bot.start(token_override=env_token or None)
        logger.info(
            "Bot de DSoundPro conectado en modo independiente como %s (%d servidor(es)). Pulsa Ctrl+C para salir.",
            status.get("bot_name") or "DSoundPro",
            len(status.get("guilds") or []),
        )
        cookie_path = os.environ.get("YTDLP_COOKIES_FILE", "").strip() or str(DATA_DIR / "cookies.txt")
        if os.path.isfile(cookie_path):
            logger.info("Usando cookies de YouTube desde: %s", cookie_path)

        while not stop_event.is_set():
            if bot._runner_task and bot._runner_task.done():
                break
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                continue
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.error("Error ejecutando el bot: %s", exc)
        return 1
    finally:
        logger.info("Deteniendo bot de Discord...")
        await bot.stop()
        await engine.close()
        db.close()
    return 0


def main() -> None:
    try:
        code = asyncio.run(_run_standalone())
    except KeyboardInterrupt:
        code = 0
    sys.exit(code)


if __name__ == "__main__":
    main()

"""Однократный запуск бота для серверного расписания (GitHub Actions).

За один запуск:
1. Проверяет Облако Mail.ru и рассылает новые/изменённые недели.
2. Забирает накопившиеся команды пользователей через getUpdates (без long polling).
3. При необходимости отправляет утреннюю сводку (с защитой от повторов).
4. Сохраняет state.json, который workflow коммитит обратно в репозиторий.
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv
from telegram import Bot, Update

from src.bot import ScheduleBotService

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("schedule_bot.once")

COMMAND_HANDLERS = {
    "start": "cmd_start",
    "stop": "cmd_stop",
    "help": "cmd_help",
    "today": "cmd_today",
    "tomorrow": "cmd_tomorrow",
    "week": "cmd_week",
    "nextweek": "cmd_nextweek",
    "weektext": "cmd_weektext",
    "check": "cmd_check",
}


async def dispatch_update(
    service: ScheduleBotService,
    update: Update,
    context: SimpleNamespace,
) -> None:
    message = update.effective_message
    if message is None:
        return
    text = (message.text or "").strip()
    if text.startswith("/"):
        command = text.split()[0].split("@")[0].lstrip("/").lower()
        handler_name = COMMAND_HANDLERS.get(command)
        if handler_name:
            await getattr(service, handler_name)(update, context)
        else:
            await message.reply_text("Неизвестная команда. Отправьте /help.")
    else:
        await service.handle_buttons(update, context)


async def process_updates(
    service: ScheduleBotService,
    bot: Bot,
    app: SimpleNamespace,
) -> None:
    offset = service.storage.state.get("update_offset")
    try:
        updates = await bot.get_updates(
            offset=offset,
            timeout=0,
            allowed_updates=Update.ALL_TYPES,
        )
    except Exception as exc:
        logger.warning("Не удалось получить команды из Telegram: %s", exc)
        return

    context = SimpleNamespace(application=app)
    for update in updates:
        try:
            await dispatch_update(service, update, context)
        except Exception:
            logger.exception("Ошибка обработки обновления %s", update.update_id)
        service.storage.state["update_offset"] = update.update_id + 1
        service.storage.save()

    if updates:
        logger.info("Обработано команд: %d", len(updates))


async def maybe_daily_briefing(
    service: ScheduleBotService,
    app: SimpleNamespace,
) -> None:
    """Отправить утреннюю сводку один раз в день, даже если cron задержался."""
    now = service.now()
    today = now.date()
    if service.storage.state.get("last_briefing_date") == today.isoformat():
        return

    scheduled = now.replace(
        hour=service.daily_hour,
        minute=service.daily_minute,
        second=0,
        microsecond=0,
    )
    delta_minutes = (now - scheduled).total_seconds() / 60
    if not 0 <= delta_minutes <= 90:
        return

    service.storage.state["last_briefing_date"] = today.isoformat()
    service.storage.save()
    await service.send_daily_briefing(app)


async def run_once(service: ScheduleBotService, bot_token: str) -> None:
    async with Bot(token=bot_token) as bot:
        app = SimpleNamespace(bot=bot)
        if service._cache_is_fresh():
            logger.info(
                "Облако проверялось недавно — пропуск скачивания PDF "
                "(команды и сводка всё равно обрабатываются)."
            )
        else:
            await service.sync_and_notify(app)
        await process_updates(service, bot, app)
        await maybe_daily_briefing(service, app)
        service.storage.save()


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    schedule_url = os.getenv("SCHEDULE_URL", "").strip()
    if not bot_token or not schedule_url:
        raise RuntimeError("Нужны BOT_TOKEN и SCHEDULE_URL (переменные окружения или .env).")

    service = ScheduleBotService(
        bot_token=bot_token,
        schedule_url=schedule_url,
        timezone_name=os.getenv("TIMEZONE", "Asia/Krasnoyarsk"),
        daily_hour=int(os.getenv("DAILY_HOUR", "7")),
        daily_minute=int(os.getenv("DAILY_MINUTE", "30")),
        check_interval_minutes=int(os.getenv("CHECK_INTERVAL_MINUTES", "15")),
        data_dir=os.getenv("DATA_DIR", "data"),
    )
    asyncio.run(run_once(service, bot_token))


if __name__ == "__main__":
    main()

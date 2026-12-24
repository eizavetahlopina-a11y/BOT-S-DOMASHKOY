from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from dotenv import load_dotenv
from telegram import KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.error import Conflict, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from src.cloud_mail import CloudMailDownloadError, download_schedule_pdf
from src.parser import (
    WeekSchedule,
    describe_week_changes,
    find_week_for_date,
    format_daily_briefing,
    format_full_week_text,
    parse_schedule_pdf,
    render_week_image,
)
from src.storage import BotStorage

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("schedule_bot")

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [KeyboardButton("📅 Сегодня"), KeyboardButton("📆 Завтра")],
        [KeyboardButton("🖼 Неделя (фото)"), KeyboardButton("📋 Неделя (текст)")],
        [KeyboardButton("🔄 Проверить обновления")],
    ],
    resize_keyboard=True,
)


class ScheduleBotService:
    def __init__(
        self,
        bot_token: str,
        schedule_url: str,
        timezone_name: str = "Asia/Krasnoyarsk",
        daily_hour: int = 7,
        daily_minute: int = 30,
        check_interval_minutes: int = 15,
        data_dir: str = "data",
    ) -> None:
        self.bot_token = bot_token
        self.schedule_url = schedule_url
        self.tz = ZoneInfo(timezone_name)
        self.daily_hour = daily_hour
        self.daily_minute = daily_minute
        self.check_interval_minutes = check_interval_minutes
        self.storage = BotStorage(data_dir=data_dir)
        self.sync_lock = asyncio.Lock()
        self.scheduler: Optional[AsyncIOScheduler] = None

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def _cache_is_fresh(self) -> bool:
        last_check = self.storage.state.get("last_check_iso")
        if not last_check:
            return False
        try:
            age_minutes = (self.now() - datetime.fromisoformat(last_check)).total_seconds() / 60
        except (TypeError, ValueError):
            return False
        return 0 <= age_minutes < self.check_interval_minutes

    async def _download_and_update_cache(
        self,
    ) -> tuple[bytes, list[WeekSchedule]]:
        pdf_bytes = await asyncio.to_thread(
            download_schedule_pdf, self.schedule_url
        )
        weeks = await asyncio.to_thread(parse_schedule_pdf, pdf_bytes)
        new_hash = hashlib.sha256(pdf_bytes).hexdigest()
        old_hash = self.storage.state.get("pdf_hash")

        self.storage.save_pdf_bytes(pdf_bytes)
        self.storage.state["pdf_hash"] = new_hash
        if old_hash != new_hash or not self.storage.state.get("weeks"):
            self.storage.state["weeks"] = {
                w.week_id: w.to_snapshot() for w in weeks
            }
        self.storage.state["last_check_iso"] = self.now().isoformat()
        self.storage.save()
        return pdf_bytes, weeks

    async def get_pdf_and_weeks(
        self, force_download: bool = False
    ) -> tuple[bytes, list[WeekSchedule]]:
        cached = self.storage.load_cached_pdf_bytes()
        if not force_download and cached and self._cache_is_fresh():
            weeks = await asyncio.to_thread(parse_schedule_pdf, cached)
            return cached, weeks

        try:
            return await self._download_and_update_cache()
        except Exception as exc:
            if cached:
                logger.warning(
                    "Не удалось обновить кэш, показываю сохранённое расписание: %s",
                    exc,
                )
                weeks = await asyncio.to_thread(parse_schedule_pdf, cached)
                return cached, weeks
            raise

    async def sync_and_notify(
        self, app: Application, notify_if_unchanged_chat_id: Optional[int] = None
    ) -> None:
        async with self.sync_lock:
            try:
                pdf_bytes = await asyncio.to_thread(
                    download_schedule_pdf, self.schedule_url
                )
            except CloudMailDownloadError as exc:
                logger.error("Ошибка скачивания расписания: %s", exc)
                if notify_if_unchanged_chat_id is not None:
                    await app.bot.send_message(
                        chat_id=notify_if_unchanged_chat_id,
                        text=f"⚠️ Не удалось проверить Облако Mail.ru:\n{exc}",
                    )
                return

            new_pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()
            old_pdf_hash = self.storage.state.get("pdf_hash")
            self.storage.state["last_check_iso"] = self.now().isoformat()

            if old_pdf_hash == new_pdf_hash:
                # Даже если файл не менялся, проверяем полноту снимков недель:
                # раньше из-за коллизии week_id часть страниц терялась.
                weeks = await asyncio.to_thread(parse_schedule_pdf, pdf_bytes)
                known_ids = set(self.storage.state.get("weeks", {}).keys())
                if not known_ids.issuperset(w.week_id for w in weeks):
                    self.storage.state["weeks"] = {
                        w.week_id: w.to_snapshot() for w in weeks
                    }
                    self.storage.save_pdf_bytes(pdf_bytes)
                    logger.info("Восстановлены недостающие снимки недель в кэше.")
                self.storage.save()
                logger.info("PDF не изменился.")
                if notify_if_unchanged_chat_id is not None:
                    await app.bot.send_message(
                        chat_id=notify_if_unchanged_chat_id,
                        text="✅ Изменений в расписании пока нет.",
                    )
                return

            weeks = await asyncio.to_thread(parse_schedule_pdf, pdf_bytes)
            old_weeks: dict = self.storage.state.get("weeks", {})
            today = self.now().date()

            # First initialization: cache without spamming historical weeks
            if old_pdf_hash is None:
                self.storage.save_pdf_bytes(pdf_bytes)
                self.storage.state["pdf_hash"] = new_pdf_hash
                self.storage.state["weeks"] = {
                    w.week_id: w.to_snapshot() for w in weeks
                }
                self.storage.save()
                logger.info(
                    "Первичная инициализация кэша расписания: %d недель.",
                    len(weeks),
                )
                if notify_if_unchanged_chat_id is not None:
                    await app.bot.send_message(
                        chat_id=notify_if_unchanged_chat_id,
                        text="✅ Расписание загружено и сохранено.",
                    )
                return

            notifications: list[tuple[WeekSchedule, str]] = []
            for week in weeks:
                # Track current or upcoming weeks (plus page 0 as latest fallback)
                is_relevant = (
                    week.page_index == 0
                    or week.end_date is None
                    or week.end_date >= today
                )
                if not is_relevant:
                    continue

                old_snap = old_weeks.get(week.week_id)
                if old_snap is None:
                    caption = (
                        f"🆕 Появилось расписание на новую неделю: "
                        f"{week.header_range_text}"
                    )
                    notifications.append((week, caption))
                elif (
                    week.content_hash != old_snap.get("content_hash")
                    or week.image_hash != old_snap.get("image_hash")
                ):
                    diff_text = describe_week_changes(old_snap, week)
                    caption = (
                        f"🔄 Изменилось расписание на неделю: "
                        f"{week.header_range_text}\n\n{diff_text}"
                    )
                    notifications.append((week, caption[:1020]))

            self.storage.save_pdf_bytes(pdf_bytes)
            self.storage.state["pdf_hash"] = new_pdf_hash
            self.storage.state["weeks"] = {
                w.week_id: w.to_snapshot() for w in weeks
            }
            self.storage.save()

            subscribers = self.storage.get_subscribers()
            if notifications and subscribers:
                for week, caption in notifications:
                    png_bytes = await asyncio.to_thread(
                        render_week_image, pdf_bytes, week.page_index, 200
                    )
                    await self._broadcast_photo(
                        app, subscribers, png_bytes, caption
                    )
            elif notify_if_unchanged_chat_id is not None:
                await app.bot.send_message(
                    chat_id=notify_if_unchanged_chat_id,
                    text="✅ Файл обновился (старые недели), актуальная неделя без изменений.",
                )

    async def _broadcast_photo(
        self,
        app: Application,
        chat_ids: list[int],
        photo_bytes: bytes,
        caption: str,
    ) -> None:
        for chat_id in chat_ids:
            try:
                bio = io.BytesIO(photo_bytes)
                bio.name = "schedule_week.png"
                await app.bot.send_photo(
                    chat_id=chat_id,
                    photo=bio,
                    caption=caption[:1024],
                )
            except Forbidden:
                logger.warning(
                    "Пользователь %s заблокировал бота, удаляю из рассылки.",
                    chat_id,
                )
                self.storage.remove_subscriber(chat_id)
            except TelegramError as exc:
                logger.error("Ошибка отправки фото в чат %s: %s", chat_id, exc)

    async def _broadcast_text(
        self,
        app: Application,
        chat_ids: list[int],
        text: str,
    ) -> None:
        for chat_id in chat_ids:
            try:
                await app.bot.send_message(chat_id=chat_id, text=text)
            except Forbidden:
                logger.warning(
                    "Пользователь %s заблокировал бота, удаляю из рассылки.",
                    chat_id,
                )
                self.storage.remove_subscriber(chat_id)
            except TelegramError as exc:
                logger.error("Ошибка отправки текста в чат %s: %s", chat_id, exc)

    async def send_daily_briefing(self, app: Application) -> None:
        subscribers = self.storage.get_subscribers()
        if not subscribers:
            logger.info("Ежедневная рассылка пропущена: нет подписчиков.")
            return

        # Check for fresh changes right before the 07:30 briefing
        await self.sync_and_notify(app)

        try:
            pdf_bytes, weeks = await self.get_pdf_and_weeks(force_download=False)
        except Exception as exc:
            logger.error("Не удалось загрузить расписание для рассылки: %s", exc)
            await self._broadcast_text(
                app,
                subscribers,
                f"⚠️ Не удалось получить файл расписания для утренней сводки: {exc}",
            )
            return

        today = self.now().date()
        text = format_daily_briefing(
            weeks, today, heading="Сегодня", include_rest_of_week=True
        )
        await self._broadcast_text(app, subscribers, text)

        # On Monday morning also send the week's image
        if today.weekday() == 0:
            week = find_week_for_date(weeks, today)
            if week is not None:
                png_bytes = await asyncio.to_thread(
                    render_week_image, pdf_bytes, week.page_index, 200
                )
                await self._broadcast_photo(
                    app,
                    subscribers,
                    png_bytes,
                    f"🖼 Расписание на неделю: {week.header_range_text}",
                )

    async def cmd_start(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        chat = update.effective_chat
        message = update.effective_message
        if chat is None or message is None:
            return

        added = self.storage.add_subscriber(chat.id)
        status_line = (
            "Вы подписаны на рассылку!"
            if added
            else "Вы уже подписаны на рассылку."
        )
        await message.reply_text(
            f"👋 Привет! {status_line}\n\n"
            f"⏰ Каждый день в {self.daily_hour:02d}:{self.daily_minute:02d} (Сибирь, UTC+7) "
            f"я буду присылать расписание текстом на день и остаток недели.\n"
            f"🔄 Каждые {self.check_interval_minutes} мин. проверяю Облако Mail.ru — "
            f"если появится новая неделя или что-то изменится, сразу пришлю картинку.\n\n"
            f"Ваш chat_id: {chat.id}",
            reply_markup=MAIN_KEYBOARD,
        )
        await self.send_week_photo_to_chat(message, context)
        await self.send_day_text_to_chat(message, day_offset=0)

    async def cmd_stop(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        chat = update.effective_chat
        message = update.effective_message
        if chat is None or message is None:
            return
        removed = self.storage.remove_subscriber(chat.id)
        if removed:
            await message.reply_text(
                "🔕 Автоматическая рассылка отключена. Чтобы включить снова, отправьте /start."
            )
        else:
            await message.reply_text("Вы не были подписаны на рассылку.")

    async def cmd_help(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.effective_message
        if message is None:
            return
        await message.reply_text(
            "Команды бота:\n"
            "/start — подписаться на рассылку и получить расписание\n"
            "/today — расписание на сегодня (текст)\n"
            "/tomorrow — расписание на завтра (текст)\n"
            "/week — картинка текущей недели\n"
            "/weektext — вся текущая неделя текстом\n"
            "/nextweek — картинка следующей недели (если есть)\n"
            "/check — проверить обновления прямо сейчас\n"
            "/stop — отписаться от рассылки",
            reply_markup=MAIN_KEYBOARD,
        )

    async def send_day_text_to_chat(self, message, day_offset: int = 0) -> None:
        try:
            _, weeks = await self.get_pdf_and_weeks(force_download=False)
        except Exception as exc:
            await message.reply_text(f"⚠️ Ошибка загрузки расписания: {exc}")
            return

        target_date = self.now().date() + timedelta(days=day_offset)
        heading = "Сегодня" if day_offset == 0 else "Завтра"
        text = format_daily_briefing(
            weeks, target_date, heading=heading, include_rest_of_week=True
        )
        await message.reply_text(text, reply_markup=MAIN_KEYBOARD)

    async def send_week_photo_to_chat(
        self, message, context: ContextTypes.DEFAULT_TYPE, next_week: bool = False
    ) -> None:
        try:
            pdf_bytes, weeks = await self.get_pdf_and_weeks(force_download=False)
        except Exception as exc:
            await message.reply_text(f"⚠️ Ошибка загрузки расписания: {exc}")
            return

        today = self.now().date()
        target = today + timedelta(days=7) if next_week else today
        week = find_week_for_date(weeks, target)
        if week is None:
            await message.reply_text("⚠️ Не найдено страниц с расписанием.")
            return

        if next_week and week.start_date and week.start_date <= today:
            await message.reply_text(
                f"ℹ️ Следующая неделя ещё не опубликована. "
                f"Последняя доступная: {week.header_range_text}."
            )
            return

        png_bytes = await asyncio.to_thread(
            render_week_image, pdf_bytes, week.page_index, 200
        )
        bio = io.BytesIO(png_bytes)
        bio.name = "schedule_week.png"
        await message.reply_photo(
            photo=bio,
            caption=f"🖼 Расписание на неделю: {week.header_range_text}",
            reply_markup=MAIN_KEYBOARD,
        )

    async def cmd_today(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if update.effective_message:
            await self.send_day_text_to_chat(update.effective_message, day_offset=0)

    async def cmd_tomorrow(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if update.effective_message:
            await self.send_day_text_to_chat(update.effective_message, day_offset=1)

    async def cmd_week(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if update.effective_message:
            await self.send_week_photo_to_chat(
                update.effective_message, context, next_week=False
            )

    async def cmd_nextweek(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if update.effective_message:
            await self.send_week_photo_to_chat(
                update.effective_message, context, next_week=True
            )

    async def cmd_weektext(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.effective_message
        if message is None:
            return
        try:
            _, weeks = await self.get_pdf_and_weeks(force_download=False)
        except Exception as exc:
            await message.reply_text(f"⚠️ Ошибка загрузки расписания: {exc}")
            return

        week = find_week_for_date(weeks, self.now().date())
        if week is None:
            await message.reply_text("⚠️ Не найдено расписания.")
            return
        await message.reply_text(
            format_full_week_text(week), reply_markup=MAIN_KEYBOARD
        )

    async def cmd_check(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        chat = update.effective_chat
        message = update.effective_message
        if chat is None or message is None:
            return
        self.storage.add_subscriber(chat.id)
        await message.reply_text("🔍 Проверяю Облако Mail.ru...")
        await self.sync_and_notify(
            context.application, notify_if_unchanged_chat_id=chat.id
        )

    async def handle_buttons(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        message = update.effective_message
        if message is None or not message.text:
            return
        txt = message.text.strip()
        if txt == "📅 Сегодня":
            await self.cmd_today(update, context)
        elif txt == "📆 Завтра":
            await self.cmd_tomorrow(update, context)
        elif txt == "🖼 Неделя (фото)":
            await self.cmd_week(update, context)
        elif txt == "📋 Неделя (текст)":
            await self.cmd_weektext(update, context)
        elif txt == "🔄 Проверить обновления":
            await self.cmd_check(update, context)

    async def post_init(self, app: Application) -> None:
        # Warm up initial PDF cache
        await self.sync_and_notify(app)

        scheduler = AsyncIOScheduler(timezone=self.tz)
        scheduler.add_job(
            self.sync_and_notify,
            trigger=IntervalTrigger(minutes=self.check_interval_minutes),
            args=[app],
            id="check_schedule_updates",
            replace_existing=True,
            max_instances=1,
        )
        scheduler.add_job(
            self.send_daily_briefing,
            trigger=CronTrigger(
                hour=self.daily_hour,
                minute=self.daily_minute,
                timezone=self.tz,
            ),
            args=[app],
            id="daily_schedule_briefing",
            replace_existing=True,
            max_instances=1,
        )
        scheduler.start()
        self.scheduler = scheduler
        logger.info(
            "Планировщик запущен: ежедневная рассылка в %02d:%02d (%s), проверка каждые %d мин.",
            self.daily_hour,
            self.daily_minute,
            self.tz.key,
            self.check_interval_minutes,
        )

    async def post_shutdown(self, app: Application) -> None:
        if self.scheduler and self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    async def error_handler(
        self, update: object, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        err = context.error
        if isinstance(err, Conflict):
            logger.error(
                "Конфликт polling (409): уже запущен другой экземпляр бота с этим токеном."
            )
            return
        logger.exception("Ошибка при обработке обновления Telegram:", exc_info=err)

    def run(self) -> None:
        application = (
            Application.builder()
            .token(self.bot_token)
            .post_init(self.post_init)
            .post_shutdown(self.post_shutdown)
            .build()
        )

        application.add_handler(CommandHandler("start", self.cmd_start))
        application.add_handler(CommandHandler("stop", self.cmd_stop))
        application.add_handler(CommandHandler("help", self.cmd_help))
        application.add_handler(CommandHandler("today", self.cmd_today))
        application.add_handler(CommandHandler("tomorrow", self.cmd_tomorrow))
        application.add_handler(CommandHandler("week", self.cmd_week))
        application.add_handler(CommandHandler("nextweek", self.cmd_nextweek))
        application.add_handler(CommandHandler("weektext", self.cmd_weektext))
        application.add_handler(CommandHandler("check", self.cmd_check))
        application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_buttons)
        )
        application.add_error_handler(self.error_handler)

        logger.info("Запуск Telegram-бота...")
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        application.run_polling(allowed_updates=Update.ALL_TYPES)


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    schedule_url = os.getenv("SCHEDULE_URL", "").strip()
    if not bot_token or not schedule_url:
        raise RuntimeError("В .env должны быть заданы BOT_TOKEN и SCHEDULE_URL.")

    service = ScheduleBotService(
        bot_token=bot_token,
        schedule_url=schedule_url,
        timezone_name=os.getenv("TIMEZONE", "Asia/Krasnoyarsk"),
        daily_hour=int(os.getenv("DAILY_HOUR", "7")),
        daily_minute=int(os.getenv("DAILY_MINUTE", "30")),
        check_interval_minutes=int(os.getenv("CHECK_INTERVAL_MINUTES", "15")),
        data_dir=os.getenv("DATA_DIR", "data"),
    )
    service.run()


if __name__ == "__main__":
    main()

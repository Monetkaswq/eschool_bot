from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeChat, BotCommandScopeDefault

from .bars_client import BarsClient
from .config import Settings, StateStore
from .handlers.admin import admin_router
from .handlers.group import group_router
from .scheduler import BotScheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def _register_commands(bot: Bot, admin_user_id: int) -> None:
    public_commands = [
        BotCommand(command="dz", description="ДЗ и расписание (сегодня/завтра/дата)"),
        BotCommand(command="dz_week", description="ДЗ на всю неделю"),
        BotCommand(command="tests", description="Контрольные и самостоятельные на неделю"),
        BotCommand(command="help", description="Справка по командам"),
    ]
    admin_commands = public_commands + [
        BotCommand(command="note", description="Закрепить сообщение учителя к дню"),
        BotCommand(command="unnote", description="Удалить закреплённое сообщение"),
        BotCommand(command="notes", description="Список закреплённых сообщений"),
        BotCommand(command="set_cookie", description="Обновить cookie сессии"),
        BotCommand(command="status", description="Статус бота и сессии"),
        BotCommand(command="ping", description="Проверить и продлить сессию"),
        BotCommand(command="set_group", description="Привязать группу для авто-рассылки"),
        BotCommand(command="set_time", description="Время авто-рассылки (HH:MM или off)"),
        BotCommand(command="post_now", description="Отправить ДЗ на завтра сейчас"),
        BotCommand(command="debug_api", description="Выгрузить сырой JSON от API"),
    ]
    try:
        await bot.set_my_commands(public_commands, scope=BotCommandScopeDefault())
        await bot.set_my_commands(public_commands, scope=BotCommandScopeAllGroupChats())
        await bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(chat_id=admin_user_id))
    except Exception as exc:
        logger.warning("Could not set bot commands: %s", exc)


async def run_bot() -> None:
    settings = Settings.from_env()
    store = StateStore(settings.data_dir / "state.json", settings)

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    async def on_cookie_updated(new_cookie: str) -> None:
        logger.info("Persisting refreshed cookie from Set-Cookie header.")
        await store.update_cookie(new_cookie)

    bars = BarsClient(
        host=settings.eschool_host,
        get_cookie=lambda: store.state.cookie,
        on_cookie_updated=on_cookie_updated,
        cache_ttl_minutes=settings.cache_ttl_minutes,
    )
    scheduler = BotScheduler(bot=bot, settings=settings, store=store, bars=bars)

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)
    dp.include_router(group_router)

    dp["settings"] = settings
    dp["store"] = store
    dp["bars"] = bars
    dp["scheduler"] = scheduler

    await _register_commands(bot, settings.admin_user_id)
    scheduler.start()
    logger.info("Bot started (host=%s, keepalive=%sm)", settings.eschool_host, settings.keepalive_interval_minutes)

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await scheduler.stop()
        await bars.close()
        await bot.session.close()


def main() -> None:
    asyncio.run(run_bot())


if __name__ == "__main__":
    main()

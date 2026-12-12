from __future__ import annotations

import datetime as dt
import logging

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, CallbackQuery, Message

from ..bars_client import BarsClient, BarsError, SessionExpiredError, SessionMissingError
from ..config import Settings, StateStore
from ..formatters import (
    build_day_keyboard,
    build_week_keyboard,
    format_day_message,
    format_tests_message,
    format_week_messages,
    parse_date_arg,
)
from ..scheduler import BotScheduler

logger = logging.getLogger(__name__)
group_router = Router(name="group")


def _today(settings: Settings) -> dt.date:
    return dt.datetime.now(settings.tz).date()


@group_router.message(Command("start", "help"))
async def cmd_help(message: Message, settings: Settings) -> None:
    is_admin_dm = (
        message.chat.type == ChatType.PRIVATE
        and message.from_user is not None
        and message.from_user.id == settings.admin_user_id
    )

    text = (
        "📚 <b>Бот для просмотра расписания и ДЗ (eschool.49gov.ru)</b>\n\n"
        "<b>Команды в группе и ЛС:</b>\n"
        "• <code>/dz</code> — ДЗ и расписание на сегодня\n"
        "• <code>/dz завтра</code> (или <code>/dz з</code>) — на завтра\n"
        "• <code>/dz пн</code> .. <code>/dz сб</code> — на день недели\n"
        "• <code>/dz 12.12</code> — на конкретную дату\n"
        "• <code>/dz_week</code> — сводка ДЗ на всю неделю\n"
        "• <code>/tests</code> — контрольные и самостоятельные на неделю\n\n"
        "Под каждым сообщением есть кнопки для переключения дней и обновления."
    )
    if is_admin_dm:
        text += (
            "\n\n<b>Команды администратора:</b>\n"
            "• <code>/note дата текст</code> — закрепить сообщение учителя к дню\n"
            "• <code>/unnote дата [№]</code> — удалить закреплённое сообщение\n"
            "• <code>/notes</code> — список закреплённых сообщений\n"
            "• <code>/set_cookie</code> — обновить cookie сессии\n"
            "• <code>/status</code> — состояние сессии и рассылки\n"
            "• <code>/ping</code> — ручной пинг сайта\n"
            "• <code>/set_group</code> (в группе) — привязать группу к авто-рассылке\n"
            "• <code>/set_time 18:00</code> / <code>off</code> — время авто-рассылки\n"
            "• <code>/post_now</code> — отправить ДЗ в группу прямо сейчас\n"
            "• <code>/debug_api</code> — выгрузить сырой JSON от сайта"
        )
    await message.answer(text, parse_mode="HTML")


async def _send_day(
    message: Message,
    target_date: dt.date,
    settings: Settings,
    store: StateStore,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    today = _today(settings)
    try:
        plan = await bars.get_day_plan(target_date)
    except (SessionMissingError, SessionExpiredError) as exc:
        await scheduler.notify_admin_expired(str(exc))
        await message.answer(
            "⏳ Сессия электронного дневника временно устарела. "
            "Администратору уже отправлено уведомление для обновления доступа."
        )
        return
    except BarsError as exc:
        logger.warning("Failed to fetch day %s: %s", target_date, exc)
        await message.answer("❌ Не удалось получить данные с eschool.49gov.ru. Попробуйте позже.")
        return

    text = format_day_message(plan, today, notes=store.get_day_notes(target_date))
    kb = build_day_keyboard(target_date, today, plan=plan, eschool_host=settings.eschool_host)
    await message.answer(
        text,
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
    )


@group_router.message(Command("dz"))
async def cmd_dz(
    message: Message,
    command: CommandObject,
    settings: Settings,
    store: StateStore,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    today = _today(settings)
    target_date = parse_date_arg(command.args, today)
    if target_date is None:
        await message.answer(
            "❓ Не понял дату. Примеры:\n"
            "<code>/dz</code>, <code>/dz завтра</code>, <code>/dz пт</code>, <code>/dz 08.12</code>",
            parse_mode="HTML",
        )
        return
    await _send_day(message, target_date, settings, store, bars, scheduler)


@group_router.message(Command("dz_week", "week"))
async def cmd_dz_week(
    message: Message,
    settings: Settings,
    store: StateStore,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    today = _today(settings)
    anchor = today + dt.timedelta(days=1) if today.weekday() == 6 else today
    monday = anchor - dt.timedelta(days=anchor.weekday())

    try:
        plans = await bars.get_week_plan(monday)
    except (SessionMissingError, SessionExpiredError) as exc:
        await scheduler.notify_admin_expired(str(exc))
        await message.answer(
            "⏳ Сессия электронного дневника временно устарела. "
            "Администратору уже отправлено уведомление для обновления доступа."
        )
        return
    except BarsError as exc:
        logger.warning("Failed to fetch week %s: %s", monday, exc)
        await message.answer("❌ Не удалось получить расписание на неделю. Попробуйте позже.")
        return

    chunks = format_week_messages(plans, today, notes_by_date=store.state.day_notes)
    kb = build_week_keyboard(monday)
    for idx, chunk in enumerate(chunks):
        await message.answer(
            chunk,
            parse_mode="HTML",
            reply_markup=kb if idx == len(chunks) - 1 else None,
            disable_web_page_preview=True,
        )


@group_router.message(Command("tests", "kr"))
async def cmd_tests(
    message: Message,
    settings: Settings,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    today = _today(settings)
    anchor = today + dt.timedelta(days=1) if today.weekday() == 6 else today
    monday = anchor - dt.timedelta(days=anchor.weekday())

    try:
        plans = await bars.get_week_plan(monday)
    except (SessionMissingError, SessionExpiredError) as exc:
        await scheduler.notify_admin_expired(str(exc))
        await message.answer(
            "⏳ Сессия электронного дневника временно устарела. "
            "Администратору уже отправлено уведомление для обновления доступа."
        )
        return
    except BarsError as exc:
        logger.warning("Failed to fetch tests week %s: %s", monday, exc)
        await message.answer("❌ Не удалось получить список контрольных. Попробуйте позже.")
        return

    text = format_tests_message(plans, today)
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True)


@group_router.callback_query(F.data.startswith(("dz:", "refresh:")))
async def cb_day_navigation(
    callback: CallbackQuery,
    settings: Settings,
    store: StateStore,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    if not callback.data or not callback.message:
        return
    action, date_str = callback.data.split(":", 1)
    try:
        target_date = dt.date.fromisoformat(date_str)
    except ValueError:
        await callback.answer("Некорректная дата", show_alert=True)
        return

    force = action == "refresh"
    today = _today(settings)
    try:
        plan = await bars.get_day_plan(target_date, force_refresh=force)
    except (SessionMissingError, SessionExpiredError) as exc:
        await scheduler.notify_admin_expired(str(exc))
        await callback.answer("Сессия дневника устарела, админ уведомлён.", show_alert=True)
        return
    except BarsError:
        await callback.answer("Ошибка связи с дневником. Попробуйте позже.", show_alert=True)
        return

    text = format_day_message(plan, today, notes=store.get_day_notes(target_date))
    kb = build_day_keyboard(target_date, today, plan=plan, eschool_host=settings.eschool_host)
    try:
        await callback.message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("edit_text failed: %s", exc)
    await callback.answer("Обновлено" if force else None)


@group_router.callback_query(F.data.startswith(("week:", "week_refresh:")))
async def cb_week_navigation(
    callback: CallbackQuery,
    settings: Settings,
    store: StateStore,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    if not callback.data or not callback.message:
        return
    action, date_str = callback.data.split(":", 1)
    try:
        monday = dt.date.fromisoformat(date_str)
    except ValueError:
        await callback.answer("Некорректная дата", show_alert=True)
        return

    force = action == "week_refresh"
    today = _today(settings)
    try:
        plans = await bars.get_week_plan(monday, force_refresh=force)
    except (SessionMissingError, SessionExpiredError) as exc:
        await scheduler.notify_admin_expired(str(exc))
        await callback.answer("Сессия дневника устарела, админ уведомлён.", show_alert=True)
        return
    except BarsError:
        await callback.answer("Ошибка связи с дневником. Попробуйте позже.", show_alert=True)
        return

    chunks = format_week_messages(plans, today, notes_by_date=store.state.day_notes)
    kb = build_week_keyboard(monday)
    try:
        await callback.message.edit_text(
            chunks[0],
            parse_mode="HTML",
            reply_markup=kb if len(chunks) == 1 else None,
            disable_web_page_preview=True,
        )
        for idx, extra in enumerate(chunks[1:], start=1):
            await callback.message.answer(
                extra,
                parse_mode="HTML",
                reply_markup=kb if idx == len(chunks) - 1 else None,
                disable_web_page_preview=True,
            )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            logger.warning("week edit_text failed: %s", exc)
    await callback.answer("Неделя обновлена" if force else None)


@group_router.callback_query(F.data.startswith("file:"))
async def cb_download_file(
    callback: CallbackQuery,
    settings: Settings,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    if not callback.data or not callback.message:
        return
    parts = callback.data.split(":")
    if len(parts) != 4:
        await callback.answer("Некорректный запрос файла.", show_alert=True)
        return
    _, date_str, l_idx_str, a_idx_str = parts
    try:
        target_date = dt.date.fromisoformat(date_str)
        l_idx = int(l_idx_str)
        a_idx = int(a_idx_str)
    except ValueError:
        await callback.answer("Некорректный индекс файла.", show_alert=True)
        return

    try:
        plan = await bars.get_day_plan(target_date)
    except (SessionMissingError, SessionExpiredError) as exc:
        await scheduler.notify_admin_expired(str(exc))
        await callback.answer("Сессия дневника устарела, админ уведомлён.", show_alert=True)
        return
    except BarsError:
        await callback.answer("Ошибка связи с дневником.", show_alert=True)
        return

    if not (0 <= l_idx < len(plan.lessons)):
        await callback.answer("Урок не найден (попробуй нажать 🔄 Обновить).", show_alert=True)
        return
    lesson = plan.lessons[l_idx]
    if not (0 <= a_idx < len(lesson.attachments)):
        await callback.answer("Файл не найден (попробуй нажать 🔄 Обновить).", show_alert=True)
        return
    att = lesson.attachments[a_idx]
    if not att.url:
        await callback.answer("У этого вложения нет ссылки для скачивания.", show_alert=True)
        return

    await callback.answer("Загружаю файл...")
    try:
        data = await bars.download_file(att.url)
    except (SessionMissingError, SessionExpiredError) as exc:
        await scheduler.notify_admin_expired(str(exc))
        await callback.message.answer("⏳ Сессия дневника устарела, администратор уведомлён.")
        return
    except BarsError as exc:
        logger.warning("File download failed (%s): %s", att.name, exc)
        await callback.message.answer(f"❌ Не удалось скачать файл «{att.name}»: {exc}")
        return

    doc = BufferedInputFile(data, filename=att.name or "file")
    await callback.message.answer_document(
        doc,
        caption=f"📎 {lesson.subject} ({target_date.strftime('%d.%m.%Y')})",
    )

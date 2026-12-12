from __future__ import annotations

import datetime as dt
import html
import json

from aiogram import F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ..bars_client import BarsClient, normalize_cookie
from ..config import Settings, StateStore, _parse_hhmm
from ..formatters import WEEKDAY_NAMES_SHORT, parse_date_arg
from ..scheduler import BotScheduler

admin_router = Router(name="admin")


class AdminStates(StatesGroup):
    waiting_for_cookie = State()


COOKIE_HELP_TEXT = (
    "🔑 <b>Как получить cookie от eschool.49gov.ru:</b>\n"
    "1. Войди в дневник через Госуслуги в браузере (ПК).\n"
    "2. Нажми <code>F12</code> → вкладка <b>Application</b> (Приложение) → <b>Cookies</b> → <code>https://eschool.49gov.ru</code>.\n"
    "3. Скопируй значение <b>sessionid</b> (или весь заголовок <code>Cookie: ...</code> из вкладки Network).\n"
    "4. Отправь его сюда следующим сообщением (или командой <code>/set_cookie значение</code>).\n\n"
    "Для отмены напиши /cancel."
)


def _is_admin(user_id: int | None, settings: Settings) -> bool:
    return user_id is not None and user_id == settings.admin_user_id


async def _apply_cookie(
    raw_cookie: str,
    store: StateStore,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> tuple[bool, str]:
    normalized = normalize_cookie(raw_cookie)
    if not normalized:
        return False, "❌ Пустой cookie. Пришли значение `sessionid` или строку `Cookie`."

    await store.update_cookie(normalized)
    bars.clear_cache()
    status = await scheduler.ping_once(notify_on_expiry=False)
    if status.valid:
        who = f" ({html.escape(status.user_name)})" if status.user_name else ""
        return True, f"✅ <b>Cookie сохранён и проверен!</b>\nПрофиль активен{who}."

    reason = html.escape(status.reason or "Не удалось подтвердить авторизацию")
    return (
        False,
        f"❌ <b>Cookie не сработал:</b> {reason}\nПроверь, что скопировал актуальный <code>sessionid</code> после входа через Госуслуги.",
    )


@admin_router.message(Command("cancel"), StateFilter(AdminStates.waiting_for_cookie))
async def cmd_cancel_cookie(message: Message, state: FSMContext, settings: Settings) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return
    await state.clear()
    await message.answer("Отменено.")


@admin_router.message(Command("set_cookie"))
async def cmd_set_cookie(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    settings: Settings,
    store: StateStore,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return

    if message.chat.type != ChatType.PRIVATE:
        try:
            await message.delete()
        except Exception:
            pass
        await message.answer("⚠️ В целях безопасности отправляй /set_cookie только в личные сообщения боту!")
        return

    arg = (command.args or "").strip()
    if not arg:
        await state.set_state(AdminStates.waiting_for_cookie)
        await message.answer(COOKIE_HELP_TEXT, parse_mode="HTML")
        return

    ok, reply = await _apply_cookie(arg, store, bars, scheduler)
    if ok:
        await state.clear()
    await message.answer(reply, parse_mode="HTML")


@admin_router.callback_query(F.data == "admin:prompt_cookie")
async def cb_prompt_cookie(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    if not _is_admin(callback.from_user.id if callback.from_user else None, settings):
        await callback.answer("Только для администратора.", show_alert=True)
        return
    if callback.message and callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("Открой ЛС с ботом для обновления cookie.", show_alert=True)
        return

    await state.set_state(AdminStates.waiting_for_cookie)
    await callback.answer()
    if callback.message:
        await callback.message.answer(COOKIE_HELP_TEXT, parse_mode="HTML")


@admin_router.message(
    StateFilter(AdminStates.waiting_for_cookie),
    F.chat.type == ChatType.PRIVATE,
    F.text,
)
async def handle_pasted_cookie(
    message: Message,
    state: FSMContext,
    settings: Settings,
    store: StateStore,
    bars: BarsClient,
    scheduler: BotScheduler,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return
    if not message.text or message.text.startswith("/"):
        return

    ok, reply = await _apply_cookie(message.text, store, bars, scheduler)
    if ok:
        await state.clear()
    await message.answer(reply, parse_mode="HTML")


@admin_router.message(Command("status"))
async def cmd_status(
    message: Message,
    settings: Settings,
    store: StateStore,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return

    st = store.state
    if st.last_ping_ok is True:
        sess_line = "🟢 Активна"
    elif st.last_ping_ok is False:
        sess_line = f"🔴 Неактивна ({html.escape(st.last_ping_error or 'ошибка')})"
    else:
        sess_line = "⚪ Ещё не проверялась"

    autopost = (
        f"вкл в <b>{st.daily_post_time}</b> ({settings.timezone_name})"
        if st.daily_post_enabled and st.daily_post_time
        else "выкл"
    )
    group_str = f"<code>{st.target_chat_id}</code>" if st.target_chat_id else "не задана (/set_group в группе)"
    user_str = html.escape(st.last_user_name) if st.last_user_name else "не определён"
    ping_str = st.last_ping_at or "—"

    text = (
        "📊 <b>Состояние бота eschool.49gov.ru</b>\n\n"
        f"• Сессия: {sess_line}\n"
        f"• Профиль: {user_str}\n"
        f"• Последний пинг: {ping_str} (каждые {settings.keepalive_interval_minutes} мин)\n"
        f"• Группа рассылки: {group_str}\n"
        f"• Авторассылка ДЗ: {autopost}\n"
        f"• Последняя рассылка: {st.last_daily_post_date or '—'}"
    )
    await message.answer(text, parse_mode="HTML")


@admin_router.message(Command("ping"))
async def cmd_ping(
    message: Message,
    settings: Settings,
    scheduler: BotScheduler,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return
    status = await scheduler.ping_once(notify_on_expiry=False)
    if status.valid:
        who = f" ({html.escape(status.user_name)})" if status.user_name else ""
        await message.answer(f"🟢 Пинг успешен! Сессия жива{who}.", parse_mode="HTML")
    else:
        await message.answer(
            f"🔴 Сессия неактивна: <code>{html.escape(status.reason or 'неизвестно')}</code>\n"
            "Обнови cookie через /set_cookie.",
            parse_mode="HTML",
        )


@admin_router.message(Command("set_group"))
async def cmd_set_group(
    message: Message,
    command: CommandObject,
    settings: Settings,
    store: StateStore,
) -> None:
    user_id = message.from_user.id if message.from_user else None

    if message.chat.type == ChatType.PRIVATE:
        if not _is_admin(user_id, settings):
            return
        arg = (command.args or "").strip()
        if arg:
            try:
                chat_id = int(arg)
            except ValueError:
                await message.answer("❌ ID группы должен быть числом (например <code>-1001234567890</code>).", parse_mode="HTML")
                return
            store.state.target_chat_id = chat_id
            await store.save()
            await message.answer(f"✅ Группа <code>{chat_id}</code> привязана для ежедневной рассылки ДЗ.", parse_mode="HTML")
            return
        await message.answer(
            "Отправь <code>/set_group</code> прямо в нужной Telegram-группе (или <code>/set_group ID_группы</code> здесь в ЛС).",
            parse_mode="HTML",
        )
        return

    # If the admin has "Remain Anonymous" enabled in the group, Telegram sends from GroupAnonymousBot (1087968824)
    if not _is_admin(user_id, settings):
        is_anon_admin = (
            user_id == 1087968824
            and message.sender_chat is not None
            and message.sender_chat.id == message.chat.id
        )
        if is_anon_admin:
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="📌 Подтвердить привязку группы",
                            callback_data=f"admin:bind_group:{message.chat.id}",
                        )
                    ]
                ]
            )
            await message.answer(
                "Вижу команду от анонимного администратора. Нажми кнопку ниже, чтобы подтвердить, что это ты, и привязать группу:",
                reply_markup=kb,
            )
        return

    store.state.target_chat_id = message.chat.id
    await store.save()
    await message.answer(
        f"✅ Группа <b>{html.escape(message.chat.title or str(message.chat.id))}</b> "
        f"(<code>{message.chat.id}</code>) привязана для ежедневной рассылки ДЗ.",
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data.startswith("admin:bind_group:"))
async def cb_bind_group(
    callback: CallbackQuery,
    settings: Settings,
    store: StateStore,
) -> None:
    if not _is_admin(callback.from_user.id if callback.from_user else None, settings):
        await callback.answer("Только администратор бота может привязать группу.", show_alert=True)
        return
    if not callback.data:
        return
    try:
        chat_id = int(callback.data.split(":", 2)[2])
    except ValueError:
        await callback.answer("Некорректный ID группы.", show_alert=True)
        return

    store.state.target_chat_id = chat_id
    await store.save()
    await callback.answer("Группа привязана!", show_alert=False)
    if callback.message:
        await callback.message.edit_text(
            f"✅ Группа (<code>{chat_id}</code>) привязана для ежедневной рассылки ДЗ.",
            parse_mode="HTML",
        )


@admin_router.my_chat_member()
async def on_bot_added_to_group(
    event: ChatMemberUpdated,
    settings: Settings,
    store: StateStore,
) -> None:
    if event.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    old_st = event.old_chat_member.status
    new_st = event.new_chat_member.status
    joined = old_st in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED) and new_st in (
        ChatMemberStatus.MEMBER,
        ChatMemberStatus.ADMINISTRATOR,
    )
    if not joined:
        return

    # Notify admin in DM with a one-click bind button
    if event.from_user and event.from_user.id == settings.admin_user_id:
        title = html.escape(event.chat.title or str(event.chat.id))
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"📌 Привязать «{event.chat.title or event.chat.id}»",
                        callback_data=f"admin:bind_group:{event.chat.id}",
                    )
                ]
            ]
        )
        try:
            await event.bot.send_message(
                chat_id=settings.admin_user_id,
                text=(
                    f"➕ Меня добавили в группу <b>{title}</b> (<code>{event.chat.id}</code>).\n"
                    "Нажми кнопку ниже, чтобы привязать её для ежедневной рассылки ДЗ:"
                ),
                parse_mode="HTML",
                reply_markup=kb,
            )
        except Exception:
            pass


@admin_router.message(F.migrate_to_chat_id)
async def on_group_migrated(message: Message, store: StateStore) -> None:
    new_id = message.migrate_to_chat_id
    if new_id and store.state.target_chat_id == message.chat.id:
        store.state.target_chat_id = new_id
        await store.save()


@admin_router.message(Command("set_time"))
async def cmd_set_time(
    message: Message,
    command: CommandObject,
    settings: Settings,
    store: StateStore,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return
    arg = (command.args or "").strip().lower()
    if not arg:
        await message.answer(
            "Использование: <code>/set_time 18:00</code> или <code>/set_time off</code>",
            parse_mode="HTML",
        )
        return
    if arg in ("off", "выкл", "disable"):
        store.state.daily_post_enabled = False
        await store.save()
        await message.answer("🔕 Ежедневная авто-рассылка отключена.")
        return

    try:
        hour, minute = _parse_hhmm(arg)
    except ValueError:
        await message.answer("❌ Неверный формат времени. Используй <code>HH:MM</code>, например <code>18:30</code>.", parse_mode="HTML")
        return

    formatted = f"{hour:02d}:{minute:02d}"
    store.state.daily_post_time = formatted
    store.state.daily_post_enabled = True
    await store.save()
    await message.answer(
        f"⏰ Ежедневная авто-рассылка включена на <b>{formatted}</b> ({settings.timezone_name}).",
        parse_mode="HTML",
    )


@admin_router.message(Command("post_now"))
async def cmd_post_now(
    message: Message,
    settings: Settings,
    scheduler: BotScheduler,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return
    ok, info = await scheduler.post_daily_homework(force=True)
    prefix = "✅" if ok else "❌"
    await message.answer(f"{prefix} {html.escape(info)}", parse_mode="HTML")


@admin_router.message(Command("note", "pin"))
async def cmd_add_note(
    message: Message,
    command: CommandObject,
    settings: Settings,
    store: StateStore,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return

    raw_args = (command.args or "").strip()
    today = dt.datetime.now(settings.tz).date()

    # Support replying to a message pasted from MAX with `/note завтра`
    reply_text = ""
    if message.reply_to_message:
        reply_text = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()

    if not raw_args:
        await message.answer(
            "📌 <b>Как закрепить сообщение учителя к дню:</b>\n"
            "• <code>/note завтра 1 урок отменён, приходим к 9:20</code>\n"
            "• <code>/note пн Принести тетрадь для контрольной</code>\n"
            "• <code>/note 14.12 Текст сообщения из MAX</code>\n"
            "• Или ответь командой <code>/note завтра</code> на пересланное/вставленное сообщение.\n\n"
            "Удалить: <code>/unnote дата [номер]</code> • Список: <code>/notes</code>",
            parse_mode="HTML",
        )
        return

    parts = raw_args.split(None, 1)
    date_token = parts[0]
    note_text = parts[1].strip() if len(parts) > 1 else reply_text

    target_date = parse_date_arg(date_token, today)
    if target_date is None:
        await message.answer(
            "❌ Не понял дату. Укажи дату первым словом: <code>сегодня</code>, <code>завтра</code>, <code>пн</code>..<code>сб</code> или <code>14.12</code>.",
            parse_mode="HTML",
        )
        return

    if not note_text:
        await message.answer(
            "❌ Не указан текст сообщения. Напиши его после даты или ответь командой <code>/note дата</code> на нужное сообщение.",
            parse_mode="HTML",
        )
        return

    idx = await store.add_day_note(target_date, note_text)
    wd = WEEKDAY_NAMES_SHORT[target_date.weekday()]
    await message.answer(
        f"📌 Сообщение №{idx} закреплено на <b>{wd}, {target_date.strftime('%d.%m.%Y')}</b>:\n"
        f"📢 {html.escape(note_text)}",
        parse_mode="HTML",
    )


@admin_router.message(Command("unnote", "unpin"))
async def cmd_remove_note(
    message: Message,
    command: CommandObject,
    settings: Settings,
    store: StateStore,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return

    raw_args = (command.args or "").strip()
    if not raw_args:
        await message.answer(
            "Использование: <code>/unnote завтра</code> (удалит все за день) или <code>/unnote завтра 1</code> (удалит №1).",
            parse_mode="HTML",
        )
        return

    today = dt.datetime.now(settings.tz).date()
    parts = raw_args.split()
    target_date = parse_date_arg(parts[0], today)
    if target_date is None:
        await message.answer("❌ Не понял дату. Пример: <code>/unnote завтра</code> или <code>/unnote 14.12 1</code>.", parse_mode="HTML")
        return

    idx: int | None = None
    if len(parts) > 1:
        try:
            idx = int(parts[1])
        except ValueError:
            await message.answer("❌ Номер заметки должен быть числом (например <code>/unnote завтра 1</code>).", parse_mode="HTML")
            return

    removed = await store.remove_day_note(target_date, idx)
    if removed == 0:
        await message.answer(f"На <b>{target_date.strftime('%d.%m.%Y')}</b> таких закреплённых сообщений нет.", parse_mode="HTML")
        return

    await message.answer(
        f"🗑 Удалено сообщений за <b>{target_date.strftime('%d.%m.%Y')}</b>: {removed}.",
        parse_mode="HTML",
    )


@admin_router.message(Command("notes"))
async def cmd_list_notes(
    message: Message,
    settings: Settings,
    store: StateStore,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return

    if not store.state.day_notes:
        await message.answer("📌 Закреплённых сообщений учителя пока нет.")
        return

    blocks: list[str] = ["📌 <b>Закреплённые сообщения учителя:</b>"]
    for iso_date in sorted(store.state.day_notes.keys()):
        notes = store.state.day_notes[iso_date]
        if not notes:
            continue
        try:
            d = dt.date.fromisoformat(iso_date)
            label = f"{WEEKDAY_NAMES_SHORT[d.weekday()]}, {d.strftime('%d.%m.%Y')}"
        except ValueError:
            label = iso_date
        lines = [f"📅 <b>{label}</b>"]
        for i, n in enumerate(notes, start=1):
            lines.append(f"  {i}. {html.escape(n)}")
        blocks.append("\n".join(lines))

    await message.answer("\n\n".join(blocks), parse_mode="HTML")


@admin_router.message(Command("debug_api"))
async def cmd_debug_api(
    message: Message,
    command: CommandObject,
    settings: Settings,
    bars: BarsClient,
) -> None:
    if not _is_admin(message.from_user.id if message.from_user else None, settings):
        return
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Отправляй /debug_api в личные сообщения боту.")
        return

    arg = (command.args or "").strip()
    today = dt.datetime.now(settings.tz).date()
    try:
        target = dt.date.fromisoformat(arg) if arg else today
    except ValueError:
        await message.answer("Формат даты: YYYY-MM-DD (например /debug_api 2026-12-07).")
        return

    raw = await bars.fetch_raw_debug(target)
    payload = json.dumps(raw, ensure_ascii=False, indent=2).encode("utf-8")
    doc = BufferedInputFile(payload, filename=f"debug_{target.isoformat()}.json")
    await message.answer_document(doc, caption=f"Сырой ответ API за {target.isoformat()}")

from __future__ import annotations

import asyncio
import datetime as dt
import logging

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .bars_client import (
    BarsClient,
    BarsError,
    SessionExpiredError,
    SessionMissingError,
    SessionStatus,
)
from .config import Settings, StateStore, _parse_hhmm
from .formatters import build_day_keyboard, format_day_message, next_school_day

logger = logging.getLogger(__name__)


def build_expired_alert_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔑 Обновить cookie",
                    callback_data="admin:prompt_cookie",
                )
            ]
        ]
    )


class BotScheduler:
    """Manages periodic session keep-alive pings and daily group homework broadcasts."""

    def __init__(
        self,
        bot: Bot,
        settings: Settings,
        store: StateStore,
        bars: BarsClient,
    ) -> None:
        self.bot = bot
        self.settings = settings
        self.store = store
        self.bars = bars
        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()
        self._ping_lock = asyncio.Lock()

    def start(self) -> None:
        self._stop_event.clear()
        self._tasks = [
            asyncio.create_task(self._keepalive_loop(), name="keepalive_loop"),
            asyncio.create_task(self._daily_post_loop(), name="daily_post_loop"),
        ]

    async def stop(self) -> None:
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def notify_admin_expired(self, reason: str) -> None:
        """Send a single DM alert to the admin when the session expires."""
        if self.store.state.notified_expired:
            return
        self.store.state.notified_expired = True
        self.store.state.last_ping_ok = False
        self.store.state.last_ping_error = reason
        await self.store.save()

        text = (
            "⚠️ <b>Сессия eschool.49gov.ru слетела!</b>\n\n"
            f"Причина: <code>{reason}</code>\n\n"
            "Нажми кнопку ниже или отправь команду:\n"
            "<code>/set_cookie твой_sessionid</code>"
        )
        try:
            await self.bot.send_message(
                chat_id=self.settings.admin_user_id,
                text=text,
                parse_mode="HTML",
                reply_markup=build_expired_alert_keyboard(),
            )
        except Exception as exc:
            logger.error("Failed to send expiry DM to admin: %s", exc)

    async def ping_once(self, *, notify_on_expiry: bool = True) -> SessionStatus:
        """Execute one keep-alive ping and update persisted state."""
        async with self._ping_lock:
            now_str = dt.datetime.now(self.settings.tz).strftime("%d.%m.%Y %H:%M:%S")
            if not self.store.state.cookie.strip():
                status = SessionStatus(valid=False, reason="Cookie не задан")
                self.store.state.last_ping_at = now_str
                self.store.state.last_ping_ok = False
                self.store.state.last_ping_error = status.reason
                await self.store.save()
                if notify_on_expiry:
                    await self.notify_admin_expired(status.reason or "Cookie не задан")
                return status

            try:
                status = await self.bars.check_session()
            except BarsError as exc:
                # Transient network error: record it, do not treat as expired cookie
                self.store.state.last_ping_at = now_str
                self.store.state.last_ping_error = str(exc)
                await self.store.save()
                logger.warning("Keep-alive network error: %s", exc)
                return SessionStatus(valid=False, reason=str(exc))

            self.store.state.last_ping_at = now_str
            if status.valid:
                self.store.state.last_ping_ok = True
                self.store.state.last_ping_error = None
                self.store.state.notified_expired = False
                if status.user_name:
                    self.store.state.last_user_name = status.user_name
                await self.store.save()
                return status

            self.bars.clear_cache()
            self.store.state.last_ping_ok = False
            self.store.state.last_ping_error = status.reason or "Сессия истекла"
            await self.store.save()
            if notify_on_expiry:
                await self.notify_admin_expired(self.store.state.last_ping_error)
            return status

    async def post_daily_homework(self, *, force: bool = False) -> tuple[bool, str]:
        """Send tomorrow's (or next school day's) homework to the configured group."""
        chat_id = self.store.state.target_chat_id
        if not chat_id:
            return False, "Целевая группа (TARGET_CHAT_ID) не задана."

        now = dt.datetime.now(self.settings.tz)
        today = now.date()
        target_date = next_school_day(today)

        try:
            plan = await self.bars.get_day_plan(target_date, force_refresh=True)
        except (SessionMissingError, SessionExpiredError) as exc:
            await self.notify_admin_expired(str(exc))
            return False, f"Сессия неактивна: {exc}"
        except BarsError as exc:
            return False, f"Ошибка запроса к дневнику: {exc}"

        if not force and not plan.lessons and plan.is_holiday:
            return False, "Завтра выходной/каникулы — рассылка пропущена."

        text = format_day_message(
            plan,
            today,
            title_prefix="🌙 <b>Ежедневная рассылка ДЗ</b>",
            notes=self.store.get_day_notes(target_date),
        )
        kb = build_day_keyboard(target_date, today, plan=plan, eschool_host=self.settings.eschool_host)
        await self.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        self.store.state.last_daily_post_date = today.isoformat()
        await self.store.save()
        return True, f"Отправлено в чат {chat_id} на {target_date.strftime('%d.%m.%Y')}."

    async def _keepalive_loop(self) -> None:
        interval = self.settings.keepalive_interval_minutes * 60
        while not self._stop_event.is_set():
            try:
                await self.ping_once(notify_on_expiry=True)
            except Exception as exc:
                logger.exception("Unexpected error in keepalive_loop: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _daily_post_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                state = self.store.state
                if (
                    state.daily_post_enabled
                    and state.daily_post_time
                    and state.target_chat_id
                ):
                    now = dt.datetime.now(self.settings.tz)
                    today_iso = now.date().isoformat()
                    if state.last_daily_post_date != today_iso:
                        hour, minute = _parse_hhmm(state.daily_post_time)
                        now_mins = now.hour * 60 + now.minute
                        target_mins = hour * 60 + minute
                        if 0 <= (now_mins - target_mins) < 15:
                            ok, msg = await self.post_daily_homework(force=False)
                            logger.info("Daily post attempt: ok=%s msg=%s", ok, msg)
                            # Mark today done even on holiday skip so we don't retry every 30s
                            if state.last_daily_post_date != today_iso and "выходной" in msg.lower():
                                state.last_daily_post_date = today_iso
                                await self.store.save()
            except Exception as exc:
                logger.exception("Unexpected error in daily_post_loop: %s", exc)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30)
            except asyncio.TimeoutError:
                continue

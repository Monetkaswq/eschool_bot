from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from eschool_bot.bars_client import (
    Attachment,
    SessionStatus,
    merge_schedule_and_homework,
    merge_set_cookies,
    normalize_cookie,
)
from eschool_bot.config import Settings, StateStore, resolve_timezone
from eschool_bot.formatters import (
    build_day_keyboard,
    detect_assessment,
    format_day_message,
    format_tests_message,
    format_week_messages,
    parse_date_arg,
)
from eschool_bot.scheduler import BotScheduler


def test_normalize_cookie_variants() -> None:
    assert normalize_cookie("abc123") == "sessionid=abc123"
    assert normalize_cookie("Cookie: csrftoken=xyz; sessionid=abc123") == "csrftoken=xyz; sessionid=abc123"
    assert normalize_cookie('"sessionid=abc123"') == "sessionid=abc123"
    assert normalize_cookie("   ") == ""


def test_merge_set_cookies_updates_sessionid() -> None:
    updated = merge_set_cookies(
        "csrftoken=old; sessionid=old_id",
        ["sessionid=new_id; Path=/; HttpOnly; SameSite=Lax"],
    )
    assert "sessionid=new_id" in updated
    assert "csrftoken=old" in updated


def test_merge_schedule_and_homework() -> None:
    week = [dt.date(2026, 12, 7) + dt.timedelta(days=i) for i in range(6)]
    schedule_payload = {
        "days": [
            {
                "date": "2026-12-08",
                "lessons": [
                    {
                        "index": 2,
                        "discipline": "<span>Алгебра</span>",
                        "time_begin": "09:20",
                        "time_end": "10:00",
                        "room": "204",
                    },
                    {
                        "index": 1,
                        "discipline": "Физика",
                        "time_begin": "08:30",
                        "time_end": "09:10",
                    },
                ],
            }
        ]
    }
    homework_payload = {
        "days": [
            {
                "date": "2026-12-08",
                "homeworks": [
                    {
                        "discipline": "Алгебра",
                        "homework": "<p>Стр. 45<br/>№ 123 &amp; 124\u200b</p>",
                        "materials": [{"name": "Лист.pdf", "url": "/files/1.pdf"}],
                    }
                ],
            }
        ]
    }

    plans = merge_schedule_and_homework(
        week,
        schedule_payload,
        homework_payload,
        base_url="https://eschool.49gov.ru",
    )
    tue = plans[dt.date(2026, 12, 8)]
    assert [l.subject for l in tue.lessons] == ["Физика", "Алгебра"]
    assert tue.lessons[1].homework == "Стр. 45\n№ 123 & 124"
    assert tue.lessons[1].room == "204"
    assert tue.lessons[1].attachments[0].url == "https://eschool.49gov.ru/files/1.pdf"


def test_parse_date_arg() -> None:
    monday = dt.date(2026, 12, 7)
    assert parse_date_arg(None, monday) == monday
    assert parse_date_arg("завтра", monday) == dt.date(2026, 12, 8)
    assert parse_date_arg("пт", monday) == dt.date(2026, 12, 11)
    assert parse_date_arg("12.12", monday) == dt.date(2026, 12, 12)
    assert parse_date_arg("invalid", monday) is None

    sunday = dt.date(2026, 12, 13)
    assert parse_date_arg(None, sunday) == dt.date(2026, 12, 14)
    assert parse_date_arg("вт", sunday) == dt.date(2026, 12, 15)


def test_formatters_and_escaping() -> None:
    week = [dt.date(2026, 12, 7) + dt.timedelta(days=i) for i in range(6)]
    plans = merge_schedule_and_homework(
        week,
        None,
        [{"date": "2026-12-07", "discipline": "Информатика", "homework": "a < b & c > d"}],
    )
    msg = format_day_message(plans[week[0]], week[0])
    assert "a &lt; b &amp; c &gt; d" in msg
    kb = build_day_keyboard(week[0], week[0])
    assert kb.inline_keyboard[0][1].callback_data == "dz:2026-12-07"

    week_msgs = format_week_messages([plans[d] for d in week], week[0])
    assert len(week_msgs) == 1
    assert "Информатика" in week_msgs[0]


@pytest.mark.asyncio
async def test_scheduler_notifies_admin_once_on_expiry(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123:ABC",
        admin_user_id=999,
        target_chat_id=-1001,
        eschool_host="https://eschool.49gov.ru",
        initial_cookie="sessionid=bad",
        timezone_name="Asia/Magadan",
        tz=resolve_timezone("Asia/Magadan"),
        keepalive_interval_minutes=20,
        daily_post_time="18:00",
        cache_ttl_minutes=10,
        data_dir=tmp_path,
    )
    store = StateStore(tmp_path / "state.json", settings)

    fake_bot = SimpleNamespace(send_message=AsyncMock())
    fake_bars = SimpleNamespace(
        check_session=AsyncMock(return_value=SessionStatus(valid=False, reason="Expired")),
        clear_cache=lambda: None,
    )

    scheduler = BotScheduler(bot=fake_bot, settings=settings, store=store, bars=fake_bars)

    st1 = await scheduler.ping_once(notify_on_expiry=True)
    assert not st1.valid
    assert fake_bot.send_message.await_count == 1
    assert store.state.notified_expired is True

    # Second ping while still expired must not spam admin
    await scheduler.ping_once(notify_on_expiry=True)
    assert fake_bot.send_message.await_count == 1

    # Updating cookie clears notified_expired, and valid ping succeeds
    await store.update_cookie("sessionid=good")
    assert store.state.notified_expired is False
    fake_bars.check_session = AsyncMock(
        return_value=SessionStatus(valid=True, user_name="Иванов И.")
    )
    st2 = await scheduler.ping_once(notify_on_expiry=True)
    assert st2.valid
    assert store.state.last_user_name == "Иванов И."


def test_consecutive_same_lessons_subgroups_and_assessments() -> None:
    week = [dt.date(2026, 12, 7) + dt.timedelta(days=i) for i in range(6)]
    homework_payload = [
        {
            "date": "2026-12-08",
            "homeworks": [
                {
                    "discipline": "Геометрия",
                    "homework": "<p>п.21 №41</p>",
                    "schedulelessontype": "Контрольная работа",
                    "teacher": "Белоусова Лилия Владимировна",
                    "theme": "Контрольная работа №2",
                },
                {
                    "discipline": "Физика",
                    "homework": "<p>§31</p>",
                    "schedulelessontype": "Самостоятельная работа",
                    "teacher": "Макаренко Анастасия Игоревна",
                },
                {
                    "discipline": "Иностранный язык (англ)",
                    "homework": "<p>упр.4, стр.58</p>",
                    "schedulelessontype": "Работа на уроке",
                    "teacher": "Гуменюк Елена Викторовна",
                },
                {
                    "discipline": "Иностранный язык (англ)",
                    "homework": "",
                    "schedulelessontype": "Работа на уроке",
                    "teacher": "Гуменюк Елена Викторовна",
                },
            ],
        }
    ]
    plans = merge_schedule_and_homework(week, None, homework_payload)
    tue = plans[dt.date(2026, 12, 8)]
    assert len(tue.lessons) == 4
    assert [l.number for l in tue.lessons] == [1, 2, 3, 4]
    assert detect_assessment(tue.lessons[0]) == ("🚨", "Контрольная работа")
    assert detect_assessment(tue.lessons[1]) == ("⚠️", "Самостоятельная работа")
    assert detect_assessment(tue.lessons[2]) is None

    day_msg = format_day_message(
        tue,
        dt.date(2026, 12, 8),
        notes=["1 урок отменён, приходим к 9:20"],
    )
    assert "🚨 <b>КОНТРОЛЬНАЯ РАБОТА</b>" in day_msg
    assert "⚠️ <b>Самостоятельная работа</b>" in day_msg
    assert "Белоусова" not in day_msg
    assert "Макаренко" not in day_msg
    assert day_msg.count("1 группа") == 2
    assert "Елена Викторовна" in day_msg
    assert "Ирина Геннадьевна" in day_msg
    assert "От классного руководителя:" in day_msg
    assert "1 урок отменён, приходим к 9:20" in day_msg

    # Verify next-week button and protected file download button
    tue.lessons[0].attachments.append(
        Attachment(name="task.docx", url="https://eschool.49gov.ru/media/uploads/task.docx")
    )
    kb = build_day_keyboard(dt.date(2026, 12, 8), dt.date(2026, 12, 8), plan=tue)
    all_buttons = [btn for row in kb.inline_keyboard for btn in row]
    assert any(b.callback_data == "dz:2026-12-14" and "След. неделя" in b.text for b in all_buttons)
    assert any(b.callback_data == "file:2026-12-08:0:0" and "task.docx" in b.text for b in all_buttons)

    tests_msg = format_tests_message([plans[d] for d in week], dt.date(2026, 12, 8))
    assert "Геометрия" in tests_msg
    assert "Физика" in tests_msg


@pytest.mark.asyncio
async def test_state_store_day_notes_persistence(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123:ABC",
        admin_user_id=999,
        target_chat_id=None,
        eschool_host="https://eschool.49gov.ru",
        initial_cookie="",
        timezone_name="Asia/Magadan",
        tz=resolve_timezone("Asia/Magadan"),
        keepalive_interval_minutes=20,
        daily_post_time="18:00",
        cache_ttl_minutes=10,
        data_dir=tmp_path,
    )
    store = StateStore(tmp_path / "state.json", settings)
    d = dt.date(2026, 12, 14)
    assert await store.add_day_note(d, "Принести сменку") == 1
    assert await store.add_day_note(d, "Замена: 3 урок химия") == 2

    reloaded = StateStore(tmp_path / "state.json", settings)
    assert reloaded.get_day_notes(d) == ["Принести сменку", "Замена: 3 урок химия"]
    assert await reloaded.remove_day_note(d, 1) == 1
    assert reloaded.get_day_notes(d) == ["Замена: 3 урок химия"]
    assert await reloaded.remove_day_note(d) == 1
    assert reloaded.get_day_notes(d) == []

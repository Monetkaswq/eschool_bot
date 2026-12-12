from __future__ import annotations

import datetime as dt
import html
import re

from dataclasses import dataclass

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .bars_client import DayPlan, LessonEntry


@dataclass(frozen=True)
class SubgroupConfig:
    """Subgroup teacher labels for subjects split into two class halves."""

    group1_teacher: str
    group2_teacher: str


DEFAULT_SUBGROUP_SUBJECTS: dict[str, SubgroupConfig] = {
    "иностранный язык (англ)": SubgroupConfig(
        group1_teacher="Елена Викторовна",
        group2_teacher="Ирина Геннадьевна",
    ),
    "английский язык": SubgroupConfig(
        group1_teacher="Елена Викторовна",
        group2_teacher="Ирина Геннадьевна",
    ),
}

WEEKDAY_NAMES_FULL = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)

WEEKDAY_NAMES_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")

_WEEKDAY_ALIASES: dict[str, int] = {
    "пн": 0,
    "понедельник": 0,
    "вт": 1,
    "вторник": 1,
    "ср": 2,
    "среда": 2,
    "среду": 2,
    "чт": 3,
    "четверг": 3,
    "пт": 4,
    "пятница": 4,
    "пятницу": 4,
    "сб": 5,
    "суббота": 5,
    "субботу": 5,
    "вс": 6,
    "воскресенье": 6,
}

TELEGRAM_MAX_LEN = 4000


def parse_date_arg(arg: str | None, today: dt.date) -> dt.date | None:
    """Parse `/dz` date argument such as `завтра`, `пн`, `08.12`, or `2026-12-08`."""
    if arg is None or not arg.strip():
        return today if today.weekday() < 6 else today + dt.timedelta(days=1)

    token = arg.strip().lower()
    if token in ("сегодня", "с", "today"):
        return today
    if token in ("завтра", "з", "tomorrow"):
        return today + dt.timedelta(days=1)
    if token in ("послезавтра", "пз"):
        return today + dt.timedelta(days=2)
    if token in ("вчера", "в", "yesterday"):
        return today - dt.timedelta(days=1)

    if token in _WEEKDAY_ALIASES:
        target_wd = _WEEKDAY_ALIASES[token]
        # On Sunday, weekday shortcuts refer to the upcoming week; otherwise current Mon-Sun week
        base_monday = (
            today + dt.timedelta(days=1)
            if today.weekday() == 6
            else today - dt.timedelta(days=today.weekday())
        )
        return base_monday + dt.timedelta(days=target_wd)

    # DD.MM or DD.MM.YYYY
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?", token)
    if m:
        day_num, month_num = int(m.group(1)), int(m.group(2))
        year_num = int(m.group(3)) if m.group(3) else today.year
        try:
            return dt.date(year_num, month_num, day_num)
        except ValueError:
            return None

    # YYYY-MM-DD
    try:
        return dt.date.fromisoformat(token)
    except ValueError:
        return None


def next_school_day(today: dt.date) -> dt.date:
    """Return tomorrow, skipping Sunday to Monday."""
    tomorrow = today + dt.timedelta(days=1)
    if tomorrow.weekday() == 6:
        return tomorrow + dt.timedelta(days=1)
    return tomorrow


def _date_badge(target: dt.date, today: dt.date) -> str:
    if target == today:
        return " (сегодня)"
    if target == today + dt.timedelta(days=1):
        return " (завтра)"
    if target == today - dt.timedelta(days=1):
        return " (вчера)"
    return ""


def _short_teacher(full_name: str | None) -> str | None:
    """Format 'Фамилия Имя Отчество' as 'Фамилия И.О.' for compact headers."""
    if not full_name:
        return None
    parts = [p for p in full_name.strip().split() if p]
    if len(parts) >= 3:
        return f"{parts[0]} {parts[1][0]}.{parts[2][0]}."
    if len(parts) == 2:
        return f"{parts[0]} {parts[1][0]}."
    return parts[0] if parts else None


def _name_patronymic(full_name: str | None) -> str | None:
    """Format 'Фамилия Имя Отчество' as 'Имя Отчество'."""
    if not full_name:
        return None
    parts = [p for p in full_name.strip().split() if p]
    if len(parts) >= 3:
        return f"{parts[1]} {parts[2]}"
    return " ".join(parts) if parts else None


def _match_subgroup(subject: str) -> SubgroupConfig | None:
    norm = re.sub(r"\s+", " ", subject.strip().lower())
    return DEFAULT_SUBGROUP_SUBJECTS.get(norm)


def _is_protected_eschool_url(url: str | None, eschool_host: str = "https://eschool.49gov.ru") -> bool:
    if not url:
        return False
    host = eschool_host.rstrip("/")
    return url.startswith("/") or url.startswith(f"{host}/")


def _format_attachments(lesson: LessonEntry, eschool_host: str = "https://eschool.49gov.ru") -> list[str]:
    out: list[str] = []
    for att in lesson.attachments:
        att_name = html.escape(att.name)
        if att.url and not _is_protected_eschool_url(att.url, eschool_host):
            out.append(f'📎 <a href="{html.escape(att.url, quote=True)}">{att_name}</a>')
        elif att.url:
            out.append(f"📎 {att_name} <i>(скачать кнопкой ниже)</i>")
        else:
            out.append(f"📎 {att_name}")
    return out


_ROUTINE_LESSON_TYPES = {
    "работа на уроке",
    "урок",
    "лекция",
    "ответ на уроке",
    "обычный урок",
}

_CRITICAL_ASSESSMENT_KEYWORDS = (
    "контрольн",
    "экзамен",
    "впр",
    "диагностич",
    "административн",
    "итогов",
)

_WARNING_ASSESSMENT_KEYWORDS = (
    "самостоятельн",
    "проверочн",
    "тест",
    "зачет",
    "зачёт",
    "диктант",
    "сочинен",
    "изложен",
    "лабораторн",
    "практическ",
)

_TOPIC_ASSESSMENT_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("контрольная работа", "🚨", "Контрольная работа"),
    ("административная работа", "🚨", "Административная работа"),
    ("диагностическая работа", "🚨", "Диагностическая работа"),
    ("самостоятельная работа", "⚠️", "Самостоятельная работа"),
    ("проверочная работа", "⚠️", "Проверочная работа"),
    ("зачетная работа", "⚠️", "Зачётная работа"),
    ("зачётная работа", "⚠️", "Зачётная работа"),
    ("лабораторная работа", "⚠️", "Лабораторная работа"),
)


def detect_assessment(lesson: LessonEntry) -> tuple[str, str] | None:
    """Return (emoji, label) if the lesson is a test, quiz, or graded work."""
    raw_type = (lesson.lesson_type or "").strip()
    low_type = raw_type.lower()
    if raw_type and low_type not in _ROUTINE_LESSON_TYPES:
        if any(kw in low_type for kw in _CRITICAL_ASSESSMENT_KEYWORDS):
            return "🚨", raw_type
        if any(kw in low_type for kw in _WARNING_ASSESSMENT_KEYWORDS):
            return "⚠️", raw_type
        return "⚠️", raw_type

    low_topic = (lesson.topic or "").strip().lower()
    if low_topic:
        for needle, icon, label in _TOPIC_ASSESSMENT_PATTERNS:
            if needle in low_topic:
                return icon, label
    return None


def _format_lesson(lesson: LessonEntry, fallback_idx: int) -> str:
    num = lesson.number if lesson.number is not None else fallback_idx
    subject = html.escape(lesson.subject or "Предмет")
    subgroup = _match_subgroup(lesson.subject or "")
    assessment = detect_assessment(lesson)

    meta_parts: list[str] = []
    if lesson.time_start and lesson.time_end:
        meta_parts.append(f"{html.escape(lesson.time_start)}–{html.escape(lesson.time_end)}")
    elif lesson.time_start:
        meta_parts.append(html.escape(lesson.time_start))
    if lesson.room:
        meta_parts.append(f"каб. {html.escape(lesson.room)}")

    meta = f" <i>({', '.join(meta_parts)})</i>" if meta_parts else ""
    lines = [f"<b>{num}. {subject}</b>{meta}"]

    if assessment:
        icon, label = assessment
        lines.append(f"{icon} <b>{html.escape(label.upper() if icon == '🚨' else label)}</b>")

    if subgroup:
        g1_teacher = _name_patronymic(lesson.teacher) or subgroup.group1_teacher
        lines.append(f"👥 <b>1 группа</b> <i>({html.escape(g1_teacher)})</i>:")
        if lesson.homework:
            lines.append(f"📝 {html.escape(lesson.homework)}")
        else:
            lines.append("<i>ДЗ не задано</i>")
        lines.extend(_format_attachments(lesson))
        lines.append(f"👥 <b>2 группа</b> <i>({html.escape(subgroup.group2_teacher)})</i>:")
        lines.append("⏳ <i>ДЗ пока не подключено</i>")
        return "\n".join(lines)

    if lesson.homework:
        lines.append(f"📝 {html.escape(lesson.homework)}")
    else:
        lines.append("<i>ДЗ не задано</i>")

    lines.extend(_format_attachments(lesson))
    return "\n".join(lines)


def _format_notes_block(notes: list[str] | None) -> str:
    if not notes:
        return ""
    body = "\n".join(f"• {html.escape(n)}" for n in notes if n.strip())
    if not body:
        return ""
    return f"📢 <b>От классного руководителя:</b>\n{body}"


def format_day_message(
    plan: DayPlan,
    today: dt.date,
    *,
    title_prefix: str = "📚 <b>Расписание и ДЗ</b>",
    notes: list[str] | None = None,
) -> str:
    """Format a single day's schedule, homework, and pinned teacher notes as Telegram HTML."""
    wd_name = WEEKDAY_NAMES_FULL[plan.date.weekday()]
    badge = _date_badge(plan.date, today)
    header = f"{title_prefix}\n📅 <b>{wd_name}, {plan.date.strftime('%d.%m.%Y')}</b>{badge}"
    notes_block = _format_notes_block(notes)

    if plan.is_holiday:
        holiday = html.escape(plan.holiday_name) if plan.holiday_name else "Выходной / каникулы"
        text = f"{header}\n\n🎉 {holiday}"
        return f"{text}\n\n{notes_block}" if notes_block else text

    if not plan.lessons:
        text = f"{header}\n\n<i>Уроков и домашних заданий на этот день нет.</i>"
        return f"{text}\n\n{notes_block}" if notes_block else text

    blocks = [_format_lesson(lesson, idx) for idx, lesson in enumerate(plan.lessons, start=1)]
    text = f"{header}\n\n" + "\n\n".join(blocks)
    if notes_block:
        text = f"{text}\n\n{notes_block}"

    if len(text) > TELEGRAM_MAX_LEN:
        trimmed = text[: TELEGRAM_MAX_LEN - 40].rsplit("\n", 1)[0]
        text = f"{trimmed}\n\n<i>…сообщение обрезано по лимиту Telegram</i>"
    return text


def format_week_messages(
    plans: list[DayPlan],
    today: dt.date,
    *,
    notes_by_date: dict[str, list[str]] | None = None,
) -> list[str]:
    """Format a week's homework into one or more Telegram HTML messages."""
    if not plans:
        return ["📆 <b>ДЗ на неделю</b>\n\n<i>Нет данных за эту неделю.</i>"]

    start_d = plans[0].date.strftime("%d.%m")
    end_d = plans[-1].date.strftime("%d.%m.%Y")
    header = f"📆 <b>ДЗ и расписание на неделю ({start_d} – {end_d})</b>"

    day_sections: list[str] = []
    for plan in plans:
        wd = WEEKDAY_NAMES_SHORT[plan.date.weekday()]
        badge = _date_badge(plan.date, today)
        day_head = f"📅 <b>{wd}, {plan.date.strftime('%d.%m')}</b>{badge}"
        day_notes = (notes_by_date or {}).get(plan.date.isoformat(), [])

        if plan.is_holiday:
            holiday = html.escape(plan.holiday_name or "Выходной")
            sec = f"{day_head}\n🎉 {holiday}"
            if day_notes:
                sec += "\n" + "\n".join(f"  📢 {html.escape(n)}" for n in day_notes)
            day_sections.append(sec)
            continue
        if not plan.lessons:
            sec = f"{day_head}\n<i>Нет уроков</i>"
            if day_notes:
                sec += "\n" + "\n".join(f"  📢 {html.escape(n)}" for n in day_notes)
            day_sections.append(sec)
            continue

        rows: list[str] = [day_head]
        for idx, lesson in enumerate(plan.lessons, start=1):
            num = lesson.number if lesson.number is not None else idx
            subj = html.escape(lesson.subject or "Предмет")
            assessment = detect_assessment(lesson)
            tag = f" {assessment[0]} <i>[{html.escape(assessment[1])}]</i>" if assessment else ""
            subgroup = _match_subgroup(lesson.subject or "")
            if subgroup:
                g1_teacher = _name_patronymic(lesson.teacher) or subgroup.group1_teacher
                if lesson.homework:
                    hw_one_line = html.escape(lesson.homework.replace("\n", "; "))
                    rows.append(
                        f"  {num}. <b>{subj}</b>{tag}\n"
                        f"     • 1 гр. ({html.escape(g1_teacher)}): {hw_one_line}\n"
                        f"     • 2 гр. ({html.escape(subgroup.group2_teacher)}): <i>пока не подключено</i>"
                    )
                else:
                    rows.append(
                        f"  {num}. <b>{subj}</b>{tag}\n"
                        f"     • 1 гр. ({html.escape(g1_teacher)}): <i>—</i>\n"
                        f"     • 2 гр. ({html.escape(subgroup.group2_teacher)}): <i>пока не подключено</i>"
                    )
            elif lesson.homework:
                hw_one_line = html.escape(lesson.homework.replace("\n", "; "))
                rows.append(f"  {num}. <b>{subj}</b>{tag}: {hw_one_line}")
            else:
                rows.append(f"  {num}. <b>{subj}</b>{tag}: <i>—</i>")
        for note in day_notes:
            rows.append(f"  📢 {html.escape(note.replace(chr(10), ' '))}")
        day_sections.append("\n".join(rows))

    messages: list[str] = []
    current = header
    for section in day_sections:
        candidate = f"{current}\n\n{section}"
        if len(candidate) <= TELEGRAM_MAX_LEN:
            current = candidate
        else:
            messages.append(current)
            current = section
    if current:
        messages.append(current)
    return messages


def format_tests_message(plans: list[DayPlan], today: dt.date) -> str:
    """Format all tests, quizzes, and graded works found in the given week."""
    if not plans:
        return "🚨 <b>Контрольные и самостоятельные</b>\n\n<i>Нет данных за эту неделю.</i>"

    start_d = plans[0].date.strftime("%d.%m")
    end_d = plans[-1].date.strftime("%d.%m.%Y")
    header = f"🚨 <b>Контрольные и самостоятельные ({start_d} – {end_d})</b>"

    rows: list[str] = []
    for plan in plans:
        wd = WEEKDAY_NAMES_SHORT[plan.date.weekday()]
        badge = _date_badge(plan.date, today)
        for lesson in plan.lessons:
            assessment = detect_assessment(lesson)
            if not assessment:
                continue
            icon, label = assessment
            subj = html.escape(lesson.subject or "Предмет")
            line = f"{icon} <b>{wd}, {plan.date.strftime('%d.%m')}</b>{badge} — <b>{subj}</b> ({html.escape(label)})"
            if lesson.topic:
                line += f"\n    <i>{html.escape(lesson.topic)}</i>"
            rows.append(line)

    if not rows:
        return f"{header}\n\n<i>На эту неделю контрольных и самостоятельных не отмечено.</i>"
    return f"{header}\n\n" + "\n\n".join(rows)


def build_day_keyboard(
    target_date: dt.date,
    today: dt.date,
    *,
    plan: DayPlan | None = None,
    eschool_host: str = "https://eschool.49gov.ru",
) -> InlineKeyboardMarkup:
    """Build inline navigation and file-download buttons below a daily homework message."""
    prev_day = target_date - dt.timedelta(days=1)
    next_day = target_date + dt.timedelta(days=1)
    monday = target_date - dt.timedelta(days=target_date.weekday())
    next_monday = monday + dt.timedelta(days=7)

    row_nav = [
        InlineKeyboardButton(text="⬅️ Пред.", callback_data=f"dz:{prev_day.isoformat()}"),
        InlineKeyboardButton(text="📅 Сегодня", callback_data=f"dz:{today.isoformat()}"),
        InlineKeyboardButton(text="➡️ След.", callback_data=f"dz:{next_day.isoformat()}"),
    ]

    row_weekdays: list[InlineKeyboardButton] = []
    for i in range(6):
        d = monday + dt.timedelta(days=i)
        label = WEEKDAY_NAMES_SHORT[i]
        if d == target_date:
            label = f"• {label} •"
        row_weekdays.append(
            InlineKeyboardButton(text=label, callback_data=f"dz:{d.isoformat()}")
        )

    row_actions = [
        InlineKeyboardButton(text="📆 Вся неделя", callback_data=f"week:{monday.isoformat()}"),
        InlineKeyboardButton(text="⏭ След. неделя", callback_data=f"dz:{next_monday.isoformat()}"),
        InlineKeyboardButton(text="🔄 Обновить", callback_data=f"refresh:{target_date.isoformat()}"),
    ]

    rows: list[list[InlineKeyboardButton]] = [row_nav, row_weekdays, row_actions]

    if plan is not None:
        for l_idx, lesson in enumerate(plan.lessons):
            for a_idx, att in enumerate(lesson.attachments):
                if _is_protected_eschool_url(att.url, eschool_host):
                    short_name = att.name if len(att.name) <= 32 else f"{att.name[:29]}..."
                    rows.append(
                        [
                            InlineKeyboardButton(
                                text=f"📎 {short_name}",
                                callback_data=f"file:{target_date.isoformat()}:{l_idx}:{a_idx}",
                            )
                        ]
                    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_week_keyboard(monday: dt.date) -> InlineKeyboardMarkup:
    """Build inline navigation buttons below a weekly homework message."""
    prev_week = monday - dt.timedelta(days=7)
    next_week = monday + dt.timedelta(days=7)

    row_days = [
        InlineKeyboardButton(
            text=f"{WEEKDAY_NAMES_SHORT[i]} {(monday + dt.timedelta(days=i)).strftime('%d.%m')}",
            callback_data=f"dz:{(monday + dt.timedelta(days=i)).isoformat()}",
        )
        for i in range(6)
    ]
    row_weeks = [
        InlineKeyboardButton(text="⬅️ Пред. неделя", callback_data=f"week:{prev_week.isoformat()}"),
        InlineKeyboardButton(text="➡️ След. неделя", callback_data=f"week:{next_week.isoformat()}"),
    ]
    row_refresh = [
        InlineKeyboardButton(text="🔄 Обновить неделю", callback_data=f"week_refresh:{monday.isoformat()}"),
    ]
    return InlineKeyboardMarkup(
        inline_keyboard=[row_days[:3], row_days[3:], row_weeks, row_refresh]
    )

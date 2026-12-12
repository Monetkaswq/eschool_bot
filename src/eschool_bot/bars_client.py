from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from typing import Any

import aiohttp


PROFILE_URL = "/api/ProfileService/GetPersonData"
HOMEWORK_URL = "/api/HomeworkService/GetHomeworkFromRange"
SCHEDULE_URL = "/api/ScheduleService/GetSchedule"
DESK_URL = "/desk"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_TAG_BR_RE = re.compile(r"<\s*br\s*/?\s*>", re.IGNORECASE)
_TAG_P_END_RE = re.compile(r"</\s*(?:p|div|li)\s*>", re.IGNORECASE)
_TAG_ANY_RE = re.compile(r"</?[a-zA-Z][^>]*>")


class BarsError(Exception):
    """Base error for eschool.49gov.ru client."""


class SessionMissingError(BarsError):
    """Raised when no cookie is configured yet."""


class SessionExpiredError(BarsError):
    """Raised when the eschool session cookie is invalid or expired."""


class BarsRequestError(BarsError):
    """Raised on network or unexpected server errors."""


@dataclass
class Attachment:
    name: str
    url: str | None = None


@dataclass
class LessonEntry:
    number: int | None = None
    subject: str = ""
    time_start: str | None = None
    time_end: str | None = None
    room: str | None = None
    teacher: str | None = None
    topic: str | None = None
    lesson_type: str | None = None
    homework: str | None = None
    attachments: list[Attachment] = field(default_factory=list)


@dataclass
class DayPlan:
    date: dt.date
    lessons: list[LessonEntry] = field(default_factory=list)
    is_holiday: bool = False
    holiday_name: str | None = None


@dataclass
class SessionStatus:
    valid: bool
    user_name: str | None = None
    reason: str | None = None


def normalize_cookie(raw: str) -> str:
    """Normalize pasted cookie header or bare sessionid token into a Cookie string."""
    cleaned = raw.strip().strip('"').strip("'").strip()
    cleaned = re.sub(r"[\r\n]+", " ", cleaned)
    if cleaned.lower().startswith("cookie:"):
        cleaned = cleaned[7:].strip()
    if not cleaned:
        return ""
    if "=" not in cleaned:
        return f"sessionid={cleaned}"

    parts: list[str] = []
    for chunk in cleaned.split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            parts.append(f"{k}={v}")
    return "; ".join(parts)


def parse_cookie_dict(cookie_header: str) -> dict[str, str]:
    """Parse a Cookie header string into a key->value dict."""
    result: dict[str, str] = {}
    for chunk in cookie_header.split(";"):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        k, v = chunk.split("=", 1)
        k = k.strip()
        v = v.strip()
        if k:
            result[k] = v
    return result


def merge_set_cookies(current_cookie: str, set_cookie_headers: list[str]) -> str:
    """Merge Set-Cookie headers from HTTP responses into the stored Cookie header."""
    if not set_cookie_headers:
        return current_cookie
    cookies = parse_cookie_dict(current_cookie)
    changed = False
    for header in set_cookie_headers:
        parsed = SimpleCookie()
        try:
            parsed.load(header)
        except Exception:
            continue
        for name, morsel in parsed.items():
            if morsel.value and cookies.get(name) != morsel.value:
                cookies[name] = morsel.value
                changed = True
    if not changed:
        return current_cookie
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


def clean_text(value: Any) -> str:
    """Clean HTML markup, entities, and invisible spaces returned by BARs."""
    if value is None:
        return ""
    text = str(value).replace("\u200b", "")
    text = _TAG_BR_RE.sub("\n", text)
    text = _TAG_P_END_RE.sub("\n", text)
    text = _TAG_ANY_RE.sub("", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _parse_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    if not isinstance(value, str):
        return None
    raw = value.strip().split("T")[0].split(" ")[0]
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return dt.datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _norm_subject(name: str) -> str:
    return re.sub(r"\s+", " ", name.strip().lower())


def _extract_attachments(item: dict[str, Any], base_url: str) -> list[Attachment]:
    attachments: list[Attachment] = []
    for key in ("materials", "files", "attachments", "homework_files"):
        raw = item.get(key)
        if not isinstance(raw, list):
            continue
        for entry in raw:
            if isinstance(entry, str):
                attachments.append(Attachment(name=clean_text(entry) or "Файл"))
            elif isinstance(entry, dict):
                name = clean_text(
                    entry.get("name")
                    or entry.get("filename")
                    or entry.get("title")
                    or "Файл"
                )
                url = entry.get("url") or entry.get("link") or entry.get("file_url")
                if isinstance(url, str) and url.startswith("/"):
                    url = f"{base_url}{url}"
                attachments.append(
                    Attachment(name=name, url=url if isinstance(url, str) else None)
                )
    return attachments


def _extract_homework_text(item: dict[str, Any]) -> str:
    hw = item.get("homework")
    if hw is None:
        hw = item.get("text") or item.get("task") or item.get("description")
    if isinstance(hw, list):
        parts = [clean_text(x.get("text") or x.get("homework") or x) if isinstance(x, dict) else clean_text(x) for x in hw]
        return "\n".join(p for p in parts if p)
    if isinstance(hw, dict):
        return clean_text(hw.get("text") or hw.get("homework") or hw.get("description"))
    return clean_text(hw)


def _extract_day_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("days", "schedule", "homeworks", "items", "data", "result"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                nested = _extract_day_list(val)
                if nested:
                    return nested
    return []


def _parse_lesson_dict(item: dict[str, Any], base_url: str) -> LessonEntry:
    num_raw = item.get("index") or item.get("number") or item.get("lesson_num") or item.get("num")
    try:
        number = int(num_raw) if num_raw is not None else None
    except (TypeError, ValueError):
        number = None

    subject = clean_text(
        item.get("discipline")
        or item.get("subject")
        or item.get("lesson")
        or item.get("name")
        or ""
    )

    time_start = clean_text(item.get("time_begin") or item.get("start_time") or item.get("time_start")) or None
    time_end = clean_text(item.get("time_end") or item.get("end_time")) or None
    if not time_start and isinstance(item.get("time"), str) and "-" in item["time"]:
        parts = [p.strip() for p in item["time"].split("-", 1)]
        time_start = parts[0] or None
        time_end = parts[1] or None

    room = clean_text(item.get("room") or item.get("cabinet") or item.get("office")) or None
    teacher = clean_text(item.get("teacher") or item.get("employee")) or None
    topic = clean_text(item.get("theme") or item.get("topic")) or None
    lesson_type = clean_text(
        item.get("schedulelessontype")
        or item.get("lesson_type")
        or item.get("work_type")
        or item.get("type")
    ) or None
    homework = _extract_homework_text(item) or None
    attachments = _extract_attachments(item, base_url)

    return LessonEntry(
        number=number,
        subject=subject,
        time_start=time_start,
        time_end=time_end,
        room=room,
        teacher=teacher,
        topic=topic,
        lesson_type=lesson_type,
        homework=homework,
        attachments=attachments,
    )


def merge_schedule_and_homework(
    week_dates: list[dt.date],
    schedule_payload: Any,
    homework_payload: Any,
    base_url: str = "https://eschool.49gov.ru",
) -> dict[dt.date, DayPlan]:
    """Combine ScheduleService and HomeworkService payloads into DayPlan objects."""
    plans: dict[dt.date, DayPlan] = {d: DayPlan(date=d) for d in week_dates}

    def ingest(payload: Any, *, append_only: bool, is_homework_source: bool) -> None:
        items = _extract_day_list(payload)
        matched_ids: set[int] = set()
        for item in items:
            # Case 1: item represents a day containing lessons/homeworks list
            if any(k in item for k in ("lessons", "homeworks", "items", "schedule")):
                day_date = _parse_date(item.get("date") or item.get("day"))
                if day_date is None:
                    continue
                plan = plans.setdefault(day_date, DayPlan(date=day_date))
                if item.get("is_holiday"):
                    plan.is_holiday = True
                    plan.holiday_name = clean_text(item.get("holiday_name") or item.get("comment")) or None
                sub_items = (
                    item.get("lessons")
                    or item.get("homeworks")
                    or item.get("items")
                    or item.get("schedule")
                    or []
                )
                if isinstance(sub_items, list):
                    for idx, sub in enumerate(sub_items, start=1):
                        if isinstance(sub, dict):
                            entry = _parse_lesson_dict(sub, base_url)
                            if append_only:
                                if entry.number is None:
                                    entry.number = idx
                                if entry.subject or entry.homework:
                                    plan.lessons.append(entry)
                            else:
                                _merge_entry(plan, entry, is_homework_source, matched_ids)
                continue

            # Case 2: flat list of homework/lesson entries each carrying a date
            entry_date = _parse_date(
                item.get("date")
                or item.get("lesson_date")
                or item.get("homework_date")
                or item.get("target_date")
            )
            if entry_date is not None:
                plan = plans.setdefault(entry_date, DayPlan(date=entry_date))
                entry = _parse_lesson_dict(item, base_url)
                if append_only:
                    if entry.number is None:
                        entry.number = len(plan.lessons) + 1
                    if entry.subject or entry.homework:
                        plan.lessons.append(entry)
                else:
                    _merge_entry(plan, entry, is_homework_source, matched_ids)

    if schedule_payload is not None:
        ingest(schedule_payload, append_only=True, is_homework_source=False)
        if homework_payload is not None:
            ingest(homework_payload, append_only=False, is_homework_source=True)
    elif homework_payload is not None:
        # When schedule endpoint is absent (e.g. eschool.49gov.ru), homework payload
        # already contains each lesson in order, including repeated subjects on the same day.
        ingest(homework_payload, append_only=True, is_homework_source=True)

    for plan in plans.values():
        plan.lessons.sort(key=lambda l: (l.number if l.number is not None else 999, l.time_start or ""))

    return plans


def _merge_entry(
    plan: DayPlan,
    incoming: LessonEntry,
    is_homework_source: bool,
    matched_ids: set[int] | None = None,
) -> None:
    if not incoming.subject and not incoming.homework:
        return

    norm_in = _norm_subject(incoming.subject)
    match: LessonEntry | None = None

    # Prefer matching by subject + lesson number, then by first unmatched subject slot
    for existing in plan.lessons:
        if matched_ids is not None and id(existing) in matched_ids:
            continue
        if norm_in and _norm_subject(existing.subject) == norm_in:
            if incoming.number is not None and existing.number is not None:
                if incoming.number == existing.number:
                    match = existing
                    break
            else:
                match = existing
                if is_homework_source and not existing.homework:
                    break

    if match is None and incoming.number is not None:
        for existing in plan.lessons:
            if matched_ids is not None and id(existing) in matched_ids:
                continue
            if existing.number == incoming.number and not existing.subject:
                match = existing
                break

    if match is None:
        plan.lessons.append(incoming)
        return

    if matched_ids is not None:
        matched_ids.add(id(match))

    if not match.subject and incoming.subject:
        match.subject = incoming.subject
    if match.number is None and incoming.number is not None:
        match.number = incoming.number
    if not match.time_start and incoming.time_start:
        match.time_start = incoming.time_start
    if not match.time_end and incoming.time_end:
        match.time_end = incoming.time_end
    if not match.room and incoming.room:
        match.room = incoming.room
    if not match.teacher and incoming.teacher:
        match.teacher = incoming.teacher
    if not match.topic and incoming.topic:
        match.topic = incoming.topic
    if not match.lesson_type and incoming.lesson_type:
        match.lesson_type = incoming.lesson_type
    if incoming.homework:
        if not match.homework:
            match.homework = incoming.homework
        elif incoming.homework not in match.homework:
            match.homework = f"{match.homework}\n{incoming.homework}"
    for att in incoming.attachments:
        if att not in match.attachments:
            match.attachments.append(att)


class BarsClient:
    """Async HTTP client for BARs Electronic School (eschool.49gov.ru)."""

    def __init__(
        self,
        host: str,
        get_cookie: Callable[[], str],
        on_cookie_updated: Callable[[str], Awaitable[None]] | None = None,
        cache_ttl_minutes: int = 10,
        timeout_seconds: int = 20,
    ) -> None:
        self.host = host.rstrip("/")
        self._get_cookie = get_cookie
        self._on_cookie_updated = on_cookie_updated
        self._cache_ttl = cache_ttl_minutes * 60
        self._timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self._session: aiohttp.ClientSession | None = None
        self._day_cache: dict[dt.date, tuple[float, DayPlan]] = {}
        self._cache_lock = asyncio.Lock()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self._timeout)
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def clear_cache(self) -> None:
        self._day_cache.clear()

    def _build_headers(self) -> dict[str, str]:
        cookie = self._get_cookie().strip()
        if not cookie:
            raise SessionMissingError("Cookie сессии не задан.")
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Referer": f"{self.host}{DESK_URL}",
            "Origin": self.host,
            "Cookie": cookie,
            "X-Requested-With": "XMLHttpRequest",
        }
        cookie_map = parse_cookie_dict(cookie)
        if "csrftoken" in cookie_map:
            headers["X-CSRFToken"] = cookie_map["csrftoken"]
        return headers

    async def _maybe_persist_cookies(self, resp: aiohttp.ClientResponse) -> None:
        set_cookies = resp.headers.getall("Set-Cookie", [])
        if not set_cookies:
            return
        current = self._get_cookie()
        updated = merge_set_cookies(current, list(set_cookies))
        if updated != current and self._on_cookie_updated is not None:
            await self._on_cookie_updated(updated)

    @staticmethod
    def _is_auth_failure(status: int, final_url: str, body: str) -> bool:
        if status in (401, 403):
            return True
        if "/auth/login" in final_url or "/auth/esia" in final_url:
            return True
        if "Server.UserNotAuthenticated" in body or "Вы не авторизованы" in body:
            return True
        if 'action="/auth/login"' in body or "loginPage" in body:
            return True
        return False

    async def _request_json(
        self,
        path: str,
        *,
        method: str = "POST",
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        session = await self._ensure_session()
        headers = self._build_headers()
        url = f"{self.host}{path}"
        try:
            async with session.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                allow_redirects=True,
            ) as resp:
                await self._maybe_persist_cookies(resp)
                text = await resp.text()
                final_url = str(resp.url)

                if self._is_auth_failure(resp.status, final_url, text):
                    raise SessionExpiredError("Сессия истекла или cookie недействителен.")

                if resp.status >= 400:
                    raise BarsRequestError(f"HTTP {resp.status} при запросе {path}: {text[:200]}")

                cleaned = text.replace("\u200b", "")
                try:
                    return json.loads(cleaned)
                except json.JSONDecodeError as exc:
                    raise BarsRequestError(
                        f"Неожиданный ответ (не JSON) от {path}: {text[:200]}"
                    ) from exc
        except aiohttp.ClientError as exc:
            raise BarsRequestError(f"Сетевая ошибка при обращении к {path}: {exc}") from exc

    async def check_session(self) -> SessionStatus:
        """Ping eschool.49gov.ru (/desk + GetPersonData) to keep session alive & verify auth."""
        if not self._get_cookie().strip():
            return SessionStatus(valid=False, reason="Cookie не задан")

        session = await self._ensure_session()
        headers = self._build_headers()

        # Touch /desk first so any web-side sliding session timeout resets too
        try:
            async with session.get(
                f"{self.host}{DESK_URL}",
                headers=headers,
                allow_redirects=True,
            ) as resp:
                await self._maybe_persist_cookies(resp)
                text = await resp.text()
                if self._is_auth_failure(resp.status, str(resp.url), text):
                    return SessionStatus(valid=False, reason="Сессия истекла (редирект на вход)")
        except aiohttp.ClientError as exc:
            raise BarsRequestError(f"Сетевая ошибка при пинге /desk: {exc}") from exc

        try:
            person = await self._request_json(PROFILE_URL, method="POST")
        except SessionExpiredError as exc:
            return SessionStatus(valid=False, reason=str(exc))

        user_name = None
        if isinstance(person, dict):
            user_name = clean_text(
                person.get("fullname")
                or person.get("full_name")
                or person.get("fio")
                or person.get("name")
                or ""
            ) or None
            if not user_name:
                parts = [
                    clean_text(person.get(k))
                    for k in ("surname", "last_name", "name", "first_name", "patronymic", "middle_name")
                ]
                joined = " ".join(p for p in parts if p)
                user_name = joined or None

        return SessionStatus(valid=True, user_name=user_name)

    async def _fetch_with_date_fallbacks(self, path: str, anchor: dt.date) -> Any:
        monday = anchor - dt.timedelta(days=anchor.weekday())
        sunday = monday + dt.timedelta(days=6)
        attempts: list[tuple[str, dict[str, Any] | None, dict[str, Any] | None]] = [
            ("POST", {"date": anchor.isoformat()}, None),
            ("GET", {"date": anchor.isoformat()}, None),
            ("POST", {"date_from": monday.isoformat(), "date_to": sunday.isoformat()}, None),
            ("POST", None, {"date": anchor.isoformat()}),
            ("POST", None, {"date_from": monday.isoformat(), "date_to": sunday.isoformat()}),
        ]
        last_err: Exception | None = None
        for method, params, body in attempts:
            try:
                data = await self._request_json(path, method=method, params=params, json_body=body)
                if isinstance(data, dict) and data.get("faultcode") == "Client.ValidationError":
                    last_err = BarsRequestError(data.get("faultstring", "Client.ValidationError"))
                    continue
                return data
            except SessionExpiredError:
                raise
            except BarsRequestError as exc:
                last_err = exc
                continue
        if last_err is not None:
            raise last_err
        return None

    def _is_fresh(self, target_date: dt.date) -> bool:
        if self._cache_ttl <= 0 or target_date not in self._day_cache:
            return False
        cached_at, _ = self._day_cache[target_date]
        return (time.monotonic() - cached_at) < self._cache_ttl

    async def _fetch_and_cache_anchor(self, anchor: dt.date) -> dict[dt.date, DayPlan]:
        monday = anchor - dt.timedelta(days=anchor.weekday())
        week_dates = [monday + dt.timedelta(days=i) for i in range(6)]

        homework_payload = await self._fetch_with_date_fallbacks(HOMEWORK_URL, anchor)
        schedule_payload: Any = None
        if not homework_payload:
            try:
                schedule_payload = await self._fetch_with_date_fallbacks(SCHEDULE_URL, anchor)
            except SessionExpiredError:
                raise
            except BarsRequestError:
                schedule_payload = None

        days_map = merge_schedule_and_homework(
            week_dates,
            schedule_payload,
            homework_payload,
            base_url=self.host,
        )

        now = time.monotonic()
        non_empty_days = [d for d, p in days_map.items() if p.lessons or p.is_holiday]
        # Cache all week days if server returned a multi-day payload; otherwise cache only anchor
        dates_to_cache = list(days_map.keys()) if len(non_empty_days) > 1 else [anchor]
        if self._cache_ttl > 0:
            for d in dates_to_cache:
                self._day_cache[d] = (now, days_map.get(d, DayPlan(date=d)))
        return days_map

    async def get_week_plan(
        self,
        anchor: dt.date,
        *,
        force_refresh: bool = False,
    ) -> list[DayPlan]:
        """Return Monday..Saturday DayPlan list for anchor's week."""
        monday = anchor - dt.timedelta(days=anchor.weekday())
        week_dates = [monday + dt.timedelta(days=i) for i in range(6)]

        async with self._cache_lock:
            if not force_refresh and all(self._is_fresh(d) for d in week_dates):
                return [self._day_cache[d][1] for d in week_dates]

            days_map = await self._fetch_and_cache_anchor(monday)
            missing = [
                d
                for d in week_dates[1:]
                if force_refresh or not self._is_fresh(d)
            ]
            if missing:
                results = await asyncio.gather(
                    *(self._fetch_and_cache_anchor(d) for d in missing),
                    return_exceptions=True,
                )
                for d, res in zip(missing, results):
                    if isinstance(res, SessionExpiredError):
                        raise res
                    if isinstance(res, dict) and d in res:
                        days_map[d] = res[d]

            return [
                self._day_cache[d][1]
                if d in self._day_cache
                else days_map.get(d, DayPlan(date=d))
                for d in week_dates
            ]

    async def get_day_plan(
        self,
        target_date: dt.date,
        *,
        force_refresh: bool = False,
    ) -> DayPlan:
        """Return DayPlan for a specific date."""
        async with self._cache_lock:
            if not force_refresh and self._is_fresh(target_date):
                return self._day_cache[target_date][1]
            days_map = await self._fetch_and_cache_anchor(target_date)
            return days_map.get(target_date, DayPlan(date=target_date))

    async def download_file(self, url: str, *, max_bytes: int = 45 * 1024 * 1024) -> bytes:
        """Download an attachment from eschool using the authenticated session cookie."""
        if url.startswith("/"):
            full_url = f"{self.host}{url}"
        elif url.startswith(f"{self.host}/"):
            full_url = url
        else:
            raise BarsRequestError("Скачивание поддерживается только для файлов с сайта дневника.")

        session = await self._ensure_session()
        headers = self._build_headers()
        headers["Accept"] = "*/*"
        try:
            async with session.get(full_url, headers=headers, allow_redirects=True) as resp:
                await self._maybe_persist_cookies(resp)
                final_url = str(resp.url)
                if resp.status in (401, 403) or "/auth/login" in final_url or "/auth/esia" in final_url:
                    raise SessionExpiredError("Сессия истекла или cookie недействителен.")
                if resp.status >= 400:
                    raise BarsRequestError(f"Файл недоступен (HTTP {resp.status}).")
                data = await resp.read()
                if len(data) > max_bytes:
                    raise BarsRequestError("Файл слишком большой для отправки в Telegram (>45 МБ).")
                return data
        except aiohttp.ClientError as exc:
            raise BarsRequestError(f"Сетевая ошибка при скачивании файла: {exc}") from exc

    async def fetch_raw_debug(self, target_date: dt.date) -> dict[str, Any]:
        """Fetch raw API payloads for admin troubleshooting."""
        out: dict[str, Any] = {"date": target_date.isoformat()}
        for name, path in (
            ("profile", PROFILE_URL),
            ("schedule", SCHEDULE_URL),
            ("homework", HOMEWORK_URL),
        ):
            try:
                if path == PROFILE_URL:
                    out[name] = await self._request_json(path, method="POST")
                else:
                    out[name] = await self._fetch_with_date_fallbacks(path, target_date)
            except Exception as exc:
                out[name] = {"error": str(exc)}
        return out

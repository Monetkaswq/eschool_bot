from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def resolve_timezone(tz_name: str) -> dt.tzinfo:
    """Resolve an IANA timezone name with a safe UTC+11 fallback for Magadan."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name == "Asia/Magadan":
            return dt.timezone(dt.timedelta(hours=11), name="Asia/Magadan")
        return dt.timezone.utc


@dataclass(frozen=True)
class Settings:
    """Immutable startup configuration loaded from environment variables."""

    bot_token: str
    admin_user_id: int
    target_chat_id: int | None
    eschool_host: str
    initial_cookie: str
    timezone_name: str
    tz: dt.tzinfo
    keepalive_interval_minutes: int
    daily_post_time: str | None
    cache_ttl_minutes: int
    data_dir: Path

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> Settings:
        """Load configuration from `.env` and process environment."""
        resolved_env = env_path or (PROJECT_ROOT / ".env")
        load_dotenv(dotenv_path=resolved_env if resolved_env.exists() else None)

        def _env(key: str, default: str = "") -> str:
            return os.getenv(key, default).strip().strip('"').strip("'").strip()

        bot_token = _env("BOT_TOKEN") or _env("TOKEN") or _env("TELEGRAM_BOT_TOKEN")
        if not bot_token:
            raise ValueError("BOT_TOKEN is required in .env or environment")

        admin_raw = _env("ADMIN_USER_ID")
        if not admin_raw:
            raise ValueError("ADMIN_USER_ID is required in .env or environment")
        admin_user_id = int(admin_raw)

        target_raw = _env("TARGET_CHAT_ID")
        target_chat_id = int(target_raw) if target_raw else None

        host = (_env("ESCHOOL_HOST", "https://eschool.49gov.ru") or "https://eschool.49gov.ru").rstrip("/")
        if not host.startswith(("http://", "https://")):
            host = f"https://{host}"

        tz_name = _env("TIMEZONE", "Asia/Magadan") or "Asia/Magadan"
        tz = resolve_timezone(tz_name)

        keepalive_min = max(1, int(_env("KEEPALIVE_INTERVAL_MINUTES", "20") or "20"))
        cache_ttl_min = max(0, int(_env("CACHE_TTL_MINUTES", "10") or "10"))

        daily_time = _env("DAILY_POST_TIME", "18:00") or None
        if daily_time is not None:
            _parse_hhmm(daily_time)

        data_dir_raw = _env("DATA_DIR")
        data_dir = Path(data_dir_raw) if data_dir_raw else (PROJECT_ROOT / "data")

        return cls(
            bot_token=bot_token,
            admin_user_id=admin_user_id,
            target_chat_id=target_chat_id,
            eschool_host=host,
            initial_cookie=_env("ESCHOOL_COOKIE"),
            timezone_name=tz_name,
            tz=tz,
            keepalive_interval_minutes=keepalive_min,
            daily_post_time=daily_time,
            cache_ttl_minutes=cache_ttl_min,
            data_dir=data_dir,
        )


def _parse_hhmm(value: str) -> tuple[int, int]:
    """Validate and parse HH:MM 24-hour time string."""
    parts = value.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time format: {value!r}")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Hour/minute out of range: {value!r}")
    return hour, minute


@dataclass
class BotState:
    """Mutable runtime state persisted across restarts."""

    cookie: str = ""
    target_chat_id: int | None = None
    daily_post_time: str | None = "18:00"
    daily_post_enabled: bool = True
    last_daily_post_date: str | None = None
    last_ping_at: str | None = None
    last_ping_ok: bool | None = None
    last_ping_error: str | None = None
    last_user_name: str | None = None
    notified_expired: bool = False
    day_notes: dict[str, list[str]] = field(default_factory=dict)


class StateStore:
    """Async-safe JSON persistence for BotState."""

    def __init__(self, path: Path, settings: Settings) -> None:
        self._path = path
        self._lock = asyncio.Lock()
        self.state = self._load_initial(settings)

    def _load_initial(self, settings: Settings) -> BotState:
        state = BotState(
            cookie=settings.initial_cookie,
            target_chat_id=settings.target_chat_id,
            daily_post_time=settings.daily_post_time,
            daily_post_enabled=settings.daily_post_time is not None,
        )
        if not self._path.exists():
            return state

        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return state

        if isinstance(raw, dict):
            for field_name in asdict(state):
                if field_name in raw and raw[field_name] is not None:
                    setattr(state, field_name, raw[field_name])
                elif field_name in raw and field_name in (
                    "target_chat_id",
                    "daily_post_time",
                    "last_daily_post_date",
                    "last_ping_at",
                    "last_ping_ok",
                    "last_ping_error",
                    "last_user_name",
                ):
                    setattr(state, field_name, raw[field_name])

        # Fall back to env values if persisted values are empty
        if not state.cookie and settings.initial_cookie:
            state.cookie = settings.initial_cookie
        if state.target_chat_id is None and settings.target_chat_id is not None:
            state.target_chat_id = settings.target_chat_id
        return state

    async def save(self) -> None:
        """Atomically persist current state to disk."""
        async with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._path.with_suffix(".tmp")
            payload = json.dumps(asdict(self.state), ensure_ascii=False, indent=2)
            tmp_path.write_text(payload, encoding="utf-8")
            tmp_path.replace(self._path)

    async def update_cookie(self, cookie: str) -> None:
        """Persist a new cookie and clear expired-notification flag."""
        self.state.cookie = cookie
        self.state.notified_expired = False
        self.state.last_ping_error = None
        await self.save()

    async def add_day_note(self, target_date: dt.date, text: str) -> int:
        """Attach a teacher/class note to a specific date and return its 1-based index."""
        key = target_date.isoformat()
        notes = self.state.day_notes.setdefault(key, [])
        notes.append(text.strip())
        await self.save()
        return len(notes)

    async def remove_day_note(self, target_date: dt.date, index: int | None = None) -> int:
        """Remove a specific 1-based note or all notes for a date. Returns count removed."""
        key = target_date.isoformat()
        notes = self.state.day_notes.get(key)
        if not notes:
            return 0
        if index is None:
            count = len(notes)
            self.state.day_notes.pop(key, None)
            await self.save()
            return count
        if 1 <= index <= len(notes):
            notes.pop(index - 1)
            if not notes:
                self.state.day_notes.pop(key, None)
            await self.save()
            return 1
        return 0

    def get_day_notes(self, target_date: dt.date) -> list[str]:
        """Return pinned notes for a date."""
        return list(self.state.day_notes.get(target_date.isoformat(), []))

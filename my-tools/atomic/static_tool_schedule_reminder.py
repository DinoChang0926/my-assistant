import asyncio
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Optional

from pydantic import Field

from src.utils.json_store import read_json, update_json

REMINDER_PREFIX = "reminder_"
# The scheduler can only deliver to Telegram chats. Group ids are negative.
DELIVERABLE_SESSION = re.compile(r"telegram_-?\d+")
DEFAULT_YEARLY_TIME = "09:00"
NAME_LENGTH_LIMIT = 40
# Any leap year, so that February 29 is accepted as a yearly date
LEAP_YEAR = 2024


async def schedule_reminder(
    action: Annotated[
        Literal["create", "list", "update", "delete", "toggle"],
        Field(description="create 建立、list 列出、update 修改、toggle 暫時關閉或重新開啟、delete 永久刪除"),
    ],
    name: Annotated[str, Field(description="提醒的唯一名稱，例如 phone_bill。create 不填時以 text 當名稱；update、toggle、delete 必填，可先用 list 查")] = "",
    text: Annotated[Optional[str], Field(description="提醒時要傳送的文字，create 必填")] = None,
    schedule_type: Annotated[
        Optional[Literal["once", "daily", "weekly", "yearly"]],
        Field(description="once 單次（填 at）、daily 每天（填 time）、weekly 每週（填 weekday、time）、yearly 每年（填 month、day）。create 必填"),
    ] = None,
    at: Annotated[Optional[str], Field(description="單次提醒的當地日期時間，例如 2026-02-23T09:00")] = None,
    time: Annotated[Optional[str], Field(description="24 小時制時間 HH:MM，例如 09:00")] = None,
    weekday: Annotated[Optional[int], Field(description="星期，0 是週一，6 是週日")] = None,
    month: Annotated[Optional[int], Field(description="月份 1-12")] = None,
    day: Annotated[Optional[int], Field(description="日期 1-31")] = None,
    lead_days: Annotated[int, Field(description="每年提醒要提前幾天", ge=0)] = 0,
    active: Annotated[Optional[bool], Field(description="是否啟用。toggle 不填時切換成相反狀態")] = None,
    chat_id: Annotated[Optional[str], Field(description="建立提醒的對話，由主程式填入")] = None,
) -> dict:
    """管理提醒，時間到時由 Telegram 通知使用者。"""
    memory_file = Path(os.environ.get("STORAGE_PATH", "storage")) / "local_memory.json"

    if action == "list":
        memory = await asyncio.to_thread(read_json, memory_file, {})
        return {"reminders": {key: value for key, value in memory.items() if key.startswith(REMINDER_PREFIX)}}

    text = (text or "").strip() or None
    if action == "create":
        # Small models often leave the name out, and the user never sees it
        name = name or (text or "")[:NAME_LENGTH_LIMIT]
    key = REMINDER_PREFIX + name.removeprefix(REMINDER_PREFIX)
    schedule = None
    if schedule_type:
        schedule = _build_schedule(schedule_type, at, time, weekday, month, day, lead_days)
    elif any(value is not None for value in (at, time, weekday, month, day)):
        raise ValueError("指定時間時必須一起填 schedule_type")
    fields = {"text": text, "schedule": schedule, "active": active}
    if action == "create":
        if not DELIVERABLE_SESSION.fullmatch(chat_id or ""):
            raise ValueError("提醒只能送到 Telegram，目前的對話不是 Telegram 對話")
        fields["chat_id"] = chat_id
    reminder = await asyncio.to_thread(_change, memory_file, action, key, fields)
    return {"status": "success", "action": action, "name": key, "reminder": reminder}


def _change(memory_file: Path, action: str, key: str, fields: dict[str, Any]) -> dict:
    """Apply one change to the stored reminders and return the reminder it was about."""
    schedule, active = fields["schedule"], fields["active"]
    with update_json(memory_file, {}) as memory:
        if action == "create" and key in memory:
            raise ValueError(f"提醒 {key} 已存在，請改用 update")
        if action != "create" and key not in memory:
            existing = [name.removeprefix(REMINDER_PREFIX) for name in memory if name.startswith(REMINDER_PREFIX)]
            raise ValueError(f"找不到提醒 {key}，現有的提醒：{', '.join(existing) or '無'}")
        if action == "create":
            required = (("text", fields["text"]), ("schedule_type", schedule))
            missing = [label for label, value in required if not value]
            if missing:
                raise ValueError(f"缺少 {', '.join(missing)}")
            memory[key] = {**fields, "active": active is not False, "last_triggered": _handled_until(schedule)}
        elif action == "update":
            reminder = memory[key]
            if schedule:
                # The scheduler switches a one-time reminder off after sending it; a new time revives it
                if reminder["schedule"].get("type") == "once" and reminder.get("last_triggered"):
                    reminder["active"] = True
                reminder["last_triggered"] = _handled_until(schedule)
            reminder.update({field: value for field, value in fields.items() if value is not None})
        elif action == "toggle":
            memory[key]["active"] = active if active is not None else not memory[key].get("active", True)
        return memory.pop(key) if action == "delete" else memory[key]


def _handled_until(schedule: dict[str, Any]) -> Optional[str]:
    """A repeating reminder whose time has passed today starts with its next date, not right away."""
    now = _now()
    passed = schedule["type"] != "once" and schedule["time"] < now.strftime("%H:%M")
    return now.isoformat() if passed else None


def _now() -> datetime:
    return datetime.now()


def _build_schedule(
    schedule_type: str,
    at: Optional[str],
    time: Optional[str],
    weekday: Optional[int],
    month: Optional[int],
    day: Optional[int],
    lead_days: int,
) -> dict[str, Any]:
    """Return the schedule in the form the scheduler reads, or raise ValueError saying what to correct."""
    if schedule_type == "once":
        return {"type": "once", "at": _parse_future_time(at)}
    if schedule_type == "yearly":
        time = time or DEFAULT_YEARLY_TIME
    schedule: dict[str, Any] = {"type": schedule_type, "time": _parse_clock_time(time)}
    if schedule_type == "weekly":
        if weekday is None or not 0 <= weekday <= 6:
            raise ValueError("每週提醒的 weekday 必須是 0（週一）到 6（週日）")
        schedule["weekday"] = weekday
    if schedule_type == "yearly":
        try:
            datetime(LEAP_YEAR, month or 0, day or 0)
        except ValueError:
            raise ValueError("每年提醒需要有效的 month 與 day") from None
        schedule.update(month=month, day=day, lead_days=lead_days)
    return schedule


def _parse_clock_time(value: Optional[str]) -> str:
    try:
        return datetime.strptime(value or "", "%H:%M").strftime("%H:%M")
    except ValueError:
        raise ValueError("time 必須是 HH:MM，例如 09:00") from None


def _parse_future_time(value: Optional[str]) -> str:
    try:
        moment = datetime.fromisoformat(value or "")
    except ValueError:
        raise ValueError("at 必須是日期時間，例如 2026-02-23T09:00") from None
    if moment.tzinfo:
        # The scheduler compares with the local clock, which has no time zone
        moment = moment.astimezone().replace(tzinfo=None)
    if moment <= _now():
        raise ValueError(f"at 的時間 {moment.isoformat()} 已經過去，現在是 {_now():%Y-%m-%dT%H:%M}")
    return moment.isoformat()

import asyncio
import logging
from datetime import datetime, time
from pathlib import Path
from typing import Optional

from telegram.error import BadRequest, Forbidden, TelegramError

from src.config import settings
from src.perception.telegram_bot import TelegramBot
from src.utils.json_store import read_json, update_json

logger = logging.getLogger(__name__)

class SchedulerService:
    """
    Background service that periodically checks local_memory.json for active reminders
    and dispatches them via Telegram.
    """

    def __init__(self, bot: TelegramBot):
        self.bot = bot
        self.storage_path = Path(settings.SESSION_STORAGE_PATH)
        self.memory_file = self.storage_path / "local_memory.json"
        self._running = False
        self._task: Optional[asyncio.Task] = None

    async def start(self):
        """Start the background scheduler loop."""
        if self._running:
            return
        
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info("SchedulerService started.")

    async def stop(self):
        """Stop the background scheduler loop."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("SchedulerService stopped.")

    async def _loop(self):
        """Main check loop, runs every 60 seconds."""
        while self._running:
            try:
                await self._tick()
            except Exception as e:
                logger.error(f"Error in SchedulerService tick: {e}", exc_info=True)
            
            # Sleep until the start of the next minute for precision
            now = datetime.now()
            sleep_seconds = 60 - now.second
            await asyncio.sleep(sleep_seconds)

    async def _tick(self):
        """Send every reminder that is due."""
        memory = await asyncio.to_thread(read_json, self.memory_file, {})
        now = datetime.now()
        for key, data in memory.items():
            # Reminders are stored with "reminder_" prefix
            if not key.startswith("reminder_") or not isinstance(data, dict) or not data.get("active", True):
                continue
            try:
                due = self._should_trigger(data, now)
            except (AttributeError, TypeError, ValueError) as error:
                logger.error("Reminder %s has an invalid schedule: %s", key, error)
                continue
            if due:
                deliverable = await self._trigger(key, data)
                if deliverable is not None:
                    await asyncio.to_thread(self._mark_handled, key, data, now, deliverable)

    def _mark_handled(self, key: str, sent: dict, now: datetime, deliverable: bool) -> None:
        """Sending takes time, so change only this reminder in the file as it is now."""
        with update_json(self.memory_file, {}) as memory:
            current = memory.get(key)
            if not isinstance(current, dict) or current.get("schedule") != sent["schedule"]:
                return  # Deleted or rescheduled while it was being sent
            current["last_triggered"] = now.isoformat()
            if not deliverable or current["schedule"].get("type") == "once":
                current["active"] = False

    def _should_trigger(self, data: dict, now: datetime) -> bool:
        """Determines if a reminder should trigger based on its schedule."""
        schedule = data.get("schedule", {})
        sched_type = schedule.get("type")
        last_triggered_str = data.get("last_triggered")
        last_triggered = datetime.fromisoformat(last_triggered_str) if last_triggered_str else None

        if sched_type == "once":
            at_str = schedule.get("at")
            if not at_str:
                return False
            at_dt = datetime.fromisoformat(at_str)
            # If time has passed and we haven't triggered it yet
            return now >= at_dt and last_triggered is None

        if sched_type == "daily":
            target_time_str = schedule.get("time") # HH:MM
            if not target_time_str:
                return False
            
            h, m = map(int, target_time_str.split(":"))
            target_time = time(h, m)
            
            # Is it time yet today?
            current_target = datetime.combine(now.date(), target_time)
            
            # If it's currently at or after target time, and we haven't triggered it TODAY
            if now >= current_target:
                if not last_triggered or last_triggered.date() < now.date():
                    return True
            return False

        if sched_type == "weekly":
            weekday = schedule.get("weekday") # 0-6
            target_time_str = schedule.get("time")
            if weekday is None or not target_time_str:
                return False
            
            if now.weekday() != weekday:
                return False
                
            h, m = map(int, target_time_str.split(":"))
            target_time = time(h, m)
            current_target = datetime.combine(now.date(), target_time)
            
            if now >= current_target:
                 if not last_triggered or last_triggered.date() < now.date():
                    return True
            return False

        if sched_type == "yearly":
            month = schedule.get("month")
            day = schedule.get("day")
            target_time_str = schedule.get("time", "09:00")
            lead_days = int(schedule.get("lead_days", 0))
            if not month or not day:
                return False
            
            h, m = map(int, target_time_str.split(":"))
            target_time = time(h, m)
            
            # Find next trigger date for this year or next year
            from datetime import timedelta as td
            try:
                event_date = datetime(now.year, month, day)
            except ValueError:
                return False  # Invalid date (e.g. Feb 30)
            
            trigger_date = event_date - td(days=lead_days)
            current_target = datetime.combine(trigger_date.date(), target_time)
            
            # If this year's trigger already passed, check next year
            if now.date() > trigger_date.date():
                try:
                    event_date_next = datetime(now.year + 1, month, day)
                except ValueError:
                    return False
                trigger_date = event_date_next - td(days=lead_days)
                current_target = datetime.combine(trigger_date.date(), target_time)
            
            if now.date() == trigger_date.date() and now >= current_target:
                if not last_triggered or last_triggered.date() < now.date():
                    return True
            return False

        return False

    async def _trigger(self, key: str, data: dict) -> Optional[bool]:
        """Send the reminder. Returns True when sent, False when it can never be sent, None to try again."""
        chat_id = str(data.get("chat_id") or "").removeprefix("telegram_")
        logger.info("Triggering reminder %s for chat_id %s", key, chat_id)
        try:
            # Plain text: the user's words may contain characters that Markdown would reject
            await self.bot.app.bot.send_message(
                chat_id=int(chat_id), text=f"⏰ 提醒時間到！\n\n{data.get('text') or '時間到了！'}"
            )
        except (ValueError, BadRequest, Forbidden) as error:
            logger.error("Reminder %s cannot be delivered and was switched off: %s", key, error)
            return False
        except TelegramError as error:
            logger.warning("Reminder %s was not sent, trying again in a minute: %s", key, error)
            return None
        return True

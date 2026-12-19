import importlib
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src.perception.scheduler import SchedulerService
from src.tools.registry import ToolRegistry

MCP_FOLDER = Path(__file__).parents[1] / "my-tools"


@pytest.fixture
def mcp_server(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(sys, "path", [str(MCP_FOLDER), *sys.path])
    return importlib.import_module("server").mcp


def undescribed_fields(name, schema):
    return [f"{name}.{field}" for field, spec in schema.get("properties", {}).items() if not spec.get("description")]


async def test_every_tool_field_is_described_to_the_model(mcp_server):
    # schedule_reminder once took an unexplained JSON string, so the model could not fill it in
    registry = ToolRegistry()
    await registry.refresh()
    schemas = {tool.name: tool.inputSchema for tool in await mcp_server.list_tools()}
    schemas |= {spec.name: spec.parameters for spec in await registry.list_specs(None)}
    assert {"schedule_reminder", "send_telegram_buttons"} <= schemas.keys()
    assert [field for name, schema in schemas.items() for field in undescribed_fields(name, schema)] == []


@pytest.fixture
def set_clock(mcp_server, monkeypatch):
    def set_to(moment):
        monkeypatch.setattr("atomic.static_tool_schedule_reminder._now", lambda: moment)

    return set_to


@pytest.fixture
def remind(mcp_server, set_clock, tmp_path):
    set_clock(datetime(2026, 1, 5, 8, 0))

    async def call(**arguments):
        await mcp_server.call_tool("schedule_reminder", arguments)
        return json.loads((tmp_path / "local_memory.json").read_text(encoding="utf-8"))

    return call


DAILY = {"action": "create", "name": "tea", "text": "喝茶", "schedule_type": "daily", "time": "9:00", "chat_id": "telegram_1"}


@pytest.mark.parametrize("fields, due", [
    ({"schedule_type": "daily", "time": "09:00"}, datetime(2030, 1, 7, 9, 0)),
    ({"schedule_type": "weekly", "weekday": 0, "time": "09:00"}, datetime(2030, 1, 7, 9, 0)),
    ({"schedule_type": "once", "at": "2030-01-07T09:00"}, datetime(2030, 1, 7, 9, 0)),
    ({"schedule_type": "yearly", "month": 1, "day": 8, "lead_days": 1}, datetime(2030, 1, 7, 9, 0)),
])
async def test_the_scheduler_fires_what_the_tool_stores(remind, fields, due):
    stored = await remind(**{**DAILY, "time": None, **fields})
    scheduler = SchedulerService(bot=None)
    assert not scheduler._should_trigger(stored["reminder_tea"], due - timedelta(minutes=1))
    assert scheduler._should_trigger(stored["reminder_tea"], due)


async def test_a_time_with_an_offset_is_stored_as_local_time(remind):
    stored = await remind(**{**DAILY, "time": None, "schedule_type": "once", "at": "2030-01-07T09:00+00:00"})
    at = datetime.fromisoformat(stored["reminder_tea"]["schedule"]["at"])
    assert at.tzinfo is None
    assert at.astimezone() == datetime.fromisoformat("2030-01-07T09:00+00:00")


async def test_update_keeps_the_fields_that_were_not_given(remind):
    before = (await remind(**DAILY))["reminder_tea"]
    after = (await remind(action="update", name="tea", time="10:30", schedule_type="daily"))["reminder_tea"]
    assert after == {**before, "schedule": {"type": "daily", "time": "10:30"}}


async def test_a_reminder_that_already_fired_works_again_at_a_new_time(remind, tmp_path):
    once = {**DAILY, "time": None, "schedule_type": "once", "at": "2030-01-07T09:00"}
    stored = await remind(**once)
    file = tmp_path / "local_memory.json"
    file.write_text(json.dumps(stored), encoding="utf-8")
    scheduler = SchedulerService(bot=None)
    scheduler.memory_file = file
    scheduler._mark_handled("reminder_tea", stored["reminder_tea"], datetime(2030, 1, 7, 9, 0), deliverable=True)

    after = (await remind(action="update", name="tea", schedule_type="once", at="2030-02-01T09:00"))["reminder_tea"]
    assert after["active"] is True
    assert scheduler._should_trigger(after, datetime(2030, 2, 1, 9, 0))


@pytest.mark.parametrize("action", ["create", "update"])
async def test_a_time_that_has_passed_today_starts_tomorrow(remind, set_clock, action):
    if action == "update":
        await remind(**{**DAILY, "time": "23:59"})
    set_clock(datetime(2030, 1, 7, 15, 0))
    stored = (await remind(**{**DAILY, "action": action, "time": "09:00"}))["reminder_tea"]
    scheduler = SchedulerService(bot=None)
    assert not scheduler._should_trigger(stored, datetime(2030, 1, 7, 15, 1))
    assert scheduler._should_trigger(stored, datetime(2030, 1, 8, 9, 0))


async def test_changing_the_time_keeps_a_reminder_switched_off(remind):
    await remind(**DAILY)
    await remind(action="toggle", name="tea")
    after = await remind(action="update", name="tea", schedule_type="daily", time="10:00")
    assert after["reminder_tea"]["active"] is False


async def test_toggle_switches_off_and_on_again(remind):
    await remind(**DAILY)
    assert (await remind(action="toggle", name="tea"))["reminder_tea"]["active"] is False
    assert (await remind(action="toggle", name="tea"))["reminder_tea"]["active"] is True


async def test_a_reminder_without_a_name_is_named_after_its_text(remind):
    assert "reminder_喝茶" in await remind(**{**DAILY, "name": ""})
    with pytest.raises(Exception, match="現有的提醒：喝茶"):
        await remind(action="update", schedule_type="daily", time="10:00")


async def test_a_change_from_another_chat_does_not_move_the_reminder(remind):
    await remind(**DAILY)
    after = await remind(action="update", name="tea", text="喝水", chat_id="web")
    assert after["reminder_tea"]["chat_id"] == "telegram_1" and after["reminder_tea"]["text"] == "喝水"


async def test_delete_keeps_everything_else_in_memory(remind, tmp_path):
    (tmp_path / "local_memory.json").write_text('{"cat_name": "小黑"}', encoding="utf-8")
    await remind(**DAILY)
    assert await remind(action="delete", name="tea") == {"cat_name": "小黑"}


@pytest.mark.parametrize("change, message", [
    ({"schedule_type": None, "time": None}, "schedule_type"),
    ({"schedule_type": None}, "schedule_type"),
    ({"time": "九點"}, "HH:MM"),
    ({"schedule_type": "weekly"}, "weekday"),
    ({"schedule_type": "yearly", "month": 2, "day": 30}, "month"),
    ({"schedule_type": "once", "at": "2020-01-01T09:00"}, "已經過去"),
    ({"schedule_type": "once"}, "at"),
    ({"text": None}, "text"),
    ({"text": "  ", "name": ""}, "text"),
    ({"chat_id": None}, "Telegram"),
    ({"chat_id": "api_1"}, "Telegram"),
    ({"chat_id": "telegram_abc"}, "Telegram"),
])
async def test_a_reminder_that_could_not_work_is_refused(remind, tmp_path, change, message):
    with pytest.raises(Exception, match=message):
        await remind(**{**DAILY, **change})
    assert not (tmp_path / "local_memory.json").exists()

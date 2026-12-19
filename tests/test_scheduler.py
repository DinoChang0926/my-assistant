import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from telegram.error import Forbidden, NetworkError

from src.perception.scheduler import SchedulerService


def reminder(**changes):
    past = (datetime.now() - timedelta(minutes=1)).isoformat()
    return {"text": "phone_bill", "schedule": {"type": "once", "at": past}, "active": True,
            "chat_id": "telegram_7", "last_triggered": None, **changes}


@pytest.fixture
def tick(tmp_path):
    """Run one check of the scheduler over the given memory and return the memory afterwards."""
    file = tmp_path / "local_memory.json"

    async def run(memory, send):
        file.write_text(json.dumps(memory), encoding="utf-8")
        scheduler = SchedulerService(SimpleNamespace(app=SimpleNamespace(bot=SimpleNamespace(send_message=send))))
        scheduler.memory_file = file
        await scheduler._tick()
        return json.loads(file.read_text(encoding="utf-8"))

    run.file = file
    return run


async def test_a_sent_reminder_is_switched_off(tick):
    sent = []

    async def send(**message):
        sent.append(message)

    after = (await tick({"reminder_a": reminder()}, send))["reminder_a"]
    assert sent[0]["chat_id"] == 7 and "phone_bill" in sent[0]["text"]
    assert "parse_mode" not in sent[0]
    assert after["active"] is False and after["last_triggered"]


async def test_a_network_error_leaves_the_reminder_for_the_next_minute(tick):
    async def send(**message):
        raise NetworkError("offline")

    after = (await tick({"reminder_a": reminder()}, send))["reminder_a"]
    assert after["active"] is True and after["last_triggered"] is None


@pytest.mark.parametrize("chat_id, error", [("telegram_7", Forbidden("blocked")), ("api_1", None)])
async def test_a_reminder_that_can_never_be_delivered_is_switched_off(tick, chat_id, error):
    async def send(**message):
        raise error

    assert (await tick({"reminder_a": reminder(chat_id=chat_id)}, send))["reminder_a"]["active"] is False


async def test_memory_saved_while_a_reminder_is_being_sent_is_kept(tick):
    async def send(**message):
        memory = json.loads(tick.file.read_text(encoding="utf-8"))
        tick.file.write_text(json.dumps({**memory, "cat_name": "小黑"}), encoding="utf-8")

    after = await tick({"reminder_a": reminder()}, send)
    assert after["cat_name"] == "小黑"
    assert after["reminder_a"]["active"] is False


async def test_one_broken_reminder_does_not_stop_the_others(tick):
    sent = []

    async def send(**message):
        sent.append(message)

    broken = reminder(schedule={"type": "daily", "time": "nine"})
    await tick({"reminder_bad": broken, "reminder_worse": reminder(schedule=None), "reminder_good": reminder()}, send)
    assert len(sent) == 1

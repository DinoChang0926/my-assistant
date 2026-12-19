import json
import logging
from urllib.parse import quote

import pytest

from src.utils.recent_logs import RecentLogs


@pytest.fixture
def logger():
    logger = logging.Logger("test")
    yield logger
    logger.handlers.clear()


def test_only_new_entries_are_returned_and_old_ones_are_dropped(logger):
    logs = RecentLogs(capacity=2)
    logger.addHandler(logs)
    for number in range(3):
        logger.warning("message %d", number)
    assert [(entry["number"], entry["message"]) for entry in logs.entries()] == [(2, "message 1"), (3, "message 2")]
    assert [entry["number"] for entry in logs.entries(after=2)] == [3]
    assert logs.entries(after=3) == []


def test_configured_secrets_are_masked_in_messages_and_tracebacks(logger):
    logs = RecentLogs(secrets=("hunter2", None, ""))
    logger.addHandler(logs)
    try:
        raise ValueError("bad token hunter2")
    except ValueError:
        logger.exception("failed with %s", "hunter2")
    [entry] = logs.entries()
    assert "hunter2" not in entry["message"]
    assert "Traceback" in entry["message"] and "ValueError" in entry["message"]


def test_a_very_long_message_is_shortened(logger):
    logs = RecentLogs()
    logger.addHandler(logs)
    logger.error("x" * 100_000)
    assert len(logs.entries()[0]["message"]) < 5000


def test_time_and_level_are_not_repeated_in_the_message(monkeypatch):
    root = logging.Logger("root")
    monkeypatch.setattr(logging, "root", root)
    logs = RecentLogs()
    logging.basicConfig(format="%(levelname)s %(message)s", handlers=[logs])
    root.error("boom")
    assert logs.entries()[0]["message"] == "boom"


@pytest.mark.parametrize("spell", [quote, lambda secret: quote(secret, safe=""), json.dumps, lambda secret: repr(secret)[1:-1]])
def test_encoded_secrets_are_masked(logger, spell):
    secret = "12:a/b\"c\\d"
    logs = RecentLogs(secrets=(secret,))
    logger.addHandler(logs)
    logger.warning("value %s end", spell(secret))
    assert logs.entries()[0]["message"].replace("\"", "") == "value [已遮蔽] end"

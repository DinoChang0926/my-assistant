"""Saved versions and questions."""
import json

import pytest

from src.evolution.approvals import Questions
from src.evolution.store import ToolStore

TOOL = {
    "name": "double", "description": "加倍", "requirements": ["回傳兩倍"], "parameters": {}, "returns": "兩倍",
    "source": "def run(n): return n * 2",
}


def test_versions_are_added_and_never_changed(tmp_path):
    store = ToolStore(tmp_path)
    assert store.add_version(TOOL) == 1
    first = (tmp_path / "tools" / "double" / "1.json").read_text("utf-8")
    assert store.add_version({**TOOL, "source": "new"}) == 2
    assert (tmp_path / "tools" / "double" / "1.json").read_text("utf-8") == first


def test_a_saved_version_is_not_in_use(tmp_path):
    store = ToolStore(tmp_path)
    store.add_version(TOOL)
    assert store.enabled_tools() == [] and store.overview() == {}


def test_a_version_that_does_not_exist_cannot_be_enabled(tmp_path):
    store = ToolStore(tmp_path)
    with pytest.raises(OSError):
        store.enable("double", 1)
    assert store.overview() == {}


def test_an_unapproved_version_is_not_loaded(tmp_path):
    """Only editing the file could lead to this."""
    store = ToolStore(tmp_path)
    store.add_version(TOOL)
    (tmp_path / "index.json").write_text(json.dumps({"double": {"enabled": 1, "approved": {}}}), "utf-8")
    assert store.enabled_tools() == []


@pytest.mark.parametrize("content", ["{", "{}", "[]"])
def test_a_damaged_file_costs_only_its_own_tool(tmp_path, content):
    store = ToolStore(tmp_path)
    for name in ("double", "half"):
        store.enable(name, store.add_version({**TOOL, "name": name}))
    (tmp_path / "tools" / "double" / "1.json").write_text(content, "utf-8")
    assert [tool["name"] for tool in store.enabled_tools()] == ["half"]


def test_a_damaged_index_is_reported_and_kept(tmp_path):
    store = ToolStore(tmp_path)
    version = store.add_version(TOOL)
    (tmp_path / "index.json").write_text("{broken", "utf-8")
    with pytest.raises(Exception):
        store.enable("double", version)
    assert (tmp_path / "index.json").read_text("utf-8") == "{broken"


def test_jobs_are_listed_newest_first(tmp_path):
    store = ToolStore(tmp_path)
    for name in ("20260101-1", "20260103-1", "20260102-1"):
        store.save_job({"id": name})
    assert [job["id"] for job in store.recent_jobs(2)] == ["20260103-1", "20260102-1"]
    assert store.read_job("missing") is None


def test_a_damaged_job_does_not_hide_the_others(tmp_path):
    store = ToolStore(tmp_path)
    store.save_job({"id": "20260101-1"})
    (tmp_path / "jobs" / "20260102-1.json").write_text("{", "utf-8")
    assert [job["id"] for job in store.recent_jobs(5)] == ["20260101-1"]


def test_a_question_is_answered_once_by_the_right_chat_with_a_real_option(tmp_path):
    questions = Questions(tmp_path / "questions.json")
    code = questions.ask("a", "tool:x", "?", ["是", "否"], {"kind": "k"})
    assert questions.take(code, 2, "a") is None
    assert questions.take(code, -1, "a") is None
    assert questions.take(code, 0, "b") is None
    assert questions.take("guess", 0, "a") is None
    assert questions.take(code, 0, "a")["action"] == {"kind": "k"}
    assert questions.take(code, 0, "a") is None

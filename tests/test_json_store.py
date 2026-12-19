import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.utils.json_store import read_json, update_json

ROOT = Path(__file__).parents[1]
ADD_TWENTY = """
import sys
from pathlib import Path
from src.utils.json_store import update_json
for number in range(20):
    with update_json(Path(sys.argv[1]), {}) as data:
        data[f"{sys.argv[2]}{number}"] = number
"""


def add(path, key):
    with update_json(path, {}) as data:
        data[key] = True


def test_changes_made_at_the_same_time_are_all_kept(tmp_path):
    path = tmp_path / "data.json"
    with ThreadPoolExecutor(20) as pool:
        list(pool.map(lambda number: add(path, str(number)), range(60)))
    assert len(read_json(path, {})) == 60


def test_processes_do_not_overwrite_each_other(tmp_path):
    path = tmp_path / "data.json"
    writers = [subprocess.Popen([sys.executable, "-c", ADD_TWENTY, str(path), name], cwd=ROOT) for name in "abc"]
    assert [writer.wait(30) for writer in writers] == [0, 0, 0]
    assert len(read_json(path, {})) == 60


@pytest.mark.parametrize("content", ["{damaged", "", "[]"])
def test_a_file_that_cannot_be_understood_is_left_alone(tmp_path, content):
    path = tmp_path / "data.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        add(path, "new")
    assert path.read_text(encoding="utf-8") == content


def test_nothing_is_saved_when_the_change_fails(tmp_path):
    path = tmp_path / "data.json"
    add(path, "old")
    with pytest.raises(RuntimeError):
        with update_json(path, {}) as data:
            data["new"] = True
            raise RuntimeError
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}


def test_reading_a_missing_file_creates_nothing(tmp_path):
    assert read_json(tmp_path / "storage" / "data.json", {}) == {}
    assert list(tmp_path.iterdir()) == []

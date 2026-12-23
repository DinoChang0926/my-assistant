"""Versions of self-made tools and the record of how they were made.

A version is written once and never changed. Which one is in use is kept apart from it, so going
back to an older version needs no rebuilding and a failed change leaves the tool as it was.
"""
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from src.utils.json_store import locked, read_json, replace_file, update_json

logger = logging.getLogger(__name__)

_FIELDS_IN_USE = {"name", "description", "requirements", "parameters", "returns", "source"}


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class ToolStore:
    def __init__(self, root: Path):
        self._root = root
        self._index = root / "index.json"

    def add_version(self, tool: dict) -> int:
        """Save a tool that passed its tests. It is not in use until it is enabled."""
        directory = self._root / "tools" / tool["name"]
        directory.mkdir(parents=True, exist_ok=True)
        with locked(self._index):
            number = max((int(path.stem) for path in directory.glob("*.json")), default=0) + 1
            with open(directory / f"{number}.json", "x", encoding="utf-8") as file:
                json.dump({**tool, "version": number, "created": now()}, file, ensure_ascii=False, indent=2)
        return number

    def enable(self, name: str, version: int) -> None:
        """Only called after the user approved exactly this version."""
        self._read_version(name, version)
        with update_json(self._index, {}) as index:
            entry = index.setdefault(name, {"enabled": None, "approved": {}})
            entry["enabled"] = version
            entry["approved"].setdefault(str(version), now())

    def disable(self, name: str) -> None:
        with update_json(self._index, {}) as index:
            index[name]["enabled"] = None

    def overview(self) -> dict:
        """Per tool: the version in use, or None, and the approved versions with their time."""
        return read_json(self._index, {})

    def enabled_tools(self) -> list[dict]:
        """A damaged file costs its own tool and no other."""
        tools = []
        for name, entry in self.overview().items():
            if entry["enabled"] is None or str(entry["enabled"]) not in entry["approved"]:
                continue
            try:
                tools.append(self._read_version(name, entry["enabled"]))
            except (OSError, ValueError) as error:
                logger.error("[Workshop] Tool %s cannot be read: %s", name, type(error).__name__)
        return tools

    def save_job(self, job: dict) -> None:
        path = self._job_path(job["id"])
        with locked(path):
            replace_file(path, json.dumps(job, ensure_ascii=False, indent=2).encode("utf-8"))

    def read_job(self, job_id: str) -> Optional[dict]:
        return read_json(self._job_path(job_id), {}) or None

    def recent_jobs(self, limit: int) -> list[dict]:
        """Newest first. A damaged record is left out."""
        jobs = []
        for path in sorted((self._root / "jobs").glob("*.json"), reverse=True)[:limit]:
            try:
                jobs.append(read_json(path, {}))
            except (OSError, ValueError) as error:
                logger.error("[Workshop] The record %s cannot be read: %s", path.name, type(error).__name__)
        return jobs

    def _job_path(self, job_id: str) -> Path:
        return self._root / "jobs" / f"{job_id}.json"

    def _read_version(self, name: str, version: int) -> dict:
        tool = json.loads((self._root / "tools" / name / f"{version}.json").read_text("utf-8"))
        if not isinstance(tool, dict) or not _FIELDS_IN_USE <= tool.keys():
            raise ValueError(f"Version {version} of {name} is incomplete")
        return tool

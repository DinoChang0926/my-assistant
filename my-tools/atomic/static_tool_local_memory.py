import asyncio
import os
import re
from pathlib import Path
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import Field

from src.utils.json_store import read_json, update_json


# Keys are part of every later system prompt, so a web page must not be able to write paragraphs with them
_KEY = re.compile(r"[\w.\- ]{1,60}")


# --- Helper functions (module-level, replacing instance methods) ---

def _get_file_path(data_type: str) -> Path:
    storage_dir = Path(os.environ.get("STORAGE_PATH", "storage"))
    filename = "local_memory.json" if data_type == "fact" else "event_log.json"
    return storage_dir / filename


def _cleanup_event_log(logs: list) -> list:
    """Cleanup logic: max 50 entries and max 7 days old."""
    now = datetime.now()
    threshold = now - timedelta(days=7)

    filtered = []
    for entry in logs:
        try:
            ts_str = entry.get("timestamp")
            if ts_str:
                ts = datetime.fromisoformat(ts_str)
                if ts > threshold:
                    filtered.append(entry)
        except Exception:
            filtered.append(entry)

    return filtered[-50:]


# --- Tool definition ---

async def local_memory(
    action: Annotated[Literal["set", "get", "delete", "list"], Field(description="set 儲存、get 讀取、delete 刪除、list 全部列出")],
    data_type: Annotated[Literal["fact", "event"], Field(description="fact 長期事實、event 近期事件")] = "fact",
    key: Annotated[str, Field(description="簡短的英文名稱，例如 cat_name。list 以外都要填")] = "",
    value: Annotated[str, Field(description="要儲存的內容，set 必填")] = "",
) -> dict:
    """
    儲存與讀取記憶的工具。支援兩種類型：
    1. 'fact' (長期事實): 用於記錄使用者偏好、姓名、重要人事物。會永久保留。
    2. 'event' (事件紀錄): 用於記錄對話摘要、任務執行結果。會定期自動清理。

    支援的操作(action)：
    - 'set': 儲存記憶 (需提供 data_type, key, value)。
    - 'get': 讀取特定記憶 (需提供 data_type, key)。
    - 'delete': 刪除特定記憶 (需提供 data_type, key)。
    - 'list': 列出所有鍵值 (需提供 data_type)。
    """
    return await asyncio.to_thread(_run, action, data_type, key, value)


def _run(action: str, data_type: str, key: str, value: str) -> dict:
    path = _get_file_path(data_type)
    empty = {} if data_type == "fact" else []

    if action == "list":
        data = read_json(path, empty)
        keys = list(data) if data_type == "fact" else [entry.get("key") for entry in data]
        return {"status": "success", "data_type": data_type, "keys": keys}

    if not key:
        raise ValueError(f"{action} 需要 key")
    if action == "set" and not _KEY.fullmatch(key):
        raise ValueError("key 要是簡短的名稱：最多 60 個字，只能有文字、數字、底線、點、連字號與空格")

    if action == "get":
        data = read_json(path, empty)
        if data_type == "fact" and key in data:
            return {"status": "success", "value": data[key]}
        if data_type == "event":
            for entry in reversed(data):
                if entry.get("key") == key:
                    return {"status": "success", "value": entry.get("value"), "timestamp": entry.get("timestamp")}
        return {"status": "not_found", "message": f"{data_type} 中沒有 {key}"}

    with update_json(path, empty) as data:
        if action == "set":
            if data_type == "fact":
                data[key] = value
            else:
                entry = {"timestamp": datetime.now().isoformat(), "key": key, "value": value}
                data[:] = _cleanup_event_log([*data, entry])
            return {"status": "success", "message": f"已儲存到 {data_type}", "key": key}

        if data_type == "fact":
            found = key in data
            data.pop(key, None)
        else:
            kept = [entry for entry in data if entry.get("key") != key]
            found = len(kept) < len(data)
            data[:] = kept
    if not found:
        return {"status": "not_found", "message": f"{data_type} 中沒有 {key}"}
    return {"status": "success", "message": f"已從 {data_type} 刪除 {key}"}

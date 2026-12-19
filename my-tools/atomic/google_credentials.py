"""Google authorisations on disk. They are JSON: loading a pickle would run whatever code is in the file."""
import os
from pathlib import Path
from typing import Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from src.utils.json_store import locked, read_json, replace_file


def client_secret_path() -> Path:
    return _storage() / "google_credentials.json"


def load(name: str) -> Optional[Credentials]:
    """Return a usable authorisation, refreshed if necessary, or None."""
    data = read_json(_storage() / name, {})
    if not data:
        return None
    credentials = Credentials.from_authorized_user_info(data)
    if credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())
        save(name, credentials)
    return credentials if credentials.valid else None


def save(name: str, credentials: Credentials) -> None:
    path = _storage() / name
    with locked(path):
        replace_file(path, credentials.to_json().encode("utf-8"))


def _storage() -> Path:
    return Path(os.environ.get("STORAGE_PATH", "storage"))

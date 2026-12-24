"""The environment of the assistant holds the keys of its services, so other programs get only what is listed here."""
import os

_PASSED_ON = (
    "PATH", "HOME", "LANG", "TZ",
    # For programs on Windows
    "SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
)


def basic_environment(*more: str) -> dict[str, str]:
    return {name: os.environ[name] for name in (*_PASSED_ON, *more) if name in os.environ}

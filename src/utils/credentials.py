"""Credentials for other services, kept by the user in KeePassXC.

KeePassXC exports one group to ``storage/assistant.kdbx``, with a password of its own. Whatever is not in this
group never gets here. Only the main program has the password, and nothing here is offered to a model as a tool.
"""
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, Optional

import httpx
from pykeepass import PyKeePass
from pykeepass.exceptions import CredentialsError

from src.utils.json_store import read_json, update_json
from src.utils.text import spellings_of

# The log is masked with the values of this file, so reading the file must not write to the log
logging.getLogger("pykeepass").setLevel(logging.CRITICAL + 1)

FILE_NAME = "assistant.kdbx"
# An additional attribute of an entry in KeePassXC
HEADER_ATTRIBUTE = "header"
DEFAULT_HEADER = "Authorization"
# Can write to the repository of the self-made tools, so no model may use it, not even to read
TOOLS_REPO_CREDENTIAL = "my-assistant-tools"
# Shorter values would also be masked inside ordinary words
SHORTEST_VALUE = 8
_MASK = "[已遮蔽]"
_LOG_ENTRIES = 500
_NAME = re.compile(r"[\w.-]([\w. -]{0,38}[\w.-])?")
_HEADER = re.compile(r"[A-Za-z0-9-]{1,60}")
# Without spaces and line breaks, which could begin another header
_VALUE = re.compile(rf"[!-~]{{{SHORTEST_VALUE},4000}}")


class CredentialError(Exception):
    """The message can be shown to anybody. It never quotes a value."""


@dataclass(frozen=True)
class Credential:
    site: str
    """Host name, with a port if it is not 443."""
    header: str
    value: str = field(repr=False)

    @property
    def header_value(self) -> str:
        return f"Bearer {self.value}" if self.header == DEFAULT_HEADER else self.value


class _Opened(NamedTuple):
    version: Optional[tuple] = None
    credentials: dict[str, Credential] = {}
    problems: dict[str, str] = {}
    pattern: Optional[re.Pattern] = None
    """Finds the values. From the last file that could be read."""
    error: str = ""


class CredentialStore:
    def __init__(self, directory: Path, password: Optional[str]):
        self._path = directory / FILE_NAME
        self._log_path = directory / "credential_log.json"
        self._password = password
        # Always replaced as a whole, because threads share it
        self._opened = _Opened()

    def readable(self) -> dict[str, Credential]:
        """What a model may choose from."""
        return {name: found for name, found in self._current().credentials.items() if not _is_reserved(name)}

    def for_program(self, name: str) -> Optional[Credential]:
        """One that is kept from the models. Never give it to a tool."""
        return next((found for title, found in self._current().credentials.items() if _letters_of(title) == _letters_of(name)), None)

    def problems(self) -> dict[str, str]:
        """Entries that cannot be used, with the reason."""
        return self._current().problems

    def record(self, action: str, name: str, target: str = "") -> None:
        entry = {"time": datetime.now().isoformat(timespec="seconds"), "action": action, "name": name, "target": target}
        with update_json(self._log_path, []) as entries:
            entries.append(entry)
            del entries[:-_LOG_ENTRIES]

    def log(self) -> list[dict]:
        return read_json(self._log_path, [])

    def mask(self, text: str) -> str:
        """Replace every stored value. The log uses this too, so it must neither log nor raise."""
        try:
            self._refresh()
        except OSError:
            pass  # What was known before still counts
        pattern = self._opened.pattern
        return pattern.sub(_MASK, text) if pattern else text

    def _current(self) -> _Opened:
        opened = self._refresh()
        if opened.error:
            raise CredentialError(opened.error)
        return opened

    def _refresh(self) -> _Opened:
        """Opening takes over a second, so it happens once for every version of the file, also if it fails."""
        opened = self._opened
        try:
            status = self._path.stat()
        except FileNotFoundError:
            return _Opened()
        version = (status.st_mtime_ns, status.st_size)
        if version != opened.version:
            try:
                opened = _Opened(version, *_read(self._path, self._password))
            except CredentialError as error:
                opened = _Opened(version, pattern=opened.pattern, error=str(error))
            except OSError:
                raise
            except Exception:  # A damaged file causes many kinds, from several libraries
                opened = _Opened(version, pattern=opened.pattern, error=f"{FILE_NAME} 的內容讀不懂，請在 KeePassXC 重新存檔")
            self._opened = opened
        return opened


def _is_reserved(name: str) -> bool:
    return _letters_of(name) == _letters_of(TOOLS_REPO_CREDENTIAL)


def _letters_of(name: str) -> str:
    """So that "My_Assistant Tools" is not given to a model because of its spelling."""
    return re.sub(r"[\W_]", "", name).lower()


def _read(path: Path, password: Optional[str]) -> tuple[dict[str, Credential], dict[str, str], Optional[re.Pattern]]:
    if not password:
        raise CredentialError("沒有設定 CREDENTIAL_PASSWORD")
    try:
        entries = PyKeePass(path, password=password).entries
    except CredentialsError as error:
        raise CredentialError(f"CREDENTIAL_PASSWORD 打不開 {FILE_NAME}，請確認它和 KeePassXC 分享設定的密碼相同") from error
    credentials, problems = {}, {}
    for entry in entries:
        name = entry.title or ""
        try:
            if name in credentials:
                raise CredentialError("有另一筆使用相同的名稱，只使用第一筆")
            credentials[name] = _credential(name, entry.url or "", entry.password or "", entry.get_custom_property(HEADER_ATTRIBUTE))
        except CredentialError as error:
            problems[name] = str(error)
    # Also those that cannot be used, because the user expects them to be protected
    return credentials, problems, _pattern_for({entry.password for entry in entries if len(entry.password or "") >= SHORTEST_VALUE})


def _credential(name: str, site: str, value: str, header: Optional[str]) -> Credential:
    header = header or DEFAULT_HEADER
    if not _NAME.fullmatch(name):
        raise CredentialError("名稱只能用文字、數字、空格、底線、點和減號，最多 40 個字")
    if not _HEADER.fullmatch(header):
        raise CredentialError(f"自訂欄位 {HEADER_ATTRIBUTE} 只能用英文、數字和減號")
    if not _VALUE.fullmatch(value):
        raise CredentialError(f"密碼至少要 {SHORTEST_VALUE} 個字元，只能用英文、數字和符號，不能有空白")
    return Credential(_host_of(site), header, value)


def _pattern_for(values: set[str]) -> Optional[re.Pattern]:
    spellings = {spelling for value in values for spelling in spellings_of(value)}
    # Longest first, so that a shorter one cannot leave the rest of a longer one behind.
    # The model sometimes changes the case when it repeats a value
    pattern = "|".join(map(re.escape, sorted(spellings, key=len, reverse=True)))
    return re.compile(pattern, re.IGNORECASE) if pattern else None


def _host_of(site: str) -> str:
    """Accepts ``api.github.com`` as well as its whole address."""
    try:
        url = httpx.URL(site if "://" in site else f"https://{site}")
        # Reading it decodes international names, which can fail
        usable = url.scheme == "https" and url.host and not url.userinfo and url.raw_path == b"/" and not url.fragment
    except (httpx.InvalidURL, ValueError) as error:
        raise CredentialError("網址的格式不對，例如 https://api.github.com") from error
    if not usable:
        raise CredentialError("網址只要主機名稱，而且必須是 https，例如 https://api.github.com")
    return url.netloc.decode("ascii")

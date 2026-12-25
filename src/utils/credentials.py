"""Credentials for other services.

``storage/credentials.json`` holds ``{"name": "encrypted value"}``. ``scripts/credential.py`` writes it, outside
of any conversation. Only the main program has the private key, and nothing here is offered to a model as a tool.
"""
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx
from nacl.encoding import Base64Encoder
from nacl.exceptions import CryptoError
from nacl.public import PrivateKey, SealedBox

from src.utils.json_store import read_json, update_json
from src.utils.text import spellings_of

DEFAULT_HEADER = "Authorization"
# Shorter values would also be masked inside ordinary words
SHORTEST_VALUE = 8
_MASK = "[已遮蔽]"
_LOG_ENTRIES = 500
_NAME = re.compile(r"[\w.-]{1,40}")
_HEADER = re.compile(r"[A-Za-z0-9-]{1,60}")
# Without spaces and line breaks, which could begin another header
_VALUE = re.compile(rf"[!-~]{{{SHORTEST_VALUE},4000}}")


class CredentialError(Exception):
    """The message can be shown to anybody. It never quotes a value."""


@dataclass(frozen=True)
class Credential:
    site: str
    """Host name, with a port if it is not 443. Encrypted together with the value, so it cannot be exchanged."""
    header: str
    value: str = field(repr=False)

    @property
    def header_value(self) -> str:
        return f"Bearer {self.value}" if self.header == DEFAULT_HEADER else self.value


def new_private_key() -> str:
    return PrivateKey.generate().encode(Base64Encoder).decode()


class CredentialStore:
    def __init__(self, directory: Path, private_key: Optional[str]):
        self._path = directory / "credentials.json"
        self._log_path = directory / "credential_log.json"
        self._private_key = private_key
        # The version of the file and the pattern for its values. Always replaced together, because threads share it
        self._known: tuple[Optional[tuple], Optional[re.Pattern]] = (None, None)

    def names(self) -> list[str]:
        try:
            return list(read_json(self._path, {}))
        except ValueError as error:
            raise CredentialError("credentials.json 的內容讀不懂，請修正或移走後重新輸入") from error

    def readable(self) -> dict[str, Credential]:
        """Leaves out those that were encrypted for another key."""
        names = self.names()
        if not names:
            return {}
        box = SealedBox(self._key())
        opened = {}
        for name, encrypted in read_json(self._path, {}).items():
            try:
                opened[name] = Credential(**json.loads(box.decrypt(encrypted.encode(), Base64Encoder)))
            except (CryptoError, ValueError, TypeError, AttributeError):
                continue
        return opened

    def put(self, name: str, site: str, value: str, header: str = DEFAULT_HEADER) -> Credential:
        if not _NAME.fullmatch(name):
            raise CredentialError("名稱只能用文字、數字、底線、點和減號，最多 40 個字")
        if not _HEADER.fullmatch(header):
            raise CredentialError("標頭名稱只能用英文、數字和減號")
        if not _VALUE.fullmatch(value):
            raise CredentialError(f"憑證至少要 {SHORTEST_VALUE} 個字元，只能用英文、數字和符號，不能有空白")
        credential = Credential(_host_of(site), header, value)
        encrypted = SealedBox(self._key().public_key).encrypt(json.dumps(asdict(credential)).encode(), Base64Encoder)
        with update_json(self._path, {}) as stored:
            action = "更換" if name in stored else "新增"
            stored[name] = encrypted.decode()
        self.record(action, name, credential.site)
        return credential

    def remove(self, name: str) -> None:
        with update_json(self._path, {}) as stored:
            if stored.pop(name, None) is None:
                raise CredentialError(f"沒有名為 {name} 的憑證")
        self.record("刪除", name)

    def record(self, action: str, name: str, target: str = "") -> None:
        entry = {"time": datetime.now().isoformat(timespec="seconds"), "action": action, "name": name, "target": target}
        with update_json(self._log_path, []) as entries:
            entries.append(entry)
            del entries[:-_LOG_ENTRIES]

    def log(self) -> list[dict]:
        return read_json(self._log_path, [])

    def mask(self, text: str) -> str:
        """Replace every stored value. The log uses this too, so it must neither log nor raise."""
        known = self._known
        try:
            status = self._path.stat()
            version = (status.st_mtime_ns, status.st_size)
            if version != known[0]:
                values = {spelling for found in self.readable().values() for spelling in spellings_of(found.value)}
                # Longest first, so that a shorter one cannot leave the rest of a longer one behind.
                # The model sometimes changes the case when it repeats a value
                pattern = "|".join(map(re.escape, sorted(values, key=len, reverse=True)))
                known = self._known = (version, re.compile(pattern, re.IGNORECASE) if pattern else None)
        except (OSError, ValueError, CredentialError):
            pass  # What was known before still counts
        return known[1].sub(_MASK, text) if known[1] else text

    def _key(self) -> PrivateKey:
        if not self._private_key:
            raise CredentialError("沒有設定 CREDENTIAL_PRIVATE_KEY")
        try:
            return PrivateKey(self._private_key.encode(), Base64Encoder)
        except (CryptoError, ValueError, TypeError) as error:
            raise CredentialError("CREDENTIAL_PRIVATE_KEY 的格式不對") from error


def _host_of(site: str) -> str:
    """Accepts ``api.github.com`` as well as its whole address."""
    try:
        url = httpx.URL(site if "://" in site else f"https://{site}")
    except httpx.InvalidURL as error:
        raise CredentialError("網站的格式不對，例如 api.github.com") from error
    if url.scheme != "https" or not url.host or url.userinfo or url.raw_path != b"/" or url.fragment:
        raise CredentialError("網站只要主機名稱，而且必須支援 https，例如 api.github.com")
    return url.netloc.decode("ascii")

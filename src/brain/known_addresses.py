"""Which addresses the model may open.

A page can contain instructions, and a small model follows them: read something private, then open an address that
carries it to a stranger. So the model only picks among the addresses that the user wrote or that a search returned.
What is opened is always their text, never the text of the model, because that could still carry something.
"""
import re
from typing import Iterator
from urllib.parse import unquote

from src.core.replies import CHOSEN
from src.utils.text import links_in_json, shorten

FETCH_TOOL = "url_fetcher"
_SEARCH_TOOL = "web_search"
# Overlapping, because one address can directly follow another. Not after @, which is an email address
_WRITTEN = re.compile(
    r"(?=((?:(?<![a-z0-9])https?://[^\s/?#@\\]{1,255}"
    r"|(?<![a-z0-9@._%+/-])(?:[a-z0-9-]{1,63}\.){1,10}[a-z0-9-]{2,63}(?::\d{1,5})?)"
    r"(?:[/?#][^\s<>\"]{0,2000})?))", re.IGNORECASE)
_ENDS_BEFORE = ",;!)]}'*|`_"
_NOT_AT_THE_END = ".:?" + _ENDS_BEFORE


def known_address(wanted: object, messages: list[dict]) -> str | None:
    """The address as the user or a search wrote it, or None. ``messages`` are what the model can see, in order."""
    plain = _plain(wanted) if isinstance(wanted, str) else ""
    if not plain:
        return None
    called: list[str] = []
    similar = None
    for message in messages:
        content = message.get("content") or ""
        found: Iterator[str] | list[str] = []
        if message["role"] == "assistant":
            called = [call["function"]["name"] for call in message.get("tool_calls") or []]
        # The model writes the text of the buttons
        elif message["role"] == "user" and not content.startswith(CHOSEN):
            found = _written_in(content)
        # By position, because servers may repeat call ids. A failure is no JSON and can quote the model
        elif message["role"] == "tool" and called and called.pop(0) == _SEARCH_TOOL and content.startswith("{"):
            found = links_in_json(content)
        for address in found:
            if address == wanted:
                return _with_scheme(address)
            if similar is None and _plain(address) == plain:
                similar = _with_scheme(address)
    return similar


def _with_scheme(address: str) -> str:
    return address if re.match("https?://", address, re.IGNORECASE) else f"https://{address}"


def refusal(wanted: object) -> str:
    shown = shorten(str(wanted), 300).encode("utf-8", "replace").decode()
    return (
        f"沒有打開 {shown}，因為這個網址不是使用者給的，也不在搜尋結果裡。需要找資料時，先用 web_search。"
        "一定要開這個網址時，把完整網址給使用者看，提醒他先檢查網址裡有沒有自己的資料，再自己貼上來。不要說已經讀過。"
    )


def _written_in(text: str) -> Iterator[str]:
    """Every address in the text, the longest reading first: the words around it may follow without a space."""
    for match in _WRITTEN.finditer(text):
        address = match[1]
        yield address
        for end in range(len(address) - 1, 0, -1):
            if address[end] in _ENDS_BEFORE or not address[end].isascii() or not address[end:].strip(_NOT_AT_THE_END):
                yield address[:end]


def _plain(address: str) -> str:
    """Without the differences a model likes to make."""
    address = re.sub(r"^https?://", "", address.strip(), flags=re.IGNORECASE).partition("#")[0]
    host, slash, rest = unquote(address).partition("/")
    return (host.lower().removeprefix("www.") + slash + rest).rstrip("/")

import json
from urllib.parse import quote

_SHORTENED_MARK = "…（內容過長，已截斷）"


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + _SHORTENED_MARK


def spellings_of(secret: str) -> set[str]:
    """The secret as it is, and as it looks inside a URL, JSON or a repr."""
    return {secret, quote(secret), quote(secret, safe=""), json.dumps(secret)[1:-1], repr(secret)[1:-1]}

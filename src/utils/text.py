import json
import re
from urllib.parse import quote

_SHORTENED_MARK = "…（內容過長，已截斷）"
# Quotes and line breaks inside a value are escaped in JSON, so a value cannot pretend to be this field
_LINK = re.compile(r'"href"\s*:\s*("(?:[^"\\\n]|\\.)*")')


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + _SHORTENED_MARK


def links_in_json(text: str) -> list[str]:
    """The "href" fields. Also works for JSON that was cut off."""
    links = []
    for found in _LINK.findall(text):
        try:
            links.append(json.loads(found))
        except ValueError:
            continue
    return links


def spellings_of(secret: str) -> set[str]:
    """The secret as it is, and as it looks inside a URL, JSON or a repr."""
    in_json = json.dumps(secret)[1:-1]
    return {secret, quote(secret), quote(secret, safe=""), in_json, in_json.replace("/", "\\/"), repr(secret)[1:-1]}

_SHORTENED_MARK = "…（內容過長，已截斷）"


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + _SHORTENED_MARK

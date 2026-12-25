"""What the model is told to say, where other code has to check that it is true."""

MAKE_TOOL = "make_tool"
MAKING_STARTED = "開始準備了，有問題要問或規格準備好時，會直接傳給你。"


def claims_making_started(text: str) -> bool:
    """Without the end of the sentence, because a small model changes it a little."""
    return MAKING_STARTED.partition("，")[0] in text

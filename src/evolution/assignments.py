"""What the coding agent is asked for, and the form of its answers.

It works in two conversations that know nothing of each other. One proposes and writes the tool. The other
only gets what the user wants and works out test questions, so a rule that can be read in two ways shows up
as two different answers.
"""
from src.evolution.checks import MIN_EXAM_CASES, to_json
from src.evolution.messages import describe_outcome

INSTRUCTIONS = (
    "你替一個個人助理製作小工具，全部用繁體中文說明。工具是一個 Python 3.11 函式 run，只能用標準函式庫，"
    "在隔離環境執行：不能連網、不能讀寫檔案、不能開其他程式、不會記得上一次的呼叫，也不知道現在的時間。"
    "輸入和回傳值都必須能用 JSON 表示。你自己不能執行程式，不要宣稱測試過；程式會由系統執行，結果再告訴你。"
)

_TEXT = {"type": "string"}
_ARGUMENTS = {"type": "object", "description": "參數名稱與值，要符合 parameters"}
_EXPECTED = {"description": "正確的回傳值，用 JSON 的值，不要包成文字"}


def _form(properties: dict, optional: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object", "properties": properties, "additionalProperties": False,
        "required": [name for name in properties if name not in optional],
    }


def _list_of(items: dict, **limits) -> dict:
    return {"type": "array", "items": items, **limits}


PROPOSAL_FORM = _form(
    {
        "impossible": {**_TEXT, "description": "在隔離環境做不到時，說明原因；做得到就填空字串"},
        "questions": _list_of(_form({
            "question": _TEXT,
            "why": {**_TEXT, "description": "不同的選擇會讓什麼輸入得到什麼不同的結果"},
            "options": _list_of(_TEXT, minItems=2, maxItems=4),
        }), maxItems=3),
        "tool": _form({
            "name": {**_TEXT, "description": "小寫英文與底線，例如 count_words。修改既有工具時用原本的名稱"},
            "description": {**_TEXT, "description": "一句話，讓助理知道什麼時候該用這個工具"},
            "parameters": {"type": "object", "description": "參數的 JSON Schema，每個參數都要有 description，additionalProperties 為 false"},
            "returns": {**_TEXT, "description": "回傳值的型別與意思"},
            "requirements": _list_of(_TEXT, minItems=1),
            "plan": _list_of(_TEXT, minItems=1),
            "examples": _list_of(_form({"arguments": _ARGUMENTS, "expected": _EXPECTED})),
        }),
    },
    optional=("tool",),
)
EXAM_FORM = _form({
    "cases": _list_of(_form({"why": _TEXT, "arguments": _ARGUMENTS, "expected": _EXPECTED}), minItems=MIN_EXAM_CASES, maxItems=12),
})
PROGRAM_FORM = _form({"source": {**_TEXT, "description": "完整的 Python 程式"}})


def ask_for_proposal(request: str, own_tools: list[dict]) -> str:
    existing = "\n".join(
        f"- {tool['name']}：{tool['description']}需求：{'；'.join(tool['requirements'])}\n  參數：{to_json(tool['parameters'])}" for tool in own_tools
    )
    return (
        f"使用者的要求：\n{request}\n\n已經做好的工具：\n{existing or '沒有'}\n\n"
        "先不要寫程式。如果要求有兩種以上合理的解讀，而且會讓某些輸入得到不同的結果，就先問使用者，不要自己決定。"
        "一次問完，只問會影響結果的事，選項要具體。\n"
        "沒有疑問時提出規格：requirements 一條一條寫清楚規則，包含不合理的輸入怎麼處理；"
        "由你補上、使用者沒有說過的規則，結尾標註「（我補充的）」。使用者要在手機上讀完再核准，所以每條一句話，相近的合併，不影響結果的不要寫。plan 用使用者看得懂的話說明做法。"
        "examples 只放使用者自己給過或確認過答案的例子，沒有就留空，不要自己編。"
        "修改既有工具時沿用原本的參數，除非這次的要求一定要改；參數變了，使用者確認過的例子就不能再用。"
    )


def tell_answers(answers: list[dict]) -> str:
    listed = "\n".join(f"問：{item['question']}\n答：{item['answer']}" for item in answers)
    return f"使用者的回答：\n{listed}\n\n還有不清楚的就再問，沒有就提出規格。"


def tell_change(decisions: list[dict]) -> str:
    """All of them: answers the user decided on while the program was tested are new to this conversation."""
    return f"使用者到目前為止的決定，最後一項是新的：\n{_decided(decisions)}\n\n依照這些調整。不清楚就再問，沒有就重新提出完整的規格。"


def ask_for_exam(job: dict) -> str:
    """Without the plan and without anything the other conversation said about its program."""
    tool = job["tool"]
    return (
        f"有人依照下面的要求做了一個工具，請出 {MIN_EXAM_CASES} 到 12 題檢查它。\n\n使用者的要求：\n{job['request']}\n\n"
        f"使用者後來的決定：\n{_decided(job['decisions']) or '沒有'}\n\n用途：{tool['description']}\n規則：\n{_numbered(tool['requirements'])}\n"
        f"參數：{to_json(tool['parameters'])}\n回傳：{tool['returns']}\n\n"
        "每條規則至少一題，並包含邊界情況、容易做錯的輸入，以及規則沒有講清楚的地方。"
        "輸入要短，讓使用者能自己判斷答案。仔細推算每一題的正確答案，why 說明這題檢查什麼、答案怎麼來的。"
    )


def ask_for_program(job: dict, previous_source: str = "") -> str:
    previous = f"目前使用中的程式：\n{previous_source}\n\n" if previous_source else ""
    names = "、".join(job["tool"]["parameters"]["properties"])
    return f"使用者核准了規格。{previous}現在寫出完整的程式：一個函式 run，參數是 {names}，可省略的參數要有預設值，用 return 回傳結果。"


def tell_failures(failures: list[dict]) -> str:
    listed = "\n\n".join(
        f"輸入：{to_json(item['arguments'])}\n應該得到：{to_json(item['expected'])}\n實際得到：{describe_outcome(item)}"
        + ("\n執行過程：\n" + "\n".join(item["trace"]) if item["trace"] else "")
        for item in failures
    )
    return f"實際執行後，這些確認過答案的例子不對：\n\n{listed}\n\n找出原因，重寫完整的程式。不要針對這些輸入寫死答案。"


def _decided(decisions: list[dict]) -> str:
    return "\n".join(f"- {item['question']} {item['answer']}" for item in decisions)


def _numbered(lines: list[str]) -> str:
    return "\n".join(f"{number}. {line}" for number, line in enumerate(lines, 1))

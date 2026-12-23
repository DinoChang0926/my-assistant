"""What the user reads while a tool is made. Everything needed for a decision is in the text itself."""
from src.evolution.checks import same_value, to_json


def describe_question(job: dict) -> str:
    question = job["questions"][0]
    listed = "\n".join(f"{letter}. {option}" for letter, option in zip("ABCD", question["options"]))
    return f"要做的工具：{job['request']}\n\n有一件事要你決定：\n{question['question']}\n為什麼問：{question['why']}\n\n{listed}"


def describe_proposal(job: dict) -> str:
    tool = job["tool"]
    required = tool["parameters"].get("required", [])
    parameters = "\n".join(
        f"- {name}（{schema['type']}{'' if name in required else '，可省略'}）：{schema['description']}"
        for name, schema in tool["parameters"]["properties"].items()
    )
    known = "\n".join(f"- {to_json(case['arguments'])} → {to_json(case['expected'])}" for case in job["known"])
    return (
        f"工具：{tool['name']}\n用途：{tool['description']}\n\n參數：\n{parameters}\n回傳：{tool['returns']}\n\n"
        f"規則：\n{_numbered(tool['requirements'])}\n\n做法：\n{_numbered(tool['plan'])}\n\n"
        f"程式一定要答對的例子：\n{known or '沒有。做好之後要靠你看實際結果。'}"
    )


def describe_dispute(job: dict) -> str:
    """Two answers that were worked out separately. Neither of them is known to be right."""
    item = job["disputed"]
    return (
        f"{job['tool']['name']} 有一題的答案不一致，可能是程式寫錯，也可能是規則沒講清楚，請你判斷。\n\n"
        f"輸入：{to_json(item['arguments'])}\n程式得到：{describe_outcome(item)}\n出題的一方認為：{to_json(item['expected'])}\n理由：{item['why']}"
    )


def describe_failures(failures: list[dict]) -> str:
    return "\n\n".join(
        f"輸入：{to_json(item['arguments'])}\n應該得到：{to_json(item['expected'])}\n程式得到：{describe_outcome(item)}" for item in failures
    )


def describe_results(job: dict) -> str:
    """The results themselves, because the user decides on them and not on what the agent says."""
    known = len(job["known"])
    notes = [
        f"{job['tool']['name']} 第 {job['version']} 版寫好了。確認過答案的例子 {known} 題，"
        f"另外獨立出的題目 {len(job['results']) - known} 題，實際執行的結果全部一致。"
    ]
    lines = [
        f"{number}. {to_json(item['arguments'])} → {describe_outcome(item)}{'（確認過）' if number <= known else ''}"
        for number, item in enumerate(job["results"], 1)
    ]
    return "\n\n".join([*notes, "實際結果，請看看對不對：\n" + "\n".join(lines), f"程式：\n\n{job['source']}"])


def describe_outcome(item: dict) -> str:
    return f"執行失敗（{item['error']}）" if item["error"] is not None else to_json(item["result"])


def is_right(item: dict) -> bool:
    return item["error"] is None and same_value(item["result"], item["expected"])


def _numbered(lines: list[str]) -> str:
    return "\n".join(f"{number}. {line}" for number, line in enumerate(lines, 1))

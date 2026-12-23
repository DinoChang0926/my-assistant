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
    known = _listed(job["known"]) or ("沒有新的。" if job["earlier"] else "沒有。做好之後要靠你看實際結果。")
    earlier = f"\n\n舊版確認過的例子，新版的答案不同時會問你：\n{_listed(job['earlier'])}" if job["earlier"] else ""
    unusable = f"\n\n參數和舊版不同，有 {job['unusable']} 個確認過的例子不能再用。" if job["unusable"] else ""
    return (
        f"工具：{tool['name']}\n用途：{tool['description']}\n\n參數：\n{parameters}\n回傳：{tool['returns']}\n\n"
        f"規則：\n{_numbered(tool['requirements'])}\n\n做法：\n{_numbered(tool['plan'])}\n\n"
        f"程式一定要答對的例子：\n{known}{earlier}{unusable}"
    )


def describe_dispute(job: dict) -> str:
    """Two answers that were worked out separately. Neither of them is known to be right."""
    item = job["disputed"]
    confirmed = [case for case in job["earlier"] if same_value(case["arguments"], item["arguments"])]
    return (
        f"{job['tool']['name']} 有一題的答案不一致，可能是程式寫錯，也可能是規則沒講清楚，請你判斷。\n\n"
        f"輸入：{to_json(item['arguments'])}\n程式得到：{describe_outcome(item)}\n出題的一方認為：{to_json(item['expected'])}\n理由：{item['why']}"
        + "".join(f"\n你在舊版確認過：{to_json(case['expected'])}" for case in confirmed)
    )


def describe_changed_answer(job: dict) -> str:
    """The change can be meant to do this, or it broke something. Only the user knows."""
    item = job["disputed"]
    return (
        f"{job['tool']['name']} 的新版改變了一個你確認過的答案，可能是這次修改本來就要這樣，也可能是改壞了，請你判斷。\n\n"
        f"輸入：{to_json(item['arguments'])}\n新答案：{describe_outcome(item)}\n舊答案：{to_json(item['expected'])}"
    )


def describe_failures(failures: list[dict]) -> str:
    return "\n\n".join(
        f"輸入：{to_json(item['arguments'])}\n應該得到：{to_json(item['expected'])}\n程式得到：{describe_outcome(item)}" for item in failures
    )


def describe_results(job: dict) -> str:
    """The results themselves, because the user decides on them and not on what the agent says."""
    known = len(job["known"]) + len(job["earlier"])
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


def _listed(cases: list[dict]) -> str:
    return "\n".join(
        f"- {to_json(case['arguments'])} → {to_json(case['expected'])}" + (f"（舊版是 {to_json(case['before'])}）" if "before" in case else "")
        for case in cases
    )


def _numbered(lines: list[str]) -> str:
    return "\n".join(f"{number}. {line}" for number, line in enumerate(lines, 1))

"""What the program checks by itself in the answers of the coding agent. Every problem is worded for the agent, which gets it back."""
import ast
import json
import math
import re
from typing import Any, Collection

from jsonschema import Draft202012Validator, SchemaError

_NAME = re.compile(r"[a-z][a-z0-9_]{2,39}")
_PARAMETER = re.compile(r"[a-z][a-z0-9_]*")
# Enough to describe the arguments of a small tool
_KEYWORDS = {
    "type", "title", "description", "properties", "required", "additionalProperties", "items", "anyOf", "enum", "const", "default", "examples",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength", "maxLength", "minItems", "maxItems", "uniqueItems",
}
MIN_EXAM_CASES = 6


def same_value(first: Any, second: Any) -> bool:
    """Equal as JSON. True is not 1, and 0.1 + 0.2 is 0.3."""
    if isinstance(first, bool) or isinstance(second, bool):
        return first is second
    if isinstance(first, int) and isinstance(second, int):
        return first == second
    if isinstance(first, (int, float)) and isinstance(second, (int, float)):
        try:
            return math.isclose(first, second, rel_tol=1e-9, abs_tol=1e-9)
        except OverflowError:
            # An integer beyond the range of float
            return False
    if isinstance(first, list) and isinstance(second, list):
        return len(first) == len(second) and all(map(same_value, first, second))
    if isinstance(first, dict) and isinstance(second, dict):
        return first.keys() == second.keys() and all(same_value(first[key], second[key]) for key in first)
    return type(first) is type(second) and first == second


def to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def fits(arguments: dict, parameters: dict) -> bool:
    return Draft202012Validator(parameters).is_valid(arguments)


def problem_of_proposal(found: dict, taken_names: Collection[str]) -> str:
    if found["impossible"] or found["questions"]:
        return ""
    if "tool" not in found:
        return "沒有問題要問，就要填 tool"
    tool = found["tool"]
    if not _NAME.fullmatch(tool["name"]):
        return "name 只能用小寫英文、數字與底線，3 到 40 個字"
    if tool["name"] in taken_names:
        return f"已經有內建工具叫 {tool['name']}，請換一個名稱"
    return _problem_of_parameters(tool["parameters"]) or _problem_of_cases(tool["examples"], tool["parameters"])


def problem_of_exam(cases: list[dict], tool: dict) -> str:
    different: list[Any] = []
    for case in cases:
        if not any(same_value(case["arguments"], other) for other in different):
            different.append(case["arguments"])
    if len(different) < MIN_EXAM_CASES:
        return f"不同的輸入只有 {len(different)} 組，至少要 {MIN_EXAM_CASES} 組"
    if all(same_value(case["expected"], cases[0]["expected"]) for case in cases):
        return "每一題的答案都一樣，分不出程式做得對不對"
    return _problem_of_cases(cases, tool["parameters"])


def problem_of_program(source: str, parameters: dict) -> str:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
        return f"程式有語法錯誤：{error}"
    names = set(parameters["properties"])
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "run":
            accepted = {argument.arg for argument in node.args.args + node.args.kwonlyargs}
            return "" if accepted == names else f"run 的參數必須剛好是 {'、'.join(sorted(names))}"
    return "必須有一個名為 run 的函式，不能是 async"


def _problem_of_parameters(parameters: dict) -> str:
    try:
        Draft202012Validator.check_schema(parameters)
    except SchemaError as error:
        return f"parameters 不是正確的 JSON Schema：{error.message[:200]}"
    if keyword := _unknown_keyword(parameters):
        return f"parameters 不能使用 {keyword}，請改在程式裡檢查。可以用的有：{'、'.join(sorted(_KEYWORDS))}"
    properties = parameters.get("properties")
    if parameters.get("type") != "object" or not properties:
        return "parameters 必須是 type 為 object 的 JSON Schema，而且至少有一個參數"
    for name, schema in properties.items():
        if not _PARAMETER.fullmatch(name):
            return f"參數名稱 {name} 只能用小寫英文、數字與底線"
        if not isinstance(schema, dict) or not isinstance(schema.get("type"), str) or not schema.get("description"):
            return f"參數 {name} 必須有一個 type 和 description"
        if schema["type"] == "array" and "items" not in schema:
            return f"參數 {name} 是 array，必須有 items"
    # The assistant refuses fields the program does not know
    return "" if parameters.get("additionalProperties") is False else "parameters 必須設定 additionalProperties 為 false"


def _unknown_keyword(schema: Any) -> str:
    """The main program checks arguments with this schema, outside the sandbox. Among the other keywords are some
    that load an address ("$ref") or can take hours ("pattern", nested "unevaluatedProperties").
    """
    if not isinstance(schema, dict):
        return ""
    if unknown := next((keyword for keyword in schema if keyword not in _KEYWORDS), ""):
        return unknown
    inner = [*schema.get("properties", {}).values(), *schema.get("anyOf", []), schema.get("items"), schema.get("additionalProperties")]
    return next(filter(None, map(_unknown_keyword, inner)), "")


def _problem_of_cases(cases: list[dict], parameters: dict) -> str:
    validator = Draft202012Validator(parameters)
    for case in cases:
        if problem := next(validator.iter_errors(case["arguments"]), None):
            return f"輸入 {to_json(case['arguments'])} 不符合 parameters：{problem.message[:200]}"
    return ""

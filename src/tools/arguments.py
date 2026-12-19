"""Checks the arguments the model filled in before a tool runs."""
import logging
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

logger = logging.getLogger(__name__)


def find_argument_problems(schema: dict, arguments: dict) -> list[str]:
    """Describe what does not fit the schema. Values are not quoted, because they may contain a password."""
    try:
        errors = list(Draft202012Validator(schema).iter_errors(arguments))
    except Exception as error:
        # The schema itself is unusable. The tool worked without this check, so let it decide
        logger.warning("[Tool] The arguments could not be checked: %s", type(error).__name__)
        return []
    problems = [_describe(error) for error in errors if not _may_be_converted(error)]
    unknown = [name for name in arguments if name not in schema.get("properties", {})]
    if problems and unknown:
        # An unknown field alone is accepted. Next to another problem it can be a misnamed field, so name it
        problems.append(f"沒有 {'、'.join(unknown)} 這個欄位")
    return problems


def example_arguments(schema: dict) -> Any:
    """The smallest value that has the right shape."""
    if not isinstance(schema, dict):
        return "文字"
    for key in ("anyOf", "oneOf"):
        if schema.get(key):
            return example_arguments(schema[key][0])
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((name for name in kind if name != "null"), None)
    if kind == "object":
        properties = schema.get("properties", {})
        return {name: example_arguments(properties.get(name, {})) for name in schema.get("required", [])}
    if kind == "array":
        return [example_arguments(schema.get("items", {}))]
    return {"integer": 1, "number": 1, "boolean": True}.get(kind, "文字")


def _may_be_converted(error: ValidationError) -> bool:
    """Tools convert text such as "5" to a number and 1 to true, so they decide about these themselves."""
    if error.validator not in ("type", "anyOf"):
        return False
    return isinstance(error.instance, (str, bool)) or (error.validator_value == "boolean" and error.instance in (0, 1))


def _describe(error: ValidationError) -> str:
    place = "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in error.absolute_path).lstrip(".")
    place = place or "參數"
    if error.validator == "required":
        missing = [name for name in error.validator_value if name not in error.instance]
        return f"{place} 缺少 {'、'.join(missing)}"
    if error.validator == "type":
        return f"{place} 的型別必須是 {error.validator_value}"
    if error.validator == "enum":
        return f"{place} 必須是其中之一：{'、'.join(map(str, error.validator_value))}"
    return f"{place} 不符合 {error.validator} 的限制"

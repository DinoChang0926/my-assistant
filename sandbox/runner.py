"""Runs one call of a tool and writes the outcome as JSON to stdout.

Runs in the same process as the tool, so nothing written here can be trusted: a tool can write its own
outcome. It can only lie about its own result, which the main program compares with the expected one.
"""
import json
import os
import reprlib
import sys
from collections import deque

TOOL_FILE = "<tool>"
MAX_VALUE_CHARACTERS = 160
TRACE_HEAD = 12
TRACE_TAIL = 28


class Trace:
    """Every change of a variable, every exception and every returned value, in the order they happened.

    Exceptions are included because tools often swallow them, and then the result does not say what went wrong.
    """

    def __init__(self):
        self._head: list[str] = []
        self._tail: deque[str] = deque(maxlen=TRACE_TAIL)
        self._count = 0
        self._short = reprlib.Repr()
        self._short.maxstring = self._short.maxother = self._short.maxlong = MAX_VALUE_CHARACTERS
        self._short.maxlist = self._short.maxtuple = self._short.maxset = self._short.maxdict = 12

    def __call__(self, frame, event, argument):
        """Called by Python for every new frame."""
        name = frame.f_code.co_name
        if frame.f_code.co_filename != TOOL_FILE or name.startswith("<"):
            return None
        seen: dict[str, str] = {}

        def follow(frame, event, argument):
            for variable, value in frame.f_locals.items():
                text = self._describe(value)
                if seen.get(variable) != text:
                    seen[variable] = text
                    self._add(f"{name}: {variable} = {text}")
            if event == "exception":
                self._add(f"{name}: 發生例外 {argument[0].__name__}: {str(argument[1])[:MAX_VALUE_CHARACTERS]}")
            elif event == "return":
                self._add(f"{name}: 回傳 {self._describe(argument)}")
            return follow

        return follow(frame, event, argument)

    def lines(self) -> list[str]:
        omitted = self._count - len(self._head) - len(self._tail)
        return [*self._head, *([f"（省略 {omitted} 行）"] if omitted else []), *self._tail]

    def _describe(self, value) -> str:
        return self._short.repr(value)[:MAX_VALUE_CHARACTERS]

    def _add(self, line: str) -> None:
        self._count += 1
        if len(self._head) < TRACE_HEAD:
            self._head.append(line)
        else:
            self._tail.append(line)


def call(source: str, arguments: dict, trace: Trace | None) -> dict:
    try:
        namespace = {"__name__": "tool"}
        exec(compile(source, TOOL_FILE, "exec"), namespace)
        sys.settrace(trace)
        try:
            result = namespace["run"](**arguments)
        finally:
            sys.settrace(None)
        # Fails here, where the reason can still be reported
        json.dumps(result, allow_nan=False)
        return {"result": result}
    except BaseException as error:
        return {"error": f"{type(error).__name__}: {error}"[:500]}


def main() -> None:
    request = json.load(sys.stdin)
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as output:
        # What the tool prints must not mix with the outcome
        silence = os.open(os.devnull, os.O_WRONLY)
        os.dup2(silence, 1)
        trace = Trace() if request["trace"] else None
        outcome = call(request["source"], request["arguments"], trace)
        if trace:
            outcome["trace"] = trace.lines()
        json.dump(outcome, output)


if __name__ == "__main__":
    main()

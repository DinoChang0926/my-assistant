"""What the runner reports and how the client reads it. The isolation itself is tested in tests/sandbox."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from src.evolution.sandbox import Sandbox, SandboxUnavailable, read_answer

RUNNER = Path(__file__).parent.parent / "sandbox" / "runner.py"


def run(source: str, trace: bool = False, **arguments):
    request = json.dumps({"source": source, "arguments": arguments, "trace": trace})
    done = subprocess.run([sys.executable, "-I", str(RUNNER)], input=request.encode(), capture_output=True, timeout=30)
    return read_answer(answer(done.stdout.decode()))


def answer(output: str, timed_out=False, exit_code=0) -> bytes:
    return json.dumps({"output": output, "timed_out": timed_out, "exit_code": exit_code}).encode()


def test_result_is_not_mixed_with_prints():
    outcome = run("print('noise')\ndef run(a):\n    print('more')\n    return [a]", a="中文")
    assert outcome.result == ["中文"] and outcome.error is None and outcome.trace == []


@pytest.mark.parametrize("source, error", [
    ("def run(: pass", "SyntaxError"),
    ("x = 1", "KeyError: 'run'"),
    ("def run(): return {1, 2}", "TypeError"),
    ("def run(): return float('nan')", "ValueError"),
    ("def run(): raise SystemExit(0)", "SystemExit"),
    ("def run(): return 'x' * 100000", "回傳值太大"),
])
def test_errors_are_reported(source, error):
    outcome = run(source)
    assert error in outcome.error and outcome.result is None


def test_trace_shows_what_a_swallowed_exception_hides():
    source = """
def clean(text):
    return text.strip()

def run(text):
    cleaned = clean(text)
    try:
        return int(cleaned)
    except ValueError:
        return False
"""
    outcome = run(source, trace=True, text=" 1 2 ")
    assert outcome.result is False
    assert outcome.trace[:3] == ["run: text = ' 1 2 '", "clean: text = ' 1 2 '", "clean: 回傳 '1 2'"]
    assert any("cleaned = '1 2'" in line for line in outcome.trace)
    assert any("發生例外 ValueError" in line for line in outcome.trace)
    assert outcome.trace[-1] == "run: 回傳 False"


def test_long_traces_keep_the_beginning_and_the_end():
    outcome = run("def run(n):\n    total = 0\n    for i in range(n):\n        total += i\n    return total", trace=True, n=5000)
    assert len(outcome.trace) < 50 and any("省略" in line for line in outcome.trace)
    assert outcome.trace[0] == "run: n = 5000" and outcome.trace[-1] == "run: 回傳 12497500"


@pytest.mark.parametrize("output", ["", "not json", "[1]", "{}", '{"result": 1, "error": "x"}', pytest.param("[" * 100000, id="nested"),
                                    pytest.param('{"result":' + "[" * 60000 + "]" * 60000 + "}", id="nested result")])
def test_unusable_output_is_an_error_of_the_tool(output):
    assert read_answer(answer(output, exit_code=-9)).error.startswith("NoResult")


@pytest.mark.parametrize("broken", [b"", b"\n", b'{"output": "x', b"{}", b"[]", b"\xff\xfe", b"[" * 100000], ids=range(7))
def test_a_broken_answer_is_not_blamed_on_the_tool(broken):
    with pytest.raises(SandboxUnavailable):
        read_answer(broken)


def test_sizes_are_limited_on_the_trusted_side():
    """A tool can write an outcome itself and skip every check inside the sandbox."""
    assert "太大" in read_answer(answer(json.dumps({"result": "x" * 50000}))).error
    outcome = read_answer(answer(json.dumps({"error": "x" * 50000, "trace": ["y" * 50000] * 10000})))
    assert len(outcome.error) == 500 and len(outcome.trace) == 60 and len(outcome.trace[0]) == 400


def test_timeout_is_reported():
    assert read_answer(answer("", timed_out=True)).error.startswith("Timeout")


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
async def test_a_missing_sandbox_is_reported(tmp_path):
    with pytest.raises(SandboxUnavailable):
        await Sandbox(str(tmp_path / "nothing")).run("def run(): pass", {})

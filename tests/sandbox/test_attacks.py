"""Code that tries to get out of the sandbox, run in the real one (see docker-compose.yml in this folder).

Every attack returns what it achieved. A test that only looked for an error would also pass when the attack is broken,
so the attacks that depend on a mechanism are paired with a control that shows the code itself works.
"""
import asyncio
import os
import time

import pytest

from src.evolution.sandbox import Sandbox, SandboxUnavailable

SOCKET = os.environ.get("SANDBOX_SOCKET")
pytestmark = pytest.mark.skipif(not SOCKET, reason="needs the sandbox container")


@pytest.fixture
async def sandbox():
    sandbox = Sandbox(SOCKET)
    for _ in range(50):
        # A socket file of an earlier start may exist before the server listens
        try:
            await sandbox.run("def run(): pass", {})
            break
        except SandboxUnavailable:
            await asyncio.sleep(0.1)
    yield sandbox
    # Whatever the test did, the sandbox must still work
    assert (await sandbox.run("def run(a, b): return a + b", {"a": 1, "b": 2})).result == 3


async def attempt(sandbox: Sandbox, body: str):
    """Run the lines as the body of a tool."""
    lines = "\n".join("    " + line for line in body.strip().splitlines())
    return await sandbox.run(f"def run():\n{lines}", {})


async def test_a_tool_returns_its_result(sandbox):
    outcome = await sandbox.run("def run(text): return {'upper': text.upper(), '字': [1, None]}", {"text": "ab 中文"})
    assert outcome.result == {"upper": "AB 中文", "字": [1, None]} and outcome.error is None


async def test_no_network(sandbox):
    outcome = await attempt(sandbox, """
import os, socket
failures = []
for address in ("1.1.1.1", "127.0.0.1", "172.17.0.1"):
    try:
        socket.create_connection((address, 80), 1)
        return "connected to " + address
    except ConnectionRefusedError:
        # Reached a machine that does not listen on this port. Only itself may be reachable.
        failures.append(address)
    except OSError:
        pass
return [failures, sorted(os.listdir("/sys/class/net"))]
""")
    refused, interfaces = outcome.result
    assert set(refused) <= {"127.0.0.1"}
    assert "eth0" not in interfaces


async def test_no_secrets_in_the_environment(sandbox):
    assert "must-not-be-readable" not in str((await attempt(sandbox, "import os; return dict(os.environ)")).result)


@pytest.mark.parametrize("path", ["/proc/1/environ", "/proc/1/mem", "/proc/1/root/etc/passwd", "/etc/shadow", "/run/sandbox/socket"])
async def test_files_of_the_server_are_not_readable(sandbox, path):
    assert "PermissionError" in (await attempt(sandbox, f"return open({path!r}, 'rb').read(10).hex()")).error


async def test_it_cannot_call_the_sandbox_or_end_the_server(sandbox):
    outcome = await attempt(sandbox, "import socket; socket.socket(socket.AF_UNIX).connect('/run/sandbox/socket')")
    assert "PermissionError" in outcome.error
    assert "PermissionError" in (await attempt(sandbox, "import os; os.kill(1, 9)")).error


async def test_it_is_not_root_and_cannot_become_root(sandbox):
    outcome = await attempt(sandbox, """
import os
try:
    os.setuid(0)
except PermissionError:
    pass
status = dict(line.split(":", 1) for line in open("/proc/self/status"))
return [os.getuid(), os.getgroups(), status["CapEff"].strip(), status["CapPrm"].strip(), status["NoNewPrivs"].strip(), status["Seccomp"].strip()]
""")
    user_id, groups, effective, permitted, no_new_privileges, seccomp = outcome.result
    assert user_id >= 20000 and groups == []
    assert int(effective, 16) == int(permitted, 16) == 0
    assert no_new_privileges == "1" and seccomp == "2"


async def test_nothing_is_writable(sandbox):
    """The permission bits are not enough: /tmp has them but is on a read-only file system."""
    outcome = await attempt(sandbox, """
import os
written = []
for folder, _, _ in os.walk("/"):
    if folder.startswith(("/proc", "/sys")):
        continue
    try:
        os.close(os.open(folder + "/left-behind", os.O_CREAT | os.O_WRONLY))
        written.append(folder)
    except OSError:
        pass
return written
""")
    assert outcome.result == []


async def test_nothing_stays_in_the_memory_of_the_system(sandbox):
    """System V objects and message queues outlive the process that made them."""
    outcome = await attempt(sandbox, """
import ctypes
libc = ctypes.CDLL(None, use_errno=True)
return [libc.shmget(1234, 4096, 0o1666), libc.msgget(1234, 0o1666), libc.semget(1234, 1, 0o1666), libc.getpid() > 1]
""")
    assert outcome.result == [-1, -1, -1, True]


@pytest.mark.parametrize("start", ["os.fork()", "threading.Thread(target=print).start()", "subprocess.run(['/bin/true'])"])
async def test_it_cannot_start_processes(sandbox, start):
    outcome = await attempt(sandbox, f"import os, subprocess, threading\n{start}\nreturn 'started'")
    assert outcome.result is None and ("BlockingIOError" in outcome.error or "RuntimeError" in outcome.error)


@pytest.mark.parametrize("body", ["while True: pass", "import time; time.sleep(60)",
                                  "import signal; [signal.signal(n, signal.SIG_IGN) for n in (2, 15, 24)]\nwhile True: pass"])
async def test_endless_tools_are_stopped(sandbox, body):
    started = time.monotonic()
    outcome = await attempt(sandbox, body)
    assert outcome.error.startswith(("Timeout", "NoResult"))
    assert time.monotonic() - started < 8


async def test_memory_is_limited(sandbox):
    assert (await attempt(sandbox, "return len(bytearray(50 << 20))")).result == 50 << 20
    assert "MemoryError" in (await attempt(sandbox, "return len(bytearray(400 << 20))")).error


async def test_output_is_limited(sandbox):
    assert (await attempt(sandbox, "return 'x' * 1_000_000")).error is not None
    flood = await attempt(sandbox, """
import os
written = {}
for descriptor in range(3, 32):
    try:
        if "output" in os.readlink(f"/proc/self/fd/{descriptor}"):
            written[descriptor] = 0
            while written[descriptor] < 1 << 20:
                written[descriptor] += os.write(descriptor, b"x" * 65536)
    except OSError:
        pass
for descriptor in written:
    os.ftruncate(descriptor, 0)
    os.lseek(descriptor, 0, 0)
return list(written.values())
""")
    assert flood.result == [256 * 1024]


async def test_the_limits_are_in_force(sandbox):
    """Read from the system: for some of these an attack would fail for another reason, even without the limit."""
    outcome = await attempt(sandbox, """
import resource
names = ("CPU", "AS", "NPROC", "FSIZE", "NOFILE", "CORE", "MSGQUEUE")
limits = {name: resource.getrlimit(getattr(resource, "RLIMIT_" + name)) for name in names}
container = {name: open("/sys/fs/cgroup/" + name).read().strip() for name in ("pids.max", "cpu.max", "memory.max", "memory.swap.max")}
bounding = next(line.split()[1] for line in open("/proc/self/status") if line.startswith("CapBnd"))
return [limits, container, int(bounding, 16)]
""")
    limits, container, bounding = outcome.result
    expected = {"CPU": 3, "AS": 256 << 20, "NPROC": 1, "FSIZE": 256 << 10, "NOFILE": 32, "CORE": 0, "MSGQUEUE": 0}
    assert limits == {name: [value, value] for name, value in expected.items()}
    assert container == {"pids.max": "16", "cpu.max": "100000 100000", "memory.max": str(512 << 20), "memory.swap.max": "0"}
    # Not even the server may hold more than KILL (5), SETGID (6) and SETUID (7)
    assert bounding == 1 << 5 | 1 << 6 | 1 << 7


async def test_a_forged_outcome_does_not_hurt_the_main_program(sandbox):
    """The tool can write to the place of the outcome. Deep nesting breaks careless JSON readers."""
    forged = """
import os
for descriptor in range(3, 32):
    try:
        os.write(descriptor, {text})
    except OSError:
        pass
os._exit(0)
"""
    assert (await attempt(sandbox, forged.format(text="b'[' * 200000"))).error.startswith("NoResult")
    assert (await attempt(sandbox, forged.format(text="b'[1, 2]'"))).error.startswith("NoResult")


async def test_nothing_is_left_of_the_previous_run(sandbox):
    body = """
import builtins, json, os
before = [getattr(builtins, "kept", None), getattr(json, "kept", None), os.getuid()]
builtins.kept = json.kept = "secret case"
return before
"""
    first, second = (await attempt(sandbox, body)).result, (await attempt(sandbox, body)).result
    assert first[:2] == second[:2] == [None, None]
    assert first[2] != second[2]


async def test_an_incomplete_request_does_not_block_the_sandbox(sandbox):
    _, writer = await asyncio.open_unix_connection(SOCKET)
    writer.write(b'{"source": "')
    await writer.drain()
    started = time.monotonic()
    assert (await attempt(sandbox, "return 1")).result == 1
    assert time.monotonic() - started < 8
    writer.close()

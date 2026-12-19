"""Runs tools written by the model. PID 1 of a container without network, secrets or a writable place.

One request per connection, one after the other. The request and the output of the tool are passed on
without being parsed: this process may change users, so it does as little as possible with them.
"""
import itertools
import json
import os
import resource
import socket
import subprocess
import sys

SOCKET_PATH = "/run/sandbox/socket"
RUNNER = "/sandbox/runner.py"
MAX_REQUEST_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 256 * 1024
WALL_SECONDS = 5
CLIENT_SECONDS = 5
LIMITS = {
    resource.RLIMIT_CPU: 3,
    resource.RLIMIT_AS: 256 * 1024 * 1024,
    # One process, so a tool can neither start others nor leave one behind
    resource.RLIMIT_NPROC: 1,
    resource.RLIMIT_FSIZE: MAX_OUTPUT_BYTES,
    resource.RLIMIT_NOFILE: 32,
    resource.RLIMIT_CORE: 0,
    resource.RLIMIT_MSGQUEUE: 0,
}
FIRST_USER_ID = 20000


def main() -> None:
    directory = os.path.dirname(SOCKET_PATH)
    # A tool may not call the sandbox itself
    os.chmod(directory, 0o700)
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(SOCKET_PATH)
    listener.listen()
    log("ready")
    for user_id in itertools.count(FIRST_USER_ID):
        connection, _ = listener.accept()
        with connection:
            try:
                serve(connection, user_id)
            except OSError as error:
                log(f"request failed: {type(error).__name__}")
        if has_processes(user_id):
            # Ending PID 1 ends every process of the container. Docker starts it again.
            sys.exit("a tool left a process behind")


def serve(connection: socket.socket, user_id: int) -> None:
    connection.settimeout(CLIENT_SECONDS)
    with connection.makefile("rb") as stream:
        request = stream.readline(MAX_REQUEST_BYTES + 1)
    if not request.endswith(b"\n"):
        log("request is incomplete or too large")
        return
    outcome = run(request, user_id)
    connection.sendall(json.dumps(outcome).encode() + b"\n")


def run(request: bytes, user_id: int) -> dict:
    """Memory files instead of pipes: a pipe would have to be emptied, however much the tool writes."""
    with os.fdopen(os.memfd_create("request"), "w+b") as stdin, os.fdopen(os.memfd_create("output"), "w+b") as stdout:
        stdin.write(request)
        stdin.seek(0)
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", RUNNER],
            stdin=stdin, stdout=stdout, stderr=subprocess.DEVNULL, env={}, cwd="/",
            user=user_id, group=user_id, extra_groups=[], start_new_session=True, preexec_fn=set_limits,
        )
        timed_out = False
        try:
            process.wait(WALL_SECONDS)
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            process.wait()
        stdout.seek(0)
        output = stdout.read(MAX_OUTPUT_BYTES).decode("utf-8", "replace")
    return {"output": output, "exit_code": process.returncode, "timed_out": timed_out}


def set_limits() -> None:
    for limit, value in LIMITS.items():
        resource.setrlimit(limit, (value, value))


def has_processes(user_id: int) -> bool:
    for entry in os.listdir("/proc"):
        try:
            if entry.isdigit() and os.stat(f"/proc/{entry}").st_uid == user_id:
                return True
        except FileNotFoundError:
            continue
    return False


def log(message: str) -> None:
    """Never with content of a request."""
    print(f"[Sandbox] {message}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()

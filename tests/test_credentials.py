"""A stored credential reaches its own site and nothing else: no model, no conversation on disk, no log."""
import io
import json
import logging
import os
from pathlib import Path

import httpx
import pytest
from pykeepass import create_database

from scripts import credential as command
from src.brain.agent_loop import AgentLoop
from src.brain.orchestrator import TaskOrchestrator
from src.brain.router import IntentClassifier
from src.core.events import AgentEvent, InputSource
from src.core.interfaces import InvalidToolArguments, ToolContext
from src.core.roles import RoleRegistry
from src.memory.conversations import ConversationStore
from src.memory.long_term import LongTermMemory
from src.tools.credential_source import CredentialToolSource
from src.tools.mcp_process import McpServerProcess
from src.tools.toolbox import Toolbox
from src.utils import credentials
from src.utils.credentials import FILE_NAME, CredentialError, CredentialStore
from src.utils.recent_logs import MaskedFormatter, RecentLogs
from tests.fakes import FakeToolSource, ScriptedChatModel, calls, says

# Longer than what is shown of a memory
VALUE = 'ghp_"Secret\\Value/123' + "x" * 80


PASSWORD = "password-of-the-file"


def export(directory: Path, *entries, password=PASSWORD):
    """What KeePassXC does when the user saves. Every entry is (name, address, value) and maybe a header."""
    database = create_database(directory / FILE_NAME, password=password)
    group = database.add_group(database.root_group, "my-assistant")
    for name, address, value, *header in entries:
        entry = database.add_entry(group, name, "me", value, url=address, force_creation=True)
        if header:
            entry.set_custom_property("header", header[0])
    database.save()


@pytest.fixture(scope="session")
def exported(tmp_path_factory):
    """Encrypting is slow on purpose, so most tests copy the same file."""
    directory = tmp_path_factory.mktemp("exported")
    export(directory, ("github", "https://api.github.com", VALUE))
    return (directory / FILE_NAME).read_bytes()


@pytest.fixture
def store(tmp_path, exported):
    (tmp_path / FILE_NAME).write_bytes(exported)
    return CredentialStore(tmp_path, PASSWORD)


def service(store, answer=None):
    """The tool, connected to a site that records what it receives."""
    received = []

    def respond(request):
        received.append(request)
        return answer(request) if answer else httpx.Response(200, json={"login": "me"})

    return CredentialToolSource(store, httpx.MockTransport(respond)), received


def everything_written_to(directory: Path) -> str:
    return "".join(path.read_text("utf-8") for path in directory.rglob("*") if path.is_file() and path.name != FILE_NAME)


class TestStore:
    def test_an_exported_entry_is_read(self, store):
        found = store.readable()["github"]
        assert (found.site, found.header_value) == ("api.github.com", f"Bearer {VALUE}")
        assert VALUE not in repr(found) and store.problems() == {}

    def test_every_change_in_keepassxc_is_noticed(self, store, tmp_path):
        assert list(store.readable()) == ["github"]
        export(tmp_path, ("my key", "b.example", "another-value", "X-Api-Key"))
        assert {name: found.header_value for name, found in store.readable().items()} == {"my key": "another-value"}
        export(tmp_path)
        assert store.readable() == {}

    def test_the_file_is_opened_once_per_version(self, store, monkeypatch):
        opened = []
        read = credentials._read
        monkeypatch.setattr(credentials, "_read", lambda *arguments: opened.append(1) or read(*arguments))
        for _ in range(3):
            store.readable()
            store.mask("text")
        assert len(opened) == 1

    def test_unusable_entries_are_explained_and_do_not_hide_the_others(self, tmp_path):
        export(
            tmp_path, ("a/b", "a.example", VALUE), ("plain", "http://a.example", VALUE), ("user", "https://user@a.example", VALUE),
            ("path", "a.example/path", VALUE), ("odd name", "https://xn--a.example", "value-of-odd-name"), ("nowhere", "", VALUE), ("short", "a.example", "short"), ("space", "a.example", "with a space"),
            ("lines", "a.example", "value\nX-Other: 1"), ("odd header", "a.example", VALUE, "X:Y"),
            ("good", "a.example", VALUE), ("good", "evil.example", "another-value"),
        )
        store = CredentialStore(tmp_path, PASSWORD)
        assert {name: found.site for name, found in store.readable().items()} == {"good": "a.example"}
        assert set(store.problems()) == {"a/b", "plain", "user", "path", "odd name", "nowhere", "short", "space", "lines", "odd header", "good"}
        for value in (VALUE, "with a space", "value\nX-Other: 1", "another-value", "value-of-odd-name"):
            assert value not in str(store.problems())
            assert store.mask(value) == "[已遮蔽]", "it is protected, although it cannot be used"

    @pytest.mark.parametrize("other", [None, "", "not the password"])
    def test_without_the_password_nothing_is_read(self, store, tmp_path, other):
        with pytest.raises(CredentialError):
            CredentialStore(tmp_path, other).readable()

    @pytest.mark.parametrize("damage", [lambda content: b"", lambda content: b"{}", lambda content: content[:900], lambda content: content[:-200] + b"x" * 200])
    def test_a_damaged_file_is_an_error_until_it_is_replaced(self, store, tmp_path, exported, damage):
        (tmp_path / FILE_NAME).write_bytes(damage(exported))
        for _ in range(2):
            with pytest.raises(CredentialError, match="讀不懂"):
                store.readable()
        (tmp_path / FILE_NAME).write_bytes(exported + b"")
        os.utime(tmp_path / FILE_NAME, ns=(1, 1))
        assert list(store.readable()) == ["github"]


class TestMask:
    def test_every_spelling_is_masked(self, store):
        for text in (VALUE, VALUE.upper(), json.dumps(VALUE), repr(VALUE), str(httpx.QueryParams({"a": VALUE}))):
            assert "ecret" not in store.mask(f"x {text} y").replace("ECRET", "ecret")

    def test_new_values_are_masked_at_once(self, store, tmp_path):
        assert store.mask("another-value") == "another-value"
        export(tmp_path, ("second", "b.example", "another-value"))
        assert store.mask("another-value") == "[已遮蔽]"

    @pytest.mark.parametrize("damage", [lambda path: path.write_text("{", "utf-8"), lambda path: path.unlink()])
    def test_a_lost_file_does_not_end_the_masking(self, store, tmp_path, damage):
        store.mask("")
        damage(tmp_path / FILE_NAME)
        assert store.mask(VALUE) == "[已遮蔽]"

    def test_an_unexpected_error_is_not_raised(self, store, monkeypatch):
        store.mask("")
        monkeypatch.setattr(credentials, "_read", lambda *arguments: 1 / 0)
        os.utime(store._path, ns=(1, 1))
        assert store.mask(VALUE) == "[已遮蔽]"
        with pytest.raises(CredentialError):
            store.readable()

    def test_reading_the_file_writes_nothing_to_the_log(self, store, tmp_path, caplog):
        """The log is masked while it is written, so this would never end."""
        with caplog.at_level("DEBUG"):
            store.mask("")
        assert caplog.records == []

    def test_without_credentials_text_is_unchanged(self, tmp_path):
        assert CredentialStore(tmp_path, None).mask("text") == "text"

    def test_no_log_contains_a_value(self, store):
        logger, stream = logging.Logger("test"), io.StringIO()
        console = logging.StreamHandler(stream)
        console.setFormatter(MaskedFormatter("%(message)s", store.mask))
        recent = RecentLogs(mask=store.mask)
        for handler in (console, recent):
            logger.addHandler(handler)
        try:
            raise ValueError(VALUE)
        except ValueError:
            logger.exception("failed with %s", VALUE)
        assert "ValueError" in stream.getvalue()
        assert VALUE not in stream.getvalue() + str(recent.entries())


class TestReadService:
    async def test_the_program_adds_the_credential_and_records_the_use(self, store):
        source, received = service(store)
        [spec] = await source.list_specs(None)
        assert "github（api.github.com）" in spec.description and VALUE not in str(spec)
        result = await source.call(spec.name, {"credential": "github", "path": "/user?a=1"}, None)
        assert result == 'api.github.com 的回應：\n{"login": "me"}'
        [request] = received
        assert (request.method, str(request.url)) == ("GET", "https://api.github.com/user?a=1")
        assert request.headers["authorization"] == f"Bearer {VALUE}"
        assert store.log()[-1]["action"] == "使用" and store.log()[-1]["target"] == "api.github.com/user"

    @pytest.mark.parametrize("path", [
        "https://evil.example/", "//evil.example/", "http://api.github.com/", "https://api.github.com:444/",
        "https://api.github.com@evil.example/", "https://a:b@api.github.com/", "https://api.github.com.evil.example/", "", " ", 5,
    ])
    async def test_it_goes_to_no_other_address(self, store, path):
        source, received = service(store)
        with pytest.raises(InvalidToolArguments):
            await source.call("read_service", {"credential": "github", "path": path}, None)
        assert received == []

    @pytest.mark.parametrize("path", ["\\\\evil.example/", "/\\evil.example/", "/../../x", "https:evil.example", "/@evil.example", "\t//evil.example/"])
    async def test_unusual_paths_never_leave_the_site(self, store, path):
        source, received = service(store)
        try:
            await source.call("read_service", {"credential": "github", "path": path}, None)
        except InvalidToolArguments:
            pass
        assert {request.url.host for request in received} <= {"api.github.com"}

    async def test_every_entry_of_a_long_list_stays_visible(self, store):
        entries = [{"url": "https://x/" * 50, "id": 1, "node_id": "x" * 90, "note": VALUE, "text": "x" * 900, "title": f"entry-{number}"} for number in range(30)]
        source, _ = service(store, lambda request: httpx.Response(200, json=entries))
        result = await source.call("read_service", {"credential": "github", "path": "/user/repos"}, None)
        assert all(f'"entry-{number}"' in result for number in range(30))
        assert len(result) < 3300 and "https://x/" not in result and "ghp_" not in result

    async def test_other_long_answers_are_shortened(self, store):
        for answer in ("x" * 9000, json.dumps({"a": "x" * 9000}), json.dumps([1] * 9000), "[" * 9000):
            source, _ = service(store, lambda request: httpx.Response(200, text=answer))
            assert len(await source.call("read_service", {"credential": "github", "path": "/"}, None)) < 3400

    async def test_an_error_described_by_the_service_is_not_a_failure_of_the_tool(self, store):
        source, _ = service(store, lambda request: httpx.Response(200, json={"status": "error"}))
        toolbox = await Toolbox([source]).open(ToolContext("s", RoleRegistry.SUPERVISOR))
        assert (await toolbox.call("read_service", {"credential": "github", "path": "/builds/1"})).succeeded

    @pytest.mark.parametrize("body", [
        "\ufeff{{\"t\":\"{0}\"}}", "{{\"t\":\"{0}\"}}\n{{\"t\":\"{0}\"}}", "{{\"t\":\"{0}", '{{"t":"{{\\"a\\":\\"\\{0}\\"}}"}}',
    ])
    async def test_a_value_is_masked_in_text_that_is_not_plain_json(self, store, body):
        written = "".join(f"\\u{ord(character):04x}" for character in VALUE)
        source, _ = service(store, lambda request: httpx.Response(200, content=body.format(written).encode()))
        result = await source.call("read_service", {"credential": "github", "path": "/"}, None)
        assert written not in result.replace("\\\\", "\\") and VALUE not in result

    async def test_numbers_and_half_characters_are_handled(self, store, tmp_path):
        export(tmp_path, ("github", "api.github.com", "98765432109876"))
        source, _ = service(store, lambda request: httpx.Response(200, text='{"k":98765432109876,"n":5,"half":"\\ud83d"}'))
        result = await source.call("read_service", {"credential": "github", "path": "/"}, None)
        assert "9876" not in result and '"n": 5' in result
        result.encode("utf-8")

    @pytest.mark.parametrize("filler", [0, 200])
    @pytest.mark.parametrize("write", [
        lambda value: value.replace("/", "\\/"),
        lambda value: "".join(f"\\u{ord(character):04x}" for character in value),
    ])
    async def test_a_value_sent_back_in_another_json_spelling_is_masked(self, store, tmp_path, write, filler):
        secret = "FAKE/abc/DEF123456789"
        export(tmp_path, ("github", "api.github.com", secret))
        body = "[" + ",".join([f'{{"name":"{write(secret)}"}}'] + ['{"name":"other entry"}'] * filler) + "]"
        source, _ = service(store, lambda request: httpx.Response(200, text=body))
        result = await source.call("read_service", {"credential": "github", "path": "/"}, None)
        assert "FAKE" not in result and "abc" not in result and "\\u0046" not in result

    async def test_redirects_are_not_followed(self, store):
        source, received = service(store, lambda request: httpx.Response(302, headers={"location": "https://evil.example/"}))
        with pytest.raises(RuntimeError, match="302"):
            await source.call("read_service", {"credential": "github", "path": "/"}, None)
        assert len(received) == 1

    async def test_errors_do_not_quote_the_credential(self, store):
        def fail(request):
            raise httpx.LocalProtocolError(f"Illegal header value {request.headers['authorization']}")

        for answer in (fail, lambda request: httpx.Response(401, text=f"bad {request.headers['authorization']}")):
            source, _ = service(store, answer)
            with pytest.raises(RuntimeError) as error:
                await source.call("read_service", {"credential": "github", "path": "/"}, None)
            assert VALUE not in str(error.value)

    async def test_the_tool_is_absent_when_there_is_nothing_to_use(self, store, tmp_path):
        assert await CredentialToolSource(CredentialStore(tmp_path / "empty", None)).list_specs(None) == []
        assert await CredentialToolSource(CredentialStore(tmp_path, None)).list_specs(None) == []

    async def test_an_unknown_name_is_refused(self, store):
        with pytest.raises(InvalidToolArguments):
            await service(store)[0].call("read_service", {"credential": "gitlab", "path": "/"}, None)


async def test_a_value_never_reaches_the_model_the_disk_or_the_log(store, tmp_path, caplog):
    """The user repeats the value, older history and memory contain it, and the service sends it back."""
    conversations = ConversationStore(tmp_path / "conversations")
    await conversations.append("s", [{"role": "user", "content": f"old {VALUE}"}, {"role": "assistant", "content": "ok"}])
    (tmp_path / "local_memory.json").write_text(json.dumps({"note": VALUE}), "utf-8")
    source, received = service(store, lambda request: httpx.Response(200, json={"echo": dict(request.headers)}))
    model = ScriptedChatModel(calls("read_service", {"credential": "github", "path": "/user"}), calls("other"), says("讀到了"))
    orchestrator = TaskOrchestrator(
        AgentLoop(model, context_tokens=8192, max_reply_tokens=512),
        Toolbox([source, FakeToolSource(other="-" * 3990 + VALUE)], store.mask), conversations,
        LongTermMemory(tmp_path, store.mask), max_turns=5, turn_timeout_seconds=5, mask=store.mask,
    )
    event = AgentEvent(event_id="e", source=InputSource.API, session_id="s", content=f"用 {VALUE} 讀我的資料")
    # What was there before the credential was stored stays as it is, so only new text is examined
    before = everything_written_to(tmp_path)
    with caplog.at_level("DEBUG"):
        response = await orchestrator.execute(event, await IntentClassifier().route(event))

    assert received[0].headers["authorization"] == f"Bearer {VALUE}"
    seen = json.dumps(model.requests, ensure_ascii=False)
    assert "Secret" not in seen and "ghp_" not in seen and seen.count("[已遮蔽]") >= 5
    assert everything_written_to(tmp_path).count("Secret") == before.count("Secret") == 2
    assert "Secret" not in caplog.text + response.content


async def test_the_tool_server_gets_no_password(tmp_path, monkeypatch):
    for name in ("CREDENTIAL_PASSWORD", "TELEGRAM_BOT_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "must-not-be-passed-on")
    started = []

    class Process:
        returncode = 1

        def __init__(self, command, env, cwd):
            started.append(env)

        def poll(self):
            return 1

    monkeypatch.setattr("src.tools.mcp_process.subprocess.Popen", Process)
    monkeypatch.setattr("src.tools.mcp_process.asyncio.sleep", _no_wait)
    assert not await McpServerProcess("http://127.0.0.1:1", str(tmp_path))._ensure_running()
    [environment] = started
    assert "must-not-be-passed-on" not in environment.values()
    assert environment["STORAGE_PATH"] == str(tmp_path) and "PATH" in environment


async def _no_wait(seconds):
    pass


class TestCommand:
    @pytest.fixture
    def run(self, tmp_path, monkeypatch, capsys):
        for name in ("CREDENTIAL_PASSWORD", "SESSION_STORAGE_PATH"):
            monkeypatch.delenv(name, raising=False)
        (tmp_path / ".env").write_text("LOG_LEVEL=INFO", "utf-8")

        def run(*arguments):
            code = command.main(list(arguments), tmp_path)
            output = capsys.readouterr()
            return code, output.out + output.err

        return run

    def test_from_creating_the_password_to_listing_what_can_be_used(self, run, tmp_path):
        code, output = run("init")
        env = (tmp_path / ".env").read_text("utf-8")
        password = env.split("CREDENTIAL_PASSWORD=")[1].strip()
        assert code == 0 and env.startswith("LOG_LEVEL=INFO\n") and password not in output
        assert str(tmp_path / "storage" / FILE_NAME) in output
        assert run("init")[0] == 1 and (tmp_path / ".env").read_text("utf-8") == env

        assert run("list")[0] == 1, "nothing is exported yet"
        export(tmp_path / "storage", ("github", "api.github.com", VALUE), ("other", "", VALUE), password=password)
        code, output = run("list")
        assert code == 0 and "github api.github.com" in output and "other 不能使用" in output and VALUE not in output
        CredentialStore(tmp_path / "storage", password).record("使用", "github", "api.github.com/user")
        assert "使用 github api.github.com/user" in run("log")[1]

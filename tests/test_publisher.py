"""Approved tools go to a private repository. The repository here is a small imitation of GitHub's API."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from src.core.interfaces import ToolContext
from src.core.roles import RoleRegistry
from src.evolution.publisher import ToolPublisher
from src.evolution.store import ToolStore
from src.tools.credential_source import CredentialToolSource
from src.utils import credentials as credentials_module
from src.utils.credentials import TOOLS_REPO_CREDENTIAL, Credential, CredentialStore
from tests.test_workshop import CHAT, Agent, Chat

TOKEN = "github_pat_only-for-the-tools"
TOOL = {
    "name": "double", "description": "把數字|加倍。\n", "parameters": {"type": "object"}, "returns": "整數", "requirements": ["回傳兩倍"],
    "source": "def run(n):\n    return n * 2", "request": "my own words", "decisions": [{"question": "q", "answer": "my answer"}],
    "plan": ["乘以二"], "job": "20261225-1", "known": [{"arguments": {"n": 3}, "expected": 6, "note": "hidden"}],
    "exam": [{"why": "the user said: my own words", "arguments": {"n": 100}, "expected": 200}],
}


class GitHub:
    def __init__(self):
        self.private = True
        self.status = None
        self.requests = []
        self.commits = [{"message": "Initial commit", "files": {"README.md": "old"}}]

    def __call__(self, request):
        self.requests.append(request)
        if self.status:
            return httpx.Response(self.status, json={"message": request.headers["authorization"]})
        path = request.url.path.removeprefix("/repos/me/tools")
        body = json.loads(request.content) if request.content else {}
        if path == "":
            return httpx.Response(200, json={"private": self.private, "default_branch": "main"})
        if path == "/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": str(len(self.commits) - 1)}})
        if path.startswith("/git/commits/"):
            return httpx.Response(200, json={"tree": {"sha": self._tree(self.commits[int(path.rsplit("/", 1)[1])]["files"])}})
        if path == "/git/trees":
            assert body["base_tree"] == self._tree(self.commits[-1]["files"])
            self.next = self.commits[-1]["files"] | {entry["path"]: entry["content"] for entry in body["tree"]}
            return httpx.Response(201, json={"sha": self._tree(self.next)})
        if path == "/git/commits":
            assert body["parents"] == [str(len(self.commits) - 1)]
            self.created = {"message": body["message"], "files": self.next, "author": body["author"], "committer": body["committer"]}
            return httpx.Response(201, json={"sha": str(len(self.commits))})
        assert (request.method, path, body["force"]) == ("PATCH", "/git/refs/heads/main", False)
        self.commits.append(self.created)
        return httpx.Response(200, json={})

    @staticmethod
    def _tree(files):
        return str(hash(json.dumps(files, sort_keys=True)))

    @property
    def messages(self):
        return [commit["message"] for commit in self.commits[1:]]


@pytest.fixture
def stored():
    """What KeePassXC exports."""
    return {"github": Credential("api.github.com", "Authorization", "ghp_for-reading-only"),
            TOOLS_REPO_CREDENTIAL: Credential("api.github.com", "Authorization", TOKEN)}


@pytest.fixture
def credentials(tmp_path, monkeypatch, stored):
    def read(path, password):
        return stored, {}, credentials_module._pattern_for({found.value for found in stored.values()})

    monkeypatch.setattr(credentials_module, "_read", read)
    (tmp_path / credentials_module.FILE_NAME).write_bytes(b"")
    return CredentialStore(tmp_path, "password")


@pytest.fixture
def setup(tmp_path, credentials):
    github, told = GitHub(), []
    store = ToolStore(tmp_path / "tools")

    async def notify(message):
        told.append(message)

    def publisher(answer=github):
        return ToolPublisher(store, tmp_path / "tools" / "published.json", "me/tools", credentials, httpx.MockTransport(answer))

    async def publish():
        """Each time by a new object, as after a restart."""
        current = publisher()
        current.start(notify)
        await current.wait()

    return SimpleNamespace(github=github, told=told, store=store, publish=publish, publisher=publisher, credentials=credentials, notify=notify)


async def test_an_approved_version_is_committed_without_the_words_of_the_user(setup):
    setup.store.add_version(TOOL)
    await setup.publish()
    assert setup.github.requests == [], "nothing is approved yet"
    setup.store.enable("double", 1)
    await setup.publish()
    [commit] = setup.github.commits[1:]
    files = commit["files"]
    assert set(files) == {"README.md", "tools/double/tool.py", "tools/double/tool.json", "tools/double/examples.json"}
    assert files["tools/double/tool.py"] == TOOL["source"] + "\n"
    assert json.loads(files["tools/double/tool.json"])["in_use"] is True
    assert json.loads(files["tools/double/examples.json"])["confirmed"] == [{"arguments": {"n": 3}, "expected": 6}]
    assert "| 把數字\\|加倍。 | 第 1 版 |" in files["README.md"]
    assert not any(words in str(files) for words in ("my own words", "my answer", "20261225-1", "hidden"))
    assert commit["author"] == commit["committer"] and commit["author"]["email"].endswith(".invalid")
    assert {request.headers["authorization"] for request in setup.github.requests} == {f"Bearer {TOKEN}"}
    assert setup.credentials.log()[-1]["name"] == TOOLS_REPO_CREDENTIAL and setup.told == []


async def test_every_change_is_one_commit_and_nothing_is_sent_twice(setup):
    for _ in range(3):
        setup.store.add_version(TOOL)
    setup.store.enable("double", 1)
    setup.store.enable("double", 3)
    setup.store.enable("double", 1)
    await setup.publish()
    assert setup.github.messages == ["double 第 1 版", "double 第 3 版", "double 改用第 1 版"], "the second was never approved"
    count = len(setup.github.requests)
    await setup.publish()
    assert len(setup.github.requests) == count
    setup.store.disable("double")
    await setup.publish()
    setup.store.enable("double", 1)
    await setup.publish()
    assert setup.github.messages[3:] == ["停用 double", "double 改用第 1 版"]
    assert "（不在使用中）" in setup.github.commits[4]["files"]["README.md"]


@pytest.mark.parametrize("status, reason", [(401, "過期"), (403, "權限"), (404, "找不到"), (301, "301"), (500, "500")])
async def test_a_failure_is_told_and_made_up_for_later(setup, status, reason, caplog):
    setup.store.add_version(TOOL)
    setup.store.enable("double", 1)
    setup.github.status = status
    await setup.publish()
    [message] = setup.told
    assert reason in message and TOKEN not in message + caplog.text
    assert setup.store.enabled_tools()[0]["name"] == "double"
    setup.github.status = None
    await setup.publish()
    assert setup.github.messages == ["double 第 1 版"]


async def test_a_commit_that_was_not_noted_is_not_repeated(setup, tmp_path):
    setup.store.add_version(TOOL)
    setup.store.enable("double", 1)
    await setup.publish()
    (tmp_path / "tools" / "published.json").unlink()
    await setup.publish()
    assert setup.github.messages == ["double 第 1 版"]


async def test_nothing_is_sent_to_a_public_repository(setup):
    setup.store.add_version(TOOL)
    setup.store.enable("double", 1)
    setup.github.private = False
    await setup.publish()
    assert len(setup.github.requests) == 1 and "公開" in setup.told[0]


async def test_a_tool_that_contains_a_credential_stays_here_and_the_others_do_not_wait(setup):
    setup.store.add_version({**TOOL, "name": "leaky", "source": 'KEY = "ghp_for-reading-only"'})
    setup.store.add_version(TOOL)
    setup.store.enable("leaky", 1)
    setup.store.enable("double", 1)
    await setup.publish()
    assert setup.github.messages == ["double 第 1 版"] and "leaky" not in str(setup.github.commits)
    assert "leaky 第 1 版含有已存的憑證" in setup.told[0]
    await setup.publish()
    assert len(setup.told) == 1, "once is enough"


async def test_a_withheld_version_does_not_hold_up_the_next_ones(setup):
    clean, leaky = TOOL, {**TOOL, "source": 'KEY = "ghp_for-reading-only"'}
    for version, tool in enumerate((clean, leaky, clean), start=1):
        setup.store.add_version(tool)
        setup.store.enable("double", version)
        await setup.publish()
    setup.store.enable("double", 2)
    await setup.publish()
    assert setup.github.messages == ["double 第 1 版", "double 改用沒有上傳的第 2 版", "double 第 3 版", "double 改用沒有上傳的第 2 版"]
    assert "ghp_" not in str(setup.github.commits)


async def test_a_failure_afterwards_does_not_hide_what_is_withheld(setup):
    setup.store.add_version({**TOOL, "source": 'KEY = "ghp_for-reading-only"'})
    setup.store.add_version(TOOL)
    setup.store.enable("double", 1)
    setup.store.enable("double", 2)

    def fail(request):
        return httpx.Response(500) if request.method == "POST" else setup.github(request)

    current = setup.publisher(fail)
    current.start(setup.notify)
    await current.wait()
    withheld, failed = setup.told
    assert "第 1 版含有已存的憑證" in withheld and "再試" not in withheld and "500" in failed
    await setup.publish()
    assert setup.github.messages == ["double 第 2 版"] and len(setup.told) == 2


async def test_a_version_that_became_a_secret_later_is_not_tried_forever(setup, stored):
    setup.store.add_version({**TOOL, "source": 'KEY = "stored-later-on"'})
    setup.store.enable("double", 1)
    await setup.publish()
    stored["other"] = Credential("a.example", "Authorization", "stored-later-on")
    setup.credentials._opened = credentials_module._Opened()
    setup.store.disable("double")
    for _ in range(2):
        await asyncio.wait_for(setup.publish(), 5)
    assert setup.github.messages == ["double 第 1 版"] and len(setup.told) == 1


async def test_a_damaged_file_costs_only_its_own_tool(setup, tmp_path):
    for name in ("first", "second"):
        setup.store.add_version({**TOOL, "name": name})
    setup.store.enable("first", 1)
    await setup.publish()
    (tmp_path / "tools" / "tools" / "first" / "1.json").write_text("{", "utf-8")
    setup.store.disable("first")
    setup.store.enable("second", 1)
    await setup.publish()
    assert setup.github.messages == ["first 第 1 版", "second 第 1 版"]
    assert len(setup.told) == 1 and "first 第 1 版的檔案讀不出來" in setup.told[0]


@pytest.mark.parametrize("change", [lambda stored: stored.pop(TOOLS_REPO_CREDENTIAL),
                                    lambda stored: stored.update({TOOLS_REPO_CREDENTIAL: Credential("evil.example", "Authorization", TOKEN)})])
async def test_without_the_right_token_nothing_is_requested(setup, stored, change):
    change(stored)
    setup.store.add_version(TOOL)
    setup.store.enable("double", 1)
    await setup.publish()
    assert setup.github.requests == [] and TOOLS_REPO_CREDENTIAL in setup.told[0]


@pytest.mark.parametrize("title", [TOOLS_REPO_CREDENTIAL, "My-Assistant-Tools", "my_assistant tools"])
async def test_no_model_can_use_the_token(credentials, stored, title):
    stored[title] = stored.pop(TOOLS_REPO_CREDENTIAL)
    source = CredentialToolSource(credentials, httpx.MockTransport(lambda request: pytest.fail("used")))
    [spec] = await source.list_specs(None)
    assert spec.parameters["properties"]["credential"]["enum"] == ["github"] and "tools" not in spec.description.lower()
    with pytest.raises(Exception, match="不是已存好的名稱"):
        await source.call("read_service", {"credential": title, "path": "/user"}, None)
    assert credentials.for_program(TOOLS_REPO_CREDENTIAL).value == TOKEN
    assert TOKEN not in credentials.mask(f"x {TOKEN}")


async def test_the_workshop_reports_every_change(tmp_path):
    chat = Chat(tmp_path, Agent())
    changes = []
    chat.workshop._on_change = lambda notify: changes.append(notify)
    await chat.request()
    await chat.press("核准")
    assert changes == []
    await chat.press("啟用")
    assert changes == [chat.notify]
    for choice in ("停用", "第 1 版"):
        await chat.workshop.ask_version("double", ToolContext(CHAT, RoleRegistry.SUPERVISOR, chat.notify))
        await chat.press(choice)
    assert changes == [chat.notify] * 3


async def test_a_stop_between_two_steps_is_made_up_for(setup, tmp_path):
    """The commit has arrived, but the program ends before it is noted."""
    arrived = asyncio.Event()

    async def hang_at_the_end(request):
        response = setup.github(request)
        if request.method == "PATCH":
            arrived.set()
            await asyncio.Event().wait()
        return response

    setup.store.add_version(TOOL)
    setup.store.enable("double", 1)
    current = setup.publisher(hang_at_the_end)
    current.start()
    await arrived.wait()
    await current.stop()
    assert not (tmp_path / "tools" / "published.json").exists()
    await setup.publish()
    assert setup.github.messages == ["double 第 1 版"]
    assert (tmp_path / "tools" / "published.json").exists() and setup.told == []

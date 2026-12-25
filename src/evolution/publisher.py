"""Keeps the approved versions of self-made tools in a private GitHub repository, one commit per change.

Only this program writes there, never a model. Nothing is read back: the tools in ``storage/`` stay the ones in use,
so whoever changes the repository cannot change the assistant.
"""
import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, NamedTuple, Optional

import httpx

from src.core.interfaces import StatusCallback
from src.evolution.store import ToolStore
from src.utils.credentials import TOOLS_REPO_CREDENTIAL, Credential, CredentialError, CredentialStore
from src.utils.json_store import read_json, update_json

logger = logging.getLogger(__name__)

_SITE = "api.github.com"
_TIMEOUT_SECONDS = 30
_REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[\w.-]+", re.ASCII)
# Otherwise GitHub fills in the name and address of the owner of the token. This address can belong to nobody
_AUTHOR = {"name": "my-assistant", "email": "my-assistant@localhost.invalid"}
_REASONS = {
    401: "GitHub 不接受這個 Token，可能已經過期",
    403: "Token 沒有寫入這個 repo 的權限",
    404: "找不到 repo，或 Token 沒有它的權限",
}


class PublishError(Exception):
    """The message is shown to the user. It never quotes a value."""


class _Withheld(PublishError):
    """This version contains a credential. The others are sent anyway."""


class _Snapshot(NamedTuple):
    """A tool as the repository should show it."""
    version: int
    in_use: bool
    message: str


class ToolPublisher:
    def __init__(
        self, store: ToolStore, state_path: Path, repository: str, credentials: CredentialStore,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self._store = store
        # Per tool: the versions that were sent or withheld, and what the repository shows
        self._state_path = state_path
        self._repository = repository
        self._credentials = credentials
        self._transport = transport
        self._one_at_a_time = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()

    def start(self, notify: Optional[StatusCallback] = None) -> None:
        """Send what is missing, in the background. The tools can be used whether or not it works."""
        task = asyncio.create_task(self._publish_and_report(notify))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait(self) -> None:
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await self.wait()

    async def _publish_and_report(self, notify: Optional[StatusCallback]) -> None:
        try:
            async with self._one_at_a_time:
                await self._publish(notify)
            return
        except PublishError as error:
            reason = str(error)
        except Exception as error:
            # Its message may quote a header or the content
            reason = type(error).__name__
        logger.error("[Publisher] Not everything was saved to the repository: %s", reason)
        await _tell(notify, f"工具可以照常使用，但沒有存進 GitHub：{reason}。下次啟動或更換版本時會再試一次。")

    async def _publish(self, notify: Optional[StatusCallback]) -> None:
        overview = await asyncio.to_thread(self._store.overview)
        state = await asyncio.to_thread(read_json, self._state_path, {})
        if not any(_next(name, entry, state.get(name, {})) for name, entry in overview.items()):
            return
        if not _REPOSITORY.fullmatch(self._repository):
            raise PublishError("TOOLS_REPO 的格式應該是「帳號/名稱」")
        credential = await asyncio.to_thread(self._credential)
        # Before the first request, so that no use can go unrecorded
        await asyncio.to_thread(self._credentials.record, "使用", TOOLS_REPO_CREDENTIAL, f"{_SITE}/repos/{self._repository}")
        problems: list[str] = []
        async with httpx.AsyncClient(
            base_url=f"https://{_SITE}/repos/{self._repository}", trust_env=False, follow_redirects=False,
            timeout=_TIMEOUT_SECONDS, transport=self._transport,
            headers={credential.header: credential.header_value, "User-Agent": "my-assistant/0.2 (personal assistant)"},
        ) as client:
            branch = await self._branch(client)
            for name, entry in overview.items():
                while snapshot := _next(name, entry, state.get(name, {})):
                    try:
                        files, description = await asyncio.to_thread(self._files, name, snapshot, state)
                    except _Withheld as error:
                        logger.warning("[Publisher] Version %s of %s is withheld", snapshot.version, name)
                        state = await asyncio.to_thread(self._withhold, name, snapshot.version)
                        # At once, because it is not tried again
                        await _tell(notify, f"工具可以照常使用，但{error}。")
                        continue
                    except (OSError, ValueError):
                        # Costs this tool and no other
                        problems.append(f"{name} 第 {snapshot.version} 版的檔案讀不出來")
                        break
                    await self._commit(client, branch, files, snapshot.message)
                    state = await asyncio.to_thread(self._remember, name, snapshot, description)
        if problems:
            raise PublishError("；".join(problems))

    def _credential(self) -> Credential:
        try:
            credential = self._credentials.for_program(TOOLS_REPO_CREDENTIAL)
        except CredentialError as error:
            raise PublishError(str(error)) from error
        if credential is None:
            raise PublishError(f"KeePassXC 的 my-assistant 群組裡沒有可以使用的 {TOOLS_REPO_CREDENTIAL}")
        if credential.site != _SITE:
            raise PublishError(f"{TOOLS_REPO_CREDENTIAL} 的網址應該是 https://{_SITE}")
        return credential

    def _remember(self, name: str, snapshot: _Snapshot, description: str) -> dict:
        with update_json(self._state_path, {}) as state:
            entry = state.setdefault(name, {})
            entry["sent"] = sorted({*entry.get("sent", []), snapshot.version})
            entry["shown"] = {"version": snapshot.version, "in_use": snapshot.in_use, "description": description}
        return state

    def _withhold(self, name: str, version: int) -> dict:
        with update_json(self._state_path, {}) as state:
            entry = state.setdefault(name, {})
            entry["withheld"] = sorted({*entry.get("withheld", []), version})
        return state

    def _files(self, name: str, snapshot: _Snapshot, state: dict) -> tuple[dict[str, str], str]:
        """And the description. Neither the words of the user nor the record of the work are among them."""
        tool = self._store.read_version(name, snapshot.version)
        fields = {field: tool[field] for field in ("name", "description", "parameters", "returns", "requirements", "version")}
        examples = {"confirmed": _cases(tool.get("known")), "exam": _cases(tool.get("exam"))}
        shown = {other: entry["shown"] for other, entry in state.items() if "shown" in entry}
        shown[name] = {"version": snapshot.version, "in_use": snapshot.in_use, "description": tool["description"]}
        files = {
            f"tools/{name}/tool.py": tool["source"].rstrip("\n") + "\n",
            f"tools/{name}/tool.json": _to_text({**fields, "in_use": snapshot.in_use}),
            f"tools/{name}/examples.json": _to_text(examples),
        }
        if any(self._credentials.mask(text) != text for text in files.values()):
            raise _Withheld(f"{name} 第 {snapshot.version} 版含有已存的憑證，所以不會上傳")
        return {**files, "README.md": _overview(shown)}, tool["description"]

    async def _branch(self, client: httpx.AsyncClient) -> str:
        repository = await _send(client, "GET", "")
        if repository.get("private") is not True:
            raise PublishError("這個 repo 是公開的，工具的例子可能含有你的資料，所以沒有上傳")
        return repository["default_branch"]

    async def _commit(self, client: httpx.AsyncClient, branch: str, files: dict[str, str], message: str) -> None:
        parent = (await _send(client, "GET", f"/git/ref/heads/{branch}"))["object"]["sha"]
        base = (await _send(client, "GET", f"/git/commits/{parent}"))["tree"]["sha"]
        entries = [{"path": path, "mode": "100644", "type": "blob", "content": text} for path, text in files.items()]
        tree = (await _send(client, "POST", "/git/trees", {"base_tree": base, "tree": entries}))["sha"]
        if tree == base:
            return  # Sent before, but the program ended before it was noted
        commit = {"message": message, "tree": tree, "parents": [parent], "author": _AUTHOR, "committer": _AUTHOR}
        created = (await _send(client, "POST", "/git/commits", commit))["sha"]
        await _send(client, "PATCH", f"/git/refs/heads/{branch}", {"sha": created, "force": False})


async def _tell(notify: Optional[StatusCallback], message: str) -> None:
    if notify is None:
        return
    try:
        await notify(message)
    except Exception as error:
        logger.warning("[Publisher] The user could not be told: %s", type(error).__name__)


def _next(name: str, entry: dict, noted: dict) -> Optional[_Snapshot]:
    """Every approved version once, in the order of approval, and then the present state."""
    withheld = noted.get("withheld", [])
    done = {*noted.get("sent", []), *withheld}
    for number, _ in sorted(entry["approved"].items(), key=lambda item: (item[1], int(item[0]))):
        if int(number) not in done:
            return _Snapshot(int(number), True, f"{name} 第 {number} 版")
    if "shown" not in noted:
        return None
    shown, enabled = noted["shown"], entry["enabled"]
    if enabled is None or enabled in withheld:
        reason = f"停用 {name}" if enabled is None else f"{name} 改用沒有上傳的第 {enabled} 版"
        # What was sent earlier can be withheld now, if its content was stored as a credential since
        return _Snapshot(shown["version"], False, reason) if shown["in_use"] and shown["version"] not in withheld else None
    if (enabled, True) != (shown["version"], shown["in_use"]):
        return _Snapshot(enabled, True, f"{name} 改用第 {enabled} 版")
    return None


def _overview(shown: dict[str, dict]) -> str:
    rows = []
    for name, tool in sorted(shown.items()):
        description = " ".join(tool["description"].split()).replace("|", "\\|")
        rows.append(f"| [{name}](tools/{name}) | {description} | 第 {tool['version']} 版{'' if tool['in_use'] else '（不在使用中）'} |")
    return "\n".join((
        "# my-assistant-tools", "", "my-assistant 的自製工具，由程式在使用者核准後自動提交。在這裡修改不會影響助理。", "",
        "| 工具 | 說明 | 版本 |", "|---|---|---|", *rows, "",
    ))


def _cases(cases: Optional[list[dict]]) -> list[dict]:
    """Without the remarks of the examiner: it knows the words of the user, who has not seen what it wrote."""
    return [{field: case[field] for field in ("arguments", "expected") if field in case} for case in cases or []]


def _to_text(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


async def _send(client: httpx.AsyncClient, method: str, path: str, body: Optional[dict] = None) -> dict:
    try:
        # An empty path would add a slash, which GitHub does not know
        response = await client.request(method, f"{str(client.base_url).rstrip('/')}{path}", json=body)
    except httpx.HTTPError as error:
        raise PublishError(f"連不上 GitHub（{type(error).__name__}）") from None
    if response.status_code >= 300:
        raise PublishError(_REASONS.get(response.status_code, f"GitHub 回應 {response.status_code}"))
    return response.json()

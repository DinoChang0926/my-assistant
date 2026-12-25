"""Stores credentials for the assistant, encrypted and without any model seeing them.

    python scripts/credential.py init                         create the key, once
    python scripts/credential.py set github api.github.com    add or replace; asks for the value
    python scripts/credential.py list
    python scripts/credential.py remove github
    python scripts/credential.py log                          when they were changed and used
"""
import argparse
import getpass
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.config import Settings  # noqa: E402
from src.utils.credentials import DEFAULT_HEADER, CredentialError, CredentialStore, new_private_key  # noqa: E402

_KEY_NAME = "CREDENTIAL_PRIVATE_KEY"


def main(arguments: list[str], root: Path = ROOT) -> int:
    options = _parser().parse_args(arguments)
    env_path = root / ".env"
    settings = Settings(_env_file=env_path)
    store = CredentialStore(root / settings.SESSION_STORAGE_PATH, settings.CREDENTIAL_PRIVATE_KEY)
    try:
        if options.command == "init":
            _create_key(env_path, settings.CREDENTIAL_PRIVATE_KEY)
        elif options.command == "set":
            credential = store.put(options.name, options.site, _ask_value(options.stdin), options.header)
            print(f"已加密存好 {options.name}，只會送到 {credential.site}。")
        elif options.command == "remove":
            store.remove(options.name)
            print(f"已刪除 {options.name}。要讓它完全失效，請到該服務的網站撤銷。")
        elif options.command == "list":
            _show(store)
        else:
            for entry in store.log():
                print(entry["time"], entry["action"], entry["name"], entry["target"])
    except CredentialError as error:
        print(f"沒有完成：{error}", file=sys.stderr)
        if not settings.CREDENTIAL_PRIVATE_KEY:
            print("請先執行 python scripts/credential.py init", file=sys.stderr)
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="管理助理使用的憑證")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="產生金鑰，只需要做一次")
    put = commands.add_parser("set", help="新增或更換憑證")
    put.add_argument("name", help="名稱，助理看得到，例如 github")
    put.add_argument("site", help="只會送到這個網站，例如 api.github.com")
    put.add_argument("--header", default=DEFAULT_HEADER, help="放在哪個標頭，預設是 Authorization: Bearer")
    put.add_argument("--stdin", action="store_true", help="從標準輸入讀取憑證，給程式使用")
    commands.add_parser("remove", help="刪除憑證").add_argument("name")
    commands.add_parser("list", help="列出名稱與網站")
    commands.add_parser("log", help="列出更換與使用紀錄")
    return parser


def _create_key(env_path: Path, existing: str | None) -> None:
    if existing:
        raise CredentialError(f"{_KEY_NAME} 已經存在。換掉它之後，現有的憑證都要重新輸入；確定要換的話，請先從 .env 刪除那一行")
    with open(env_path, "a", encoding="utf-8") as env_file:
        env_file.write(f"\n# Decrypts storage/credentials.json. Without it the credentials have to be entered again.\n{_KEY_NAME}={new_private_key()}\n")
    print("金鑰已寫入 .env。使用 Docker 時請執行 docker compose up -d --build，助理才會拿到它。")


def _ask_value(from_stdin: bool) -> str:
    # Not an argument, because those stay in the history of the terminal
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    if not sys.stdin.isatty():
        # [推論] For example Git Bash on Windows
        raise CredentialError("這個終端機不能隱藏輸入的內容，請改用 PowerShell")
    return getpass.getpass("憑證（輸入時不會顯示）：")


def _show(store: CredentialStore) -> None:
    readable = store.readable()
    for name in store.names():
        print(name, readable[name].site if name in readable else "（金鑰不同，無法解密，請重新輸入）")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

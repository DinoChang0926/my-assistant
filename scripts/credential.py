"""Connects the assistant to KeePassXC and shows what it can use. It never shows a value.

    python scripts/credential.py init    create the password of the shared file, once
    python scripts/credential.py list    what the assistant can use, and why something is left out
    python scripts/credential.py log     when credentials were used
"""
import argparse
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.config import Settings  # noqa: E402
from src.utils.credentials import FILE_NAME, TOOLS_REPO_CREDENTIAL, CredentialError, CredentialStore  # noqa: E402

_PASSWORD_NAME = "CREDENTIAL_PASSWORD"


def main(arguments: list[str], root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description="連接助理與 KeePassXC")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="產生分享檔的密碼，只需要做一次")
    commands.add_parser("list", help="列出助理可以使用的憑證")
    commands.add_parser("log", help="列出使用紀錄")
    command = parser.parse_args(arguments).command

    env_path = root / ".env"
    settings = Settings(_env_file=env_path)
    storage = (root / settings.SESSION_STORAGE_PATH).resolve()
    store = CredentialStore(storage, settings.CREDENTIAL_PASSWORD)
    try:
        if command == "init":
            _create_password(env_path, settings.CREDENTIAL_PASSWORD, storage / FILE_NAME)
        elif command == "list":
            _show(store, storage / FILE_NAME)
        else:
            for entry in store.log():
                print(entry["time"], entry["action"], entry["name"], entry["target"])
    except CredentialError as error:
        print(f"沒有完成：{error}", file=sys.stderr)
        return 1
    return 0


def _create_password(env_path: Path, existing: str | None, shared_file: Path) -> None:
    if existing:
        raise CredentialError(f"{_PASSWORD_NAME} 已經存在。要更換的話，請先從 .env 刪除那一行，之後也要更新 KeePassXC 的分享設定")
    # KeePassXC writes the file into it, maybe before the assistant has run for the first time
    shared_file.parent.mkdir(parents=True, exist_ok=True)
    with open(env_path, "a", encoding="utf-8") as env_file:
        env_file.write(f"\n# Opens storage/{FILE_NAME}. The same password is in the sharing settings of KeePassXC.\n{_PASSWORD_NAME}={secrets.token_urlsafe(32)}\n")
    print(f"密碼已寫入 {env_path}。\n請在 KeePassXC 的 my-assistant 群組設定分享：\n"
          f"  類型：匯出\n  路徑：{shared_file}\n  密碼：.env 中 {_PASSWORD_NAME}= 後面的文字")


def _show(store: CredentialStore, shared_file: Path) -> None:
    if not shared_file.exists():
        raise CredentialError(f"找不到 {shared_file}，請確認 KeePassXC 的分享設定，再存檔一次")
    for name, credential in store.readable().items():
        print(name, credential.site)
    reserved = store.for_program(TOOLS_REPO_CREDENTIAL)
    if reserved:
        print(TOOLS_REPO_CREDENTIAL, reserved.site, "（只用來存放自製工具，模型不能使用）")
    for name, reason in store.problems().items():
        print(f"{name or '（沒有名稱）'} 不能使用：{reason}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

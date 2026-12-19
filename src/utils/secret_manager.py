import json
import logging
import os
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from dotenv import dotenv_values

from src.utils.json_store import locked, replace_file

logger = logging.getLogger(__name__)

class BaseSecretStore(ABC):
    @abstractmethod
    def get_secret(self, service: str, username: str) -> Optional[str]:
        pass

    @abstractmethod
    def set_secret(self, service: str, username: str, password: str) -> bool:
        pass

    @abstractmethod
    def delete_secret(self, service: str, username: str) -> bool:
        pass

class EnvSecretStore(BaseSecretStore):
    """
    優先順序 1: 從環境變數讀取 (唯讀)
    這適用於 Docker 中從外部注入的安全變數。
    格式為 CREDENTIAL_{SERVICE}_{USERNAME}（全部大寫，@ 與 . 可換成底線）。
    固定前綴讓其他環境變數（例如機器人 Token）不會被當成憑證讀取。
    """
    def get_secret(self, service: str, username: str) -> Optional[str]:
        env_key = f"CREDENTIAL_{service}_{username}".upper()
        # 由於 @ 等符號在 ENV 中可能不合法，也允許底線轉換的版本
        safe_env_key = env_key.replace("@", "_").replace(".", "_")
        return os.getenv(env_key) or os.getenv(safe_env_key)

    def set_secret(self, service: str, username: str, password: str) -> bool:
        # 環境變數通常不建議在這裡動態寫入 (不會持久化)，所以總是回傳 False 讓後果處理
        return False

    def delete_secret(self, service: str, username: str) -> bool:
        return False

class KeyringSecretStore(BaseSecretStore):
    """
    優先順序 2: O.S 原生 Credential Manager
    """
    def __init__(self):
        try:
            import keyring
            self.keyring = keyring
            self._available = True
        except ImportError:
            self.keyring = None
            self._available = False
            logger.warning("Keyring module not installed. OS native secret storage disabled.")

    def get_secret(self, service: str, username: str) -> Optional[str]:
        if not self._available:
            return None
        try:
            return self.keyring.get_password(service, username)
        except Exception as e:
            logger.debug(f"Failed to get secret from keyring: {e}")
            return None

    def set_secret(self, service: str, username: str, password: str) -> bool:
        if not self._available:
            return False
        try:
            self.keyring.set_password(service, username, password)
            return True
        except Exception as e:
            logger.debug(f"Failed to set secret to keyring: {e}")
            return False

    def delete_secret(self, service: str, username: str) -> bool:
        if not self._available:
            return False
        try:
            self.keyring.delete_password(service, username)
            return True
        except Exception as e:
            # 可能本來就不存在
            return False

class SecretStoreError(Exception):
    """The credential file exists but cannot be used. It is left untouched."""


class EncryptedFileSecretStore(BaseSecretStore):
    """
    優先順序 3: Docker 或無 Keyring 系統的 Fallback
    存在 `storage/.secrets.enc`，並使用 `SECRET_MASTER_KEY` 進行 Fernet 對稱加密
    """
    def __init__(self, env_path: Path = Path(".env")):
        self._env_path = env_path

    @property
    def _file(self) -> Path:
        return Path(os.environ.get("STORAGE_PATH", "storage")) / ".secrets.enc"

    def get_secret(self, service: str, username: str) -> Optional[str]:
        return self._load_data().get(service, {}).get(username)

    def set_secret(self, service: str, username: str, password: str) -> bool:
        with locked(self._file):
            data = self._load_data()
            data.setdefault(service, {})[username] = password
            self._save_data(data)
        return True

    def delete_secret(self, service: str, username: str) -> bool:
        with locked(self._file):
            data = self._load_data()
            if username not in data.get(service, {}):
                return False
            del data[service][username]
            if not data[service]:
                del data[service]
            self._save_data(data)
        return True

    def _load_data(self) -> dict:
        encrypted = self._file.read_bytes() if self._file.exists() else b""
        if not encrypted:
            return {}
        key = self._find_master_key()
        if not key:
            raise SecretStoreError("憑證檔已存在，但沒有設定 SECRET_MASTER_KEY")
        try:
            return json.loads(Fernet(key).decrypt(encrypted))
        except (InvalidToken, ValueError) as error:
            raise SecretStoreError("憑證檔無法解密，SECRET_MASTER_KEY 可能和建立時不同") from error

    def _save_data(self, data: dict) -> None:
        key = self._find_master_key() or self._create_master_key()
        replace_file(self._file, Fernet(key).encrypt(json.dumps(data).encode()))

    def _find_master_key(self) -> Optional[str]:
        # Only Settings reads .env by itself; this process may not have the key in its environment
        return os.getenv("SECRET_MASTER_KEY") or dotenv_values(self._env_path).get("SECRET_MASTER_KEY")

    def _create_master_key(self) -> str:
        key = Fernet.generate_key().decode()
        with open(self._env_path, "a", encoding="utf-8") as env_file:
            env_file.write(f"\n# Auto-generated. Keep this safe to retain your stored secrets.\nSECRET_MASTER_KEY={key}\n")
        logger.warning("Generated SECRET_MASTER_KEY in %s. In Docker, copy it to your own .env before rebuilding.", self._env_path)
        return key


class SecretManagerFacade:
    def __init__(self):
        self.stores = [
            EnvSecretStore(),
            KeyringSecretStore(),
            EncryptedFileSecretStore()
        ]

    def get(self, service: str, username: str) -> Optional[str]:
        for store in self.stores:
            val = store.get_secret(service, username)
            if val is not None:
                return val
        return None

    def set(self, service: str, username: str, password: str) -> bool:
        # 從優先級高的開始嘗試 Set (Env跳過，因為那不是持久化儲存)，通常是 Keyring
        # 如果 Keyring 失敗，則 fallback 到 File
        for store in self.stores[1:]:
            if store.set_secret(service, username, password):
                logger.info(f"Successfully stored secret for {service}/{username} using {store.__class__.__name__}")
                return True
        return False

    def delete(self, service: str, username: str) -> bool:
        # 刪除時嘗試所有的 Store 免得有殘留
        success = False
        for store in self.stores[1:]:
            if store.delete_secret(service, username):
                success = True
        return success

# Global instance
SecretManager = SecretManagerFacade()

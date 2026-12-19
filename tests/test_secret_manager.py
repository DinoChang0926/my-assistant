import pytest
from cryptography.fernet import Fernet

from src.utils.secret_manager import EncryptedFileSecretStore, EnvSecretStore, SecretManagerFacade, SecretStoreError


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A file store in an empty folder, with no master key anywhere."""
    monkeypatch.setenv("STORAGE_PATH", str(tmp_path))
    monkeypatch.delenv("SECRET_MASTER_KEY", raising=False)
    return EncryptedFileSecretStore(env_path=tmp_path / ".env")


def test_env_secret_store(monkeypatch):
    """測試環境變數是否擁有最高讀取優先權"""
    # 模擬環境變數
    monkeypatch.setenv("CREDENTIAL_TESTSERVICE_ALICE_EXAMPLE_COM", "my_env_password")
    
    store = EnvSecretStore()
    # 測試正常格式
    assert store.get_secret("TESTSERVICE", "alice@example.com") == "my_env_password"
    # 確保 set_secret 對 Env 無效
    assert store.set_secret("TESTSERVICE", "bob", "new_pw") == False

def test_other_environment_variables_are_not_credentials(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("SECRET_MASTER_KEY", "key")
    assert EnvSecretStore().get_secret("TELEGRAM", "BOT_TOKEN") is None
    assert EnvSecretStore().get_secret("SECRET_MASTER", "KEY") is None


def test_encrypted_file_round_trip(store, tmp_path):
    assert store.set_secret("GITHUB", "bot", "gh_token_123")
    assert b"gh_token_123" not in (tmp_path / ".secrets.enc").read_bytes()
    assert store.get_secret("GITHUB", "bot") == "gh_token_123"
    assert store.get_secret("GITHUB", "not_exist") is None
    assert store.delete_secret("GITHUB", "bot")
    assert not store.delete_secret("GITHUB", "bot")
    assert store.get_secret("GITHUB", "bot") is None


def test_the_generated_master_key_is_found_again_after_a_restart(store, tmp_path):
    store.set_secret("GITHUB", "bot", "token")
    assert EncryptedFileSecretStore(env_path=tmp_path / ".env").get_secret("GITHUB", "bot") == "token"
    assert (tmp_path / ".env").read_text(encoding="utf-8").count("SECRET_MASTER_KEY=") == 1


@pytest.mark.parametrize("other_key", [Fernet.generate_key().decode(), "not a key", ""])
def test_credentials_are_kept_when_the_master_key_changed(store, tmp_path, monkeypatch, other_key):
    store.set_secret("GITHUB", "bot", "token")
    before = (tmp_path / ".secrets.enc").read_bytes()
    (tmp_path / ".env").unlink()
    monkeypatch.setenv("SECRET_MASTER_KEY", other_key)
    with pytest.raises(SecretStoreError):
        store.set_secret("OTHER", "bot", "new")
    assert (tmp_path / ".secrets.enc").read_bytes() == before


def test_creating_a_store_writes_nothing(store, tmp_path):
    assert store.get_secret("GITHUB", "bot") is None
    assert list(tmp_path.iterdir()) == []


def test_environment_variables_win_over_stored_credentials(store, monkeypatch):
    manager = SecretManagerFacade()
    manager.stores = [EnvSecretStore(), store]
    assert manager.set("MOCK_SERVICE", "test_user", "stored")
    assert manager.get("MOCK_SERVICE", "test_user") == "stored"
    monkeypatch.setenv("CREDENTIAL_MOCK_SERVICE_TEST_USER", "from_env")
    assert manager.get("MOCK_SERVICE", "test_user") == "from_env"
    monkeypatch.delenv("CREDENTIAL_MOCK_SERVICE_TEST_USER")
    assert manager.delete("MOCK_SERVICE", "test_user")
    assert manager.get("MOCK_SERVICE", "test_user") is None

from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Language model: any server with an OpenAI-compatible /chat/completions endpoint
    LLM_BASE_URL: str = "http://127.0.0.1:11434/v1"
    LLM_MODEL: str = "my-assistant-qwen3"
    LLM_API_KEY: Optional[str] = None
    # Must not exceed what the server really provides: Ollama drops old messages without an error.
    LLM_CONTEXT_TOKENS: int = 8192
    LLM_MAX_REPLY_TOKENS: int = 1024
    # "none" turns off Qwen3's thinking. Leave empty for servers that reject the field.
    LLM_REASONING_EFFORT: str = "none"
    # Answers instead of the model above, which then only steps in when it fails. main.py knows the possible values.
    CHAT_AGENT: str = ""
    CHAT_AGENT_MODEL: str = "claude-haiku-5-5"
    CHAT_AGENT_TIMEOUT_SECONDS: float = 45.0
    # Upper bound for one user message, including every tool call it triggers
    TURN_TIMEOUT_SECONDS: float = 180.0

    # Self-made tools. Docker Compose reads the same value and starts the sandbox they run in.
    COMPOSE_PROFILES: str = ""
    SANDBOX_SOCKET: str = "/run/sandbox/socket"
    # Writes the programs of these tools. main.py knows the possible values.
    CODING_AGENT: str = ""
    CODING_AGENT_MODEL: str = "sonnet"
    CODING_AGENT_TIMEOUT_SECONDS: float = 300.0
    # Private GitHub repository that keeps the approved versions, as "account/name". Empty: only in storage/
    TOOLS_REPO: str = ""
    CLAUDE_CODE_OAUTH_TOKEN: Optional[str] = None
    ANTHROPIC_API_KEY: Optional[str] = None

    # Opens storage/assistant.kdbx, which KeePassXC exports. scripts/credential.py creates it
    CREDENTIAL_PASSWORD: Optional[str] = None

    # Telegram Bot
    TELEGRAM_BOT_TOKEN: Optional[str] = None
    # Comma-separated user ids. Everybody else is refused, also when this is empty.
    TELEGRAM_ALLOWED_USER_IDS: str = ""

    # Server Configuration
    API_HOST: str = "127.0.0.1"
    API_PORT: int = 8000
    # Comma-separated host names under which the API may be called
    API_ALLOWED_HOSTS: str = "127.0.0.1,localhost"

    # Logging
    LOG_LEVEL: str = "INFO"

    # Conversations
    SESSION_MAX_TURNS: int = 10
    SESSION_STORAGE_PATH: str = "storage"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def self_made_tools_enabled(self) -> bool:
        return "self-made-tools" in _split(self.COMPOSE_PROFILES)

    @property
    def telegram_allowed_users(self) -> frozenset[int]:
        return frozenset(int(user_id) for user_id in _split(self.TELEGRAM_ALLOWED_USER_IDS))

    @property
    def api_allowed_hosts(self) -> list[str]:
        return _split(self.API_ALLOWED_HOSTS)


def _split(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


settings = Settings()

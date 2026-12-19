import logging
from typing import Annotated

from pydantic import Field

from src.utils.secret_manager import SecretManager

logger = logging.getLogger(__name__)

async def secret_manager_store(
    service: Annotated[str, Field(description="服務名稱，例如 GITHUB")],
    username: Annotated[str, Field(description="該服務的帳號或識別碼")],
    password: Annotated[str, Field(description="要儲存的密碼或 Token")],
) -> str:
    """
    安全儲存各種服務或 API 的機密資訊（如密碼、Token）。
    資料不論是存入作業系統管理器或本機加密檔案，都不會以明文外流。
    """
    success = SecretManager.set(service, username, password)
    if not success:
        raise RuntimeError(f"無法儲存 {service} 的憑證，請查看執行紀錄")
    logger.info(f"Store secret {service}/{username} successful.")
    return f"Secret for {service} (User: {username}) has been stored securely."


async def secret_manager_check(
    service: Annotated[str, Field(description="服務名稱，例如 GITHUB")],
    username: Annotated[str, Field(description="該服務的帳號或識別碼")],
) -> str:
    """檢查某一組憑證是否已儲存。只回報有或沒有，無法取得密碼內容。"""
    if SecretManager.get(service, username) is None:
        raise LookupError(f"找不到 {service}（{username}）的憑證")
    return f"{service}（{username}）的憑證已儲存，內容不會提供。"


async def secret_manager_delete(
    service: Annotated[str, Field(description="服務名稱，例如 GITHUB")],
    username: Annotated[str, Field(description="該服務的帳號或識別碼")],
) -> str:
    """從安全儲存庫中徹底刪除某一組機密資訊。"""
    success = SecretManager.delete(service, username)
    if not success:
        raise LookupError(f"找不到 {service}（{username}）的憑證")
    return f"Secret for {service} (User: {username}) deleted successfully."

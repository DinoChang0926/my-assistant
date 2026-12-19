import asyncio
from typing import Annotated, List

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from pydantic import Field

from atomic import google_credentials

TOKEN_NAME = "google_token.json"
# The browser has to be on the machine that runs the tools, which is never the case in a container
BROWSER_TIMEOUT_SECONDS = 60

async def google_auth(
    api_name: Annotated[str, Field(description="API 名稱，例如 calendar、gmail、drive")],
    scopes: Annotated[List[str], Field(description="需要的權限範圍網址")],
    version: Annotated[str, Field(description="API 版本，例如 v1、v3")] = "v1",
) -> dict:
    """
    處理 Google API 認證。支援從環境變數或檔案載入憑證，並回傳指定的 API service。
    """
    creds = google_credentials.load(TOKEN_NAME)
    if not creds:
        creds_path = google_credentials.client_secret_path()
        if not creds_path.exists():
            return {
                "status": "error",
                "message": "找不到 Google 用戶端憑證，請先在 Telegram 上傳 client_secret JSON 檔。",
            }
        flow = InstalledAppFlow.from_client_secrets_file(str(creds_path), scopes)
        # In a thread, because waiting for the browser would stop every other tool
        try:
            creds = await asyncio.to_thread(flow.run_local_server, port=0, timeout_seconds=BROWSER_TIMEOUT_SECONDS)
        except Exception as error:
            return {
                "status": "error",
                "message": f"沒有在本機瀏覽器完成授權（{type(error).__name__}）。要使用行事曆，"
                           "請改用 google_calendar (action='get_auth_url')。",
            }
        google_credentials.save(TOKEN_NAME, creds)

    try:
        service = build(api_name, version, credentials=creds)
        return {
            "status": "success",
            "message": f"Successfully authenticated Google {api_name} {version}.",
            "data": {
                "api": api_name,
                "version": version,
                "scopes": scopes,
            },
        }
    except Exception as e:
        return {"status": "error", "message": f"Google Auth failed: {str(e)}"}

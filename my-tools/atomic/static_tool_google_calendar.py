from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from pydantic import Field

from atomic import google_credentials

TOKEN_NAME = "google_calendar_token.json"
SCOPES = ["https://www.googleapis.com/auth/calendar"]
# Nothing listens there. The user copies the address of the page that fails to open; it contains the code.
REDIRECT_URI = "http://localhost"


def _start_flow():
    # The link and the code are handled by two separate calls, so a generated PKCE verifier would be lost
    return InstalledAppFlow.from_client_secrets_file(
        str(google_credentials.client_secret_path()), SCOPES, redirect_uri=REDIRECT_URI, autogenerate_code_verifier=False
    )


def _extract_code(answer: str) -> str:
    """Accept the code itself or the whole address it came in."""
    return parse_qs(urlsplit(answer).query).get("code", [answer])[0].strip()


async def google_calendar(
    action: Annotated[str, Field(description="要執行的操作，見上方清單")],
    auth_code: Annotated[str, Field(description="授權後瀏覽器網址列的完整網址，complete_auth 必填")] = "",
    calendar_id: Annotated[str, Field(description="行事曆 id，主要行事曆是 primary")] = "",
    summary: Annotated[str, Field(description="行事曆或事件的標題")] = "",
    description: Annotated[str, Field(description="事件說明")] = "",
    start_time: Annotated[str, Field(description="開始時間，例如 2026-02-23T09:00:00")] = "",
    end_time: Annotated[str, Field(description="結束時間，格式同 start_time")] = "",
) -> dict:
    """
    管理 Google Calendar 的工具。支援操作(action)：
    - 'get_auth_url': 取得授權連結 (若尚未驗證)。
    - 'complete_auth': 接受 'auth_code' 完成授權。
    - 'list_calendars': 列出所有行事曆。
    - 'create_calendar': 建立新行事曆 (需要 'summary')。
    - 'create_event': 在指定行事曆新增事件 (需要 'calendar_id', 'summary', 'start_time', 'end_time')。
    """
    if action == "get_auth_url":
        if not google_credentials.client_secret_path().exists():
            return {
                "status": "error",
                "message": "找不到 Google 用戶端憑證，請先在 Telegram 上傳 client_secret JSON 檔。",
            }
        auth_url, _ = _start_flow().authorization_url(prompt="consent")
        return {
            "status": "success",
            "message": "請開啟連結並同意授權。最後的頁面會打不開，這是正常的；請把網址列的完整網址貼回來。",
            "auth_url": auth_url,
            "hint": "回傳格式請使用：呼叫 google_calendar (action='complete_auth', auth_code='...') ",
        }

    if action == "complete_auth":
        if not auth_code:
            return {"status": "error", "message": "缺少 'auth_code' 參數。"}
        try:
            flow = _start_flow()
            flow.fetch_token(code=_extract_code(auth_code))
            google_credentials.save(TOKEN_NAME, flow.credentials)
            return {
                "status": "success",
                "message": "Google Calendar 授權成功！現在你可以要求我建立事件或查看行事曆了。",
            }
        except Exception as e:
            return {"status": "error", "message": f"授權碼兌換失敗: {str(e)}"}

    # Actions requiring API service
    creds = google_credentials.load(TOKEN_NAME)
    if not creds:
        return {
            "status": "error",
            "message": "尚未授權 Google Calendar 或授權已過期。",
            "next_step": "請先呼叫 google_calendar (action='get_auth_url') 取得授權連結。",
        }

    service = build("calendar", "v3", credentials=creds)

    try:
        if action == "list_calendars":
            calendar_list = service.calendarList().list().execute()
            calendars = []
            for entry in calendar_list.get("items", []):
                calendars.append({
                    "id": entry.get("id"),
                    "summary": entry.get("summary"),
                    "primary": entry.get("primary", False),
                })
            return {"status": "success", "calendars": calendars}

        elif action == "create_calendar":
            if not summary:
                return {
                    "status": "error",
                    "message": "建立行事曆需要 'summary' 參數。",
                }
            calendar_body = {"summary": summary, "timeZone": "Asia/Taipei"}
            created_calendar = service.calendars().insert(body=calendar_body).execute()
            return {
                "status": "success",
                "id": created_calendar.get("id"),
                "summary": summary,
            }

        elif action == "create_event":
            target_calendar_id = calendar_id or "primary"
            if not summary or not start_time or not end_time:
                return {
                    "status": "error",
                    "message": "建立事件需要 'summary', 'start_time', 'end_time'。",
                }
            event_body = {
                "summary": summary,
                "description": description or "",
                "start": {
                    "dateTime": start_time,
                    "timeZone": "Asia/Taipei",
                },
                "end": {"dateTime": end_time, "timeZone": "Asia/Taipei"},
            }
            event = (
                service.events()
                .insert(calendarId=target_calendar_id, body=event_body)
                .execute()
            )
            return {
                "status": "success",
                "event_id": event.get("id"),
                "htmlLink": event.get("htmlLink"),
                "message": f"已成功在 {target_calendar_id} 建立事件：{summary}",
            }

        else:
            return {"status": "error", "message": f"未知的 action: {action}"}

    except Exception as e:
        return {
            "status": "error",
            "message": f"Google Calendar API 呼叫失敗: {str(e)}",
        }

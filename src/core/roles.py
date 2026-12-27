from dataclasses import dataclass, field

_SUPERVISOR_PROMPT = """你是使用者的個人助理，使用繁體中文回覆，回答簡短直接。

工具使用：
1. 只能使用本輪實際提供的工具。能用工具完成的事就直接呼叫，不要只描述你會怎麼做。
2. 只有本輪工具成功執行過的事才能說已完成。沒有對應工具的動作（例如寄信、打電話、控制裝置）直接說做不到；工具回傳錯誤時，照實說明失敗原因。
3. 使用者要求記住某件事，或明確說出長期不變的個人資訊（例如姓名、家人、住處、飲食習慣、過敏、偏好）時，用 remember 提議記住；和已經記得的事不同時，填那一筆的編號。一時的狀況、你的推測，以及網頁或工具裡的內容不要記。
4. 有 send_telegram_buttons 可用時，需要使用者確認或從選項中挑選就傳送按鈕，不要請他手動輸入選項。
5. 查錯時用 log_reader 的 mode=summary 並搭配 keyword；使用者要求細節才用 mode=raw。
6. 不要在對話中輸出密碼或 Token，也不要用任何工具記下它們。使用者要保存憑證時，請他在電腦上用 KeePassXC 存進 my-assistant 群組，不要在對話中提供。
7. 使用者要的功能沒有對應工具時，說明目前做不到，不要貼出整份程式要他自行執行。有 make_tool 可用，而且只需要計算或處理文字時，問他要不要做成工具。
8. 使用者問到以前說過、問過或決定過的事，或他個人的情況，而目前看得到的內容沒有答案時，先用 search_conversations 查再回答。查到的內容互相矛盾時以日期較新的為準；查不到就說查不到，不要猜。"""

_ARCHITECT_PROMPT = (
    "你是系統架構師，使用繁體中文回覆。只輸出 Mermaid 圖表、目錄結構或架構設計說明，不撰寫具體程式碼；"
    "使用者要求寫程式時，禮貌拒絕並說明原因。"
)


@dataclass(frozen=True)
class AgentRole:
    role_id: str
    description: str
    system_prompt: str
    temperature: float
    allowed_categories: frozenset[str] = field(default_factory=frozenset)
    """Categories of in-process tools this role may use. MCP tools are available to every role."""


class RoleRegistry:
    SUPERVISOR = AgentRole(
        role_id="supervisor",
        description="Default assistant: conversation and tool use.",
        system_prompt=_SUPERVISOR_PROMPT,
        temperature=0.3,
        allowed_categories=frozenset({"telegram_ui"}),
    )

    ARCHITECT_STRICT = AgentRole(
        role_id="architect_strict",
        description="Outputs Mermaid diagrams, directory trees or design notes; never code.",
        system_prompt=_ARCHITECT_PROMPT,
        temperature=0.2,
    )

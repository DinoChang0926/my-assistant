# my-assistant ReviewSkill

> 2026-12-19 依本專案實況建立。由 `dev-review` 貼進審查 Agent 的 prompt。
> 只列本專案特有的審查重點；開發規範以 `.agents/rules/my-assistant.md` 為準，這裡不重複。

## 專案概況

| 項目 | 內容 |
|---|---|
| 產出 | 自架個人助理服務：主程式（`src/`）與獨立行程的 MCP 工具伺服器（`my-tools/`） |
| 分支 | feature 從 `Dev` 開，合回 `Dev`；`Dev` 再合 `main` |
| 執行環境 | Docker 內為 Python 3.11；依賴鎖定在 `requirements.txt` |
| CI | 無，驗證指令要在本機跑 |

## 必跑驗證

```bash
python -m pytest
```

Windows 上沒有啟用虛擬環境時，改用 `.\venv\Scripts\python.exe -m pytest`。必須全部通過，而且不需要模型或外部網路。

改到依賴、`Dockerfile`、啟動流程或工具時，另外要接本機模型實際對話一次，並在容器內用鎖定的版本跑測試。映像檔不含測試、`sandbox/` 與 pytest，所以掛載進去。在專案根目錄的 Linux 或 WSL shell 內執行；刻意不用 compose，避免測試碰到真實的 `.env` 與 `storage/`：

```bash
docker build -t my-assistant-test .
docker run --rm -v "$PWD/tests:/app/tests:ro" -v "$PWD/sandbox:/app/sandbox:ro" -v "$PWD/pyproject.toml:/app/pyproject.toml:ro" my-assistant-test \
  sh -c "pip install -q pytest pytest-asyncio && python -m pytest -q -p no:cacheprovider"
```

## 審查重點

### 1. 模型後端可抽換

- `src/brain/` 與 `src/tools/` 只能透過 `ChatModel` 使用模型，不能 import `src/llm/` 或廠商的 SDK，也不能寫入只有特定廠商才有的請求格式
- 送給模型的訊息必須先經過 `fit_messages`。模型服務超過長度時可能靜默丟棄訊息，不能當成它會回報錯誤
- 裁切後不能留下沒有對應呼叫的工具結果，也不能丟掉這一輪使用者的訊息

### 2. 失敗要看得見

- 模型沒有回應、回應空白、工具失敗，都要讓使用者看到，不能回覆成功
- 工具做不到時要拋出例外或回傳 `status: error`；`/chat` 的 `tool_calls` 以此判斷成功與否
- 工具伺服器中斷時仍要能對話，並說明哪些功能不能用

### 3. 使用者資料

- 失敗或逾時的回合不能寫入對話紀錄
- `storage/` 的 JSON 檔要透過 `src/utils/json_store.py` 修改；檔案損壞時不能被空白內容覆寫
- 經過密鑰工具的值不能出現在回覆、對話紀錄或事件紀錄；使用者訊息的內容不能寫進 log
- 已儲存的憑證不能回傳給模型；Telegram 的每一種更新都要先通過使用者白名單
- 由模型決定網址的連線只能連到公開位址；不能用 pickle 讀檔

### 4. 工具

- 每個欄位都要有說明，選項固定的欄位要列出選項（`tests/test_mcp_tools.py` 會檢查說明）
- 工具存下的格式要和讀取它的程式一致，用測試把兩端接起來
- 需要對話本身的工具放 `src/tools/static/`，其餘放 `my-tools/atomic/`

### 5. 公開 repo

- 不能出現 Token、個人信箱、Telegram 使用者編號、本機使用者路徑
- API 沒有身分驗證，預設只能監聽 `127.0.0.1`，並且要檢查 `Host` 與 `Origin`
- README 描述的功能都要能在程式中找到

## 不在範圍內

- 以當次 issue 的範圍為準。既有問題若不是這次改動造成的，列為後續事項，不擋合併

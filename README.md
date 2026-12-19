# my-assistant

自架的個人 AI 助理。透過 Telegram 或 REST API 對話，能搜尋網頁、管理行事曆與提醒，並記住重要的事。預設使用本機的 Qwen3 8B，對話內容不需要送到雲端模型。

以 Python、FastAPI 與 MCP 實作。對話迴圈、對話紀錄與上下文管理都是自己寫的，沒有使用 agent 框架。

## 特色

- **模型可抽換**：大腦層只依賴 `ChatModel` 介面。任何提供 OpenAI 相容 `/chat/completions` 的服務都能接上，換模型只改環境變數。
- **工具每輪重新讀取**：工具清單不綁在對話上，新工具在既有對話的下一句就能使用。
- **降級執行**：MCP 工具伺服器中斷時仍可對話，助理會說明哪些功能暫時不能用；系統在背景重新啟動它。
- **兩種記憶**：每個對話有自己的紀錄，重新啟動後接得上；長期事實與近期事件由所有對話共用。
- **憑證不外露**：經過密鑰工具的值，在送出回覆、寫入對話紀錄與事件紀錄前會遮蔽。工具不會把存好的憑證交給模型，助理只能回答有沒有存。

自我進化（由助理自行產生、驗證並啟用新工具）正在重新設計，見 [issue #3](https://github.com/DinoChang0926/my-assistant/issues/3)。目前的版本不包含這項功能。

## 架構

```mermaid
graph TD
    Telegram --> Gateway
    REST[REST API] --> Gateway
    Gateway -->|每個對話一次處理一則| Router[意圖路由]
    Router --> Orchestrator
    Orchestrator --> Loop[對話迴圈]
    Loop <-->|ChatModel 介面| Model[Ollama / 其他相容服務]
    Loop <--> Toolbox
    Toolbox --> Local[主程式內的工具]
    Toolbox -->|SSE| MCP[MCP 工具伺服器<br/>獨立行程]
    Orchestrator <--> Memory[(對話紀錄<br/>長期記憶)]
```

一則訊息的處理順序：

1. `Gateway` 鎖定該對話。同一個對話還在處理上一則時，直接回覆「仍在處理中」。
2. `Router` 用關鍵字選擇角色：要求架構圖時使用架構師，其餘使用一般助理。
3. `Orchestrator` 讀取目前可用的工具、長期記憶和最近幾輪對話，組成 system prompt。
4. `AgentLoop` 呼叫模型、執行工具、把結果交回模型，直到模型用文字回答（最多 8 次）。
5. 完整結束的回合寫入紀錄，成為之後的對話歷史。失敗或逾時的回合也會保存，但只供檢視，模型不會再看到。

### 目錄結構

```text
src/
├── main.py              組裝所有元件
├── config.py            環境變數
├── core/                介面、事件、角色
├── llm/                 模型後端
├── brain/               路由、對話迴圈、上下文長度控制
├── memory/              對話紀錄、長期記憶、憑證遮蔽
├── tools/               工具箱、MCP 連線與行程管理、主程式內的工具
├── perception/          Telegram、REST API、提醒排程
└── utils/               共用檔案讀寫、憑證存放
my-tools/                MCP 工具伺服器（獨立行程、獨立宣告依賴）
ollama/Modelfile         調整過上下文長度的模型設定
tests/                   自動化測試，不需要模型或外部網路
storage/                 執行時的資料（不進版本控制）
```

## 快速開始

需要 [Ollama](https://ollama.com/) 和約 8 GB 顯示記憶體。

### 1. 準備模型

```bash
ollama pull qwen3:8b
ollama create my-assistant-qwen3 -f ollama/Modelfile
```

第二行沿用同一份權重，只把上下文長度從 4096 調高到 8192。**這一步不能省**：超過上下文長度時，Ollama 會直接丟掉舊訊息，而且不回報錯誤。

### 2. 設定

```bash
cp .env.example .env
```

| 變數 | 預設值 | 說明 |
|---|---|---|
| `LLM_BASE_URL` | `http://127.0.0.1:11434/v1` | 模型服務位址 |
| `LLM_MODEL` | `my-assistant-qwen3` | 模型名稱 |
| `LLM_API_KEY` | 無 | 使用雲端服務時才需要 |
| `LLM_CONTEXT_TOKENS` | `8192` | 不可大於模型服務實際使用的上下文長度 |
| `LLM_MAX_REPLY_TOKENS` | `1024` | 單次回覆上限 |
| `LLM_REASONING_EFFORT` | `none` | 關閉 Qwen3 的思考模式；服務不支援這個欄位時留空 |
| `TURN_TIMEOUT_SECONDS` | `180` | 一則訊息的處理時間上限，包含所有工具呼叫 |
| `TELEGRAM_BOT_TOKEN` | 無 | 不填就只啟動 REST API |
| `TELEGRAM_ALLOWED_USER_IDS` | 無 | 可以使用機器人的 Telegram 使用者編號，以逗號分隔。沒填時拒絕所有人，並在回覆中告知對方的編號 |
| `API_HOST` / `API_PORT` | `127.0.0.1` / `8000` | API 沒有身分驗證，預設只開放本機 |
| `API_ALLOWED_HOSTS` | `127.0.0.1,localhost` | 可以用哪些主機名稱呼叫 API。用來擋掉瀏覽器中其他網站送來的請求 |
| `SESSION_MAX_TURNS` | `10` | 最多帶入幾輪歷史對話 |
| `SECRET_MASTER_KEY` | 自動產生 | 加密憑證檔用的主金鑰。使用 Docker 時請自行設定，否則重建容器後無法解開已存的憑證 |

### 3. 啟動

**Docker（Linux，或 WSL 內的 Docker）**

```bash
docker compose up --build
curl http://localhost:8081/health
```

容器使用主機網路，因此能連到只監聽 `127.0.0.1` 的 Ollama，不必把 Ollama 開放給其他機器。要換連接埠時設定 `AGENT_PORT`。

**本機**

```bash
python -m venv venv
source venv/bin/activate        # Windows：.\venv\Scripts\activate
pip install -r requirements.txt
python -m src.main
```

### 4. 對話

```bash
curl -X POST http://localhost:8081/chat \
  -H "Content-Type: application/json" \
  -d '{"content": "請記住我喜歡喝無糖綠茶", "session_id": "me"}'
```

上面是 Docker 的連接埠；在本機直接執行時，把 `8081` 換成 `8000`。

使用相同的 `session_id` 就會接續同一個對話。沒有提供時會產生新的，並放在回應的 `metadata.session_id`。模型沒有成功回覆時，`metadata.failed` 為 `true`，`tool_calls` 仍會列出中斷前執行過的工具。

## REST API

| 方法 | 路徑 | 說明 |
|---|---|---|
| `GET` | `/health` | 健康檢查 |
| `POST` | `/chat` | 對話 |
| `GET` | `/inspect` | 對話檢視頁 |
| `GET` | `/turns` | 最近的對話與每一步的細節，`limit` 預設 100、最多 500 |
| `GET` | `/skills` | 目前可用的工具，以及連不上的工具來源 |
| `GET` | `/skills/{name}` | 單一工具的參數格式 |
| `POST` | `/skills/reload` | 重新載入主程式內的工具模組 |

## 對話檢視

在瀏覽器開啟 `http://127.0.0.1:8081/inspect`（本機直接執行時是 `8000`），可以看到每一則訊息的處理過程：

- 你說的話與助理的回覆
- 每次呼叫模型的結果、token 數與耗時，包含回傳空白的那幾次
- 每個工具收到的參數、回傳的結果，以及失敗的原因
- 整輪失敗的對話，例如逾時或連不上模型

勾選「只看有問題的」可以直接找到失敗的那幾則。頁面每 5 秒更新，只讀取資料，不會修改對話。同樣的內容也能從 `GET /turns` 取得 JSON。

## 工具

| 工具 | 執行位置 | 說明 |
|---|---|---|
| `web_search` | MCP | 以 DuckDuckGo 搜尋 |
| `url_fetcher` | MCP | 讀取網頁內容，不能連到內部網路 |
| `google_auth`、`google_calendar` | MCP | Google 授權與行事曆 |
| `schedule_reminder` | MCP | 單次、每日、每週、每年提醒，由 Telegram 送出 |
| `local_memory` | MCP | 讀寫長期事實與事件 |
| `secret_manager_store`、`_check`、`_delete` | MCP | 憑證存放於作業系統的憑證管理員，容器內則使用加密檔案。`_check` 只回報有沒有存 |
| `log_reader` | MCP | 查詢執行紀錄與事件紀錄，可取摘要或原文 |
| `send_telegram_buttons` | 主程式 | 傳送選項按鈕（僅限 Telegram 對話） |

要使用行事曆，先授權一次：

1. 在 Google Cloud 建立「電腦版應用程式」的 OAuth 用戶端，把下載的 JSON 檔傳給 Telegram 機器人
2. 請助理提供行事曆的授權連結，開啟後同意授權
3. 最後的頁面會打不開，這是正常的；把網址列的完整網址貼回給助理

需要用到對話本身（例如傳送按鈕）的工具放在 `src/tools/static/`，其餘放在 `my-tools/atomic/`。

## 記憶

| 檔案（`storage/`） | 內容 | 範圍 |
|---|---|---|
| `conversations/*.jsonl` | 每行一個回合，包含每一步的結果 | 單一對話 |
| `local_memory.json` | 長期事實、備忘錄、提醒 | 所有對話共用 |
| `event_log.json` | 近期對話摘要，保留 50 筆、7 天 | 所有對話共用 |

長期事實與其他對話的近期事件會截短後放進 system prompt。長期記憶不分使用者，這個專案的設計是一個人使用。

## 設計取捨

| 決定 | 原因 | 代價 |
|---|---|---|
| 自己寫對話迴圈，不用 agent SDK | 先前使用的 SDK 由它保管對話紀錄與工具清單，設定後無法更換工具，也只能使用指定的模型 | 重試、上下文長度、錯誤處理都要自己負責 |
| 在送出前自行裁切對話 | Ollama 超過長度時靜默丟棄訊息。實測送出約 13,000 字，模型只收到 43 個 token | 長度是估算值，刻意高估，會少用一部分上下文 |
| 工具直接提供給模型，不透過統一的轉接工具 | 小樣本實測中，直接提供 4 次全部成功，透過轉接工具 5 次有 2 次回傳空白 | 工具越多，佔用的上下文越多 |
| 每次 MCP 操作各自建立連線 | 伺服器重新啟動後自動恢復，不需要重新連線的邏輯 | 每次多一次本機連線的時間 |
| 模型回傳空白時再問一次 | 小模型會在沒有錯誤的情況下回傳空白 | 發生時多一次模型呼叫 |
| `storage/` 的 JSON 檔上鎖後整檔替換，讀不懂就拒絕寫入 | 主程式與工具伺服器會同時修改同一個檔案；實測未上鎖時，30 筆同時寫入只留下 1 筆 | 檔案損壞時需要人工修復，期間不能新增記憶 |
| 憑證存入後不提供給模型 | 模型拿到的內容可能經由按鈕、記憶或網址流出，提示詞與事後遮蔽都擋不住 | 助理不能唸出忘記的密碼；需要憑證的工具要自己在程式中讀取 |
| 提醒因網路問題沒送出時，每分鐘重試 | 標成已送出的話，使用者永遠不會知道漏了一則 | 已送達但回應逾時或標記寫入失敗時，可能收到重複的提醒 |

## 已知限制

- **小模型可能謊報完成**：要求助理做它沒有工具的事（例如寄信）時，Qwen3 8B 有時會回答「已寄出」。在提示詞中明確禁止後，3 次實測仍出現 1 次。`/chat` 回應的 `tool_calls` 列出實際執行過的工具，以它為準。
- **存入當下的密碼會經過模型**：使用者用對話存密碼時，模型看得到那則訊息。遮蔽只涵蓋存入的那一輪；如果密碼在更早的訊息中就說出來（例如助理先反問帳號），那則訊息會以原文留在對話與事件紀錄，之後的對話也可能帶到。比較敏感的憑證請改用環境變數 `CREDENTIAL_{服務}_{帳號}`。
- **失敗的回合可能缺少內容**：失敗時還不知道哪個字是密碼，所以只要訊息提到密碼、憑證或金鑰，就只保存步驟，不保存內容。
- **網頁內容可能影響模型**：助理讀取的網頁若藏有指令，模型可能照做。它不能讀取存好的憑證或內部網路，但仍可能把記憶的內容帶到外部網址。
- **部分網站讀不到**：助理讀取網頁時會表明自己是程式。有些網站會因此拒絕，例如實測維基百科回應 403。
- **本機的其他網頁可以呼叫 API**：API 擋掉外部網站的請求，但不擋 `localhost` 其他連接埠上的網頁。

## 測試

```bash
pip install pytest pytest-asyncio
pytest
```

測試以預先寫好的回覆取代模型，MCP 連線則使用測試中啟動的真實伺服器。

依賴宣告在 `pyproject.toml` 與 `my-tools/pyproject.toml`。修改後以 `requirements.txt` 開頭的指令重新鎖定版本。

## 疑難排解

- **「無法連線到模型服務」**：確認 Ollama 正在執行，且 `LLM_BASE_URL` 正確。Ollama 裝在 WSL 時，WSL 停止後它也會跟著停止。
- **「模型服務回傳 404」**：還沒有建立 `LLM_MODEL` 指定的模型，見「準備模型」。
- **助理忘記前面的對話**：用 `ollama ps` 確認 `CONTEXT` 不小於 `LLM_CONTEXT_TOKENS`。
- **外部工具不能用**：呼叫 `/skills` 查看 `unavailable_sources`，並在 `storage/debug.log` 搜尋 `[MCP]`。
- **想知道助理為什麼那樣回答**：開啟[對話檢視](#對話檢視)，展開那一則訊息。
- **查詢一則訊息用了哪些工具**：在 `storage/debug.log` 搜尋 `[Tool]`，或看 `/chat` 回應的 `tool_calls`。
- **Telegram 回覆「只提供給指定的使用者」**：把回覆中的編號填進 `TELEGRAM_ALLOWED_USER_IDS` 後重新啟動。
- **「憑證檔無法解密」**：`SECRET_MASTER_KEY` 和當初儲存時不同。換回原本的值；找不回來時，移走 `storage/.secrets.enc` 後重新儲存憑證。
- **檢查工具能否載入**：執行 `python scripts/diagnose_tools.py`。

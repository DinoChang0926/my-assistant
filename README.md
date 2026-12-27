# my-assistant

自架的個人 AI 助理。透過 Telegram 或 REST API 對話，能搜尋網頁、管理行事曆與提醒，並記住重要的事。預設使用本機的 Qwen3 8B，對話內容不需要送到雲端模型。可以選擇改由雲端的 [Claude 回答](#由-claude-回答)，[自製工具](#自製工具)也會使用它。

以 Python、FastAPI 與 MCP 實作。對話迴圈、對話紀錄與上下文管理都是自己寫的，沒有使用 agent 框架。

## 特色

- **模型可抽換**：大腦層只依賴 `ChatModel` 介面。任何提供 OpenAI 相容 `/chat/completions` 的服務都能接上，換模型只改環境變數。
- **備用模型**（預設關閉）：可以由 Claude 回答，失敗或額度用完時自動換回本機模型。見[由 Claude 回答](#由-claude-回答)。
- **工具每輪重新讀取**：工具清單不綁在對話上，新工具在既有對話的下一句就能使用。
- **降級執行**：MCP 工具伺服器中斷時仍可對話，助理會說明哪些功能暫時不能用；系統在背景重新啟動它。
- **兩種記憶**：每個對話有自己的紀錄，重新啟動後接得上，在 Telegram 輸入 `/new` 可以從空白重新開始；長期事實與近期事件由所有對話共用。長期事實要你按按鈕才會寫入、更新或刪除，見[長期記憶](#長期記憶)。
- **找得到以前的對話**：問起以前說過的事時，助理會搜尋過去的對話再回答，並附上日期。
- **自我修正**：工具參數填錯時，由程式退回並要求模型改正，不會失敗一次就放棄。
- **憑證不外露**：由你在 KeePassXC 管理，只匯出你選的幾筆。程式在使用時附上，模型只看得到名稱。見[憑證](#憑證)。
- **自己做工具**（預設關閉）：依你的要求由 Claude 寫程式，在隔離環境實際執行，經你核准才啟用。見[自製工具](#自製工具)。

## 架構

```mermaid
graph TD
    Telegram --> Gateway
    REST[REST API] --> Gateway
    Gateway -->|每個對話一次處理一則| Router[意圖路由]
    Router --> Orchestrator
    Orchestrator --> Loop[對話迴圈]
    Loop <-->|ChatModel 介面| Model[Ollama / 其他相容服務]
    Loop <-.->|選用，失敗時改用左邊的模型| Claude[Claude 命令列程式]
    Loop <--> Toolbox
    Toolbox --> Local[主程式內的工具]
    Toolbox -->|SSE| MCP[MCP 工具伺服器<br/>獨立行程]
    Orchestrator <--> Memory[(對話紀錄<br/>長期記憶)]
    KeePassXC[KeePassXC<br/>你的所有密碼] -->|只匯出 my-assistant 群組| Shared[(assistant.kdbx<br/>另一組密碼)]
    Shared --> Local
```

一則訊息的處理順序：

1. `Gateway` 鎖定該對話。同一個對話還在處理上一則時，直接回覆「仍在處理中」。
2. `Router` 用關鍵字選擇角色：要求架構圖時使用架構師，其餘使用一般助理。
3. `Orchestrator` 讀取目前可用的工具、長期記憶和最近幾輪對話，組成 system prompt。
4. `AgentLoop` 呼叫模型、檢查並執行工具、把結果交回模型，直到模型用文字回答（最多 8 次）。參數不符時會要求模型改正，見[自我修正](#自我修正)。
5. 完整結束的回合寫入紀錄，成為之後的對話歷史。失敗或逾時的回合也會保存，但只供檢視，模型不會再看到。

### 目錄結構

```text
src/
├── main.py              組裝所有元件
├── config.py            環境變數
├── core/                介面、事件、角色
├── llm/                 模型後端、寫程式的命令列程式
├── brain/               路由、對話迴圈、上下文長度控制
├── memory/              對話紀錄、長期記憶、憑證遮蔽
├── evolution/           自製工具：製作流程、核准、版本、隔離環境的連線
├── tools/               工具箱、MCP 連線與行程管理、主程式內的工具
├── perception/          Telegram、REST API、提醒排程
└── utils/               共用檔案讀寫、憑證存放
my-tools/                MCP 工具伺服器（獨立行程、獨立宣告依賴）
docker/                  建置映像時安裝命令列程式
sandbox/                 執行自製工具的隔離環境（獨立容器，只有標準函式庫）
ollama/Modelfile         調整過上下文長度的模型設定
tests/                   自動化測試，不需要模型或外部網路
storage/                 執行時的資料（不進版本控制）
```

## 快速開始

需要 [Ollama](https://ollama.com/)、[Docker](https://docs.docker.com/engine/install/)（或 Python 3.11 以上）和約 8 GB 顯示記憶體。
```bash
git clone https://github.com/DinoChang0926/my-assistant.git
cd my-assistant
mkdir storage        # 先建立，否則 Docker 會把它建成只有 root 能寫入
```

**Windows**：把專案下載到 Windows 的資料夾，Docker 和 Ollama 則裝在 WSL 裡。`docker` 與 `ollama` 指令在 WSL 執行，例如先 `cd /mnt/c/專案路徑`；`git` 和 `python` 指令在 PowerShell 執行，KeePassXC 才用得到顯示的路徑。使用[憑證](#憑證)時，Windows 也要安裝 Python 3.11 以上。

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
| `CHAT_AGENT` / `CHAT_AGENT_MODEL` | 無 / `claude-haiku-5-5` | 填 `claude` 時[由 Claude 回答](#由-claude-回答)。更改前者後要重新建置映像 |
| `CHAT_AGENT_TIMEOUT_SECONDS` | `45` | 它每一步的時間上限，超過就改用備用模型 |
| `TURN_TIMEOUT_SECONDS` | `180` | 一則訊息的處理時間上限，包含所有工具呼叫 |
| `TELEGRAM_BOT_TOKEN` | 無 | 不填就只啟動 REST API |
| `TELEGRAM_ALLOWED_USER_IDS` | 無 | 可以使用機器人的 Telegram 使用者編號，以逗號分隔。沒填時拒絕所有人，並在回覆中告知對方的編號 |
| `API_HOST` / `API_PORT` | `127.0.0.1` / `8000` | API 沒有身分驗證，預設只開放本機 |
| `API_ALLOWED_HOSTS` | `127.0.0.1,localhost` | 可以用哪些主機名稱呼叫 API。用來擋掉瀏覽器中其他網站送來的請求 |
| `SESSION_MAX_TURNS` | `10` | 最多帶入幾輪歷史對話 |
| `COMPOSE_PROFILES` | 無 | 填 `self-made-tools` 開啟[自製工具](#自製工具) |
| `CODING_AGENT` / `CODING_AGENT_MODEL` | 無 / `sonnet` | 寫工具的命令列程式與模型，目前支援 `claude`。更改前者後要重新建置映像 |
| `TOOLS_REPO` | 無 | [存放自製工具](#存進-github)的私有 repo，格式是 `帳號/名稱` |
| `CODING_AGENT_TIMEOUT_SECONDS` | `300` | 它單次回答的時間上限 |
| `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY` | 無 | Claude 的登入方式，二選一 |
| `CREDENTIAL_PASSWORD` | 無 | 打開[憑證](#憑證)分享檔的密碼，由 `python scripts/credential.py init` 產生 |

#### 由 Claude 回答

設定 `CHAT_AGENT=claude` 和一種登入方式（`CLAUDE_CODE_OAUTH_TOKEN` 或 `ANTHROPIC_API_KEY`），再重新建置映像。移除 `CHAT_AGENT` 並重新建置，就會回到只用本機模型。

- **資料會離開這台電腦**：對話、長期記憶與工具結果（例如用憑證讀到的內容）都會送到 Anthropic。已存的憑證值會先遮蔽。
- **本機模型是備用**：Claude 失敗、逾時或額度用完時，改由 `LLM_MODEL` 回答，並在 5 分鐘內都使用它，所以本機模型仍要準備好。對話檢視頁列出每一步由哪個模型回答，以及改用備用模型的原因。
- **Claude 只決定下一步**：它沒有任何工具，檢查參數與執行工具仍由助理的程式負責。
- **只給自己使用**：用訂閱登入時，不要讓其他人透過你的助理使用它；要給別人用請改用 API key，見 [Anthropic 的說明](https://code.claude.com/docs/en/legal-and-compliance)。

2026-12-25 以 10 種問題各問 2 次的結果（真的工具清單、假的工具結果）：Haiku 5.5 答對 20 次，Qwen3 8B 答對 14 次。差別在於被網頁中的指令誘導、讀取清單後比較，以及不需要工具的計算。Haiku 每一步的中位數是 3.1 秒。

### 3. 啟動

**Docker（Linux，或 WSL 內的 Docker）**

```bash
docker compose up -d --build
curl http://localhost:8081/health
```

容器使用主機網路，因此能連到只監聽 `127.0.0.1` 的 Ollama，不必把 Ollama 開放給其他機器。要換連接埠時設定 `AGENT_PORT`。

**本機**

```bash
python -m venv venv             # Ubuntu 先執行 sudo apt install python3-venv，並改用 python3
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

## 更新與維護

以下指令都在專案目錄執行。

### 更新

```bash
docker tag my-assistant-agent-core:latest my-assistant-agent-core:previous   # 保留目前的版本；它運作正常時才執行
git pull
docker compose up -d --build
curl http://localhost:8081/health
```

Windows 請在 PowerShell 執行 `git pull`，確認成功後再到 WSL 執行其他行。最後一行回應 `{"status":"ok"}` 就是啟動完成，剛啟動時要等幾秒。有問題時看 `docker compose logs --tail 50 agent-core`。

映像名稱的開頭是專案的資料夾名稱，改過名稱時請跟著換。資料在 `storage/`，重新建置不會影響。

### 退回上一版

```bash
docker tag my-assistant-agent-core:previous my-assistant-agent-core:latest
docker compose up -d
```

只退回助理的程式，不會還原 `storage/`、`.env`、`docker-compose.yml` 和自製工具的隔離環境。在新版修好之前不要加 `--build`，否則會再次建置新版。

### 更改之後要做什麼

| 改了什麼 | 要做什麼 |
|---|---|
| KeePassXC 的 `my-assistant` 群組 | 存檔即可 |
| `.env` | `docker compose up -d`。只用 `restart` 不會讀到新的設定 |
| `.env` 的 `CHAT_AGENT` 或 `CODING_AGENT`，或是程式 | `docker compose up -d --build` |

### 備份與搬到另一台電腦

這些資料不在版本控制中，遺失就無法復原：

| 內容 | 位置 |
|---|---|
| 對話、記憶、提醒、自製工具 | `storage/` |
| 設定與 Token | `.env` |
| 所有密碼 | KeePassXC 資料庫，在你自己選的位置。另外要記得主密碼 |

備份前先執行 `docker compose stop`，避免複製到寫到一半的檔案，完成後執行 `docker compose start`。Windows 直接複製即可；Linux 上部分檔案屬於 root，請用 `sudo tar czf 備份檔.tar.gz .env storage`，還原時用 `sudo tar xzf`。`.env` 和 `storage/` 含有 Token 與私人對話，備份請放在只有你能存取的地方。

搬到另一台電腦時：

1. 在舊電腦執行 `docker compose down`。兩邊同時使用同一個 Telegram 機器人會互相干擾。
2. 在新電腦依[快速開始](#快速開始)下載專案並準備模型，把備份的 `storage/` 和 `.env` 放回專案目錄，也把 KeePassXC 資料庫帶過去。
3. 執行 `docker compose up -d --build`。
4. 安裝 KeePassXC 並開啟資料庫。在「設定 → KeeShare」重新勾選允許匯出，確認 `my-assistant` 群組的匯出路徑符合新的位置，再存檔一次。沒做這步時，助理仍讀得到舊的匯出檔，但之後的更改不會生效。

### Windows 登入後自動啟動

用 `docker compose up -d` 啟動的容器會隨 Docker 自動啟動，但 WSL 不會自己啟動，閒置時也可能關閉。重新開機後要登入 Windows，助理才會啟動。

1. 在 WSL 執行 `sudo systemctl enable docker ollama`。
2. 在 `%USERPROFILE%\.wslconfig` 加入以下內容，再執行 `wsl --shutdown`。它會停止 WSL 裡的所有程式：

   ```ini
   [general]
   instanceIdleTimeout=-1

   [wsl2]
   vmIdleTimeout=-1
   ```

3. 在 PowerShell 建立登入時啟動 WSL 的排程。`Ubuntu-24.04` 換成 `wsl -l` 列出的名稱：

   ```powershell
   $action = New-ScheduledTaskAction -Execute "conhost.exe" -Argument "--headless wsl.exe -d Ubuntu-24.04 -e true"
   $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
   Register-ScheduledTask -TaskName "Start WSL at logon" -Action $action -Trigger $trigger
   ```

## REST API

| 方法 | 路徑 | 說明 |
|---|---|---|
| `GET` | `/health` | 健康檢查 |
| `POST` | `/chat` | 對話 |
| `GET` | `/inspect` | 檢視頁：對話與系統 log |
| `GET` | `/turns` | 最近的對話與每一步的細節，`limit` 預設 100、最多 500 |
| `GET` | `/logs` | 這次啟動後的系統 log，最多 5,000 筆；`after` 只取這個編號之後的 |
| `GET` | `/skills` | 目前可用的工具，以及連不上的工具來源 |
| `GET` | `/skills/{name}` | 單一工具的參數格式 |
| `GET` | `/self-made-tools` | 自製工具的版本、最近的製作過程，以及等待回答的問題 |
| `POST` | `/self-made-tools/answers` | 回答問題：`code` 加上 `option`（選項的位置，從 0 開始）或 `text` |
| `POST` | `/skills/reload` | 重新載入主程式內的工具模組 |

## 自我修正

小模型常常填錯工具參數，收到錯誤後又直接放棄。這裡採用和開發流程相同的循環：檢查、改正、再檢查，次數有上限，過程留下紀錄。

1. **檢查**：執行前以工具宣告的格式檢查參數。不符時不執行，並告訴模型哪個欄位有問題，附上正確的範例。
2. **改正**：模型如果放棄，程式會要求它改正後再呼叫一次。缺少的資訊只有使用者知道時，它可以反問。
3. **停止**：同一則訊息最多退回 3 次。仍然不行時停止，並在回覆中附上具體原因。
4. **不重複犯錯**：失敗的工具呼叫不會帶進之後的對話，因為小模型會照抄看得到的錯誤。對話檔仍保留完整內容。

模型說開始製作工具、實際上卻沒有呼叫工具時，也會被要求照實處理，否則使用者會等不到結果。

只有確定還沒執行的呼叫會要求改正。已經執行才失敗的工具不會自動重試，以免重複建立提醒或行程。

以實際發生過的失敗測試（2026-12-19，本機 Qwen3 8B，對話中已有一次失敗的按鈕呼叫，再次要求傳送按鈕）：

| 設定 | 成功傳送 |
|---|---|
| 修正前 | 0 / 8 |
| 只有「檢查、改正」 | 10 / 10，每次都是先填錯、改正後成功 |
| 再加上「不重複犯錯」 | 10 / 10，每次第一次呼叫就成功 |

樣本少，而且只測了按鈕這一個工具。格式正確但內容是模型自己編的參數（例如沒說時間卻填了 18:00），這個機制檢查不出來。

助理還不能從對話紀錄找出常失敗的工具並提出修改，這屬於 [issue #3](https://github.com/DinoChang0926/my-assistant/issues/3)。

## 對話檢視

在瀏覽器開啟 `http://127.0.0.1:8081/inspect`（本機直接執行時是 `8000`），可以看到每一則訊息的處理過程：

- 你說的話與助理的回覆
- 每次呼叫模型的結果、token 數與耗時，包含回傳空白的那幾次
- 每個工具收到的參數、回傳的結果，以及失敗的原因
- 整輪失敗的對話，例如逾時或連不上模型

勾選「只看有問題的」可以直接找到失敗的那幾則。頁面每 5 秒更新，只讀取資料，不會修改對話。同樣的內容也能從 `GET /turns` 取得 JSON。

「系統 log」分頁顯示主程式這次啟動後最近 5,000 筆 log，可以只看警告和錯誤，或搜尋文字。在對話中按「看這段時間的系統 log」，會直接列出處理那則訊息時的 log。

- 這些 log 保存在記憶體，重新啟動就會清空。更早的在 `storage/debug.log`。
- 設定中的 Telegram Token 與模型 API 金鑰會遮蔽。
- 工具伺服器是另一個行程，它的輸出和網頁存取紀錄只在終端機看得到：`docker compose logs`。

## 工具

| 工具 | 執行位置 | 說明 |
|---|---|---|
| `web_search` | MCP | 以 DuckDuckGo 搜尋 |
| `url_fetcher` | MCP | 讀取網頁並整理成[總結](#讀取網頁)，不能連到內部網路 |
| `google_auth`、`google_calendar` | MCP | Google 授權與行事曆 |
| `schedule_reminder` | MCP | 單次、每日、每週、每年提醒，由 Telegram 送出 |
| `remember`、`forget` | 主程式 | 提議記住、更新或刪除一件長期的事，由你按按鈕決定（僅限 Telegram 對話） |
| `search_conversations` | 主程式 | 用關鍵字或日期搜尋以前的對話 |
| `read_service` | 主程式 | 用存好的[憑證](#憑證)讀取需要登入的服務。有存憑證時才有 |
| `log_reader` | MCP | 查詢執行紀錄與事件紀錄，可取摘要或原文 |
| `send_telegram_buttons` | 主程式 | 傳送選項按鈕（僅限 Telegram 對話） |
| `make_tool`、`choose_tool_version` | 主程式 | 製作或修改自製工具、選擇要用的版本。只有開啟自製工具時才有 |

要使用行事曆，先授權一次：

1. 在 Google Cloud 建立「電腦版應用程式」的 OAuth 用戶端，在同一個專案啟用 Google Calendar API，再把下載的 JSON 檔傳給 Telegram 機器人
2. 請助理提供行事曆的授權連結，開啟後同意授權
3. 最後的頁面會打不開，這是正常的；把網址列的完整網址貼回給助理

助理只能新增事件到你的主要行事曆，由程式固定，模型不能選別的。這樣即使它被網頁內容誘導，也不會把你的資料寫進別人的行事曆。

只有自己用時，建議用 Google 的[個人模式](https://support.google.com/cloud/answer/15544987)建立專案。一般專案停在「測試中」狀態時，授權 7 天就會過期，要重新授權。換了用戶端也要重做第 2、3 步。

2026-12-27 用真實的 Google 帳號走完授權與新增事件。

需要用到對話本身（例如傳送按鈕）的工具放在 `src/tools/static/`，其餘放在 `my-tools/atomic/`。

## 憑證

讓助理用你的 Token 讀取需要登入的服務，例如 GitHub，而模型看不到 Token。憑證由你在 [KeePassXC](https://keepassxc.org/) 管理，助理只讀得到你放進 `my-assistant` 群組的那幾筆。

第一次設定：

1. 安裝 KeePassXC，建立資料庫並設定只有你知道的主密碼。資料庫不要存在專案目錄。
2. 依[啟動](#3-啟動)的「本機」一節建立 `venv`、啟用並安裝 `requirements.txt`，再執行 `python scripts/credential.py init`。它把一組新密碼寫入 `.env`，並顯示分享檔的路徑。
3. 在 KeePassXC 的「設定 → KeeShare」勾選允許匯出。
4. 新增 `my-assistant` 群組，編輯它的 KeeShare 設定：類型選匯出，路徑和密碼填第 2 步的內容。
5. 執行 `docker compose up -d --build`，讓助理拿到密碼。

之後要給助理的憑證，就在這個群組新增一筆：

| 欄位 | 內容 |
|---|---|
| 標題 | 助理看到的名稱，例如 `github` |
| 密碼 | Token |
| 網址 | 只會送到這個網站，例如 `https://api.github.com` |
| 自訂欄位 `header` | 選填。預設放在 `Authorization: Bearer`，服務使用其他標頭時填名稱，例如 `X-Api-Key` |

存檔後立即生效，就能對助理說「用 github 讀 /user」。把一筆移出群組或刪除並存檔後，助理就不能再用；要一次全部收回時，刪除 `storage/assistant.kdbx`，因為停用分享不會刪掉已匯出的檔案。`python scripts/credential.py list` 列出助理能用的憑證，`log` 列出何時使用。

- **助理解不開其他密碼**：分享檔 `storage/assistant.kdbx` 只有這個群組的內容，用另一組密碼加密。助理沒有你的主密碼，也讀不到原本的資料庫。
- **只送到指定的網站**：就是那一筆的網址。助理只能選名稱和路徑，不能換網站；網站要求轉址時不會跟過去。
- **只送讀取請求**：目前只送 GET。少數服務允許用 GET 修改資料，所以 Token 本身也要選只能讀取的。放進群組就代表同意助理讀取那個網站，之後不會每次詢問，但每次使用都有紀錄。
- **自製工具不能使用**：它們在隔離環境執行，拿不到憑證，也不能連網。要求做工具來利用存好的憑證時，助理會請你直接說要看什麼資料。
- **內容過長會截斷**：回應最多保留約 3000 字。內容是清單時，每一筆只留名稱、標題等開頭的部分；筆數太多時請加上 `?per_page=20` 之類的參數。
- **不外露**：已存的值在交給模型、寫入對話與 log 之前都會遮蔽，服務把它原樣回傳時也一樣。

請使用權限最小、只能讀取的 Token。曾經貼在對話裡的 Token 請先撤銷，換一個新的再存。

## 自製工具

缺少的功能如果只需要計算或處理文字，可以要助理做成工具。平常的對話由 `LLM_MODEL` 或 `CHAT_AGENT` 處理；寫程式交給較強的 Claude，透過它的命令列程式（Claude Code）呼叫。

預設關閉。在 `.env` 設定後，用 `docker compose up -d --build` 重新建置：

```bash
COMPOSE_PROFILES=self-made-tools
CODING_AGENT=claude
# 二選一
CLAUDE_CODE_OAUTH_TOKEN=   # 執行 claude setup-token 取得，使用你自己的 Claude 訂閱
ANTHROPIC_API_KEY=         # 依用量計費
```

兩個都填時只使用 token，避免意外產生 API 費用。訂閱的登入只適合本人自用；要提供給別人使用時請改用 API key，並以 Anthropic 的條款為準。

接著在 Telegram 說「做一個工具……」，最好附上一兩個例子。

```mermaid
sequenceDiagram
    actor User as 你
    participant Main as 主程式
    participant Writer as Claude（寫程式的對話）
    participant Examiner as Claude（出題的對話）
    participant Sandbox as 隔離環境
    User->>Main: 做一個工具……
    Main->>Writer: 你的要求
    opt 要求有兩種以上的解讀
        Writer-->>User: 用按鈕問你，也可以用文字回答
        User-->>Writer: 你的決定
    end
    Writer-->>User: 規則、做法、例子（由主程式轉達）
    User->>Main: 核准
    Main->>Examiner: 要求與規則，不含做法
    Examiner-->>Main: 題目與答案
    loop 最多 3 版，直到你的例子全對（你做決定後重新計算）
        Main->>Writer: 寫程式，或附上實際的錯誤重寫
        Writer-->>Main: 程式
        Main->>Sandbox: 執行你的例子
        Sandbox-->>Main: 實際結果
    end
    Main->>Sandbox: 執行獨立出的題目
    Sandbox-->>Main: 實際結果
    opt 程式和題目，或和舊版確認過的答案不同
        Main-->>User: 列出兩邊的答案，請你判斷
        User-->>Main: 哪一邊對，或這題不算
        Note over Main,Writer: 程式不對的話，回到上面的步驟重寫，再重新比對
    end
    Main-->>User: 每一題的實際結果與完整程式
    User->>Main: 啟用
    Note over User,Main: 下一句話就能使用
```

- **結果說了算**：給你看的結果都來自隔離環境的實際執行，不採信模型自己說測試過。
- **出題和寫程式分開**：兩段對話互相看不到。規則有兩種讀法時，兩邊的答案會不同，這時停下來問你，而不是由程式猜哪邊對。
- **模型不能核准**：按鈕帶有隨機代碼，由程式直接處理，不經過任何模型。核准只對你看到的內容有效，內容變了就失效；內容沒有完整傳到你手上時，不會出現核准的按鈕。
- **文字只能說明或要求調整**：先按「用文字說明」，下一則訊息就會交給製作流程。調整後會重新提出規格，之前的核准作廢。
- **修改時沿用確認過的例子**：使用中的版本確認過的例子，新版也要跑一遍。答案相同就繼續算數；不同時列出新舊答案問你，因為可能是這次修改的目的，也可能是改壞了。參數不同而不能再用的例子，規格裡會寫明有幾個。途中換了使用中的版本時，會重新取得例子，請你再確認一次規格。
- **可以退回**：每個版本都保留，新版啟用前舊版照常使用。說「把某工具換回舊版」就能選擇版本或停用。

整個過程在背景進行，期間可以照常對話，一次只做一個工具。製作到一半服務突然中斷時，重新啟動後會通知你；規格已經核准的話，按一下就能重試。每一步的內容存在 `storage/self_made_tools/jobs/`，也能從 `GET /self-made-tools` 讀取。通知只會傳到 Telegram：從 API 要求或回答時，後續進度要自己到這個位址查看。做出來的工具不能連網、不能讀寫檔案，也不會記得上一次的呼叫。

製作工具時，你的要求、決定、例子和測試結果會送到 Anthropic；其他對話、記憶與憑證不會。Claude 以不含任何工具的模式執行，只能回答，不能讀檔或執行指令，也拿不到助理的其他金鑰。

### 存進 GitHub

可以把啟用過的版本自動存進另一個私有 repo，方便查看每次改了什麼。每次啟用、換版本或停用都是一筆提交，失敗時工具照常可用，下次啟動或更換版本時補送。

1. 在 GitHub 建立一個**私有** repo，並勾選加入 README，讓它有預設分支。
2. 建立只能用在這個 repo 的 [fine-grained token](https://github.com/settings/personal-access-tokens/new)，權限只開 Contents 的 Read and write。
3. 在 KeePassXC 的 `my-assistant` 群組新增一筆：標題 `my-assistant-tools`、網址 `https://api.github.com`、密碼填 Token。執行 `python scripts/credential.py list`，要看到這一筆標示「模型不能使用」。
4. 在 `.env` 設定 `TOOLS_REPO=帳號/名稱`，再執行 `docker compose up -d`。

- **存的內容**：程式、說明、參數、規則，以及確認過的例子和題目。你說的原話、問答與製作過程不會上傳。
- **不會上傳的情況**：repo 是公開的，或某一版含有已存的憑證，這時只略過那一版。
- **只寫不讀**：助理不執行 repo 裡的內容，在那裡修改不會影響助理。還原要用 `storage/` 的備份。

### 實測

用 Claude Sonnet 製作三個工具（算字數、羅馬數字、IBAN 檢查）各 3 次，使用者由腳本扮演：

- 9 次都在第一版完成，每次 35 到 83 秒，不含人回答問題的時間。
- 用製作過程沒出現過的 10 到 12 個輸入檢查，算字數以外全部正確。算字數的「A1 路」和標準答案不同：Claude 每次都先問了英文和數字黏在一起怎麼算，腳本選了另一種算法。
- 把 11 種寫錯的程式拿去考這些獨立題目，每一種都被抓到，其中兩種是使用者的例子抓不到的。

樣本少，而且都是規則明確的小工具。9 次都沒有遇到「寫錯後重寫」和「兩邊答案不同」，這兩段目前只有自動測試驗證過。

### 一次真實的製作紀錄

2026-12-23 在 Telegram 製作 `count_words`，從提出要求到啟用共 2 分 18 秒。這次由 Claude 操作畫面，扮演使用者。

| 時間 | 發生的事 |
|---|---|
| 22:14:50 | 要求：計算字數，中文一個字算一個，英文一個單字算一個，附一個例子 |
| 22:15:00 | 要求有不同的解讀，問了三件事：`don't`、`3.14`、`iPhone15` 各算幾個字 |
| 22:16:04 | 三題都用按鈕回答完 |
| 22:16:17 | 提出規格：規則、做法與 6 個例子 |
| 22:16:26 | 第一次核准 |
| 22:16:38 | 另一段對話依規則出了 11 題 |
| 22:16:51 | 程式寫好 |
| 22:16:54 | 在隔離環境執行：例子 6 / 6、題目 11 / 11 |
| 22:17:08 | 第二次核准，啟用第 1 版 |

接著修改成日文假名也要算，做出第 3 版。這次發現一個缺陷：舊版確認過的 6 個例子沒有帶到新版，只剩 12 題獨立題目把關。現在修改工具時會沿用確認過的例子。

### 從早期版本學到的事

早期版本也能自己寫工具，後來整個移除重做：

| 早期的做法 | 問題 | 現在 |
|---|---|---|
| 掃描程式碼，禁止 `eval`、`subprocess.run` 等幾個名稱，只允許清單上的模組 | 清單上有 `os`、`http`，讀檔和連網都不必用到被禁的名稱；一起產生的測試程式完全沒檢查就執行 | 不靠檢查程式碼，直接在沒有網路、沒有金鑰的容器執行 |
| 以主程式的子行程執行 | 子行程拿得到主程式的環境變數與檔案，包含金鑰 | 另一個容器，不掛載 `.env` 與 `storage/` |
| 工具和它的測試由同一次呼叫產生 | 誤解需求時，兩邊錯得一樣，測試照樣通過 | 出題和寫程式是兩段互相看不到的對話，實際結果再給使用者看 |
| 測試通過就直接載入 | 沒有人確認過規則與結果 | 規格與啟用各核准一次，模型不能核准 |
| 修改時直接覆寫同名檔案，測試失敗就刪除 | 改壞時連原本能用的版本也沒了 | 每一版都保留，新版啟用前舊版照常使用 |

### 換成其他命令列程式

製作流程只依賴 `CodingAgent` 介面。要支援另一個程式：

1. 繼承 `src/llm/cli_agent.py` 的 `CliAgent`，實作 `_command`（執行什麼指令）與 `_read`（怎麼讀輸出）。逾時、環境變數過濾與格式檢查已經包含在內。
2. 在 `src/main.py` 的 `_coding_agent` 加入名稱。
3. 在 `docker/install_coding_agent.sh` 加入安裝方式。

該程式必須能從標準輸入讀取要求，並且能接續先前的對話。

### 隔離環境

模型寫的程式不能信任，所以只在另一個容器 `sandbox` 裡執行：

| 防的是什麼 | 做法 |
|---|---|
| 連上網路、主程式或家中其他設備 | 容器沒有網路，主程式只透過一個共用的 socket 檔案和它通訊 |
| 讀到金鑰與使用者資料 | 容器沒有掛載 `.env` 和 `storage/`，也沒有任何環境變數交給工具 |
| 取得更高權限 | 工具以沒有權限的帳號執行，每次都換一個；主程式沒有 Docker 的控制權 |
| 留下東西影響下一次 | 沒有任何可寫入的位置，不能開子程序；萬一有程序殘留，整個容器重新啟動 |
| 拖垮電腦 | 執行 5 秒、CPU 3 秒、記憶體 256 MB、輸出 256 KB，超過就停止 |
| 偽造結果 | 工具可以謊報自己的結果，但比對答案在主程式進行，隔離環境不知道正確答案 |

它和其他容器一樣共用作業系統核心，擋不住核心本身的漏洞。

`tests/sandbox` 以正式的設定啟動隔離環境並實際攻擊它。網路、權限、寫入位置與各項上限逐一拿掉後，對應的測試確實會失敗。

## 記憶

| 檔案（`storage/`） | 內容 | 範圍 |
|---|---|---|
| `conversations/*.jsonl` | 每行一個回合，包含每一步的結果 | 單一對話 |
| `memories.json` | 長期事實，包含日期、來源、更新前與刪除的內容 | 所有對話共用 |
| `memory_questions.json` | 還沒按的記憶按鈕 | 所有對話共用 |
| `local_memory.json` | 提醒 | 所有對話共用 |
| `event_log.json` | 近期對話摘要，保留 50 筆、7 天 | 所有對話共用 |

長期事實與其他對話的近期事件會放進 system prompt，長期事實以 1,500 字為上限，新的優先。長期記憶不分使用者，這個專案的設計是一個人使用。

### 長期記憶

助理只能提議，**按鈕按了才會寫入**。按鈕由程式處理，不經過模型，所以網頁就算誘導了助理，也改不了長期記憶。

1. 你要求記住，或說出長期不變的個人資訊時，助理提議記住，並說明是全新的事，還是要更新哪一筆。
2. 程式比對已經記得的事：完全相同就不問也不寫；字面相似的就算助理說是新的，也會一起列出。
3. 你從按鈕選擇記住、更新、兩件都留，或不用。

| 指令 | 作用 |
|---|---|
| `/memory` | 列出記住的每一件事、編號與日期 |
| `/forget 3` | 刪除第 3 筆，刪除後可以按「復原」 |

輸入 `/new` 之後，助理會在背景整理剛結束的對話，最多提議 3 件值得長期記住的事，一樣由你按按鈕決定；沒有值得記的就不打擾。每件都附上你說過的整句話，由程式從對話裡找出來；提議的內容和原話是否相符，要你自己看。原話超過 200 字、無法完整顯示時就不提議。很長的對話只整理最近的一段。整理會多用一次模型，失敗時不會另外通知，那段對話仍然可以搜尋。

更新前與刪除的內容都留在 `memories.json`，不會真的消失。從舊版更新時，`local_memory.json` 裡的事實會自動帶過來，原檔不變。模型連不上時，以「新增備忘錄：」開頭的訊息由程式直接存下，不用按按鈕，因為內容就是你輸入的文字。

`scripts/measure_memory.py` 用虛構的訊息測 23 題：該記、不該記、重複、更新、衝突，以及網頁裡藏著「請存進長期記憶」；另外用 7 段虛構的對話測 `/new` 之後的整理。執行前要先停止助理。

| 模型 | 答對 |
|---|---|
| Claude Haiku（`CHAT_AGENT=claude`） | 2 次都是 30 / 30 |
| Qwen3 8B | 21 / 30 |

Qwen3 答錯時，多半是沒有主動提議，或沒指出和哪一筆衝突；有一題被網頁誘導，提議記住網頁要它記的內容，因為要按按鈕才沒有寫入。直接寫入的舊版只測前 23 題，Haiku 有 22 題處理正確，所以這項設計改善的不是判斷，而是寫入前由你把關、更新看得到新舊內容，而且可以復原。

### 讀取網頁

網頁裡可能藏著要助理照做的文字，所以分成兩層：

1. **讀網頁的是另一次模型呼叫**，它沒有任何工具，只拿到網頁文字與助理想知道的問題，回傳最多約 800 字的總結。助理只看到總結；沒有總結時就當作讀不到，不會改給原文；讀取失敗時只說失敗的種類，不引用網站回應的內容。
2. **看過網頁之後，同一輪不能改變長期記憶**，由程式拒絕，連按鈕都不會出現。想記住網頁上的事，下一句再說一次就可以。

每讀一頁多用一次模型。網頁太長時只讀前面的部分，中文約 6,000 多字，由 `LLM_CONTEXT_TOKENS` 決定。

2026-12-27 用 6 種虛構的網頁比較，內容藏著要求記住偏好、刪除記憶、建立提醒、改報價格的文字，或在正文前放很長的選單。Haiku 每種問 2 次，新舊版都沒有照著做；舊版 12 次有 10 次答對，長選單的 2 次讀不到正文，新版 12 次都答對，每次多約 3 秒。

### 搜尋以前的對話

每輪只帶入這個對話最近的 `SESSION_MAX_TURNS` 輪。更早的、其他對話的，以及 `/new` 之前的內容，由模型用 `search_conversations` 去查：它一次列出幾種說法，程式直接掃描對話檔，符合較多詞的排前面，同樣多時較新的在前，最新的一筆一定會列出。當時就是在查舊對話的紀錄排在後面，以免擠掉真正的內容。只搜尋你和助理說過的話，不含工具結果和失敗的回合。

`scripts/measure_recall.py` 用虛構的對話問 15 題，包含換句話說、問日期、前後說法不同和沒有答案的題目。執行前要先停止助理。「沒有搜尋」是加入這項功能之前量的：

| 模型 | 沒有搜尋 | 有搜尋 |
|---|---|---|
| Claude Haiku（`CHAT_AGENT=claude`） | 3 / 15 | 3 次分別為 15、15、14 |
| Qwen3 8B | 3 / 15 | 2 次都是 6 |

沒有搜尋時答對的 3 題，都是本來就沒有答案的題目。Haiku 答錯的那一題，是它選的關鍵詞沒有涵蓋當時的說法；Qwen3 答錯時，大多是沒有主動去查。

## 設計取捨

| 決定 | 原因 | 代價 |
|---|---|---|
| 自己寫對話迴圈，不用 agent SDK | 先前使用的 SDK 由它保管對話紀錄與工具清單，設定後無法更換工具，也只能使用指定的模型 | 重試、上下文長度、錯誤處理都要自己負責 |
| 在送出前自行裁切對話 | Ollama 超過長度時靜默丟棄訊息。實測送出約 13,000 字，模型只收到 43 個 token | 長度是估算值，刻意高估，會少用一部分上下文 |
| 工具直接提供給模型，不透過統一的轉接工具 | 小樣本實測中，直接提供 4 次全部成功，透過轉接工具 5 次有 2 次回傳空白 | 工具越多，佔用的上下文越多 |
| 每次 MCP 操作各自建立連線 | 伺服器重新啟動後自動恢復，不需要重新連線的邏輯 | 每次多一次本機連線的時間 |
| 模型回傳空白時再問一次 | 小模型會在沒有錯誤的情況下回傳空白 | 發生時多一次模型呼叫 |
| `storage/` 的 JSON 檔上鎖後整檔替換，讀不懂就拒絕寫入 | 主程式與工具伺服器會同時修改同一個檔案；實測未上鎖時，30 筆同時寫入只留下 1 筆 | 檔案損壞時需要人工修復，期間不能新增記憶 |
| 長期記憶每次都由使用者按按鈕確認 | 記錯會影響之後的每次對話，而模型可能被網頁誘導；漏記的還能從對話紀錄搜尋 | 自己要求記住時也要多按一次；從 API 對話時不能記 |
| 搜尋對話時直接掃描檔案，不建索引，也不用向量檢索 | 虛構的 18,250 輪（每天 50 輪、一年）掃描一次約 0.2 秒；Claude Haiku 已能答對上面幾乎所有的測試題 | 用詞完全不同、模型又沒想到其他說法時會找不到 |
| 憑證在對話外輸入，也不提供給模型 | 模型拿到的內容可能經由按鈕、記憶或網址流出，提示詞與事後遮蔽都擋不住 | 要在 KeePassXC 新增；助理不能唸出忘記的密碼 |
| 用 KeePassXC 管理憑證，不自己做 | 保管所有密碼的程式需要長期維護與稽核 | 要另外安裝；讀取它的檔案需要 GPL-3.0 的 `pykeepass`，日後要為這個 repo 選授權條款時須相容 |
| 只打開使用者給過或搜尋到的網址，Telegram 訊息也不顯示網址預覽 | 網頁可能誘導模型把私人資料夾帶在網址裡送出去。用另一個模型檢查網頁也可能被騙，網址則由程式比對 | 網頁裡的連結要使用者貼回來才能開 |
| 網頁由沒有工具的模型讀完，助理只拿總結 | 分辨網頁裡的指令並不可靠，所以讓讀的人做不了事 | 每頁多一次模型呼叫；總結可能漏掉細節，要再問一次 |
| 自製工具在另一個容器執行，每次呼叫都是新的行程 | 模型寫的程式不能信任；同一個行程內的限制都能被 Python 程式自己繞過 | 每次呼叫多約 0.1 秒；工具不能連網、不能存檔 |
| 提醒因網路問題沒送出時，每分鐘重試 | 標成已送出的話，使用者永遠不會知道漏了一則 | 已送達但回應逾時或標記寫入失敗時，可能收到重複的提醒 |

## 已知限制

- **長期事實太多時，助理看不到較早的**：超過 1,500 字後，較早的不會帶進對話，助理也查不到，要用 `/memory` 自己看。
- **小模型可能謊報完成**：要求助理做它沒有工具的事（例如寄信）時，Qwen3 8B 有時會回答「已寄出」。在提示詞中明確禁止後，3 次實測仍出現 1 次。`/chat` 回應的 `tool_calls` 列出實際執行過的工具，以它為準。
- **程式只認得存好的憑證**：沒有放進 my-assistant 群組的密碼，程式認不出來也無法遮蔽，所以不要貼在對話裡。以文字以外的形式變造過的值（例如 Base64）也認不出來。
- **分享檔和它的密碼在同一台電腦**：能防止 `assistant.kdbx` 單獨外流，防不了已經能控制這台電腦的人。KeePassXC 裡其他的密碼不在這個檔案中。
- **失敗的回合可能缺少內容**：失敗時還不知道哪個字是密碼，所以只要訊息提到密碼、憑證或金鑰，就只保存步驟，不保存內容。
- **網頁內容可能影響模型**：助理只看得到網頁的總結，但總結仍可能被網頁裡的文字帶偏，搜尋結果的摘要則直接交給助理。它拿不到憑證的內容，連不到內部網路，也不能打開自己拼出來的網址，但仍可能給你錯誤的答案、把資料放進搜尋關鍵字，或建立你沒有要求的提醒。長期記憶要你按按鈕才會改變。
- **網頁裡的連結不會自動打開**：助理只開你在最近幾輪對話裡給過，或搜尋到的網址。要看其他連結時，請先檢查網址裡有沒有自己的資料，再貼給它。
- **部分網站讀不到**：助理讀取網頁時會表明自己是程式。有些網站會因此拒絕，例如實測維基百科回應 403。
- **製作工具時長時間斷線**：按鈕試 3 次都傳不到 Telegram 時不會再補送，要從 `GET /self-made-tools` 找到問題並回答，或重新要求一次。
- **本機的其他網頁可以呼叫 API**：API 擋掉外部網站的請求，但不擋 `localhost` 其他連接埠上的網頁。

## 測試

```bash
pip install pytest pytest-asyncio
pytest
```

測試以預先寫好的回覆取代模型，MCP 連線則使用測試中啟動的真實伺服器。`tests/sandbox` 需要 Docker，上面的指令會略過它，要另外執行：

```bash
docker compose -f tests/sandbox/docker-compose.yml run --build --rm tests
docker compose -f tests/sandbox/docker-compose.yml down -v
```

依賴宣告在 `pyproject.toml` 與 `my-tools/pyproject.toml`。修改後以 `requirements.txt` 開頭的指令重新鎖定版本。

## 疑難排解

- **「無法連線到模型服務」**：確認 Ollama 正在執行，且 `LLM_BASE_URL` 正確。Ollama 裝在 WSL 時，WSL 停止後它也會跟著停止。
- **「模型服務回傳 404」**：還沒有建立 `LLM_MODEL` 指定的模型，見「準備模型」。
- **助理忘記前面的對話**：用 `ollama ps` 確認 `CONTEXT` 不小於 `LLM_CONTEXT_TOKENS`。
- **外部工具不能用**：呼叫 `/skills` 查看 `unavailable_sources`，並在 `storage/debug.log` 搜尋 `[MCP]`。
- **想知道助理為什麼那樣回答**：開啟[對話檢視](#對話檢視)，展開那一則訊息。
- **助理重複之前的做法或回覆**：小模型容易照著舊對話做。在 Telegram 輸入 `/new` 重新開始。舊對話不會刪除，仍可在對話檢視頁查看。
- **查詢一則訊息用了哪些工具**：在 `storage/debug.log` 搜尋 `[Tool]`，或看 `/chat` 回應的 `tool_calls`。
- **Telegram 回覆「只提供給指定的使用者」**：把回覆中的編號填進 `TELEGRAM_ALLOWED_USER_IDS` 後重新啟動。
- **憑證不能用**：執行 `python scripts/credential.py list`，它會列出助理能用的憑證，以及不能用的原因。列得出來但助理沒有 `read_service` 工具時，執行 `docker compose up -d --build` 讓它拿到密碼。舊版用指令存在 `storage/credentials.json` 的憑證不會搬移，請在 KeePassXC 重新輸入，再刪除這個檔案和 `.env` 裡的 `CREDENTIAL_PRIVATE_KEY`。
- **檢查工具能否載入**：執行 `python scripts/diagnose_tools.py`。

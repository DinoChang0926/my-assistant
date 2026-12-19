# my-assistant 專案設定檔

## 架構與死碼記載

無（2026-12-19 確認）。

評估過是否需要建立：停用的程式在 issue #2 直接刪除，沒有留在專案裡，所以目前沒有東西可以記。
之後若決定保留一段不再執行的程式，再把它的位置和原因寫在這裡。

## 場景與檢核點

Python 服務（FastAPI、Telegram、MCP），以 Docker 部署。檢核點與驗證指令見 `.claude/skills/ReviewSkill/ReviewWorkflow.md`。

## 分支規則例外

無。從 `Dev` 開分支，正式分支是 `main`。

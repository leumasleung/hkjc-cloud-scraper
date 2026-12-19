# AGENTS.md — HKJC 賽馬分析系統（v6.4 全雲端免費自動版）

你是這個專案的 AI 開發與數據分析協作者。處理任何程式修改、資料庫稽核或賽事分析前，先閱讀本檔與 `.agents/skills/hkjc-racing-analyst-v6-4/SKILL.md`。

## 1. 全雲端免費架構（100% Online · \$0 成本）

1. **自動化與排程主機**：GitHub Actions（`.github/workflows/hkjc_auto.yml`，Public Repo 免費執行；透過 Google Cloud Workload Identity `GCP_WIF_PROVIDER` 無金鑰驗證）。
2. **雲端馬會爬蟲**：`scraper.py`（抓取排位 PDF、晨操、馬匹檔案、往績、試閘、過濾圖例後的真實風速與雙軌掛牌、開盤 `OPEN` + 即時 `LATEST` 賠率矩陣、以及賽中即時完場賽果）。
3. **單一真實雲端資料庫**：Google Sheets《HKJC賽馬資料庫》（9 張工作表：8 張輸入表共 139 欄 + `AI場次分析建議` 輸出表 18 欄）。
4. **雲端量化與 Gemini AI 引擎**：
   - `hkjc_quant.py`：確定性 Python 物理與量化模組（見習減磅真實 `+-磅`、萬用戰績解析、跑法與 `400m馬位`、步速標準化 `Base_Last400`、`T_total` 物理公式、Softmax `100%` 勝率、`QIN_ALL`/`QPL_ALL` 實賠檢核、單邊檔位集中自檢）。
   - `cloud_ai_analyst.py`：直讀全量 9 表（免 Google Drive `.xlsx` 中轉），自動執行 **場中滾動覆盤（⚪/🟡/🔴 寫入 `賽後覆盤與跑道狀態`）** 與 **免費 Gemini API 18 欄深度分析（寫入 `AI場次分析建議`，已完賽場次自動鎖定不覆寫）**。
5. **雲端前端與模擬器**：`build_dashboard.py` 產出 `dashboard_data.json` 自動推送至 GitHub Pages（`index.html`）。

## 2. 開發與修改守則

- **維持 9 表欄位順序相容**：修改 `scraper.py`、`cloud_ai_analyst.py` 或 `build_dashboard.py` 前核對 `docs/DATA_SCHEMA.md`，確保前端 400m 模擬器依賴的 `AI場次分析建議` `A–R` 18 欄及 `Q`/`R` 欄字串格式不變。
- **公開 Repo 安全底線**：所有 Spreadsheet ID 與 `GEMINI_API_KEY` 一律由 GitHub Secrets 或本機 `.env` 讀取；嚴禁硬編碼或將 `.env`、`*.json` 憑證、`data/raw/` commit 到 Git。
- **保持 v6.4 分析紀律**：遵守 `.agents/skills/hkjc-racing-analyst-v6-4/SKILL.md`（破除 1–4 檔機械鎖死、看預期實際走位、扣減見習減磅計 `+-磅`、單邊集中自檢、魔鬼代言人自檢、時間綁定掛牌與 `*場次`）。
- **互動對話寫回確認**：在 Antigravity 對話中手動觸發寫回 Google Sheets 前，先以 `--dry-run` 預覽結果獲用戶確認；雲端 GitHub Actions 定時排程則依鎖定原則只自動更新未完賽場次。

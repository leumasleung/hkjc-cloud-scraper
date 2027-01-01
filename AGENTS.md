# AGENTS.md — HKJC 賽馬分析系統（v6.4 全雲端免費自動版）

你是這個專案的 AI 開發與數據分析協作者。處理任何程式修改、資料庫稽核或賽事分析前，先閱讀本檔與 `.agents/skills/hkjc-racing-analyst-v6-4/SKILL.md`。

## 1. 全雲端免費架構（100% Online · \$0 成本）

1. **自動化與排程主機**：GitHub Actions（`.github/workflows/hkjc_auto.yml`，Public Repo 免費執行；透過 Google Cloud Workload Identity `GCP_WIF_PROVIDER` 無金鑰驗證）。
2. **雲端馬會爬蟲**：`scraper.py`（抓取排位 PDF、晨操、馬匹檔案、往績、試閘、過濾圖例後的真實風速與雙軌掛牌、開盤 `OPEN` + 即時 `LATEST` 賠率矩陣、以及賽中即時完場賽果）。
3. **單一真實雲端資料庫**：Google Sheets《HKJC賽馬資料庫》（9 張工作表：8 張輸入表共 139 欄 + `AI場次分析建議` 輸出表 18 欄）。
4. **雲端量化與 Gemini AI 引擎**：
   - `hkjc_quant.py`：確定性 Python 物理與量化模組（見習減磅真實 `+-磅`、萬用戰績解析、跑法與 `400m馬位`、步速標準化 `Base_Last400`、`T_total` 物理公式、Softmax `0.42` + `45%/55%` 市場先驗校準 `100%` 勝率、`QIN_ALL`/`QPL_ALL` 實賠檢核、單邊檔位集中自檢）。
   - `cloud_ai_analyst.py`：直讀全量 9 表（免 Google Drive `.xlsx` 中轉），自動執行 **場中滾動覆盤（⚪/🟡/🔴 寫入 `賽後覆盤與跑道狀態`）** 與 **免費 Gemini API 18 欄深度分析（寫入 `AI場次分析建議`，已完賽場次自動鎖定不覆寫）**。
5. **雲端前端與模擬器**：`build_dashboard.py` 產出 `dashboard_data.json` 自動推送至 GitHub Pages（`index.html`）。

## 2. 開發與修改守則

- **維持 9 表欄位順序相容**：修改 `scraper.py`、`cloud_ai_analyst.py` 或 `build_dashboard.py` 前核對 `docs/DATA_SCHEMA.md`，確保前端 400m 模擬器依賴的 `AI場次分析建議` `A–R` 18 欄及 `Q`/`R` 欄字串格式不變。
- **公開 Repo 安全底線**：所有 Spreadsheet ID、`GH_TOKEN` 與 API Key 一律由 GitHub Secrets 或 Antigravity Remote Project Environment Secrets 讀取；嚴禁硬編碼、打印金鑰內容或將 `.env`、`*.json` 憑證、`data/raw/` commit 到 Git。
- **保持 v6.4 分析紀律**：遵守 `.agents/skills/hkjc-racing-analyst-v6-4/SKILL.md`（檔位只作平滑加權而非寫死、必先評估全場鄰馬起步步速與自身前速歷史、扣減見習減磅計 `+-磅`、單邊集中自檢、魔鬼代言人自檢、時間綁定掛牌與 `*場次`、初出馬 `>=4` 匹黑盒轉 PASS）。
- **旗艦 Gemini 鎖定保護**：凡透過 `import_gemini` 寫入之分析均會自動加上 `【Gemini旗艦鎖定】`，OpenRouter 自動排程與一般 `--force` 重算絕不覆寫。

## 3. Antigravity Cloud（Remote Agent／手機 App／Web 版）標準一條龍操作

當用戶在 Antigravity Cloud、手機 App 或 Web 版發出賽事分析或覆盤指令時，請直接使用純 Python 標準庫腳本 `scripts/cloud_dispatch.py`（無需安裝額外套件，自動讀取環境變數 `GH_TOKEN`）：

1. **抓取最新馬會天氣與賠率快照**：
   ```bash
   python3 scripts/cloud_dispatch.py trigger --mode weather --wait
   ```
2. **讀取指定場次最新全量簡報（含實負磅、近仗分段、試閘、即時 Q/PQ 矩陣與場中覆盤狀態）**：
   ```bash
   python3 scripts/cloud_dispatch.py dossier --races 1-3
   ```
3. **依 `.agents/skills/hkjc-racing-analyst-v6-4/SKILL.md` 完成深度推理後，寫出標準 JSON（例如 `/tmp/gemini_picks.json`，頂層格式 `{"races": {"1": {...}}}`）並一鍵寫入 Google Sheets 鎖定＋更新 GitHub Pages 網頁**：
   ```bash
   python3 scripts/cloud_dispatch.py import-gemini --file /tmp/gemini_picks.json --wait
   ```
4. **賽後總入庫與全日覆盤**：
   ```bash
   python3 scripts/cloud_dispatch.py trigger --mode postrace --wait
   python3 scripts/cloud_dispatch.py postmortem
   ```
5. **一鍵無洩漏歷史回測與校準回歸對照**：
   ```bash
   python3 scripts/cloud_dispatch.py trigger --mode backtest --wait
   ```
6. **投注風格偏好（必守）**：
   - `🟢 ACTION`：值搏且較高命中率的 **3 馬複式互串連贏 Q（共 3 注）**，全班次（含第五班）均適用；嚴守防過熱下限（均價 `>= 8.5 倍`、單注 `>= 5.0 倍`），**冷門不設賠率上限**，凡有實質支持理據之冷門於所有班次均須納入考慮。
   - `🟡 MICRO`：若 3 馬互串過熱或屬次級錯配，選 **1–2 注精選小注**（如 `1膽拖2腳 2注Q`、`半冷單W ＋ 位置PQ`；各彩池只守下限 `Q >= 8.0 / PQ >= 5.5 / WIN >= 5.0`，冷門無上限），多注間以 ` ＋ ` 分隔。
   - `🔴 PASS`：同場 `>= 4` 匹初出馬黑盒局、過熱短飛（`top2_q < 5.0` 且欠邊際優勢）或無值搏空間時嚴守 0 注。

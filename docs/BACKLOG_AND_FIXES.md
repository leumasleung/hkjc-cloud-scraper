# 待辦與修復清單（BACKLOG_AND_FIXES.md）

> 按「對實戰準確度與系統穩定度的影響」排優先級（`P0 > P1 > P2`）。

## P0｜立即執行（接通流程＋防止錯誤數據分析）

1. **接通並實測 `HKJC_當日分析包.xlsx` 覆寫流程**
   - `.github/workflows/export_daily_pack.yml` 已對齊現有 Workload Identity Federation（`GCP_WIF_PROVIDER` + `GOOGLE_SHEET_ID`），僅需在 GitHub Secrets 新增 `HKJC_PACK_FILE_ID`（對應 Drive 上 2026-12-18 上傳的空白佔位檔），並確認該 Drive 檔案已分享給 `hkjc-bot@project-03f378b6-279e-41df-9f3.iam.gserviceaccount.com` 具編輯權限。
   - 手動執行 `.github/workflows/export_daily_pack.yml`，驗證 `精簡包資訊` 分頁筆數與健檢提醒，以及確定不留舊賽日資料。
   - 同時決定是否解除註解 `workflow_run`，接在 `HKJC 賽馬資料庫雲端全自動抓取與儀表板更新` 成功後自動執行。
2. **打通本機直讀管道（`scripts/read_hkjc_sheets_local.py`）**
   - 本機安裝 Python + Git，設定 `.env` 後執行一次，確認成功拉下 9 表全量 CSV 到 `data/raw/`（不再受網頁端 2 列預覽限制）。
3. **補寫 2026/12/16 跑馬地 9 場覆盤至 `賽後覆盤與跑道狀態`**
   - 依據 `docs/POSTMORTEM_20261216_HV.md` 產出覆盤列並確認寫回，補齊斷層。
4. **停用舊版 Gemini 技能 `賽事深度分析師v6-2-雲端版`**
   - 避免日後混用或誤觸發舊邏輯。

## P1｜上游爬蟲修復（`scraper.py`）

1. **賠率快照保留歷史（停止覆寫）** — 對應 `scraper.py` `scrape_race_odds_snapshot()` / `capture_all_races_odds()`（L300–L458）
   - 目前 `賠率走勢與彩池快照` 覆寫同一場次只留 1 列，`J:熱門變動與落飛提示` 會失去前值對比並顯示「賠率平穩」。
   - 目標：改為 append 模式（以 `賽日 + 場次 + 時間戳` 當 `odds_uid`），或另存開盤基準快照供比對真錢落飛。
2. **修正混跑日氣象與完整移欄文字** — 對應 `scraper.py` `scrape_windtracker_snapshot()` / `extract_track_detail()` / `parse_racecard_page()` / `run_weather()`（L627–L950、L1564–L1591）
   - 2026/12/20 沙田混跑日 `天氣與跑道監測` 只抓到全天候跑道（`草地掛牌: --`）。需支援草地 + 泥地雙軌同時寫入。
   - `跑道及天氣備註` 與 `當日排位與晨操` 應保留完整欄位文字（如 `C 賽道－向後移欄`、`C+3 賽道－向後移欄`、`NA/NB`）。
3. **統一 `馬匹檔案` 欄位格式與補空值** — 對應 `scraper.py` `fetch_horse_profile_runs_and_trials()`（L1041–L1150）
   - 修正 `9-7-9-61` vs `44(1-3-6-5-29)` vs 單一總次數整數（如 `48`、`10`）混用問題；排查部分馬匹 `P–Y` 欄留空。
4. **檢查 `跑道標準與紀錄時間` `G–L` 欄空白問題** — 對應 `scraper.py` `scrape_course_standards_and_records()`（L474–L625）
   - 確認能否從 HKJC 官方分段頁面補齊 `K:標準末400秒數` 與 `I/J` 早／中段；若官方無公開值，可考慮由 `歷季賽績庫` 同馬場同途程同班次好地中位數另建參考欄。

## P2｜模型與 SKILL 升級（v6.3 → v6.4）

詳見 `.agents/skills/hkjc-racing-analyst-v6-3/SKILL_v6_4_PENDING_PATCHES.md`，重點包括：

- `+-磅` 動態計算與見習減磅陷阱修復（強制從 `M:負磅` 扣減 `N:騎師` 標示之減磅再比 `R:實際負磅`）。
- 加入全量讀取確認閘門與兩階段寫回確認。
- 補齊漏用欄位（地質戰績 `Q–W`、同程／同場同程／同級別 `T–V`、原排檔 vs 實質檔位、`S:沿途走位`、`W:往績配備`、`H:試閘配備`、`I:測濕讀數`、`M:點位風速`、班次升降）。
- 步速與 `Base_Last400` 客觀化（去除慢步速假快偏差；明確化 `400m馬位` 推導與 `T_total -> AI勝率%` 換算，防重複扣分）。
- 擴充 `賽後覆盤與跑道狀態` 結構化欄位（獨立出 `置信度`、`適用場次範圍`、`壓地/轉風備註`，並同步更新 `build_dashboard.py`）。
- 統一 `MICRO` 注數與 `ACTION` 單注最低賠率底線。
- 用 2026/12/13 與 2026/12/16 實戰數據建立離線 Python 回測腳本。

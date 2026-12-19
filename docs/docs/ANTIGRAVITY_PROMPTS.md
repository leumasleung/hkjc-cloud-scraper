# Antigravity 專用標準指令集（可直接複製貼上）

## 指令 1｜首次 Onboarding（打開 Repo 後第一句貼上）

```text
請先完整閱讀根目錄的 AGENTS.md，以及 docs/PROJECT_CONTEXT.md、docs/DATA_SCHEMA.md、docs/BACKLOG_AND_FIXES.md、docs/POSTMORTEM_20261216_HV.md 與 .agents/skills/hkjc-racing-analyst-v6-3/SKILL.md，再掃描本 Repo 現有的全部程式與 .github/workflows/ 檔案結構。
暫時不要修改任何檔案或寫入 Google Sheets。請用中文簡潔回報：
1. 你識別到的現有爬蟲／workflow 檔案，以及與 BACKLOG_AND_FIXES.md 的對應位置
2. 哪些環境變數／Secrets 還需要我本機設定
3. 建議的 P0 → P1 → P2 執行順序與第一步要做什麼
```

## 指令 2｜排查並修正上游爬蟲 Bug（P1）

```text
請檢查本 Repo 負責寫入 Google Sheets《HKJC賽馬資料庫》的爬蟲腳本（scraper.py），針對 docs/BACKLOG_AND_FIXES.md 中 P1 的 4 個問題提出修改方案（先唯讀出 diff 計劃，等我確認後才改碼）：
1. 賠率走勢與彩池快照保留歷史快照不覆寫（修復落飛偵測）
2. 天氣與跑道監測支援混跑日（沙田草地 + 全天候雙軌）並保留完整欄位文字（含「向後移欄」）
3. 統一 馬匹檔案 戰績欄格式（統一為 總次數(冠-亞-季-殿-未入) 或另開相容解析），並檢查部分馬匹 P–Y 欄留空原因
4. 檢查 跑道標準與紀錄時間 G–L 欄（尤其 K 欄標準末400秒數）抓取不到之原因
```

## 指令 3｜將 v6.3 升級實作為 v6.4（修補邏輯漏洞）

```text
請對照 .agents/skills/hkjc-racing-analyst-v6-3/SKILL.md 與 SKILL_v6_4_PENDING_PATCHES.md，幫我建立新版本 .agents/skills/hkjc-racing-analyst-v6-4/SKILL.md（保留 v6-3 舊檔供對照），並寫一個獨立的 Python 量化輔助模組 scripts/hkjc_analyzer.py 去計算見習減磅後 +-磅、領放傾向、步速標準化末400秒、T_total 與 AI勝率% 映射及 Q/PQ 賠率矩陣檢核。先輸出修改設計與公式讓我確認。
```

## 指令 4｜賽日分析（本地直讀全量 9 表 → 兩階段寫回）

```text
請先執行 python scripts/read_hkjc_sheets_local.py 拉取最新全量 9 表資料至 data/raw/，確認每張表筆數正確（絕不使用 2 列樣本）。
接著嚴格依照 .agents/skills/hkjc-racing-analyst-v6-3/SKILL.md 分析【日期：YYYY/MM/DD】【第 X 至 Y 場】。
先只在對話輸出完整分析報告、單邊集中自檢、魔鬼代言人自檢與 18 欄明細預覽，待我回覆「確認寫入」後才 upsert 回《HKJC賽馬資料庫》的 AI場次分析建議 工作表。
```

## 指令 5｜場中滾動覆盤（完場 R3/R4 後或遇壓地／轉風向）

```text
剛完場【第 X 場／R1–R4】，以下是官方結果與補充跑道資訊（或請你配合 data/raw/ 最新氣象）：
<貼上賽果／名次／檔位／沿途走位／壓地或轉風資訊>
請依照 .agents/skills/hkjc-racing-analyst-v6-3/SKILL.md 第四章「場中滾動覆盤 5 步流程」判讀橫向跑線、縱向步速、環境漂移，並判定三級置信度（⚪ / 🟡 / 🔴）與適用場次範圍。先預覽將寫入 賽後覆盤與跑道狀態 的 8 欄紀錄，待我確認後才寫回，並提示下一批場次需調整哪些權重。
```

## 指令 6｜建立 2026/12/13 與 2026/12/16 離線回測

```text
請使用 data/raw/ 的真實歷史資料與 docs/POSTMORTEM_20261216_HV.md 的賽果，寫一個離線 Python 回測腳本比較「v6-2 舊權重（硬鎖 1–4 檔）」vs「v6-4 新權重（條件式傾向 + +-磅 + 場中覆盤）」在 AI#1/AI#2/Top3 命中率與模擬 ROI 上的差異，重點檢查有否過度擬合單一賽日。
```

from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
import os
import re
import time
from datetime import datetime, timezone, timedelta

import google.auth
import gspread
from gspread.utils import rowcol_to_a1
from pypdf import PdfReader
import requests
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

HKT = timezone(timedelta(hours=8))

# 預設保留近 3 個馬季標籤（確保季初亦涵蓋至少 2 個完整馬季）；設為 0 則抓取全生涯
SEASONS_TO_KEEP = int(os.environ.get("SEASONS_TO_KEEP", "3"))
# 每次執行最多補抓幾個缺漏賽果URL/競賽事件/末段時間的歷史賽日（由最新往舊補，防超過 15 分鐘上限）
MAX_HIST_DATES_PER_RUN = int(os.environ.get("MAX_HIST_DATES", "18"))
# 設為 "1" 可強制重抓今日已更新過的馬匹檔案
FORCE_REFRESH = os.environ.get("FORCE_REFRESH", "0") == "1"
# 設為 "1"（手動執行時）忽略開賽前2小時時間窗限制，立即抓取一次天氣與賠率
FORCE_WEATHER = os.environ.get("FORCE_WEATHER", "0") == "1"
# 設為 "1" 可強制重新抓取跑道標準與紀錄時間
FORCE_COURSE_TIME = os.environ.get("FORCE_COURSE_TIME", "0") == "1"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
}

# 正規化 9 表架構（全表支援跨賽日安全累積與自動欄位遷移）
SCHEMAS = {
    "馬匹檔案": [
        "horse_id", "烙號", "馬名", "英文名", "進口類別(PP/PPG)", "出生地/馬齡",
        "性別毛色", "父系", "母系", "外祖父", "練馬師", "現時評分", "季初評分",
        "進口前賽績", "本會總賽績", "本季賽績", "沙田戰績", "谷草戰績", "泥地戰績",
        "快地戰績", "好地戰績", "黏地戰績", "軟爛地戰績", "久休復出戰績", "頭馬摘要(Wins)",
        "馬匹URL", "更新時間"
    ],
    "當日排位與晨操": [
        "card_uid", "賽日", "場次", "馬場欄位", "途程", "班次", "馬號", "horse_id", "烙號", "馬名",
        "原排檔", "實質檔位", "負磅", "騎師", "配備",
        "晨操14日快操", "騎師親試", "特別因素", "獸醫摘要",
        "同程戰績", "同場同程戰績", "同級別戰績", "同騎戰績", "同騎練戰績"
    ],
    "歷季賽績庫": [
        "run_uid", "horse_id", "烙號", "馬名", "馬季", "場次", "日期", "名次",
        "馬場跑道", "途程", "掛牌", "班次", "檔位", "評分", "騎師", "頭馬距離",
        "獨贏賠率", "實際負磅", "沿途走位", "完成時間", "完賽秒數", "排位體重", "配備",
        "末400秒數", "末200秒數", "餘勢加速差", "同場末400排名", "賽果URL", "競賽事件/備註"
    ],
    "試閘明細庫": [
        "trial_uid", "horse_id", "烙號", "馬名", "試閘日期",
        "場地與跑道", "試閘詳情(組別/騎師/途程/時間)", "配備", "資料來源"
    ],
    "天氣與跑道監測": [
        "weather_uid", "賽日", "馬場", "擷取時間(HKT)", "距首場開賽(分鐘)",
        "草地掛牌", "泥地掛牌", "硬度指數(Penetrometer)", "草地水份/測濕讀數",
        "降雨量與天氣", "直路風向風速", "風力強度分級", "各點位風速明細", "跑道及天氣備註"
    ],
    "賠率走勢與彩池快照": [
        "odds_uid", "賽日", "場次", "馬場", "擷取時間(HKT)", "距首場開賽(分鐘)",
        "獨贏賠率(WIN)", "位置賠率(PLA)", "前3熱門(獨贏)", "熱門變動與落飛提示",
        "連贏熱門前15(QIN)", "連贏完整矩陣(QIN_ALL)",
        "位置Q熱門前15(QPL)", "位置Q完整矩陣(QPL_ALL)", "來源URL"
    ],
    "跑道標準與紀錄時間": [
        "course_time_uid", "馬場跑道", "途程", "班次", "標準時間", "標準完賽秒數",
        "班次紀錄時間", "紀錄完賽秒數", "標準早段分段", "標準800-400秒數",
        "標準末400秒數", "完整分段參考", "更新時間"
    ],
    "AI場次分析建議": [
        "ai_uid", "賽日", "場次", "更新時間(HKT)", "出擊判定", "判定標籤",
        "場地幾何標籤", "步速預判標籤", "觸發劇本", "建議投注陣式", "建議投注組合",
        "彩池數學與實賠檢核", "動態PQ開關", "核心推演理據", "魔鬼代言人自檢", "焦點馬定位明細",
        "AI勝率排名明細", "最後400米走位推演"
    ],
    "賽後覆盤與跑道狀態": [
        "賽日", "場次", "馬場欄位", "掛牌", "實測黃金跑線", "實測步速傾向", "劇本3覆蓋", "注碼陣式檢討"
    ]
}


def create_http_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12, max_retries=2)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def safe_write_sheet(ws, rows: list, chunk_size: int = 2000):
    if not rows:
        return

    new_row_cnt = len(rows)
    new_col_cnt = len(rows[0])

    old_row_cnt = ws.row_count
    old_col_cnt = ws.col_count
    if old_row_cnt < new_row_cnt or old_col_cnt < new_col_cnt:
        ws.resize(rows=max(old_row_cnt, new_row_cnt + 200), cols=max(old_col_cnt, new_col_cnt))

    for start in range(0, new_row_cnt, chunk_size):
        batch = rows[start:start + chunk_size]
        end_row = start + len(batch)
        start_a1 = rowcol_to_a1(start + 1, 1)
        end_a1 = rowcol_to_a1(end_row, new_col_cnt)
        ws.update(values=batch, range_name=f"{start_a1}:{end_a1}")

    clear_ranges = []
    if old_row_cnt > new_row_cnt:
        clear_ranges.append(
            f"{rowcol_to_a1(new_row_cnt + 1, 1)}:{rowcol_to_a1(old_row_cnt, max(old_col_cnt, new_col_cnt))}"
        )
    if old_col_cnt > new_col_cnt:
        clear_ranges.append(
            f"{rowcol_to_a1(1, new_col_cnt + 1)}:{rowcol_to_a1(new_row_cnt, old_col_cnt)}"
        )
    if clear_ranges:
        ws.batch_clear(clear_ranges)


def migrate_sheet_by_header(ws, target_headers: list):
    all_values = ws.get_all_values()
    if not all_values:
        safe_write_sheet(ws, [target_headers])
        return

    old_headers = all_values[0]
    if old_headers == target_headers:
        return

    old_idx_map = {h.strip(): idx for idx, h in enumerate(old_headers) if h.strip()}
    migrated = [target_headers]
    for row in all_values[1:]:
        if not any(cell.strip() for cell in row):
            continue
        new_row = []
        for h in target_headers:
            oi = old_idx_map.get(h)
            if oi is not None and oi < len(row):
                new_row.append(row[oi])
            else:
                new_row.append("")
        if ws.title == "當日排位與晨操" and not new_row[0]:
            rd = new_row[1].replace("/", "").replace("-", "")
            rn = new_row[2]
            bn = new_row[8]
            if rd and rn and bn:
                new_row[0] = f"{rd}_R{rn}_{bn}"
        migrated.append(new_row)

    print(f"自動遷移工作表「{ws.title}」欄位結構（保留 {len(migrated) - 1} 筆舊資料）。")
    safe_write_sheet(ws, migrated)


def connect_sheets():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds, _ = google.auth.default(scopes=scopes)
    gc = gspread.authorize(creds)
    ss = gc.open_by_key(os.environ["GOOGLE_SHEET_ID"].strip())

    existing_titles = {ws.title: ws for ws in ss.worksheets()}

    if "歷季賽績庫" not in existing_titles and "近6場往績" in existing_titles:
        ws_old = existing_titles.pop("近6場往績")
        ws_old.update_title("歷季賽績庫")
        existing_titles["歷季賽績庫"] = ws_old

    for title, headers in SCHEMAS.items():
        if title not in existing_titles:
            ws = ss.add_worksheet(title=title, rows=2000, cols=len(headers))
            safe_write_sheet(ws, [headers])
        else:
            migrate_sheet_by_header(existing_titles[title], headers)
    return ss


def time_str_to_seconds(t_str: str):
    if not t_str or t_str.strip() in ("-", "---"):
        return ""
    parts = re.split(r"[:.]", t_str.strip())
    try:
        if len(parts) == 3:
            return round(int(parts[0]) * 60 + int(parts[1]) + int(parts[2]) / 100.0, 2)
    except ValueError:
        pass
    return ""


def parse_int(val: str):
    try:
        return int(re.sub(r"[^\d-]", "", str(val)))
    except (ValueError, TypeError):
        return ""


def normalize_dmy_to_ymd(d_str: str) -> str:
    s = d_str.strip()
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def safe_goto(page, url: str, wait_table_ms: int = 3500):
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_selector("table", timeout=wait_table_ms)
    except Exception:
        pass
    page.wait_for_timeout(600)


def detect_active_meeting(page):
    """每日自動偵測最新活躍賽日（不限星期幾、不限沙田或谷草）與第 1 場開跑時間"""
    safe_goto(page, "https://racing.hkjc.com/zh-hk/local/information/racecard", wait_table_ms=12000)
    html = page.content()
    soup = BeautifulSoup(html, "html.parser")
    full_text = soup.get_text(" ", strip=True)
    combined = page.url + "\n" + html

    date_match = re.search(r"racedate=(\d{4}/\d{2}/\d{2})", combined)
    course_match = re.search(r"Racecourse=(ST|HV)", combined, re.I)
    race_nos = [int(x) for x in re.findall(r"RaceNo=(\d+)", combined)]

    env_date = os.environ.get("RACE_DATE", "").strip().replace("-", "/")
    r_date = env_date or (date_match.group(1) if date_match else "")
    r_course = os.environ.get("RACECOURSE", "").strip().upper() or (
        course_match.group(1).upper() if course_match else "ST"
    )
    max_race = max(race_nos) if race_nos else 10

    r1_dt = None
    if r_date:
        m_zone = re.search(r"第\s*1\s*場(.{0,250})", full_text)
        search_txt = m_zone.group(1) if m_zone else full_text[:600]
        m_time = re.search(r"\b((?:1[0-9]|2[0-3]):[0-5]\d)\b", search_txt)
        if m_time:
            try:
                dt_naive = datetime.strptime(f"{r_date} {m_time.group(1)}", "%Y/%m/%d %H:%M")
                r1_dt = dt_naive.replace(tzinfo=HKT)
            except ValueError:
                pass

    return r_date, r_course, max_race, r1_dt


# ==========================================
# 1. 獨贏 / 位置 / 連贏 / 位置Q 賠率抓取模組
# ==========================================

def _extract_pools_recursive(obj, pools_acc: dict):
    """遞迴掃描 HKJC GraphQL JSON 回應中的 pmPools (WIN / PLA / QIN / QPL)"""
    if isinstance(obj, dict):
        o_type = obj.get("oddsType")
        nodes = obj.get("oddsNodes")
        if o_type in ("WIN", "PLA", "QIN", "QPL") and isinstance(nodes, list):
            target_dict = pools_acc.setdefault(o_type, {})
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                comb = str(node.get("combString", "")).strip()
                val_raw = node.get("oddsValue")
                if not comb or val_raw in (None, "", "SCR", "---", "-"):
                    continue
                try:
                    val_f = float(val_raw)
                    if val_f > 0:
                        # 標準化組合鍵：單號轉整數字串 "1"，雙號依小到大排序 "1-3"
                        parts = [str(int(p)) for p in re.findall(r"\d+", comb)]
                        if len(parts) == 1:
                            target_dict[parts[0]] = val_f
                        elif len(parts) == 2:
                            p_sorted = sorted(parts, key=int)
                            target_dict[f"{p_sorted[0]}-{p_sorted[1]}"] = val_f
                except (ValueError, TypeError):
                    continue
        for v in obj.values():
            _extract_pools_recursive(v, pools_acc)
    elif isinstance(obj, list):
        for item in obj:
            _extract_pools_recursive(item, pools_acc)


def _format_odds_val(v: float) -> str:
    return f"{v:.1f}" if v < 100 else f"{int(round(v))}"


def scrape_race_odds_snapshot(page, race_date: str, racecourse: str, race_no: int, r1_dt=None, prev_win_map: dict = None):
    """
    開啟 https://bet.hkjc.com/ch/racing/wpq/{YYYY-MM-DD}/{ST|HV}/{RaceNo}
    透過攔截 GraphQL JSON（輔以 wp 頁面與 DOM 備援）一次取得：
    獨贏 (WIN)、位置 (PLA)、連贏 (QIN)、位置Q (QPL) 完整賠率與落飛異動。
    """
    date_hyphen = race_date.replace("/", "-")
    wpq_url = f"https://bet.hkjc.com/ch/racing/wpq/{date_hyphen}/{racecourse}/{race_no}"
    wp_url = f"https://bet.hkjc.com/ch/racing/wp/{date_hyphen}/{racecourse}/{race_no}"

    pools_acc = {"WIN": {}, "PLA": {}, "QIN": {}, "QPL": {}}

    def handle_response(resp):
        if "graphql" in resp.url.lower() and resp.status == 200:
            try:
                data = resp.json()
                _extract_pools_recursive(data, pools_acc)
            except Exception:
                pass

    page.on("response", handle_response)
    try:
        page.goto(wpq_url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(2200)

        # 若 wpq 頁面未順帶載入 WIN/PLA，補開一次 wp 頁面觸發 GraphQL
        if not pools_acc["WIN"] or not pools_acc["PLA"]:
            page.goto(wp_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1600)
    except Exception as e:
        print(f"第 {race_no} 場賠率頁面載入異常: {e}")
    finally:
        try:
            page.remove_listener("response", handle_response)
        except Exception:
            pass

    win_map = pools_acc["WIN"]
    pla_map = pools_acc["PLA"]
    qin_map = pools_acc["QIN"]
    qpl_map = pools_acc["QPL"]

    if not win_map and not qin_map:
        return None

    now_hkt = datetime.now(HKT)
    yyyymmdd = race_date.replace("/", "").replace("-", "")
    odds_uid = f"{yyyymmdd}_R{race_no}_{now_hkt.strftime('%H%M')}"
    capture_str = now_hkt.strftime("%Y-%m-%d %H:%M")
    mins_to_r1 = int(round((r1_dt - now_hkt).total_seconds() / 60.0)) if r1_dt else ""

    # 1. 獨贏 & 位置格式化
    sorted_horses = sorted(set(win_map.keys()) | set(pla_map.keys()), key=int)
    win_str = " | ".join(f"{h}:{_format_odds_val(win_map[h])}" for h in sorted_horses if h in win_map)
    pla_str = " | ".join(f"{h}:{_format_odds_val(pla_map[h])}" for h in sorted_horses if h in pla_map)

    # 2. 前 3 熱門（獨贏）
    top3_win = sorted(win_map.items(), key=lambda kv: kv[1])[:3]
    top3_str = " / ".join(f"{h}號({_format_odds_val(v)}倍)" for h, v in top3_win) if top3_win else ""

    # 3. 熱門變動與落飛提示（對比同賽日上一筆快照）
    steam_alerts = []
    if prev_win_map and win_map:
        for h in sorted(win_map.keys(), key=int):
            if h in prev_win_map and prev_win_map[h] > 0:
                old_v = prev_win_map[h]
                new_v = win_map[h]
                pct = (new_v - old_v) / old_v * 100.0
                if pct <= -18.0 and new_v <= 30.0:
                    steam_alerts.append(
                        f"🔥落飛:{h}號({_format_odds_val(old_v)}→{_format_odds_val(new_v)}, {int(round(pct))}%)"
                    )
                elif pct >= 25.0 and old_v <= 20.0:
                    steam_alerts.append(
                        f"⬆️回飛:{h}號({_format_odds_val(old_v)}→{_format_odds_val(new_v)}, +{int(round(pct))}%)"
                    )
    steam_str = " | ".join(steam_alerts) if steam_alerts else ("基準快照(無前值對比)" if not prev_win_map else "賠率平穩(無顯著異動)")

    # 4. 連贏 (QIN) 熱門前 15 + 完整矩陣
    def pair_sort_key(kv):
        a, b = kv[0].split("-")
        return (int(a), int(b))

    qin_by_odds = sorted(qin_map.items(), key=lambda kv: kv[1])
    qin_top15_str = " | ".join(f"{k}:{_format_odds_val(v)}" for k, v in qin_by_odds[:15])
    qin_all_str = " | ".join(f"{k}:{_format_odds_val(v)}" for k, v in sorted(qin_map.items(), key=pair_sort_key))

    # 5. 位置Q (QPL) 熱門前 15 + 完整矩陣
    qpl_by_odds = sorted(qpl_map.items(), key=lambda kv: kv[1])
    qpl_top15_str = " | ".join(f"{k}:{_format_odds_val(v)}" for k, v in qpl_by_odds[:15])
    qpl_all_str = " | ".join(f"{k}:{_format_odds_val(v)}" for k, v in sorted(qpl_map.items(), key=pair_sort_key))

    return [
        odds_uid, race_date, race_no, racecourse, capture_str, mins_to_r1,
        win_str, pla_str, top3_str, steam_str,
        qin_top15_str, qin_all_str,
        qpl_top15_str, qpl_all_str, wpq_url
    ]


def odds_sort_key(row):
    """按 賽日降冪、場次升冪、擷取時間降冪 排列，確保最新賽日置頂"""
    dt = str(row[1]) if len(row) > 1 else ""
    ts = str(row[4]) if len(row) > 4 else ""
    try:
        rno = int(row[2])
    except (ValueError, TypeError):
        rno = 99
    inv_dt = "".join(chr(255 - ord(c)) for c in dt) if dt else "\xff"
    inv_ts = "".join(chr(255 - ord(c)) for c in ts) if ts else "\xff"
    return (inv_dt, rno, inv_ts)


def parse_win_map_from_cell(cell_str: str) -> dict:
    res = {}
    for part in str(cell_str).split("|"):
        if ":" in part:
            k, v = part.split(":", 1)
            try:
                res[k.strip()] = float(v.strip())
            except ValueError:
                pass
    return res


def capture_all_races_odds(ss, page, race_date: str, racecourse: str, max_race: int, r1_dt=None):
    """批量抓取整日所有場次的 獨贏、位置、連贏、位置Q 賠率並以「每賽日每場最新 1 筆」覆蓋寫入《賠率走勢與彩池快照》"""
    ws_odds = ss.worksheet("賠率走勢與彩池快照")
    existing = ws_odds.get_all_values()[1:]

    # 找出當日各場次目前試算表內既有的最新一筆快照，作為覆蓋前落飛對比基準
    prev_by_race = {}  # rno -> (ts, win_map)
    for r in existing:
        if len(r) >= 7 and str(r[1]).strip() == race_date:
            try:
                rno = int(r[2])
            except (ValueError, TypeError):
                continue
            ts = str(r[4]).strip()
            if rno not in prev_by_race or ts >= prev_by_race[rno][0]:
                prev_by_race[rno] = (ts, parse_win_map_from_cell(r[6]))

    new_rows = []
    for r_no in range(1, max_race + 1):
        prev_map = prev_by_race[r_no][1] if r_no in prev_by_race else None
        row = scrape_race_odds_snapshot(page, race_date, racecourse, r_no, r1_dt, prev_map)
        if row:
            new_rows.append(row)

    if new_rows:
        # 依複合鍵 (賽日=col 1, 場次=col 2) 覆蓋寫入，每個賽日每場僅保留最新 1 筆快照
        upsert_sheet_rows_by_composite_key(ws_odds, (1, 2), new_rows, sort_fn=odds_sort_key, preserve_nonempty=False)
        print(f"彩池賠率快照覆蓋更新完成：共 {len(new_rows)}/{max_race} 場（每賽日每場僅保留最新 1 筆）。")
    else:
        print(f"賽日 {race_date} 彩池尚未開售或暫無賠率數據。")


# ==========================================
# 2. 跑道標準時間、班次紀錄與參考分段模組
# ==========================================

def normalize_class_label(raw_cls: str) -> str:
    s = raw_cls.strip()
    mapping = {
        "1": "第一班", "第一班": "第一班",
        "2": "第二班", "第二班": "第二班",
        "3": "第三班", "第三班": "第三班",
        "4": "第四班", "第四班": "第四班",
        "5": "第五班", "第五班": "第五班",
        "分級賽": "分級賽", "新馬賽": "新馬賽"
    }
    return mapping.get(s, s)


def scrape_course_standards_and_records(page) -> list:
    url = "https://racing.hkjc.com/zh-hk/local/page/racing-course-time#StandardSectional"
    safe_goto(page, url, wait_table_ms=10000)
    page.wait_for_timeout(1500)

    for tab_txt in ("跑道標準時間", "班次紀錄時間", "參考分段時間"):
        try:
            loc = page.locator(f"text={tab_txt}").first
            if loc.is_visible(timeout=1000):
                loc.click()
                page.wait_for_timeout(500)
        except Exception:
            pass

    soup = BeautifulSoup(page.content(), "html.parser")
    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M")
    records_map = {}

    def ensure_rec(trk: str, dist: str, cls: str):
        key = (trk, dist, cls)
        if key not in records_map:
            records_map[key] = {
                "std_time": "", "rec_time": "", "early_segs": "",
                "sec_800_400": "", "sec_last_400": "", "all_segs": ""
            }
        return records_map[key]

    matrix_tables = []
    for tbl in soup.find_all("table"):
        txt = tbl.get_text(" ", strip=True)
        if "沙田草地跑道" in txt and "跑馬地草地跑道" in txt and "分級賽" in txt:
            prev_text = ""
            prev_el = tbl.find_previous(["h1", "h2", "h3", "h4", "div", "p"])
            if prev_el:
                prev_text = prev_el.get_text(" ", strip=True)
            is_record = "班次紀錄" in prev_text or (len(matrix_tables) == 1 and "跑道標準" not in prev_text)
            matrix_tables.append((is_record, tbl))

    class_cols = ["分級賽", "第一班", "第二班", "第三班", "第四班", "第五班", "新馬賽"]
    for is_record, tbl in matrix_tables:
        current_track = ""
        for tr in tbl.find_all("tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
            if not tds or "分級賽" in tds:
                continue
            if tds[0] in ("沙田草地跑道", "跑馬地草地跑道", "沙田全天候跑道"):
                current_track = tds[0]
                rest = tds[1:]
            else:
                rest = tds
            if not current_track or len(rest) < 2 or not rest[0].isdigit():
                continue
            dist = rest[0]
            vals = rest[1:]
            for idx, cls in enumerate(class_cols):
                if idx < len(vals):
                    val = vals[idx].strip()
                    if val and val != "-":
                        rec = ensure_rec(current_track, dist, cls)
                        if is_record:
                            rec["rec_time"] = val
                        else:
                            rec["std_time"] = val

    current_sec_track = "沙田草地跑道"
    for el in soup.find_all(["h1", "h2", "h3", "h4", "div", "span", "table"]):
        if el.name != "table":
            t = el.get_text(" ", strip=True)
            if t in ("沙田草地跑道", "跑馬地草地跑道", "沙田全天候跑道"):
                current_sec_track = t
            continue

        trs = el.find_all("tr")
        if len(trs) < 2:
            continue
        hdrs = [c.get_text(" ", strip=True) for c in trs[0].find_all(["th", "td"])]
        if not any("400米-終點" in h for h in hdrs) or not any("標準時間" in h for h in hdrs):
            continue

        seg_headers = [h for h in hdrs[3:] if h]
        current_dist = ""
        for tr in trs[1:]:
            tds = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if not tds:
                continue
            if tds[0].isdigit():
                current_dist = tds[0]
                cls_raw = tds[1] if len(tds) > 1 else ""
                std_t = tds[2] if len(tds) > 2 else ""
                seg_vals = [x for x in tds[3:] if x]
            else:
                cls_raw = tds[0]
                std_t = tds[1] if len(tds) > 1 else ""
                seg_vals = [x for x in tds[2:] if x]

            cls = normalize_class_label(cls_raw)
            if not current_dist or not cls or std_t in ("", "-"):
                continue

            rec = ensure_rec(current_sec_track, current_dist, cls)
            if not rec["std_time"]:
                rec["std_time"] = std_t

            paired = []
            if len(seg_vals) >= len(seg_headers) and seg_headers:
                aligned_vals = seg_vals[-len(seg_headers):]
                for sh, sv in zip(seg_headers, aligned_vals):
                    if sv and sv != "-":
                        paired.append(f"{sh}:{sv}")
            else:
                for sv in seg_vals:
                    if sv and sv != "-":
                        paired.append(sv)

            if len(seg_vals) >= 1 and seg_vals[-1] != "-":
                rec["sec_last_400"] = seg_vals[-1]
            if len(seg_vals) >= 2 and seg_vals[-2] != "-":
                rec["sec_800_400"] = seg_vals[-2]
            if len(paired) > 2:
                rec["early_segs"] = " | ".join(paired[:-2])
            elif paired:
                rec["early_segs"] = paired[0]
            rec["all_segs"] = " | ".join(paired)

    track_code_map = {
        "沙田草地跑道": "ST_TURF",
        "跑馬地草地跑道": "HV_TURF",
        "沙田全天候跑道": "ST_AWT"
    }
    class_order = {"分級賽": 0, "第一班": 1, "第二班": 2, "第三班": 3, "第四班": 4, "第五班": 5, "新馬賽": 6}

    rows = []
    for (trk, dist, cls), info in sorted(
        records_map.items(),
        key=lambda kv: (kv[0][0], int(kv[0][1]), class_order.get(kv[0][2], 9))
    ):
        uid = f"{track_code_map.get(trk, trk)}_{dist}_{cls}"
        rows.append([
            uid, trk, int(dist), cls,
            info["std_time"], time_str_to_seconds(info["std_time"]),
            info["rec_time"], time_str_to_seconds(info["rec_time"]),
            info["early_segs"], info["sec_800_400"], info["sec_last_400"],
            info["all_segs"], now_str
        ])

    print(f"跑道標準與紀錄時間抓取完成：共 {len(rows)} 筆基準紀錄。")
    return rows


# ==========================================
# 3. 天氣與風向風速監測模組 (WindTracker)
# ==========================================

def scrape_windtracker_snapshot(page, race_date: str, racecourse: str, r1_dt=None) -> list:
    url = "https://racing.hkjc.com/zh-hk/local/info/windtracker"
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(2500)

    target_cn = "跑馬地" if racecourse == "HV" else "沙田"
    try:
        tab = page.locator(f"text={target_cn}").first
        if tab.is_visible(timeout=2000):
            tab.click()
            page.wait_for_timeout(1500)
    except Exception:
        pass

    soup = BeautifulSoup(page.content(), "html.parser")
    raw_text = soup.get_text("\n", strip=True)
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    flat_text = " ".join(lines)

    now_hkt = datetime.now(HKT)
    yyyymmdd = race_date.replace("/", "").replace("-", "")
    weather_uid = f"{yyyymmdd}_{now_hkt.strftime('%H%M')}_{racecourse}"
    capture_str = now_hkt.strftime("%Y-%m-%d %H:%M")

    mins_to_r1 = int(round((r1_dt - now_hkt).total_seconds() / 60.0)) if r1_dt else ""

    m_upd = re.search(r"最後更新\s*[：:]\s*([^\n]+)", raw_text)
    official_upd = m_upd.group(1).strip() if m_upd else ""

    m_rail = re.search(r'(草地\s*[,，\-－]?\s*["「『“\']?[ABC](?:\+[23])?["」』”\']?\s*賽道|全天候跑道)', flat_text)
    rail_info = m_rail.group(1).strip() if m_rail else ""

    turf_going, awt_going, penetrometer, moisture = "--", "--", "--", "--"

    m_turf = re.search(r"草地.{0,40}?場地\s*[：:]?\s*(好至快地|好地|好至黏地|黏地|軟地|重地|--)", flat_text)
    if m_turf:
        turf_going = m_turf.group(1)

    m_awt = re.search(r"全天候跑道.{0,40}?場地\s*[：:]?\s*(好地|濕慢|濕快|正常|--)", flat_text)
    if m_awt:
        awt_going = m_awt.group(1)

    m_pen = re.search(r"(?:度地儀指數|硬度計指數|硬度指數)\s*[：:]?\s*(\d+\.\d+|--)", flat_text)
    if m_pen:
        penetrometer = m_pen.group(1)

    m_mois = re.search(r"(?:水份|測濕|含水量)\s*[：:]?\s*(\d+(?:\.\d+)?%?|--)", flat_text)
    if m_mois:
        moisture = m_mois.group(1)

    m_temp = re.search(r"氣溫\s*[：:]?\s*(-?\d+(?:\.\d+)?\s*°?C)", flat_text)
    temp_str = m_temp.group(1).replace(" ", "") if m_temp else "--"

    m_hum = re.search(r"相對濕度\s*[：:]?\s*(\d+\s*%)", flat_text)
    hum_str = m_hum.group(1).replace(" ", "") if m_hum else "--"

    m_rain = re.search(r"(?:降雨量|雨量)\s*[：:]?\s*(\d+(?:\.\d+)?\s*(?:毫米|mm)|無雨|--)", flat_text)
    rain_str = m_rain.group(1) if m_rain else "無雨/未報"

    weather_summary = f"降雨:{rain_str}｜氣溫:{temp_str}｜濕度:{hum_str}"

    sector_details = []
    speeds = []
    gusts = []
    main_dir = ""

    dir_pattern = re.compile(r"(東北偏東|東北偏北|東南偏東|東南偏南|西南偏西|西南偏南|西北偏西|西北偏北|東北|東南|西南|西北|東風|南風|西風|北風|偏東|偏南|偏西|偏北)")
    for i, ln in enumerate(lines):
        window = " ".join(lines[max(0, i - 1):min(len(lines), i + 4)])
        if ("km/h" in ln.lower() or "公里" in ln) and len(ln) < 40:
            m_d = dir_pattern.search(window)
            d_txt = m_d.group(1) if m_d else ""
            if d_txt and not main_dir:
                main_dir = d_txt

            nums = [int(x) for x in re.findall(r"\b(\d{1,3})\b", window)]
            spd = nums[0] if nums else None
            gst = nums[1] if len(nums) > 1 else None
            if spd is not None and spd <= 150:
                speeds.append(spd)
            if gst is not None and gst <= 200:
                gusts.append(gst)

            m_loc = re.search(r"(\d{3,4}米[^\s]*|直路|對面直路|終點|轉彎|看台)", window)
            loc_txt = m_loc.group(1) if m_loc else f"測風點{len(sector_details)+1}"
            entry_str = f"{loc_txt}:{d_txt} {ln}"
            if entry_str not in sector_details:
                sector_details.append(entry_str)

    if not main_dir:
        m_d_any = dir_pattern.search(flat_text)
        main_dir = m_d_any.group(1) if m_d_any else "未標示"

    max_spd = max(speeds) if speeds else 0
    max_gst = max(gusts) if gusts else 0

    if max_spd or max_gst:
        straight_wind = f"{main_dir} 風速{max_spd}km/h" + (f" (陣風{max_gst}km/h)" if max_gst else "")
    else:
        straight_wind = f"{main_dir} (風速數值未更新)"

    if max_spd >= 15 or max_gst >= 25:
        wind_grade = "強風/清勁(顯著影響步速與遮擋)"
    elif max_spd >= 10 or max_gst >= 18:
        wind_grade = "和緩風(留意直路風向)"
    else:
        wind_grade = "微風(影響輕微)"

    notes_parts = []
    if rail_info:
        notes_parts.append(f"賽道:{rail_info}")
    if official_upd:
        notes_parts.append(f"馬會更新:{official_upd}")
    notes_parts.append("來源:HKJC WindTracker")

    return [
        weather_uid, race_date, racecourse, capture_str, mins_to_r1,
        turf_going, awt_going, penetrometer, moisture, weather_summary,
        straight_wind, wind_grade,
        " | ".join(sector_details[:6]) if sector_details else "尚未有分點讀數",
        "｜".join(notes_parts)
    ]


# ==========================================
# 4. 排位、PDF、晨操、試閘、賽績與競賽事件模組
# ==========================================

def extract_track_detail(text: str) -> str:
    if "全天候跑道" in text:
        return "全天候跑道"
    m = re.search(r'草地\s*[-－–]?\s*["「『“\']?\s*([ABC](?:\+[23])?)\s*["」』”\']?\s*賽道', text)
    if m:
        return f'草地"{m.group(1)}"賽道'
    return ""


def parse_starter_pdf_structured(session: requests.Session, race_date: str, race_no: int, runners: list):
    yyyymmdd = race_date.replace("/", "").replace("-", "")
    pdf_url = f"https://racing.hkjc.com/racing/content/PDF/RaceCard/{yyyymmdd}_starter_r{race_no}_chi.pdf"
    race_meta = {"race_class": "", "distance": "", "course_detail": ""}
    stats_by_brand = {}

    try:
        resp = session.get(pdf_url, timeout=15)
        if resp.status_code != 200 or not resp.content.startswith(b"%PDF"):
            print(f"第 {race_no} 場排位 PDF 尚未發布或不可用 ({resp.status_code})")
            return race_meta, stats_by_brand

        reader = PdfReader(BytesIO(resp.content))
        raw_text = "\n".join(p.extract_text() or "" for p in reader.pages)
        clean_text = re.sub(r"[ \t]+", " ", raw_text)

        header_zone = clean_text[:550]
        m_cls = re.search(r"(第[一二三四五]班|新馬賽|一級賽|二級賽|三級賽|四歲馬經典賽事)", header_zone)
        if m_cls:
            race_meta["race_class"] = m_cls.group(1)
        m_dist = re.search(r"(\d{3,4})\s*米", header_zone)
        if m_dist:
            race_meta["distance"] = int(m_dist.group(1))
        race_meta["course_detail"] = extract_track_detail(header_zone)

        anchors = []
        for it in runners:
            bno = it["brand_no"]
            hname = it["horse_name"]
            letter = bno[0]
            num_no_zero = str(int(bno[1:]))
            pattern = re.compile(rf"{re.escape(hname)}\s+{letter}0*{num_no_zero}\b")
            m = pattern.search(clean_text)
            if not m:
                m = re.search(rf"\b{letter}0*{num_no_zero}\b", clean_text)
            if m:
                anchors.append((m.start(), bno))

        anchors.sort(key=lambda x: x[0])

        def extract_kv(text: str, pattern: str) -> str:
            m = re.search(pattern, text)
            return m.group(1).strip() if m else ""

        for idx, (start_pos, bno) in enumerate(anchors):
            end_pos = anchors[idx + 1][0] if idx + 1 < len(anchors) else len(clean_text)
            flat = re.sub(r"\s+", " ", clean_text[start_pos:end_pos]).strip()

            eng_name, sex_color, dam, wins_summary = "", "", "", ""
            m_head = re.search(
                r"[A-Z]\d{2,3}\s+([A-Z0-9\s'&-]+?)\s+\([A-Z]{2,3}\)\s+(\d+\s+[a-z/]+\s+[a-z]+)\s+(?:PP|PPG|ISG|GR)",
                flat
            )
            if m_head:
                eng_name = m_head.group(1).strip()
                sex_color = m_head.group(2).strip()

            m_dam = re.search(r"[—–-]\s*([^()]+?(?:\([A-Z]+\))?)\s+by\s+", flat)
            if m_dam:
                dam = m_dam.group(1).strip()

            if re.search(r"(?:ﬁ|fi)rst start in a HKJC race", flat, re.I):
                wins_summary = "初出新馬(在港首戰)"
            else:
                m_win = re.search(r"Wins?:\s*(.+?)(?=\s*馬主|\s*OWNER|$)", flat)
                if m_win:
                    wins_summary = m_win.group(1).strip().rstrip(".")

            stats_by_brand[bno] = {
                "eng_name": eng_name,
                "sex_color": sex_color,
                "dam": dam,
                "wins_summary": wins_summary,
                "pre_import": extract_kv(flat, r"進口前\s*[：:]\s*([^\s]+)"),
                "hk_total": extract_kv(flat, r"本會賽績\s*[：:]\s*([^\s]+)"),
                "season_rec": extract_kv(flat, r"\b\d{2}/\d{2}\s*[：:]\s*([^\s]+)"),
                "st_rec": extract_kv(flat, r"(?:^|\s)田\s*[：:]\s*([^\s]+)"),
                "hv_rec": extract_kv(flat, r"(?:^|\s)谷\s*[：:]\s*([^\s]+)"),
                "awt_rec": extract_kv(flat, r"(?:^|\s)泥\s*[：:]\s*([^\s]+)"),
                "dist_rec": extract_kv(flat, r"(?:^|\s)同程\s*[：:]\s*([^\s]+)"),
                "cd_rec": extract_kv(flat, r"同場同程\s*[：:]\s*([^\s]+)"),
                "class_rec": extract_kv(flat, r"同級別\s*[：:]\s*([^\s]+)"),
                "jockey_rec": extract_kv(flat, r"(?:^|\s)同騎\s*[：:]\s*([^\s]+)"),
                "jt_rec": extract_kv(flat, r"同騎練\s*[：:]\s*([^\s]+)"),
                "gf_rec": extract_kv(flat, r"快地\s*[：:]\s*([^\s]+)"),
                "g_rec": extract_kv(flat, r"好地\s*[：:]\s*([^\s]+)"),
                "gy_rec": extract_kv(flat, r"黏地\s*[：:]\s*([^\s]+)"),
                "s_rec": extract_kv(flat, r"軟/爛地\s*[：:]\s*([^\s]+)"),
                "fresh_rec": extract_kv(flat, r"久休復出\s*[：:]\s*([^\s]+)")
            }

        print(f"第 {race_no} 場排位 PDF 解析完成：{len(stats_by_brand)} 駒。")
    except Exception as e:
        print(f"第 {race_no} 場排位 PDF 解析異常: {e}")

    return race_meta, stats_by_brand


def parse_racecard_page(page, url: str, default_course: str, race_no: int):
    safe_goto(page, url, wait_table_ms=10000)
    soup = BeautifulSoup(page.content(), "html.parser")

    full_text = soup.get_text(" ", strip=True)
    m_zone = re.search(rf"第\s*{race_no}\s*場(.{{0,400}})", full_text)
    header_snippet = m_zone.group(1) if m_zone else full_text[:550]

    dist_m = re.search(r"(\d{3,4})\s*米", header_snippet)
    distance = int(dist_m.group(1)) if dist_m else ""

    class_m = re.search(r"(第[一二三四五]班|新馬賽|一級賽|二級賽|三級賽|四歲馬經典賽事)", header_snippet)
    race_class = class_m.group(1) if class_m else ""

    trk = extract_track_detail(header_snippet)
    course_label = f"{default_course} ({trk})" if trk else default_course

    col_map = {}
    target_table = None
    for tbl in soup.find_all("table"):
        header_tr = tbl.find("tr")
        if not header_tr:
            continue
        headers = [c.get_text(" ", strip=True) for c in header_tr.find_all(["th", "td"])]
        if "馬匹編號" in headers and "馬名" in headers:
            target_table = tbl
            for idx, h in enumerate(headers):
                col_map[h] = idx
            break

    runners = []
    if target_table:
        for tr in target_table.find_all("tr")[1:]:
            cells = tr.find_all(["td", "th"])
            if not cells:
                continue
            tds = [c.get_text(" ", strip=True) for c in cells]
            if not tds or not tds[0].isdigit():
                continue

            a_horse = tr.find("a", href=re.compile(r"horseid=", re.I))
            if not a_horse:
                continue
            m_id = re.search(r"horseid=([A-Z0-9_]+)", a_horse["href"], re.I)
            if not m_id:
                continue

            horse_id = m_id.group(1).upper()
            brand_no = horse_id.split("_")[-1]
            horse_name = a_horse.get_text(strip=True) or brand_no

            def get_col(name_candidates, fallback_idx=None):
                for name in name_candidates:
                    if name in col_map and col_map[name] < len(tds):
                        return tds[col_map[name]]
                if fallback_idx is not None and fallback_idx < len(tds):
                    return tds[fallback_idx]
                return ""

            horse_no = tds[0]
            weight = parse_int(get_col(["負磅", "實際負磅"], 5))
            jockey = get_col(["騎師"], 6)
            raw_draw = parse_int(get_col(["檔位"], 8))
            trainer = get_col(["練馬師"], 9)
            gear = get_col(["配備"], 20)
            if gear in ("PP", "PPG", "ISG"):
                gear = ""

            is_scr = "退出" in " ".join(tds)
            runners.append({
                "horse_no": horse_no,
                "horse_id": horse_id,
                "brand_no": brand_no,
                "horse_name": horse_name,
                "raw_draw": raw_draw if isinstance(raw_draw, int) else 0,
                "weight": weight,
                "jockey": jockey,
                "trainer": trainer,
                "gear": gear,
                "is_scr": is_scr
            })

    return {
        "course_label": course_label,
        "distance": distance,
        "race_class": race_class,
        "runners": runners
    }


def scrape_notes_by_horse(page, url: str, runners: list) -> dict:
    safe_goto(page, url, wait_table_ms=3000)
    soup = BeautifulSoup(page.content(), "html.parser")

    name_to_hid = {it["horse_name"]: it["horse_id"] for it in runners}
    no_to_hid = {it["horse_no"]: it["horse_id"] for it in runners}
    brand_to_hid = {it["brand_no"]: it["horse_id"] for it in runners}

    notes_map = {}
    for tr in soup.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        if len(tds) < 2:
            continue
        joined = " ".join(tds)
        if any(h in joined for h in ("馬匹編號", "日期", "馬名")) and len(tds) <= 6 and not any(c.isdigit() for c in tds[0]):
            continue

        matched_hid = None
        a_tag = tr.find("a", href=re.compile(r"horseid=", re.I))
        if a_tag:
            m_id = re.search(r"horseid=([A-Z0-9_]+)", a_tag["href"], re.I)
            if m_id:
                matched_hid = m_id.group(1).upper()

        if not matched_hid:
            m_b = re.search(r"\b([A-Z]\d{3})\b", joined)
            if m_b and m_b.group(1) in brand_to_hid:
                matched_hid = brand_to_hid[m_b.group(1)]

        if not matched_hid:
            for hname, hid in name_to_hid.items():
                if hname and hname in joined:
                    matched_hid = hid
                    break

        if not matched_hid and tds[0].isdigit() and tds[0] in no_to_hid:
            matched_hid = no_to_hid[tds[0]]

        if matched_hid:
            snippet = " ".join(tds[1:]) if tds[0].isdigit() else joined
            snippet = snippet.strip()[:180]
            if snippet:
                notes_map.setdefault(matched_hid, [])
                if snippet not in notes_map[matched_hid]:
                    notes_map[matched_hid].append(snippet)

    return {hid: " ; ".join(v)[:320] for hid, v in notes_map.items()}


def scrape_simple_table_rows(page, url: str):
    safe_goto(page, url, wait_table_ms=3000)
    soup = BeautifulSoup(page.content(), "html.parser")
    rows = []
    for tr in soup.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
        if tds:
            rows.append(tds)
    return rows


def fetch_horse_trials(session: requests.Session, horse_id: str, horse_name: str, limit: int = 8) -> list:
    url = f"https://racing.hkjc.com/zh-hk/local/information/trackworkresult?cboview=2&horseid={horse_id}"
    brand_no = horse_id.split("_")[-1]
    trials = []
    try:
        resp = session.get(url, timeout=15)
        resp.encoding = "utf-8"
        soup = BeautifulSoup(resp.text, "html.parser")
        for tr in soup.find_all("tr"):
            tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
            if len(tds) >= 4 and "試閘" in tds[1]:
                t_date = normalize_dmy_to_ymd(tds[0])
                track = tds[2]
                detail = tds[3]
                gear = tds[4] if len(tds) >= 5 else ""
                batch_m = re.search(r"第\s*(\d+)\s*組", detail)
                batch_tag = f"B{batch_m.group(1)}" if batch_m else str(len(trials) + 1)
                t_uid = f"TR_{brand_no}_{t_date}_{batch_tag}"
                trials.append([
                    t_uid, horse_id, brand_no, horse_name,
                    t_date, track, detail[:280], gear, "馬匹試閘專頁"
                ])
                if len(trials) >= limit:
                    break
    except Exception as e:
        print(f"抓取 {horse_id} 試閘紀錄失敗: {e}")
    return trials


def fetch_horse_profile_runs_and_trials(
    session: requests.Session,
    horse_id: str,
    known_name: str = "",
    pdf_info: dict = None,
    seasons_to_keep: int = SEASONS_TO_KEEP
):
    horse_url = f"https://racing.hkjc.com/zh-hk/local/information/horse?horseid={horse_id}&Option=1"
    display_url = f"https://racing.hkjc.com/zh-hk/local/information/horse?horseid={horse_id}"
    brand_no = horse_id.split("_")[-1]
    pdf_info = pdf_info or {}

    resp = session.get(horse_url, timeout=20)
    resp.encoding = "utf-8"
    soup = BeautifulSoup(resp.text, "html.parser")

    name_zh = known_name.strip()
    if not name_zh or name_zh == brand_no:
        for tag in soup.find_all(["td", "div", "span"]):
            txt = tag.get_text(" ", strip=True)
            m_name = re.match(rf"^([^\s(]+)\s*\({brand_no}\)$", txt)
            if m_name:
                name_zh = m_name.group(1)
                break
    if not name_zh:
        name_zh = brand_no

    meta = {}
    for tr in soup.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) >= 3 and tds[1] == ":":
            meta[tds[0].replace(" ", "")] = tds[2]

    raw_import = meta.get("進口類別", "")
    import_type = (
        "PPG" if "自購新馬" in raw_import
        else ("PP" if "自購馬" in raw_import else raw_import)
    )

    hk_total_pdf = pdf_info.get("hk_total", "")
    hk_total_html = meta.get("冠-亞-季-總出賽次數*", meta.get("冠-亞-季-總出賽次數", ""))
    hk_total_final = hk_total_pdf if "(" in hk_total_pdf else (hk_total_html or hk_total_pdf)

    now_str = datetime.now(HKT).strftime("%Y-%m-%d %H:%M")

    profile = [
        horse_id, brand_no, name_zh,
        pdf_info.get("eng_name", ""),
        import_type,
        meta.get("出生地/馬齡", ""),
        pdf_info.get("sex_color") or meta.get("毛色/性別", ""),
        meta.get("父系", ""),
        pdf_info.get("dam") or meta.get("母系", ""),
        meta.get("外祖父", ""),
        meta.get("練馬師", ""),
        parse_int(meta.get("現時評分")),
        parse_int(meta.get("季初評分")),
        pdf_info.get("pre_import", ""),
        hk_total_final,
        pdf_info.get("season_rec", ""),
        pdf_info.get("st_rec", ""),
        pdf_info.get("hv_rec", ""),
        pdf_info.get("awt_rec", ""),
        pdf_info.get("gf_rec", ""),
        pdf_info.get("g_rec", ""),
        pdf_info.get("gy_rec", ""),
        pdf_info.get("s_rec", ""),
        pdf_info.get("fresh_rec", ""),
        pdf_info.get("wins_summary", ""),
        display_url,
        now_str
    ]

    runs = []
    current_season = ""
    seen_seasons = []

    for tbl in soup.find_all("table"):
        txt = tbl.get_text()
        if "場次" in txt and "沿途走位" in txt and "完成時間" in txt:
            for tr in tbl.find_all("tr"):
                tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
                if not tds:
                    continue
                if "馬季" in tds[0]:
                    current_season = tds[0].replace("馬季", "").strip()
                    if current_season and current_season not in seen_seasons:
                        seen_seasons.append(current_season)
                    continue
                if seasons_to_keep > 0 and len(seen_seasons) > seasons_to_keep:
                    break
                if len(tds) >= 18 and tds[0].isdigit():
                    race_no = int(tds[0])
                    s_clean = current_season.replace("/", "") or "NA"
                    run_uid = f"{s_clean}_{race_no}_{brand_no}"
                    dt_str = normalize_dmy_to_ymd(tds[2])
                    runs.append([
                        run_uid, horse_id, brand_no, name_zh, current_season,
                        race_no, dt_str, tds[1], tds[3], parse_int(tds[4]),
                        tds[5], tds[6], parse_int(tds[7]), parse_int(tds[8]),
                        tds[10], tds[11], tds[12], parse_int(tds[13]),
                        tds[14], tds[15], time_str_to_seconds(tds[15]),
                        parse_int(tds[16]), tds[17], "", "", "", "", "", ""
                    ])
            break

    trials = fetch_horse_trials(session, horse_id, name_zh, limit=8)
    return profile, runs, trials


def parse_single_localresult_page(session: requests.Session, date_slash: str, rc: str, r_no: int):
    url = f"https://racing.hkjc.com/zh-hk/local/information/localresults?racedate={date_slash}&Racecourse={rc}&RaceNo={r_no}"
    mapping = {}
    max_rno = r_no
    try:
        resp = session.get(url, timeout=15)
        resp.encoding = "utf-8"
        html = resp.text
        soup = BeautifulSoup(html, "html.parser")

        rnos = [int(x) for x in re.findall(r"RaceNo=(\d+)", html, re.I)]
        if rnos:
            max_rno = max(rnos)

        participants = []
        for tbl in soup.find_all("table"):
            hdrs = [c.get_text(" ", strip=True) for c in tbl.find_all("tr")[0].find_all(["th", "td"])] if tbl.find_all("tr") else []
            if "名次" in hdrs and "馬名" in hdrs and ("騎師" in hdrs or "完成時間" in hdrs):
                for tr in tbl.find_all("tr")[1:]:
                    a = tr.find("a", href=re.compile(r"horseid=", re.I))
                    if not a:
                        continue
                    m_id = re.search(r"horseid=([A-Z0-9_]+)", a["href"], re.I)
                    if not m_id:
                        continue
                    hid = m_id.group(1).upper()
                    brand = hid.split("_")[-1]
                    name = a.get_text(strip=True)
                    participants.append((hid, brand, name))
                break

        if not participants:
            return False, max_rno, mapping

        incidents_by_brand = {}
        incidents_by_hid = {}
        narrative_text = ""

        for tbl in soup.find_all("table"):
            trs = tbl.find_all("tr")
            if not trs:
                continue
            hdrs = [c.get_text(" ", strip=True) for c in trs[0].find_all(["th", "td"])]
            if any("競賽事件" in h for h in hdrs) and any("馬名" in h for h in hdrs):
                for tr in trs[1:]:
                    tds = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                    if len(tds) < 3:
                        continue
                    inc_txt = tds[-1].strip()
                    if not inc_txt:
                        continue
                    a = tr.find("a", href=re.compile(r"horseid=", re.I))
                    if a:
                        m_id = re.search(r"horseid=([A-Z0-9_]+)", a["href"], re.I)
                        if m_id:
                            h_up = m_id.group(1).upper()
                            incidents_by_hid[h_up] = inc_txt
                            incidents_by_brand[h_up.split("_")[-1]] = inc_txt
                            continue
                    m_b = re.search(r"\(([A-Z]\d{3})\)", " ".join(tds))
                    if m_b:
                        incidents_by_brand[m_b.group(1)] = inc_txt

                nxt = tbl.find_next_sibling()
                steps = 0
                while nxt and steps < 5:
                    t_block = nxt.get_text(" ", strip=True)
                    if "沿途走勢評述" in t_block or "派彩" in t_block:
                        break
                    narrative_text += " " + t_block
                    nxt = nxt.find_next_sibling()
                    steps += 1
                break

        for hid, brand, name in participants:
            inc = incidents_by_hid.get(hid) or incidents_by_brand.get(brand) or ""
            if name and f"「{name}」" in narrative_text:
                for sent in re.split(r"[。；]", narrative_text):
                    if f"「{name}」" in sent and sent.strip() and sent.strip() not in inc:
                        inc = f"{inc} {sent.strip()}。".strip()
            final_inc = inc if inc else "無特別事件"
            mapping[hid] = (url, final_inc)
            mapping[brand] = (url, final_inc)

        return True, max_rno, mapping
    except Exception:
        return False, max_rno, mapping


def fetch_results_and_incidents_by_date(session: requests.Session, race_date_ymd: str, course_hint: str = "ST") -> dict:
    if "-" not in race_date_ymd:
        return {}
    date_slash = race_date_ymd.replace("-", "/")
    rc = course_hint if course_hint in ("ST", "HV") else "ST"

    ok, max_rno, merged_map = parse_single_localresult_page(session, date_slash, rc, 1)
    if not ok:
        alt_rc = "HV" if rc == "ST" else "ST"
        ok, max_rno, merged_map = parse_single_localresult_page(session, date_slash, alt_rc, 1)
        if ok:
            rc = alt_rc
        else:
            return {}

    if max_rno > 1:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(parse_single_localresult_page, session, date_slash, rc, r_no)
                for r_no in range(2, max_rno + 1)
            ]
            for fut in as_completed(futs):
                _, _, sub_map = fut.result()
                merged_map.update(sub_map)

    return merged_map


def fetch_sectionals_by_date(page, race_date_ymd: str) -> dict:
    if "-" not in race_date_ymd:
        return {}
    result = {}
    try:
        yyyy, mm, dd = race_date_ymd.split("-")
        url = f"https://racing.hkjc.com/zh-hk/local/information/displaysectionaltime?racedate={dd}/{mm}/{yyyy}&All=True"
        safe_goto(page, url, wait_table_ms=5000)
        soup = BeautifulSoup(page.content(), "html.parser")

        for tbl in soup.find_all("table"):
            items = []
            for tr in tbl.find_all("tr"):
                a = tr.find("a", href=re.compile(r"horseid=", re.I))
                if not a:
                    continue
                m = re.search(r"horseid=([A-Z0-9_]+)", a["href"], re.I)
                if not m:
                    continue
                hid = m.group(1).upper()
                raw_txt = tr.get_text(" ", strip=True)
                secs = [float(x) for x in re.findall(r"(?<![.:])\b\d{2}\.\d{2}\b(?![.:])", raw_txt)]

                matched = None
                for i in range(len(secs) - 3, -1, -1):
                    s400, s_pen, s200 = secs[i], secs[i + 1], secs[i + 2]
                    if 18.0 <= s400 <= 32.0 and 9.0 <= s_pen <= 18.0 and 9.0 <= s200 <= 18.0:
                        if abs((s_pen + s200) - s400) <= 0.06:
                            matched = (s400, s200, round(s200 - s_pen, 2))
                            break
                if matched:
                    items.append({
                        "hid": hid,
                        "last_400": matched[0],
                        "last_200": matched[1],
                        "delta": matched[2]
                    })

            if items:
                items.sort(key=lambda x: x["last_400"])
                for idx, it in enumerate(items):
                    result[it["hid"]] = (it["last_400"], it["last_200"], it["delta"], idx + 1)
    except Exception as e:
        print(f"讀取 {race_date_ymd} 分段時間失敗: {e}")
    return result


def upsert_sheet_rows(ws, key_col_idx: int, new_rows: list, sort_fn=None, preserve_nonempty: bool = True):
    if not new_rows:
        return

    all_values = ws.get_all_values()
    header = SCHEMAS.get(ws.title, all_values[0])
    target_len = len(header)

    data_rows = []
    for row in all_values[1:]:
        if not any(str(c).strip() for c in row):
            continue
        r = list(row[:target_len])
        while len(r) < target_len:
            r.append("")
        data_rows.append(r)

    original_count = len(data_rows)
    index_map = {}
    for idx, row in enumerate(data_rows):
        if len(row) > key_col_idx and str(row[key_col_idx]).strip():
            index_map[str(row[key_col_idx]).strip()] = idx

    for r in new_rows:
        row_norm = list(r[:target_len])
        while len(row_norm) < target_len:
            row_norm.append("")
        key = str(row_norm[key_col_idx]).strip()
        if not key:
            continue
        if key in index_map:
            existing = data_rows[index_map[key]]
            if preserve_nonempty:
                merged = [
                    row_norm[i] if str(row_norm[i]).strip() != "" else existing[i]
                    for i in range(target_len)
                ]
                data_rows[index_map[key]] = merged
            else:
                data_rows[index_map[key]] = row_norm
        else:
            index_map[key] = len(data_rows)
            data_rows.append(row_norm)

    if len(data_rows) < original_count:
        raise RuntimeError(f"安全熔斷：工作表 {ws.title} 寫入列數異常減少 ({original_count} -> {len(data_rows)})，已中止寫入。")

    if sort_fn:
        data_rows.sort(key=sort_fn)

    safe_write_sheet(ws, [header] + data_rows)


def upsert_sheet_rows_by_composite_key(
    ws, key_col_indices: tuple, new_rows: list, sort_fn=None, preserve_nonempty: bool = False
):
    """依複合鍵（例如 (賽日, 馬場) 或 (賽日, 場次)）原地覆蓋更新，每個賽日僅保留最新 1 筆快照，並自動合併舊重複列"""
    if not new_rows:
        return

    all_values = ws.get_all_values()
    header = SCHEMAS.get(ws.title, all_values[0])
    target_len = len(header)

    dedup_rows = []
    index_map = {}
    for row in all_values[1:]:
        if not any(str(c).strip() for c in row):
            continue
        r = list(row[:target_len])
        while len(r) < target_len:
            r.append("")
        comp_key = tuple(str(r[idx]).strip() for idx in key_col_indices if idx < len(r))
        if not all(comp_key):
            dedup_rows.append(r)
            continue
        if comp_key in index_map:
            dedup_rows[index_map[comp_key]] = r
        else:
            index_map[comp_key] = len(dedup_rows)
            dedup_rows.append(r)

    for r in new_rows:
        row_norm = list(r[:target_len])
        while len(row_norm) < target_len:
            row_norm.append("")
        comp_key = tuple(str(row_norm[idx]).strip() for idx in key_col_indices if idx < len(row_norm))
        if not all(comp_key):
            continue
        if comp_key in index_map:
            existing = dedup_rows[index_map[comp_key]]
            if preserve_nonempty:
                merged = [
                    row_norm[i] if str(row_norm[i]).strip() != "" else existing[i]
                    for i in range(target_len)
                ]
                dedup_rows[index_map[comp_key]] = merged
            else:
                dedup_rows[index_map[comp_key]] = row_norm
        else:
            index_map[comp_key] = len(dedup_rows)
            dedup_rows.append(row_norm)

    if sort_fn:
        dedup_rows.sort(key=sort_fn)

    safe_write_sheet(ws, [header] + dedup_rows)


def replace_racedate_and_accumulate(ws, race_date: str, new_entries: list):
    if not new_entries:
        return

    all_values = ws.get_all_values()
    header = SCHEMAS[ws.title]
    target_len = len(header)

    kept_rows = []
    for row in all_values[1:]:
        if not any(str(c).strip() for c in row):
            continue
        r = list(row[:target_len])
        while len(r) < target_len:
            r.append("")
        if str(r[1]).strip() != race_date:
            kept_rows.append(r)

    combined = kept_rows + new_entries

    def card_sort_key(r):
        dt = str(r[1]).strip()
        inv_dt = "".join(chr(255 - ord(c)) for c in dt) if dt else "\xff"
        try:
            rno = int(r[2])
        except (ValueError, TypeError):
            rno = 99
        try:
            hno = int(r[6])
        except (ValueError, TypeError):
            hno = 99
        return (inv_dt, rno, hno)

    combined.sort(key=card_sort_key)
    safe_write_sheet(ws, [header] + combined)


def runs_sort_key(row):
    hid = str(row[1]) if len(row) > 1 else ""
    dt = str(row[6]) if len(row) > 6 else ""
    try:
        rno = int(row[5])
    except (ValueError, TypeError):
        rno = 0
    inv_dt = "".join(chr(255 - ord(c)) for c in dt) if dt else "\xff"
    return (hid, inv_dt, -rno)


def trials_sort_key(row):
    hid = str(row[1]) if len(row) > 1 else ""
    dt = str(row[4]) if len(row) > 4 else ""
    inv_dt = "".join(chr(255 - ord(c)) for c in dt) if dt else "\xff"
    return (hid, inv_dt)


def weather_sort_key(row):
    dt = str(row[1]) if len(row) > 1 else ""
    ts = str(row[3]) if len(row) > 3 else ""
    inv_dt = "".join(chr(255 - ord(c)) for c in dt) if dt else "\xff"
    inv_ts = "".join(chr(255 - ord(c)) for c in ts) if ts else "\xff"
    return (inv_dt, inv_ts)


def backfill_results_and_sectionals(ws_runs, page, session: requests.Session, max_dates: int, t0: float):
    latest_runs_vals = ws_runs.get_all_values()
    if len(latest_runs_vals) < 2:
        return

    target_len = len(SCHEMAS["歷季賽績庫"])
    dates_need_sec = set()
    dates_need_res = set()
    course_hint_by_date = {}

    for r in latest_runs_vals[1:]:
        if len(r) < 7 or not r[6] or "-" not in r[6]:
            continue
        dt = r[6].strip()
        trk_txt = str(r[8]) if len(r) > 8 else ""
        if dt not in course_hint_by_date:
            course_hint_by_date[dt] = "HV" if "跑馬地" in trk_txt else "ST"

        if len(r) < 24 or not str(r[23]).strip():
            dates_need_sec.add(dt)
        if len(r) < 29 or not str(r[27]).strip() or not str(r[28]).strip():
            dates_need_res.add(dt)

    candidate_dates = sorted(dates_need_sec | dates_need_res, reverse=True)[:max_dates]
    if not candidate_dates:
        return

    print(f"[{round(time.time() - t0, 1)}s] 補齊最新 {len(candidate_dates)} 個賽日的賽果URL、競賽事件與末段時間...")
    sec_by_date = {}
    res_by_date = {}

    for d_ymd in candidate_dates:
        if d_ymd in dates_need_res:
            res_by_date[d_ymd] = fetch_results_and_incidents_by_date(
                session, d_ymd, course_hint_by_date.get(d_ymd, "ST")
            )
        if d_ymd in dates_need_sec:
            sec_by_date[d_ymd] = fetch_sectionals_by_date(page, d_ymd)

    updated_all_runs = []
    sec_filled, res_filled = 0, 0
    for r in latest_runs_vals[1:]:
        if not any(str(c).strip() for c in r):
            continue
        row = list(r[:target_len])
        while len(row) < target_len:
            row.append("")
        dt = row[6].strip()
        hid = row[1].strip()
        bno = row[2].strip()

        if not str(row[23]).strip() and dt in sec_by_date:
            sec_info = sec_by_date[dt].get(hid)
            if sec_info:
                row[23], row[24], row[25], row[26] = sec_info
                sec_filled += 1

        if (not str(row[27]).strip() or not str(row[28]).strip()) and dt in res_by_date:
            res_info = res_by_date[dt].get(hid) or res_by_date[dt].get(bno)
            if res_info:
                if not str(row[27]).strip():
                    row[27] = res_info[0]
                if not str(row[28]).strip():
                    row[28] = res_info[1]
                res_filled += 1

        updated_all_runs.append(row)

    updated_all_runs.sort(key=runs_sort_key)
    safe_write_sheet(ws_runs, [SCHEMAS["歷季賽績庫"]] + updated_all_runs)
    print(f"[{round(time.time() - t0, 1)}s] 補齊完成：賽果URL/競賽事件 {res_filled} 筆，末段秒數 {sec_filled} 筆。")


# ==========================================
# 5. 四大執行入口 (weather / odds / prerace / postrace)
# ==========================================

def run_weather(ss, page, race_date: str, racecourse: str, max_race: int, r1_dt=None):
    """賽日天氣與跑道監測＋即時 WIN/PLA/QIN/QPL 賠率快照（每賽日僅保留最新 1 筆覆蓋更新）"""
    now_hkt = datetime.now(HKT)
    today_str = now_hkt.strftime("%Y/%m/%d")

    if not FORCE_WEATHER:
        if race_date != today_str:
            print(f"今日 ({today_str}) 非活躍賽日 ({race_date})，略過天氣與賠率監測。")
            return
        if r1_dt:
            mins_to_r1 = (r1_dt - now_hkt).total_seconds() / 60.0
            end_buffer_mins = -(max_race * 35 + 30)
            if not (end_buffer_mins <= mins_to_r1 <= 160):
                print(
                    f"目前時間 {now_hkt.strftime('%H:%M')} 距離頭場 ({r1_dt.strftime('%H:%M')}) "
                    f"約 {int(round(mins_to_r1))} 分鐘，不在「開賽前2小時至尾場」監測窗口，略過。"
                )
                return

    ws_weather = ss.worksheet("天氣與跑道監測")
    row = scrape_windtracker_snapshot(page, race_date, racecourse, r1_dt)
    # 依複合鍵 (賽日=col 1, 馬場=col 2) 覆蓋寫入，每個賽日僅保留最新 1 筆快照
    upsert_sheet_rows_by_composite_key(ws_weather, (1, 2), [row], sort_fn=weather_sort_key, preserve_nonempty=False)
    print(f"天氣與跑道監測覆蓋更新成功：{row[0]} | {row[5]} | 硬度:{row[7]} | {row[10]}")

    # 同步抓取當下各場 WIN / PLA / QIN / QPL 賠率走勢快照（覆蓋同賽日同場次舊快照）
    capture_all_races_odds(ss, page, race_date, racecourse, max_race, r1_dt)


def run_prerace(ss, page, session: requests.Session, race_date: str, racecourse: str, max_race: int, r1_dt=None):
    t0 = time.time()
    ws_card = ss.worksheet("當日排位與晨操")
    ws_horse = ss.worksheet("馬匹檔案")
    ws_runs = ss.worksheet("歷季賽績庫")
    ws_trials = ss.worksheet("試閘明細庫")
    ws_weather = ss.worksheet("天氣與跑道監測")
    ws_ctime = ss.worksheet("跑道標準與紀錄時間")

    ctime_vals = ws_ctime.get_all_values()
    need_ctime = FORCE_COURSE_TIME or len(ctime_vals) < 10
    if not need_ctime and len(ctime_vals) >= 2 and len(ctime_vals[1]) >= 13:
        try:
            last_dt = datetime.strptime(ctime_vals[1][12][:10], "%Y-%m-%d").replace(tzinfo=HKT)
            if (datetime.now(HKT) - last_dt).days >= 7:
                need_ctime = True
        except ValueError:
            need_ctime = True

    if need_ctime:
        try:
            ctime_rows = scrape_course_standards_and_records(page)
            if ctime_rows:
                safe_write_sheet(ws_ctime, [SCHEMAS["跑道標準與紀錄時間"]] + ctime_rows)
        except Exception as e:
            print(f"更新跑道標準與紀錄時間失敗: {e}")

    today_hkt = datetime.now(HKT).strftime("%Y-%m-%d")
    horses_with_trials = {
        r[1] for r in ws_trials.get_all_values()[1:] if len(r) >= 2 and str(r[1]).strip()
    }
    updated_today = set()
    if not FORCE_REFRESH and len(horses_with_trials) > 0:
        for r in ws_horse.get_all_values()[1:]:
            if (
                len(r) >= 27
                and r[26].startswith(today_hkt)
                and str(r[2]).strip() != str(r[1]).strip()
                and (str(r[24]).strip() != "" or r[0] in horses_with_trials)
            ):
                updated_today.add(r[0])

    all_entries = []
    discovered_horses = {}
    yyyymmdd = race_date.replace("/", "").replace("-", "")

    for r_no in range(1, max_race + 1):
        base_q = f"racedate={race_date}&Racecourse={racecourse}&RaceNo={r_no}"
        card_info = parse_racecard_page(
            page,
            f"https://racing.hkjc.com/zh-hk/local/information/racecard?{base_q}",
            racecourse,
            r_no
        )
        runners = card_info["runners"]
        pdf_meta, pdf_stats_map = parse_starter_pdf_structured(
            session, race_date, r_no, runners
        )

        race_class = pdf_meta["race_class"] or card_info["race_class"]
        distance = pdf_meta["distance"] or card_info["distance"]
        course_label = (
            f"{racecourse} ({pdf_meta['course_detail']})"
            if pdf_meta["course_detail"] else card_info["course_label"]
        )

        tw_rows = scrape_simple_table_rows(
            page, f"https://racing.hkjc.com/zh-hk/local/information/localtrackwork?{base_q}"
        )
        ef_by_hid = scrape_notes_by_horse(
            page, f"https://racing.hkjc.com/zh-hk/local/information/exceptionalfactors?{base_q}", runners
        )
        vet_by_hid = scrape_notes_by_horse(
            page, f"https://racing.hkjc.com/zh-hk/local/information/veterinaryrecord?{base_q}", runners
        )

        tw_text_by_no = {}
        for r in tw_rows:
            if r and r[0].isdigit():
                tw_text_by_no[r[0]] = " ".join(r[1:])

        scratched_draws = [it["raw_draw"] for it in runners if it["is_scr"] and it["raw_draw"]]

        for item in runners:
            if item["is_scr"]:
                continue

            hid = item["horse_id"]
            bno = item["brand_no"]
            hname = item["horse_name"]
            hno = item["horse_no"]
            pinfo = pdf_stats_map.get(bno, {})
            discovered_horses[hid] = (hname, pinfo)

            rd = item["raw_draw"]
            actual_draw = rd - sum(1 for sd in scratched_draws if sd < rd) if rd else ""

            tw_raw = tw_text_by_no.get(hno, "")
            fast_cnt = len(re.findall(r"\b\d{2}\.\d\b", tw_raw))
            jockey_name = item["jockey"]
            jockey_base = jockey_name.split("(")[0].strip()
            jockey_trial = "是" if (jockey_base and jockey_base in tw_raw) else "否/助手"

            card_uid = f"{yyyymmdd}_R{r_no}_{bno}"

            all_entries.append([
                card_uid, race_date, r_no, course_label, distance, race_class,
                hno, hid, bno, hname, rd, actual_draw,
                item["weight"], jockey_name, item["gear"],
                fast_cnt, jockey_trial,
                ef_by_hid.get(hid, ""),
                vet_by_hid.get(hid, ""),
                pinfo.get("dist_rec", ""),
                pinfo.get("cd_rec", ""),
                pinfo.get("class_rec", ""),
                pinfo.get("jockey_rec", ""),
                pinfo.get("jt_rec", "")
            ])

    replace_racedate_and_accumulate(ws_card, race_date, all_entries)
    print(f"[{round(time.time() - t0, 1)}s] 當日排位與晨操（累積模式，今日 {len(all_entries)} 筆已置頂）寫入完成。")

    target_horses = [
        (hid, hname, pinfo)
        for hid, (hname, pinfo) in sorted(discovered_horses.items())
        if hid not in updated_today
    ]

    if target_horses:
        new_profiles = []
        raw_runs = []
        all_trials = []

        with ThreadPoolExecutor(max_workers=4) as pool:
            future_map = {
                pool.submit(
                    fetch_horse_profile_runs_and_trials, session, hid, hname, pinfo, SEASONS_TO_KEEP
                ): (hid, hname)
                for hid, hname, pinfo in target_horses
            }
            for fut in as_completed(future_map):
                hid, hname = future_map[fut]
                try:
                    prof, runs, trials = fut.result()
                    new_profiles.append(prof)
                    raw_runs.extend(runs)
                    all_trials.extend(trials)
                except Exception as e:
                    print(f"抓取 {hid} ({hname}) 失敗: {e}")

        upsert_sheet_rows(ws_horse, 0, new_profiles, sort_fn=lambda r: str(r[0]), preserve_nonempty=True)
        upsert_sheet_rows(ws_runs, 0, raw_runs, sort_fn=runs_sort_key, preserve_nonempty=True)
        upsert_sheet_rows(ws_trials, 0, all_trials, sort_fn=trials_sort_key, preserve_nonempty=True)
        print(
            f"[{round(time.time() - t0, 1)}s] 累積同步完成：更新馬匹 {len(new_profiles)} 匹、"
            f"合併賽績 {len(raw_runs)} 筆、合併試閘 {len(all_trials)} 筆。"
        )
    else:
        print(f"[{round(time.time() - t0, 1)}s] 今日出賽馬均已同步過，直接進入賽果URL/競賽事件/分段補齊。")

    backfill_results_and_sectionals(ws_runs, page, session, MAX_HIST_DATES_PER_RUN, t0)

    try:
        w_row = scrape_windtracker_snapshot(page, race_date, racecourse, r1_dt)
        upsert_sheet_rows_by_composite_key(ws_weather, (1, 2), [w_row], sort_fn=weather_sort_key, preserve_nonempty=False)
    except Exception as e:
        print(f"順帶抓取基準天氣失敗: {e}")

    # 若彩池已開售，順帶抓取最新賠率快照並覆蓋同賽日同場次舊列
    try:
        capture_all_races_odds(ss, page, race_date, racecourse, max_race, r1_dt)
    except Exception as e:
        print(f"順帶抓取基準賠率失敗: {e}")

    print(f"[{round(time.time() - t0, 1)}s] 賽前累積同步全數完成。")


def run_postrace(ss, page, session: requests.Session, detected_date: str):
    t0 = time.time()
    ws_card = ss.worksheet("當日排位與晨操")
    ws_horse = ss.worksheet("馬匹檔案")
    ws_runs = ss.worksheet("歷季賽績庫")

    now_hkt = datetime.now(HKT)
    today_slash = now_hkt.strftime("%Y/%m/%d")
    yesterday_slash = (now_hkt - timedelta(days=1)).strftime("%Y/%m/%d")

    card_rows = ws_card.get_all_values()[1:]
    horses_by_date = {}
    for r in card_rows:
        if len(r) >= 10 and str(r[1]).strip() and str(r[7]).strip():
            dt_s = str(r[1]).strip()
            horses_by_date.setdefault(dt_s, {})[r[7].strip()] = r[9].strip()

    target_dates = [d for d in sorted(horses_by_date.keys(), reverse=True) if d in (today_slash, yesterday_slash)]
    if not target_dates and detected_date in horses_by_date and detected_date <= today_slash:
        target_dates = [detected_date]

    if not target_dates:
        print(f"今日 ({today_slash}) 無待入庫之完賽排位，略過賽後入庫。")
        return

    for t_date in target_dates:
        day_horses = horses_by_date[t_date]
        print(f"[{round(time.time() - t0, 1)}s] 賽後入庫：重抓 {t_date} 共 {len(day_horses)} 匹出賽馬最新賽果...")
        new_profiles = []
        raw_runs = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            future_map = {
                pool.submit(
                    fetch_horse_profile_runs_and_trials, session, hid, hname, {}, SEASONS_TO_KEEP
                ): (hid, hname)
                for hid, hname in sorted(day_horses.items())
            }
            for fut in as_completed(future_map):
                hid, hname = future_map[fut]
                try:
                    prof, runs, _ = fut.result()
                    new_profiles.append(prof)
                    raw_runs.extend(runs)
                except Exception as e:
                    print(f"賽後抓取 {hid} ({hname}) 失敗: {e}")

        upsert_sheet_rows(ws_horse, 0, new_profiles, sort_fn=lambda r: str(r[0]), preserve_nonempty=True)
        upsert_sheet_rows(ws_runs, 0, raw_runs, sort_fn=runs_sort_key, preserve_nonempty=True)

    backfill_results_and_sectionals(ws_runs, page, session, MAX_HIST_DATES_PER_RUN, t0)
    print(f"[{round(time.time() - t0, 1)}s] 賽後入庫、競賽事件與分段補齊全數完成。")


def main():
    ss = connect_sheets()
    session = create_http_session()
    mode = os.environ.get("RUN_MODE", "prerace")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"]
        )
        context = browser.new_context(
            user_agent=HEADERS["User-Agent"],
            locale="zh-HK",
            timezone_id="Asia/Hong_Kong",
            viewport={"width": 1280, "height": 800}
        )
        page = context.new_page()
        r_date, r_course, max_race, r1_dt = detect_active_meeting(page)
        r1_str = r1_dt.strftime("%H:%M") if r1_dt else "未知"
        print(f"目標賽日: {r_date} | 馬場: {r_course} | 場數: {max_race} | 頭場: {r1_str} | 模式: {mode}")
        if mode == "odds":
            if r_date:
                capture_all_races_odds(ss, page, r_date, r_course, max_race, r1_dt)
        elif mode == "weather":
            if r_date:
                run_weather(ss, page, r_date, r_course, max_race, r1_dt)
        elif mode == "postrace":
            run_postrace(ss, page, session, r_date)
        else:
            if r_date:
                run_prerace(ss, page, session, r_date, r_course, max_race, r1_dt)
        browser.close()


if __name__ == "__main__":
    main()
